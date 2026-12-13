from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import shutil

import pytest

from app.main import create_app
from client_support import RoleAwareTestClient
from stella.memory.models import FactRecord, Lifecycle, MemoryLayer, MemoryRecord, MemoryTier, ScopeKind
from stella.memory.retrieval import HashEmbeddingProvider, HybridRetriever
from stella.memory.store import MemoryStore

API_KEY = "memory-episodes-test-" + "x" * 40


class Runtime:
    def __init__(self, path):
        self.config = SimpleNamespace(role_id="test-role")
        self.store = MemoryStore(path, default_role_id="test-role").open()
        self.store.register_role_scope(role_id="test-role", scope_id="scope-b")
        self.retriever = HybridRetriever(self.store, embedding_provider=HashEmbeddingProvider())
        self.diagnostics = []

    def record_diagnostic(self, *args):
        self.diagnostics.append(args)

    def close(self):
        self.store.close()


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def add_event(runtime, key, *, scope_id="scope-a", role_id="test-role", entity_ids=("entity-a",), occurred_at=None, expires_at=None):
    occurred_at = occurred_at or iso(datetime.now(timezone.utc))
    record = MemoryRecord(
        memory_id=f"source-{key}", scope_id=scope_id, content=f"Original event body {key}",
        layer=MemoryLayer.EVENT, tier=MemoryTier.HOT, source="test", entity_ids=entity_ids,
        created_at=occurred_at, updated_at=occurred_at, valid_at=occurred_at, role_id=role_id,
        expires_at=expires_at,
    )
    event_id = f"event-{key}"
    runtime.store.put_event(
        record,
        event_id=event_id,
        idempotency_key=f"api-test:{key}",
        scope_id=scope_id,
        content_hash=f"hash-{key}",
        occurred_at=occurred_at,
        payload={"source": "test"},
    )
    return record, event_id


def add_episode(runtime, key, *, scope_id="scope-a", role_id="test-role", entity_ids=("entity-a",), occurred_at=None,
                importance=0.7, dormant=False, expires_at=None, provenance=None, metadata=None):
    occurred_at = occurred_at or iso(datetime.now(timezone.utc))
    source, event_id = add_event(runtime, key, scope_id=scope_id, role_id=role_id, entity_ids=entity_ids, occurred_at=occurred_at)
    record = MemoryRecord(
        memory_id=f"episode-{key}", scope_id=scope_id, content=f"Summary for {key}",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test.consolidation",
        entity_ids=entity_ids, created_at=occurred_at, updated_at=occurred_at,
        valid_at=occurred_at, importance=importance, lifecycle=Lifecycle.CONSOLIDATED, role_id=role_id,
        expires_at=expires_at,
        metadata=metadata or {"consolidation": {"summary_kind": "deterministic_multi_event"}},
        provenance=provenance or {"source_memory_ids": [source.memory_id]},
    )
    runtime.store.put(record)
    if dormant:
        with runtime.store.transaction() as tx:
            tx.execute("UPDATE memory_retention SET dormant_at=? WHERE memory_id=?", (occurred_at, record.memory_id))
    return record, source, event_id


@pytest.fixture
def runtime(tmp_path, migrated_memory_database):
    path = tmp_path / "memory.sqlite3"
    shutil.copyfile(migrated_memory_database("test-role"), path)
    instance = Runtime(path)
    yield instance
    instance.close()


@pytest.fixture
def client(runtime):
    app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY)
    with RoleAwareTestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY},
                             default_query_params={"role_id": "test-role"}) as value:
        yield value


def test_episodes_cursor_pages_are_stable_and_scope_role_bounded(client, runtime):
    occurred_at = "2026-01-01T00:00:00Z"
    expected = []
    for index in range(100):
        record, _, _ = add_episode(runtime, f"page-{index:03d}", occurred_at=occurred_at)
        expected.append(record.memory_id)
    add_episode(runtime, "other-scope", scope_id="scope-b", occurred_at=occurred_at)
    add_episode(runtime, "other-role", role_id="another-role", occurred_at=occurred_at)

    cursor = None
    returned = []
    for _ in range(5):
        params = {"scope_id": "scope-a", "limit": 20}
        if cursor:
            params["before"] = cursor
        response = client.get("/api/v1/memory/episodes", params=params)
        assert response.status_code == 200
        data = response.json()["data"]
        returned.extend(item["id"] for item in data["items"])
        assert data["total_estimate"] == 100
        cursor = data["next_cursor"]
    assert returned == sorted(expected, reverse=True)
    assert len(returned) == len(set(returned)) == 100
    assert cursor is None

    invalid = client.get("/api/v1/memory/episodes", params={"scope_id": "scope-a", "before": "not-a-cursor"})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "INVALID_INPUT"
    invalid_filter = client.get("/api/v1/memory/episodes", params={
        "scope_id": "scope-a", "importance_min": 0.9, "importance_max": 0.1,
    })
    assert invalid_filter.status_code == 422
    assert invalid_filter.json()["error"]["code"] == "INVALID_INPUT"


def test_episode_total_estimate_does_not_decrease_during_cursor_traversal(client, runtime):
    older, _, _ = add_episode(runtime, "estimate-older", occurred_at="2026-01-01T00:00:00Z")
    add_episode(runtime, "estimate-newer", occurred_at="2026-01-02T00:00:00Z")

    first = client.get("/api/v1/memory/episodes", params={"scope_id": "scope-a", "limit": 1}).json()["data"]
    assert first["total_estimate"] == 2
    assert first["next_cursor"]

    with runtime.store.transaction() as tx:
        tx.execute("UPDATE memories SET lifecycle='tombstoned' WHERE memory_id=?", (older.memory_id,))

    next_page = client.get("/api/v1/memory/episodes", params={
        "scope_id": "scope-a", "limit": 1, "before": first["next_cursor"],
    })
    assert next_page.status_code == 200
    assert next_page.json()["data"]["total_estimate"] >= first["total_estimate"]


def test_episode_time_entity_and_importance_filters_run_before_page_limit(client, runtime):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(30):
        occurred_at = iso(base + timedelta(seconds=index))
        entity_ids = ("selected",) if index < 15 else ("other",)
        add_episode(runtime, f"filter-{index:03d}", entity_ids=entity_ids, occurred_at=occurred_at,
                    importance=0.8 if index < 15 else 0.2)
    response = client.get("/api/v1/memory/episodes", params={
        "scope_id": "scope-a", "limit": 10, "entity_id": "selected", "importance_min": 0.7,
        "occurred_after": iso(base), "occurred_before": iso(base + timedelta(days=1)),
    })
    data = response.json()["data"]
    assert response.status_code == 200
    assert data["total_estimate"] == 15, data
    assert len(data["items"]) == 10
    assert all(item["entity_ids"] == ["selected"] and item["importance"] == 0.8 for item in data["items"])


def test_dormant_episode_is_hidden_by_default_but_evidence_is_original_and_scope_checked(client, runtime):
    episode, source, event_id = add_episode(runtime, "dormant", occurred_at="2026-01-01T00:00:00Z", dormant=True)
    default_page = client.get("/api/v1/memory/episodes?scope_id=scope-a").json()["data"]
    assert episode.memory_id not in {item["id"] for item in default_page["items"]}
    explicit_page = client.get("/api/v1/memory/episodes?scope_id=scope-a&include_dormant=true").json()["data"]
    assert explicit_page["items"][0]["dormant"] is True
    evidence = client.get(f"/api/v1/memory/episodes/{episode.memory_id}/evidence?scope_id=scope-a")
    assert evidence.status_code == 200
    data = evidence.json()["data"]
    assert data["count"] == 1
    assert data["items"][0] == {
        "id": event_id,
        "memory_id": source.memory_id,
        "occurred_at": "2026-01-01T00:00:00Z",
        "content": source.content,
        "entity_ids": ["entity-a"],
    }
    assert client.get(f"/api/v1/memory/episodes/{episode.memory_id}/evidence?scope_id=scope-b").status_code == 404
    assert client.get("/api/v1/memory/episodes/not-an-episode/evidence?scope_id=scope-a").status_code == 404

    empty_episode = MemoryRecord(
        memory_id="episode-no-evidence", scope_id="scope-a", content="episode without source links",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test.consolidation",
        created_at="2026-01-02T00:00:00Z", updated_at="2026-01-02T00:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED, role_id="test-role",
    )
    runtime.store.put(empty_episode)
    empty_evidence = client.get(
        f"/api/v1/memory/episodes/{empty_episode.memory_id}/evidence?scope_id=scope-a"
    )
    assert empty_evidence.status_code == 200
    assert empty_evidence.json()["data"]["items"] == []
    assert empty_evidence.json()["data"]["total"] == 0
    assert client.get(
        f"/api/v1/memory/episodes/{empty_episode.memory_id}/evidence?scope_id=scope-a&limit=501"
    ).status_code == 422
    assert client.get(
        f"/api/v1/memory/episodes/{empty_episode.memory_id}/evidence?scope_id=scope-a&offset=-1"
    ).status_code == 422


def test_trace_supports_extraction_and_promotion_and_returns_explicit_incomplete_error(client, runtime):
    source, event_id = add_event(runtime, "trace-extraction", occurred_at="2026-01-02T00:00:00Z")
    extracted = MemoryRecord(
        memory_id="semantic-extraction", scope_id="scope-a", content="User likes cats",
        layer=MemoryLayer.SEMANTIC, source="test.extraction", entity_ids=("entity-a",),
        created_at="2026-01-02T00:00:00Z", updated_at="2026-01-02T00:00:00Z",
        provenance={"source_event_ids": [event_id]}, role_id="test-role",
    )
    runtime.store.save_memory_with_fact(
        extracted,
        FactRecord(fact_id="fact-semantic-extraction", memory_id=extracted.memory_id,
                   subject="entity-a", predicate="likes", object_value="cats",
                   valid_from="2026-01-02T00:00:00Z"),
    )
    extraction_trace = client.get(f"/api/v1/memory/{extracted.memory_id}/trace?scope_id=scope-a")
    assert extraction_trace.status_code == 200
    assert extraction_trace.json()["data"]["path_types"] == ["extraction"]
    assert extraction_trace.json()["data"]["events"][0]["id"] == event_id

    episode, _, promotion_event = add_episode(runtime, "trace-promotion", occurred_at="2026-01-03T00:00:00Z", dormant=True)
    promoted = MemoryRecord(
        memory_id="semantic-promotion", scope_id="scope-a", content="User moved to Tokyo",
        layer=MemoryLayer.SEMANTIC, source="test.promotion", entity_ids=("entity-a",),
        created_at="2026-01-03T00:00:00Z", updated_at="2026-01-03T00:00:00Z",
        provenance={"source_episode_ids": [episode.memory_id]}, role_id="test-role",
    )
    runtime.store.save_memory_with_fact(
        promoted,
        FactRecord(fact_id="fact-semantic-promotion", memory_id=promoted.memory_id,
                   subject="entity-a", predicate="location", object_value="Tokyo",
                   valid_from="2026-01-03T00:00:00Z"),
    )
    with runtime.store.transaction() as tx:
        tx.execute("INSERT INTO memory_promotions VALUES(?,?,?)", (promoted.memory_id, episode.memory_id, "2026-01-03T00:00:00Z"))
    promotion_trace = client.get(f"/api/v1/memory/{promoted.memory_id}/trace?scope_id=scope-a")
    assert promotion_trace.status_code == 200
    assert promotion_trace.json()["data"]["path_types"] == ["promotion"]
    assert promotion_trace.json()["data"]["episodes"][0]["dormant"] is True
    assert promotion_trace.json()["data"]["events"][0]["id"] == promotion_event

    incomplete = MemoryRecord(
        memory_id="semantic-incomplete", scope_id="scope-a", content="legacy memory without evidence",
        layer=MemoryLayer.SEMANTIC, source="test", created_at="2026-01-04T00:00:00Z",
        updated_at="2026-01-04T00:00:00Z", role_id="test-role",
    )
    runtime.store.put(incomplete)
    response = client.get(f"/api/v1/memory/{incomplete.memory_id}/trace?scope_id=scope-a")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INCOMPLETE_TRACE"
    assert response.json()["error"]["message"] == "记忆来源链路不完整"
    assert "No authorized source event" not in response.text
    assert response.json()["meta"]["request_id"] == response.headers["X-Request-ID"]
    assert client.get(f"/api/v1/memory/{extracted.memory_id}/trace?scope_id=scope-b").status_code == 404
    assert client.get(f"/api/v1/memory/{extracted.memory_id}/trace?scope_id=scope-a", headers={"X-API-Key": API_KEY}).status_code == 200


def test_memory_projection_is_shared_and_event_create_defaults_hot(client, runtime):
    created = iso(datetime.now(timezone.utc))
    record = MemoryRecord(
        memory_id="projection", scope_id="scope-a", content="queryable source memory",
        layer=MemoryLayer.SEMANTIC, source="model_extraction", entity_ids=("entity-a",),
        created_at=created, updated_at=created, provenance={"extractor_model": "extractor-v2"}, role_id="test-role",
    )
    runtime.store.put(record)
    managed = client.get("/api/v1/memory?scope_id=scope-a").json()["data"]["items"]
    searched = client.post("/api/v1/memory/search", json={"scope_id": "scope-a", "query": "queryable"}).json()["data"]["memories"]
    managed_record = next(item for item in managed if item["id"] == record.memory_id)
    searched_record = next(item for item in searched if item["id"] == record.memory_id)
    assert managed_record["provenance"] == searched_record["provenance"]
    assert managed_record["provenance"]["extracted_by"] == "extractor-v2"

    episode, source, _ = add_episode(runtime, "projection-episode", occurred_at=created)
    managed = client.get("/api/v1/memory?scope_id=scope-a").json()["data"]["items"]
    episode_view = next(item for item in managed if item["id"] == episode.memory_id)
    assert episode_view["provenance"]["source_event_id"] is None
    assert episode_view["provenance"]["evidence_ids"] == []
    assert source.memory_id not in episode_view["provenance"]["evidence_ids"]

    event = client.post("/api/v1/memory", json={
        "scope_id": "scope-a", "title": "Manual event", "content": "should be consolidatable", "layer": "event",
    })
    assert event.status_code == 201
    memory_id = event.json()["data"]["id"]
    stored = runtime.store.get(memory_id)
    assert stored.tier is MemoryTier.HOT
    assert runtime.store._ensure_open().execute("SELECT 1 FROM events WHERE memory_id=?", (memory_id,)).fetchone()
    assert client.post("/api/v1/memory", json={
        "scope_id": "scope-a", "title": "Invalid belief", "content": "belief", "layer": "belief",
    }).status_code == 422


def test_management_list_can_filter_retention_and_explicitly_include_dormant(client, runtime):
    dormant, _, _ = add_episode(runtime, "management-dormant", occurred_at="2026-01-01T00:00:00Z", dormant=True)
    active, _, _ = add_episode(runtime, "management-active", occurred_at="2026-01-02T00:00:00Z")
    default_ids = {item["id"] for item in client.get("/api/v1/memory?scope_id=scope-a").json()["data"]["items"]}
    explicit_ids = {item["id"] for item in client.get("/api/v1/memory?scope_id=scope-a&include_dormant=true&retention=mid").json()["data"]["items"]}
    assert dormant.memory_id not in default_ids
    assert {dormant.memory_id, active.memory_id} <= explicit_ids


def test_memory_detail_reports_dormancy_from_core_retention_state(client, runtime):
    episode, _, _ = add_episode(runtime, "dormant-detail", occurred_at="2026-01-01T00:00:00Z", dormant=True)
    response = client.get(f"/api/v1/memory/{episode.memory_id}?scope_id=scope-a")
    assert response.status_code == 200
    assert response.json()["data"]["dormant"] is True
    assert response.json()["data"]["retention"] == "mid"


def test_episode_listing_handles_non_object_consolidation_metadata(client, runtime):
    episode, _, _ = add_episode(
        runtime,
        "scalar-consolidation",
        occurred_at="2026-01-01T00:00:00Z",
        metadata={"consolidation": ["legacy"]},
    )
    response = client.get("/api/v1/memory/episodes?scope_id=scope-a")
    assert response.status_code == 200
    item = next(item for item in response.json()["data"]["items"] if item["id"] == episode.memory_id)
    assert item["narrative_kind"] == "deterministic_multi_event"


def test_episode_listing_projects_success_unavailable_and_legacy_narratives(client, runtime):
    success, _, _ = add_episode(
        runtime,
        "narrative-success",
        occurred_at="2026-01-03T00:00:00Z",
        metadata={"consolidation": {
            "summary_kind": "deterministic_multi_event",
            "narrative": "清晨的咖啡香，延续成傍晚河边的一段散步。",
            "narrative_kind": "llm_micro_story_v1",
            "narrative_status": "generated",
        }},
    )
    unavailable, _, _ = add_episode(
        runtime,
        "narrative-unavailable",
        occurred_at="2026-01-02T00:00:00Z",
        metadata={"consolidation": {
            "summary_kind": "deterministic_multi_event",
            "narrative": None,
            "narrative_kind": "unavailable",
        }},
    )
    legacy, _, _ = add_episode(
        runtime,
        "narrative-legacy",
        occurred_at="2026-01-01T00:00:00Z",
    )

    response = client.get("/api/v1/memory/episodes?scope_id=scope-a")

    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["data"]["items"]}
    assert items[success.memory_id]["summary"] == success.content
    assert items[success.memory_id]["narrative"] == "清晨的咖啡香，延续成傍晚河边的一段散步。"
    assert items[success.memory_id]["narrative_kind"] == "llm_micro_story_v1"
    assert items[unavailable.memory_id]["narrative"] is None
    assert items[unavailable.memory_id]["narrative_kind"] == "unavailable"
    assert items[legacy.memory_id]["narrative"] is None
    assert items[legacy.memory_id]["narrative_kind"] == "deterministic_multi_event"


@pytest.mark.parametrize(
    ("key", "narrative", "include_status"),
    [
        ("missing-status", "看似有效但没有生成状态。", False),
        ("overlong", "x" * 2_001, True),
        ("control", "包含\x00控制字符", True),
        ("json", '{"story":"structured"}', True),
        ("markdown", "这是 **加粗** 的格式文本", True),
        ("html", "这是 <em>HTML</em> 格式文本", True),
    ],
)
def test_episode_listing_fails_closed_for_malformed_success_metadata(
    client, runtime, key, narrative, include_status
):
    consolidation = {
        "summary_kind": "deterministic_multi_event",
        "narrative": narrative,
        "narrative_kind": "llm_micro_story_v1",
    }
    if include_status:
        consolidation["narrative_status"] = "generated"
    episode, _, _ = add_episode(
        runtime,
        f"malformed-{key}",
        occurred_at="2026-01-04T00:00:00Z",
        metadata={"consolidation": consolidation},
    )

    response = client.get("/api/v1/memory/episodes?scope_id=scope-a")

    assert response.status_code == 200
    item = next(item for item in response.json()["data"]["items"] if item["id"] == episode.memory_id)
    assert item["narrative"] is None
    assert item["narrative_kind"] == "deterministic_multi_event"


def test_evidence_and_trace_never_leak_same_scope_other_role_events(client, runtime):
    hidden_source, hidden_event = add_event(
        runtime, "same-scope-other-role", role_id="another-role", occurred_at="2026-01-01T00:00:00Z",
    )
    episode = MemoryRecord(
        memory_id="visible-episode-hidden-source", scope_id="scope-a", content="visible episode",
        layer=MemoryLayer.EPISODIC, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED, role_id="test-role", provenance={"source_memory_ids": [hidden_source.memory_id]},
    )
    runtime.store.put(episode)
    evidence = client.get(f"/api/v1/memory/episodes/{episode.memory_id}/evidence?scope_id=scope-a")
    assert evidence.status_code == 200
    assert evidence.json()["data"]["items"] == []
    assert hidden_event not in evidence.text

    semantic = MemoryRecord(
        memory_id="visible-semantic-hidden-source", scope_id="scope-a", content="visible semantic",
        layer=MemoryLayer.SEMANTIC, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        role_id="test-role", provenance={"source_event_ids": [hidden_event]},
    )
    runtime.store.put(semantic)
    trace = client.get(f"/api/v1/memory/{semantic.memory_id}/trace?scope_id=scope-a")
    assert trace.status_code == 409
    assert trace.json()["error"]["code"] == "INCOMPLETE_TRACE"
    assert hidden_event not in trace.text
    assert hidden_source.content not in trace.text


def test_evidence_and_trace_preserve_historical_expired_source_events(client, runtime):
    expired_at = "2026-01-02T00:00:00Z"
    source, event_id = add_event(
        runtime, "expired-source", occurred_at="2026-01-01T00:00:00Z", expires_at=expired_at,
    )
    episode = MemoryRecord(
        memory_id="episode-with-expired-source", scope_id="scope-a", content="expired evidence",
        layer=MemoryLayer.EPISODIC, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED, role_id="test-role", provenance={"source_memory_ids": [source.memory_id]},
    )
    runtime.store.put(episode)
    evidence = client.get(f"/api/v1/memory/episodes/{episode.memory_id}/evidence?scope_id=scope-a")
    assert evidence.status_code == 200
    assert evidence.json()["data"]["items"][0]["id"] == event_id
    assert evidence.json()["data"]["items"][0]["content"] == source.content

    semantic = MemoryRecord(
        memory_id="semantic-with-expired-source", scope_id="scope-a", content="expired source trace",
        layer=MemoryLayer.SEMANTIC, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        role_id="test-role", provenance={"source_event_ids": [event_id]},
    )
    runtime.store.put(semantic)
    trace = client.get(f"/api/v1/memory/{semantic.memory_id}/trace?scope_id=scope-a")
    assert trace.status_code == 200
    assert trace.json()["data"]["events"][0]["id"] == event_id


def test_trace_episodes_carry_the_same_narrative_projection_as_the_episode_list(client, runtime):
    """K45: a promoted memory's trace shows the source episode's micro-story too."""
    story = {"consolidation": {"summary_kind": "deterministic_multi_event", "narrative_status": "generated",
                               "narrative": "那天她说那边冷得像北极。", "narrative_kind": "llm_micro_story_v1"}}
    episodes = []
    for key, metadata in (("trace-story", story), ("trace-plain", None)):
        episode, _, _ = add_episode(runtime, key, occurred_at="2026-01-04T00:00:00Z", metadata=metadata)
        episodes.append(episode)
    promoted = MemoryRecord(
        memory_id="semantic-story", scope_id="scope-a", content="Lives somewhere cold",
        layer=MemoryLayer.SEMANTIC, source="test.promotion", entity_ids=("entity-a",),
        created_at="2026-01-04T00:00:00Z", updated_at="2026-01-04T00:00:00Z",
        provenance={"source_episode_ids": [item.memory_id for item in episodes]}, role_id="test-role",
    )
    runtime.store.save_memory_with_fact(
        promoted,
        FactRecord(fact_id="fact-semantic-story", memory_id=promoted.memory_id, subject="entity-a",
                   predicate="climate", object_value="cold", valid_from="2026-01-04T00:00:00Z"),
    )
    with runtime.store.transaction() as tx:
        for item in episodes:
            tx.execute("INSERT INTO memory_promotions VALUES(?,?,?)", (promoted.memory_id, item.memory_id, "2026-01-04T00:00:00Z"))
    response = client.get(f"/api/v1/memory/{promoted.memory_id}/trace?scope_id=scope-a")
    assert response.status_code == 200, response.text
    found = {item["id"]: item for item in response.json()["data"]["episodes"]}
    assert (found["episode-trace-story"]["narrative"], found["episode-trace-story"]["narrative_kind"]) == (
        "那天她说那边冷得像北极。", "llm_micro_story_v1")
    assert (found["episode-trace-plain"]["narrative"], found["episode-trace-plain"]["narrative_kind"]) == (
        None, "deterministic_multi_event")
    # K47 (K44b): the same state as the episode list and the counts.
    assert found["episode-trace-story"]["narrative_status"] == "generated"
    assert found["episode-trace-plain"]["narrative_status"] == "pending"
