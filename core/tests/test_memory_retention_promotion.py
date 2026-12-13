import hashlib
import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from stella.memory import MemoryPipeline, MemoryPromotionWorker, PromotionConfig, RetentionConfig, RetentionWorker
from stella.memory.models import FactRecord, Lifecycle, MemoryLayer, MemoryRecord, MemoryTier, ScopeKind
from stella.memory.store import MemoryStore
from stella.roles import load_role_package
from stella.service import StellaService, StellaServiceConfig


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def add_event(store, event_key, *, scope_id="scope-a", role_id="role-a", entity_ids=("entity-a",), occurred_at=None, expires_at=None):
    occurred_at = occurred_at or iso(datetime.now(timezone.utc))
    record = MemoryRecord(
        memory_id=f"source-{event_key}",
        scope_id=scope_id,
        content=f"source text {event_key}",
        layer=MemoryLayer.EVENT,
        tier=MemoryTier.HOT,
        source="test",
        entity_ids=entity_ids,
        created_at=occurred_at,
        updated_at=occurred_at,
        valid_at=occurred_at,
        role_id=role_id,
        scope_kind=ScopeKind.USER_GLOBAL,
        expires_at=expires_at,
    )
    event_id = f"event-{event_key}"
    store.put_event(
        record,
        event_id=event_id,
        idempotency_key=f"test:{event_key}",
        scope_id=scope_id,
        content_hash=hashlib.sha256(record.content.encode()).hexdigest(),
        occurred_at=occurred_at,
        payload={"kind": "test"},
    )
    return record, event_id


def add_episode(store, index, *, occurred_at=None, entity_ids=("entity-a",), importance=0.7, created_at=None):
    occurred_at = occurred_at or iso(datetime.now(timezone.utc))
    source, _ = add_event(store, f"episode-{index}", entity_ids=entity_ids, occurred_at=occurred_at)
    created_at = created_at or occurred_at
    episode = MemoryRecord(
        memory_id=f"episode-{index}",
        scope_id=source.scope_id,
        content=f"A deterministic episode summary {index}",
        layer=MemoryLayer.EPISODIC,
        tier=MemoryTier.WARM,
        source="test.consolidation",
        entity_ids=entity_ids,
        created_at=created_at,
        updated_at=created_at,
        valid_at=occurred_at,
        importance=importance,
        confidence=0.8,
        lifecycle=Lifecycle.CONSOLIDATED,
        metadata={"consolidation": {"summary_kind": "deterministic_multi_event"}},
        provenance={"source_memory_ids": [source.memory_id]},
        role_id=source.role_id,
    )
    store.put(episode)
    return episode, source


@pytest.fixture
def store(tmp_path):
    instance = MemoryStore(tmp_path / "memory.sqlite3").open()
    yield instance
    instance.close()


def test_legacy_migration_is_idempotent_and_preserves_all_layer_counts(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE memories (
            memory_id TEXT PRIMARY KEY,scope_id TEXT NOT NULL,content TEXT NOT NULL,
            layer TEXT NOT NULL,tier TEXT NOT NULL,source TEXT NOT NULL,created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,valid_at TEXT,invalid_at TEXT,importance REAL NOT NULL,
            confidence REAL NOT NULL,lifecycle TEXT NOT NULL,metadata_json TEXT NOT NULL,
            provenance_json TEXT NOT NULL,access_count INTEGER NOT NULL
        )"""
    )
    timestamp = "2026-01-01T00:00:00Z"
    layers = ("event", "episodic", "semantic", "procedural", "core_profile", "session", "belief")
    for index, layer in enumerate(layers):
        conn.execute(
            "INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"legacy-{layer}", "scope-a", f"legacy {layer}", layer, "warm", "legacy", timestamp,
             timestamp, timestamp, None, 0.5, 1.0, "consolidated" if layer == "episodic" else "active", "{}", "{}", 0),
        )
    before = dict(conn.execute("SELECT layer,count(*) FROM memories GROUP BY layer").fetchall())
    conn.commit()
    conn.close()

    migrated = MemoryStore(path).open()
    assert dict(migrated._ensure_open().execute("SELECT layer,count(*) FROM memories GROUP BY layer").fetchall()) == before
    expected = {"event": "short", "session": "short", "episodic": "mid", "semantic": "long", "procedural": "long", "core_profile": "long", "belief": "long"}
    actual = migrated._ensure_open().execute("SELECT m.layer,r.retention FROM memories m JOIN memory_retention r USING(memory_id)").fetchall()
    assert {row["layer"]: row["retention"] for row in actual} == expected
    indexes = {row["name"] for row in migrated._ensure_open().execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {
        "idx_memories_scope_layer_lifecycle", "idx_memories_scope_updated", "idx_memory_entities_entity",
        "idx_memory_retention_evaluation",
    } <= indexes
    migrated.close()

    reopened = MemoryStore(path).open()
    assert reopened._ensure_open().execute("SELECT count(*) FROM memory_retention").fetchone()[0] == 7
    reopened.close()


def test_runtime_migration_rolls_back_all_ddl_on_failure(store):
    conn = store._ensure_open()
    for table in ("memory_promotion_jobs", "memory_promotion_scope_state", "memory_promotions", "memory_retention"):
        conn.execute(f"DROP TABLE {table}")
    conn.commit()

    class FailingConnection:
        def execute(self, statement, parameters=()):
            if "idx_memory_promotions_episode" in statement:
                raise sqlite3.OperationalError("simulated migration failure")
            return conn.execute(statement, parameters)

    with pytest.raises(sqlite3.OperationalError, match="simulated migration failure"):
        store._ensure_memory_runtime_tables(FailingConnection())

    remaining = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('memory_retention','memory_promotions','memory_promotion_jobs','memory_promotion_scope_state')"
        )
    }
    assert remaining == set()


def test_retention_requires_two_daily_evaluations_and_preserves_vector_and_revision(store):
    old = "2025-12-01T00:00:00Z"
    record = MemoryRecord(
        memory_id="sleepy-episode", scope_id="scope-a", content="preserved body",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test", created_at=old,
        updated_at=old, valid_at=old, importance=0.1, lifecycle=Lifecycle.CONSOLIDATED,
        role_id="role-a",
    )
    store.put(record)
    with store.transaction() as tx:
        tx.execute(
            "INSERT INTO vector_index VALUES(?,?,?,?,?,?,?)",
            (record.memory_id, "model", "1", 1, "[0.1,0.2]", "body-hash", old),
        )
    day_one = "2026-02-01T00:00:00Z"
    day_two = "2026-02-02T00:00:00Z"
    first = store.evaluate_retention(now=day_one)
    same_day = store.evaluate_retention(now=day_one)
    assert first["evaluated"] == 1 and first["newly_dormant"] == 0
    assert same_day["evaluated"] == 0 and same_day["skipped_same_day"] == 0
    score = store.retention_values([record.memory_id])[record.memory_id]["retention_score"]
    second = store.evaluate_retention(now=day_two)

    assert second["newly_dormant"] == 1
    assert store.get(record.memory_id).content == "preserved body"
    assert store.get(record.memory_id).updated_at == old
    assert store._ensure_open().execute("SELECT 1 FROM vector_index WHERE memory_id=?", (record.memory_id,)).fetchone()
    assert store.retention_values([record.memory_id])[record.memory_id]["retention_score"] < score
    assert store.list(scope_id="scope-a") == []
    assert [item.memory_id for item in store.list(scope_id="scope-a", include_dormant=True)] == [record.memory_id]
    from stella.memory.retrieval import HybridRetriever
    assert HybridRetriever(store).search("preserved body", scope_id="scope-a", role_id="role-a").items == ()


def test_retention_batches_rotate_and_prioritize_second_daily_evaluation(store):
    blocker_time = "2025-09-01T00:00:00Z"
    candidate_time = "2025-09-02T00:00:00Z"
    for index in range(2):
        record = MemoryRecord(
            memory_id=f"high-importance-{index}", scope_id="scope-a", content="recently relevant",
            layer=MemoryLayer.EPISODIC, created_at=blocker_time, updated_at=blocker_time,
            importance=0.9, lifecycle=Lifecycle.CONSOLIDATED, role_id="role-a",
        )
        store.put(record)
    candidate = MemoryRecord(
        memory_id="low-importance-after-batch", scope_id="scope-a", content="dormancy candidate",
        layer=MemoryLayer.EPISODIC, created_at=candidate_time, updated_at=candidate_time,
        importance=0.1, lifecycle=Lifecycle.CONSOLIDATED, role_id="role-a",
    )
    store.put(candidate)

    first = store.evaluate_retention(now="2026-02-01T00:00:00Z", limit=2)
    assert first["evaluated"] == 2
    assert store.retention_values([candidate.memory_id])[candidate.memory_id]["retention_score"] is None

    second = store.evaluate_retention(now="2026-02-02T00:00:00Z", limit=2)
    assert second["evaluated"] == 2
    assert store._ensure_open().execute(
        "SELECT last_evaluated_day FROM memory_retention WHERE memory_id=?", (candidate.memory_id,)
    ).fetchone()[0] == "2026-02-02"

    third = store.evaluate_retention(now="2026-02-03T00:00:00Z", limit=2)
    assert third["newly_dormant"] == 1
    assert store.retention_values([candidate.memory_id])[candidate.memory_id]["dormant_at"] == "2026-02-03T00:00:00Z"


def test_retention_score_is_stable_across_different_search_queries(store):
    record = MemoryRecord(
        memory_id="query-stable", scope_id="scope-a", content="cat and dog notes",
        layer=MemoryLayer.EPISODIC, created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z", importance=0.6, lifecycle=Lifecycle.CONSOLIDATED,
        role_id="role-a",
    )
    store.put(record)
    store.evaluate_retention(now="2026-02-01T00:00:00Z")
    before = store.retention_values([record.memory_id])[record.memory_id]["retention_score"]
    from stella.memory.retrieval import HashEmbeddingProvider, HybridRetriever
    retriever = HybridRetriever(store, embedding_provider=HashEmbeddingProvider())
    retriever.search("cat", scope_id="scope-a", role_id="role-a", touch_results=False)
    retriever.search("dog", scope_id="scope-a", role_id="role-a", touch_results=False)
    after = store.retention_values([record.memory_id])[record.memory_id]["retention_score"]
    assert after == before
    assert store.get(record.memory_id).updated_at == record.updated_at


def test_episode_cursor_has_five_stable_pages_and_filters_before_limit(store):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(100):
        occurred = iso(base + timedelta(seconds=index))
        add_episode(store, f"page-{index:03d}", occurred_at=occurred, created_at=occurred)

    cursor = None
    page_ids = []
    page_count = 0
    while page_count < 5:
        page = store.list_episode_page(scope_id="scope-a", role_id="role-a", limit=20, before=cursor)
        page_ids.extend(item["record"].memory_id for item in page["items"])
        cursor = page["next_cursor"]
        page_count += 1
    assert page_count == 5
    assert page_ids == sorted(page_ids, reverse=True)
    assert len(page_ids) == len(set(page_ids)) == 100
    assert cursor is None

    filtered_store = MemoryStore(":memory:").open()
    try:
        for index in range(30):
            occurred = iso(base + timedelta(seconds=index))
            entity_ids = ("selected",) if index < 15 else ("other",)
            add_episode(filtered_store, f"filter-{index:03d}", occurred_at=occurred, entity_ids=entity_ids,
                        importance=0.8 if index < 15 else 0.2, created_at=occurred)
        page = filtered_store.list_episode_page(
            scope_id="scope-a", role_id="role-a", limit=10, entity_id="selected", importance_min=0.7,
            occurred_after=iso(base), occurred_before=iso(base + timedelta(days=1)),
        )
        assert page["total_estimate"] == 15
        assert len(page["items"]) == 10
        assert all(item["record"].importance == 0.8 for item in page["items"])
    finally:
        filtered_store.close()


def test_dormant_episode_evidence_and_extraction_trace_remain_visible(store):
    event_time = "2026-01-03T09:00:00Z"
    source, event_id = add_event(store, "dormant", occurred_at=event_time, expires_at="2026-01-04T00:00:00Z")
    episode = MemoryRecord(
        memory_id="dormant-episode", scope_id="scope-a", content="original summary",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test", entity_ids=("entity-a",),
        created_at=event_time, updated_at=event_time, valid_at=event_time, lifecycle=Lifecycle.CONSOLIDATED,
        provenance={"source_memory_ids": [source.memory_id]}, role_id="role-a",
    )
    store.put(episode)
    with store.transaction() as tx:
        tx.execute("UPDATE memory_retention SET dormant_at=? WHERE memory_id=?", ("2026-02-01T00:00:00Z", episode.memory_id))

    assert store.list_episode_page(scope_id="scope-a", role_id="role-a")["items"] == []
    visible = store.list_episode_page(scope_id="scope-a", role_id="role-a", include_dormant=True)
    assert visible["items"][0]["record"].memory_id == episode.memory_id
    evidence = store.get_episode_evidence(episode.memory_id, scope_id="scope-a", role_id="role-a")
    assert evidence["items"][0]["id"] == event_id
    assert evidence["items"][0]["content"] == source.content

    extracted = MemoryPipeline(store).remember_fact(
        "User lives in Paris", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="entity-a", predicate="lives_in", object_value="Paris",
        provenance={"source_event_ids": [event_id]},
    )
    trace = store.get_memory_trace(extracted.memory_id, scope_id="scope-a", role_id="role-a")
    assert trace["complete"] is True
    assert trace["path_types"] == ["extraction"]
    assert trace["events"][0]["id"] == event_id


class FakeProvider:
    def __init__(self, response):
        self.response = response

    def complete(self, request):
        if isinstance(self.response, Exception):
            raise self.response
        return json.dumps(self.response, ensure_ascii=False)


class _LifecycleWorker:
    def __init__(self):
        self.running = False

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False


class _LifecyclePoller:
    def __init__(self):
        self.config = SimpleNamespace(enabled=False)
        self.running = False

    async def start(self, _snapshot_provider):
        self.running = True

    async def stop(self):
        self.running = False


class _LifecycleRuntime:
    def __init__(self):
        self.config = SimpleNamespace(role_id="role-a")
        self.store = SimpleNamespace(
            recover_unqueued_extraction_jobs=lambda **_kwargs: {"memory": 0, "belief": 0},
            extraction_job_count=lambda **_kwargs: 0,
        )
        self.retention_worker = _LifecycleWorker()
        self.promotion_worker = _LifecycleWorker()
        self.mood_expression_worker = _LifecycleWorker()
        self.conversation_context = SimpleNamespace(provider=None)
        self.history = SimpleNamespace(recover_inbound=lambda **_kwargs: ())
        self.diagnostics = []

    def load_sticker_catalog(self):
        return None

    def sticker_policy(self, **_kwargs):
        return None

    def create_outbound_dispatcher(self, _channel, **_kwargs):
        return object()

    def create_retention_worker(self, *, config):
        self.retention_config = config
        return self.retention_worker

    def create_promotion_worker(self, _provider, *, model, role_id, config):
        self.promotion_model = model
        self.promotion_role_id = role_id
        self.promotion_config = config
        return self.promotion_worker

    def create_role_mood_expression_worker(self, _provider, *, model, role_package, config, role_prompt=""):
        self.mood_expression_model = model
        self.mood_expression_role_id = role_package.role_id
        self.mood_expression_config = config
        return self.mood_expression_worker

    def capability_status(self):
        return {}

    def record_diagnostic(self, *args):
        self.diagnostics.append(args)


def make_worker(store, provider, *, threshold=1, diagnostics=None):
    return MemoryPromotionWorker(
        store,
        provider,
        model="test-model",
        role_id="role-a",
        config=PromotionConfig(batch_size=20, ready_episode_threshold=threshold, retry_delay_seconds=60),
        diagnostic_sink=lambda *args: diagnostics.append(args) if diagnostics is not None else None,
    )


def test_promotion_is_atomic_idempotent_traced_and_never_invalidates_historical_fact(store):
    event_time = "2026-01-05T12:00:00Z"
    source, event_id = add_event(store, "promote", occurred_at=event_time)
    episode = MemoryRecord(
        memory_id="episode-promote", scope_id="scope-a", content="User moved to Tokyo",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test", entity_ids=("entity-a",),
        created_at=event_time, updated_at=event_time, valid_at=event_time, lifecycle=Lifecycle.CONSOLIDATED,
        provenance={"source_memory_ids": [source.memory_id]}, role_id="role-a",
    )
    store.put(episode)
    old = MemoryPipeline(store).remember_fact(
        "User lives in Paris", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="entity-a", predicate="lives_in", object_value="Paris", valid_from="2025-10-01T00:00:00Z",
        provenance={"source_event_ids": [event_id]},
    )
    diagnostics = []
    provider = FakeProvider({"memories": [{
        "memory_type": "semantic", "content": "User moved to Tokyo", "subject": "entity-a",
        "predicate": "lives_in", "object": "Tokyo", "confidence": 0.95, "importance": 0.8,
    }]})
    worker = make_worker(store, provider, diagnostics=diagnostics)
    now = "2026-02-01T00:00:00Z"
    first = worker.process_once(now=now)
    jobs = store.list_promotion_jobs(status="completed", role_id="role-a")
    assert first["completed"] == 1
    assert len(jobs) == 1 and jobs[0]["result_count"] == 1
    fact_rows = store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0]
    semantic_rows = store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0]
    assert worker.process_once(now=now)["claimed"] == 0

    request = worker._extractor.validate_response(provider.complete(None), request=__import__("stella.memory.extraction", fromlist=["MemoryExtractionRequest"]).MemoryExtractionRequest(
        source_event_id=episode.memory_id, text=episode.content, scope_id=episode.scope_id,
        entity_ids=episode.entity_ids, role_id="role-a", scope_kind=episode.scope_kind,
    ))
    occurred = worker._episode_time(episode)
    outputs = tuple(worker._build_output(episode, candidate, occurred) for candidate in request.candidates if candidate.memory_type is MemoryLayer.SEMANTIC)
    for _ in range(3):
        assert store.save_episode_promotion(
            jobs[0]["job_id"], role_id="role-a", claim_token=jobs[0]["locked_at"], outputs=outputs, now=now
        ) == 1
    assert store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0] == fact_rows
    assert store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0] == semantic_rows
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions WHERE episodic_id=?", (episode.memory_id,)).fetchone()[0] == 1
    old_after = store.get(old.memory_id)
    old_fact = store.list_facts(memory_id=old.memory_id, include_invalidated=True)[0]
    assert old_after.invalid_at is None and old_fact.valid_to is None

    promoted = store._ensure_open().execute(
        "SELECT m.memory_id,m.metadata_json,f.valid_from FROM memory_promotions p "
        "JOIN memories m ON m.memory_id=p.semantic_id JOIN facts f ON f.memory_id=m.memory_id WHERE p.episodic_id=?",
        (episode.memory_id,),
    ).fetchone()
    assert promoted["valid_from"] == event_time
    assert json.loads(promoted["metadata_json"])["promotion"]["conflict"] is True
    trace = store.get_memory_trace(promoted["memory_id"], scope_id="scope-a", role_id="role-a")
    assert trace["complete"] and trace["path_types"] == ["promotion"]
    assert trace["events"][0]["id"] == event_id

    with store.transaction() as tx:
        tx.execute("UPDATE memory_retention SET dormant_at=? WHERE memory_id=?", (now, episode.memory_id))
    assert store.get_memory_trace(promoted["memory_id"], scope_id="scope-a", role_id="role-a")["complete"]
    assert store.get_episode_evidence(episode.memory_id, scope_id="scope-a", role_id="role-a")["items"][0]["content"] == source.content


def test_promotion_provider_absence_and_failures_leave_retryable_jobs_and_zero_batch_completes(store):
    now = "2026-02-01T00:00:00Z"
    add_episode(store, "no-provider", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    diagnostics = []
    no_provider = make_worker(store, None, diagnostics=diagnostics)
    result = no_provider.process_once(now=now)
    job = store.list_promotion_jobs(role_id="role-a")[0]
    assert result["retried"] == 1
    assert job["status"] == "pending" and job["last_error"] == "provider_unavailable"
    assert diagnostics[0][0] == "memory_promotion_provider_unavailable"

    # A failed provider call follows the same durable retry path with no partial writes.
    failed = make_worker(store, FakeProvider(RuntimeError("provider unavailable")), diagnostics=diagnostics)
    retry_at = "2026-02-02T00:00:00Z"
    failed_result = failed.process_once(now=retry_at)
    assert failed_result["retried"] == 1
    assert store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0] == 0

    empty_store = MemoryStore(":memory:").open()
    try:
        add_episode(empty_store, "empty", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
        empty_worker = make_worker(empty_store, FakeProvider({"memories": []}))
        assert empty_worker.process_once(now=now)["empty"] == 1
        assert empty_worker.process_once(now=now)["claimed"] == 0
        assert empty_store.list_promotion_jobs(status="completed")[0]["result_count"] == 0
    finally:
        empty_store.close()


def test_rejected_promotion_candidates_are_retryable_and_diagnosed(store):
    now = "2026-02-01T00:00:00Z"
    add_episode(store, "rejected-candidates", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    diagnostics = []
    class RejectThenAcceptedProvider:
        responses = [
            {"memories": [{
                "memory_type": "belief", "content": "not extractable", "confidence": 0.9, "importance": 0.8,
            }]},
            {"memories": [{
                "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
                "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
            }]},
        ]

        def complete(self, _request):
            return json.dumps(self.responses.pop(0), ensure_ascii=False)

    worker = make_worker(store, RejectThenAcceptedProvider(), diagnostics=diagnostics)
    result = worker.process_once(now=now)

    job = store.list_promotion_jobs(role_id="role-a")[0]
    assert result == {"claimed": 1, "completed": 0, "empty": 0, "partial": 0, "retried": 1}
    assert job["status"] == "pending" and job["last_error"] == "candidate_validation_rejected"
    assert job["available_at"] == "2026-02-01T00:01:00Z"
    assert job["completed_at"] is None
    assert diagnostics[0][0] == "memory_promotion_validation_rejected"
    assert diagnostics[0][2]["validation_diagnostic_count"] == 1
    assert "not extractable" not in repr(diagnostics)
    assert store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:00:59Z") == []

    recovered = worker.process_once(now="2026-02-01T00:01:00Z")
    completed = store.list_promotion_jobs(role_id="role-a")[0]
    assert recovered["claimed"] == 1 and recovered["completed"] == 1 and recovered["retried"] == 0
    assert completed["status"] == "completed" and completed["result_count"] == 1
    assert "not extractable" not in repr(diagnostics)


def test_partial_promotion_saves_valid_outputs_but_remains_retryable(store):
    now = "2026-02-01T00:00:00Z"
    add_episode(store, "partial-candidates", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    diagnostics = []
    class PartialThenAcceptedProvider:
        responses = [
            {"memories": [
                {
                    "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
                    "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
                },
                {"memory_type": "belief", "content": "not extractable", "confidence": 0.9, "importance": 0.8},
            ]},
            {"memories": [
                {
                    "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
                    "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
                },
                {"memory_type": "belief", "content": "not extractable", "confidence": 0.9, "importance": 0.8},
            ]},
            {"memories": [{
                "memory_type": "semantic", "content": "User prefers coffee", "subject": "entity-a",
                "predicate": "prefers", "object": "coffee", "confidence": 0.9, "importance": 0.8,
            }]},
        ]

        def complete(self, _request):
            return json.dumps(self.responses.pop(0), ensure_ascii=False)

    worker = make_worker(store, PartialThenAcceptedProvider(), diagnostics=diagnostics)

    result = worker.process_once(now=now)

    job = store.list_promotion_jobs(role_id="role-a")[0]
    assert result == {"claimed": 1, "completed": 0, "empty": 0, "partial": 1, "retried": 1}
    assert job["status"] == "pending" and job["last_error"] == "candidate_validation_partial"
    assert job["result_count"] == 1 and job["completed_at"] is None
    assert store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0] == 1
    assert store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0] == 1
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 1
    assert diagnostics[0][0] == "memory_promotion_partially_rejected"
    assert diagnostics[0][2]["result_count"] == 1
    assert "not extractable" not in repr(diagnostics)
    assert "User likes tea" not in repr(diagnostics)
    assert job["available_at"] == "2026-02-01T00:01:00Z"
    assert store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:00:59Z") == []

    first_semantic = store._ensure_open().execute(
        "SELECT memory_id,importance FROM memories WHERE layer='semantic'"
    ).fetchone()
    repeated_partial = worker.process_once(now="2026-02-01T00:01:00Z")
    pending_job = store.list_promotion_jobs(role_id="role-a")[0]
    repeated_semantic = store._ensure_open().execute(
        "SELECT memory_id,importance FROM memories WHERE layer='semantic'"
    ).fetchone()
    assert repeated_partial["partial"] == 1 and repeated_partial["retried"] == 1
    assert pending_job["last_error"] == "candidate_validation_partial"
    assert pending_job["result_count"] == 1 and pending_job["available_at"] == "2026-02-01T00:02:00Z"
    assert (repeated_semantic["memory_id"], repeated_semantic["importance"]) == (
        first_semantic["memory_id"], first_semantic["importance"],
    )
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 1
    assert store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:01:59Z") == []

    retried = worker.process_once(now="2026-02-01T00:02:00Z")
    completed_job = store.list_promotion_jobs(role_id="role-a")[0]
    assert retried["claimed"] == 1 and retried["completed"] == 1 and retried["retried"] == 0
    assert completed_job["status"] == "completed" and completed_job["result_count"] == 2
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 2


def test_empty_retry_after_partial_completes_with_existing_result_count(store):
    add_episode(store, "partial-then-empty", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    class PartialThenEmptyProvider:
        responses = [
            {"memories": [
                {
                    "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
                    "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
                },
                {"memory_type": "belief", "content": "not extractable", "confidence": 0.9, "importance": 0.8},
            ]},
            {"memories": []},
        ]

        def complete(self, _request):
            return json.dumps(self.responses.pop(0), ensure_ascii=False)

    diagnostics = []
    worker = make_worker(store, PartialThenEmptyProvider(), diagnostics=diagnostics)
    first = worker.process_once(now="2026-02-01T00:00:00Z")
    second = worker.process_once(now="2026-02-01T00:01:00Z")
    job = store.list_promotion_jobs(role_id="role-a")[0]

    assert first["partial"] == 1 and first["retried"] == 1
    assert second["completed"] == 1 and second["empty"] == 0
    assert job["status"] == "completed" and job["result_count"] == 1
    assert [item[0] for item in diagnostics] == [
        "memory_promotion_partially_rejected", "memory_promotion_completed",
    ]


def test_partial_promotion_commit_failure_rolls_back_outputs_and_retries(store, monkeypatch):
    add_episode(store, "partial-commit-failure", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    provider = FakeProvider({"memories": [
        {
            "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
            "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
        },
        {"memory_type": "belief", "content": "not extractable", "confidence": 0.9, "importance": 0.8},
    ]})
    worker = make_worker(store, provider)
    original_audit = store._audit_tx
    failed = False

    def fail_partial_retry_once(*args, **kwargs):
        nonlocal failed
        if args[1] == "memory_promotion_retry_scheduled" and not failed:
            failed = True
            raise RuntimeError("simulated partial status failure")
        return original_audit(*args, **kwargs)

    monkeypatch.setattr(store, "_audit_tx", fail_partial_retry_once)
    result = worker.process_once(now="2026-02-01T00:00:00Z")

    job = store.list_promotion_jobs(status="pending", role_id="role-a")[0]
    assert result["retried"] == 1 and result["partial"] == 0
    assert job["last_error"] == "RuntimeError" and job["result_count"] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 0


def test_failed_promotion_commit_rolls_back_outputs_and_leaves_job_retryable(store, monkeypatch):
    add_episode(store, "commit-failure", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    provider = FakeProvider({"memories": [{
        "memory_type": "semantic", "content": "candidate", "subject": "entity-a",
        "predicate": "preference", "object": "tea", "confidence": 0.9, "importance": 0.8,
    }]})
    worker = make_worker(store, provider)

    def fail_fact_write(_tx, _fact):
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(store, "_save_fact_tx", fail_fact_write)
    result = worker.process_once(now="2026-02-01T00:00:00Z")

    assert result["retried"] == 1
    assert store.list_promotion_jobs(status="pending", role_id="role-a")[0]["last_error"] == "RuntimeError"
    assert store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM memory_promotions").fetchone()[0] == 0


def test_concurrent_promotion_claims_are_single_owner(store, tmp_path):
    add_episode(store, "claim-race", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    now = "2026-02-01T00:00:00Z"
    store.schedule_due_promotion_jobs(role_id="role-a", now=now, threshold=1)
    other = MemoryStore(store.path).open()
    try:
        def claim(target):
            return target.claim_promotion_jobs(role_id="role-a", now=now)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim, target) for target in (store, other)]
            results = [future.result() for future in futures]
        assert sum(len(items) for items in results) == 1
    finally:
        other.close()


@pytest.mark.parametrize(
    "single_valued,cross_window,normalized_diff,confidence_gate",
    [(single, window, different, confidence) for single in (False, True) for window in (False, True)
     for different in (False, True) for confidence in (False, True)],
)
def test_p1_never_invalidates_old_facts_even_when_invalidation_gates_vary(
    store, single_valued, cross_window, normalized_diff, confidence_gate
):
    """P1 only annotates its new output; invalid_at remains outside this release."""
    old_time = "2025-01-01T00:00:00Z"
    new_time = "2026-01-01T00:00:00Z"
    old_source, old_event = add_event(store, f"old-{single_valued}-{cross_window}-{normalized_diff}-{confidence_gate}", occurred_at=old_time)
    old = MemoryPipeline(store).remember_fact(
        "Existing fact", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="entity-a", predicate="status", object_value="old", valid_from=old_time if cross_window else new_time,
        provenance={"source_event_ids": [old_event], "predicate_single_valued": single_valued},
    )
    episode, source = add_episode(store, f"gates-{single_valued}-{cross_window}-{normalized_diff}-{confidence_gate}", occurred_at=new_time, created_at=new_time)
    value = " new " if normalized_diff else "old"
    candidate_confidence = 0.95 if confidence_gate else 0.2
    provider = FakeProvider({"memories": [{
        "memory_type": "semantic", "content": "candidate", "subject": "entity-a", "predicate": "status",
        "object": value, "confidence": candidate_confidence, "importance": 0.6,
        "valid_from": new_time if cross_window else old_time,
    }]})
    worker = make_worker(store, provider)
    worker.process_once(now="2026-02-01T00:00:00Z")
    old_fact = store.list_facts(memory_id=old.memory_id, include_invalidated=True)[0]
    assert store.get(old.memory_id).invalid_at is None
    assert old_fact.valid_to is None
    new_row = store._ensure_open().execute(
        "SELECT m.metadata_json,f.valid_from FROM facts f JOIN memories m ON m.memory_id=f.memory_id "
        "WHERE f.subject='entity-a' AND f.predicate='status' AND f.memory_id!=?",
        (old.memory_id,),
    ).fetchone()
    if not normalized_diff:
        # Desktop K55: the same object for the same person adds a source, not a second fact.
        assert new_row is None
        assert old_fact.provenance.get("merged_sources")
        return
    assert json.loads(new_row["metadata_json"])["promotion"]["conflict"] is True
    assert new_row["valid_from"] == new_time
    assert store.get(episode.memory_id).content == "A deterministic episode summary gates-{}-{}-{}-{}".format(single_valued, cross_window, normalized_diff, confidence_gate)


def test_runtime_migration_skips_valid_json_scalars_in_legacy_metadata(store):
    episode, _ = add_episode(store, "scalar-migration", occurred_at="2025-01-01T00:00:00Z")
    metadata_scalar, _ = add_episode(store, "scalar-metadata", occurred_at="2025-01-01T00:00:00Z")
    store._ensure_open().execute(
        "UPDATE memories SET provenance_json='[]',metadata_json='null' WHERE memory_id=?",
        (episode.memory_id,),
    )
    store._ensure_open().execute(
        "UPDATE memories SET metadata_json='[]' WHERE memory_id=?",
        (metadata_scalar.memory_id,),
    )
    store._ensure_open().commit()
    store.close()

    reopened = MemoryStore(store.path).open()
    try:
        assert reopened._ensure_open().execute(
            "SELECT count(*) FROM memories WHERE memory_id IN (?,?)",
            (episode.memory_id, metadata_scalar.memory_id),
        ).fetchone()[0] == 2
        assert reopened._ensure_open().execute(
            "SELECT count(*) FROM consolidation_sources WHERE summary_memory_id=?", (episode.memory_id,)
        ).fetchone()[0] == 0
    finally:
        reopened.close()


def test_management_search_is_literal_and_unicode_casefolded(store):
    for memory_id, content in (
        ("literal-search", "Straße 50% off _ notes"),
        ("wildcard-neighbor", "Straße 50X off Y notes"),
    ):
        store.put(MemoryRecord(
            memory_id=memory_id, scope_id="scope-a", content=content,
            layer=MemoryLayer.SEMANTIC, created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z", role_id="role-a",
        ))

    def ids(search):
        result = store.list_memory_page(
            scope_id="scope-a", role_id="role-a", page=1, page_size=20, search=search,
        )
        return {record.memory_id for record in result["records"]}

    assert ids("50% off _") == {"literal-search"}
    assert ids("STRASSE") == {"literal-search", "wildcard-neighbor"}


def test_management_title_sort_uses_display_fallback_for_non_string_titles(store):
    store.put(MemoryRecord(
        memory_id="numeric-title", scope_id="scope-a", content="Zebra fallback",
        layer=MemoryLayer.SEMANTIC, created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z", metadata={"title": 5}, role_id="role-a",
    ))
    store.put(MemoryRecord(
        memory_id="string-title", scope_id="scope-a", content="Alpha fallback",
        layer=MemoryLayer.SEMANTIC, created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z", metadata={"title": "Mango"}, role_id="role-a",
    ))
    result = store.list_memory_page(scope_id="scope-a", role_id="role-a", page=1, page_size=20, sort_by="title", sort_order="asc")
    assert [record.memory_id for record in result["records"]] == ["string-title", "numeric-title"]


def test_episode_direct_event_provenance_supplies_time_and_evidence(store):
    occurred_at = "2026-01-03T09:00:00Z"
    source, event_id = add_event(store, "episode-direct-event", occurred_at=occurred_at)
    episode = MemoryRecord(
        memory_id="episode-direct-event", scope_id="scope-a", content="direct event episode",
        layer=MemoryLayer.EPISODIC, created_at="2026-01-04T09:00:00Z",
        updated_at="2026-01-04T09:00:00Z", lifecycle=Lifecycle.CONSOLIDATED,
        provenance={"source_event_ids": [event_id]}, role_id="role-a",
    )
    store.put(episode)

    page = store.list_episode_page(scope_id="scope-a", role_id="role-a")
    item = next(value for value in page["items"] if value["record"].memory_id == episode.memory_id)
    evidence = store.get_episode_evidence(episode.memory_id, scope_id="scope-a", role_id="role-a")
    assert item["occurred_at"] == occurred_at
    assert item["evidence_count"] == 1
    assert evidence["items"][0]["id"] == event_id
    assert evidence["items"][0]["content"] == source.content


def test_episode_direct_event_provenance_is_promoted_through_all_job_stages(store):
    occurred_at = "2026-01-03T09:00:00Z"
    source, event_id = add_event(store, "episode-direct-promotion", occurred_at=occurred_at)
    _hidden_source, hidden_event_id = add_event(
        store, "episode-direct-hidden-time", scope_id="scope-b", role_id="role-b",
        occurred_at="2025-01-01T00:00:00Z",
    )
    episode = MemoryRecord(
        memory_id="episode-direct-promotion", scope_id="scope-a", content="User likes tea",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test.consolidation",
        entity_ids=("entity-a",), created_at="2026-01-04T09:00:00Z", updated_at="2026-01-04T09:00:00Z",
        valid_at=occurred_at, lifecycle=Lifecycle.CONSOLIDATED,
        provenance={"source_event_ids": [event_id, hidden_event_id]}, role_id="role-a",
    )
    store.put(episode)
    provider = FakeProvider({"memories": [{
        "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
        "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
    }]})

    result = make_worker(store, provider).process_once(now="2026-02-01T00:00:00Z")

    job = store.list_promotion_jobs(role_id="role-a")[0]
    promoted = store._ensure_open().execute(
        "SELECT f.valid_from FROM memory_promotions p JOIN facts f ON f.memory_id=p.semantic_id WHERE p.episodic_id=?",
        (episode.memory_id,),
    ).fetchone()
    assert source.memory_id != event_id
    assert result["claimed"] == 1 and result["completed"] == 1 and result["retried"] == 0
    assert job["status"] == "completed" and job["result_count"] == 1
    assert promoted["valid_from"] == occurred_at


def test_legacy_singular_event_time_is_preserved_with_memory_source(store):
    later_source, _later_event = add_event(
        store, "legacy-singular-memory-source", occurred_at="2026-01-03T09:00:00Z",
    )
    _earlier_source, earlier_event = add_event(
        store, "legacy-singular-direct-source", occurred_at="2026-01-02T09:00:00Z",
    )
    episode = MemoryRecord(
        memory_id="episode-legacy-singular-source", scope_id="scope-a", content="User likes tea",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test.consolidation",
        entity_ids=("entity-a",), created_at="2026-01-04T09:00:00Z", updated_at="2026-01-04T09:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED,
        provenance={"source_memory_ids": [later_source.memory_id], "source_event_id": earlier_event},
        role_id="role-a",
    )
    store.put(episode)
    provider = FakeProvider({"memories": [{
        "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
        "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
    }]})

    result = make_worker(store, provider).process_once(now="2026-02-01T00:00:00Z")

    promoted = store._ensure_open().execute(
        "SELECT f.valid_from FROM memory_promotions p JOIN facts f ON f.memory_id=p.semantic_id WHERE p.episodic_id=?",
        (episode.memory_id,),
    ).fetchone()
    assert result["completed"] == 1
    assert promoted["valid_from"] == "2026-01-02T09:00:00Z"


def test_promotion_revalidates_source_time_inside_commit_transaction(store, monkeypatch):
    earlier, earlier_event = add_event(store, "promotion-time-race-earlier", occurred_at="2026-01-02T09:00:00Z")
    _later, later_event = add_event(store, "promotion-time-race-later", occurred_at="2026-01-03T09:00:00Z")
    episode = MemoryRecord(
        memory_id="episode-promotion-time-race", scope_id="scope-a", content="User likes tea",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test.consolidation",
        entity_ids=("entity-a",), created_at="2026-01-04T09:00:00Z", updated_at="2026-01-04T09:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED,
        provenance={"source_event_ids": [earlier_event, later_event]}, role_id="role-a",
    )
    store.put(episode)
    provider = FakeProvider({"memories": [{
        "memory_type": "semantic", "content": "User likes tea", "subject": "entity-a",
        "predicate": "likes", "object": "tea", "confidence": 0.9, "importance": 0.8,
    }]})
    worker = make_worker(store, provider)
    read_times = store.episode_event_occurrence_times
    invalidated = False

    def invalidate_earliest_after_worker_read(*args, **kwargs):
        nonlocal invalidated
        times = read_times(*args, **kwargs)
        if not invalidated:
            with store.transaction() as tx:
                tx.execute(
                    "UPDATE memories SET invalid_at=? WHERE memory_id=?",
                    ("2026-02-01T00:00:00Z", earlier.memory_id),
                )
            invalidated = True
        return times

    monkeypatch.setattr(store, "episode_event_occurrence_times", invalidate_earliest_after_worker_read)
    result = worker.process_once(now="2026-02-01T00:00:00Z")

    promoted = store._ensure_open().execute(
        "SELECT f.valid_from FROM memory_promotions p JOIN facts f ON f.memory_id=p.semantic_id WHERE p.episodic_id=?",
        (episode.memory_id,),
    ).fetchone()
    assert result["completed"] == 1 and invalidated
    assert promoted["valid_from"] == "2026-01-03T09:00:00Z"


def test_direct_event_promotion_rejects_legacy_null_source_for_role_worker(store):
    occurred_at = "2026-01-03T09:00:00Z"
    source, event_id = add_event(store, "episode-shared-direct-promotion", role_id=None, occurred_at=occurred_at)
    with store.transaction() as tx:
        tx.execute("UPDATE memories SET role_id=NULL WHERE memory_id=?", (source.memory_id,))
    assert store._ensure_open().execute(
        "SELECT role_id FROM memories WHERE memory_id=?", (source.memory_id,)
    ).fetchone()[0] is None
    episode = MemoryRecord(
        memory_id="episode-shared-direct-promotion", scope_id="scope-a", content="User likes tea",
        layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="test.consolidation",
        entity_ids=("entity-a",), created_at="2026-01-04T09:00:00Z", updated_at="2026-01-04T09:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED, provenance={"source_event_ids": [event_id]}, role_id="role-a",
    )
    store.put(episode)
    now = "2026-02-01T00:00:00Z"
    assert store.schedule_due_promotion_jobs(role_id="role-a", now=now, threshold=1) == 0
    job_id = f"legacy-null:{episode.memory_id}"
    with store.transaction() as tx:
        tx.execute(
            """INSERT INTO memory_promotion_jobs(
                   job_id,episode_id,scope_id,role_key,status,attempts,available_at,created_at,updated_at
               ) VALUES(?,?,?,'role-a','pending',0,?,?,?)""",
            (job_id, episode.memory_id, episode.scope_id, now, now, now),
        )
    assert store.claim_promotion_jobs(role_id="role-a", now=now) == []
    with store.transaction() as tx:
        tx.execute(
            "UPDATE memory_promotion_jobs SET status='running',locked_at=? WHERE job_id=?",
            (now, job_id),
        )
    with pytest.raises(RuntimeError, match="promotion_episode_has_no_reachable_event"):
        store.save_episode_promotion(job_id, role_id="role-a", claim_token=now, outputs=(), now=now)


@pytest.mark.parametrize(
    "source_scope,source_role,source_state",
    [
        ("scope-b", "role-a", "active"),
        ("scope-a", "role-b", "active"),
        ("scope-a", "role-a", "tombstoned"),
        ("scope-a", "role-a", "invalidated"),
        ("scope-a", "role-a", "wrong_layer"),
    ],
)
def test_direct_event_promotion_source_visibility_is_enforced_at_each_stage(store, source_scope, source_role, source_state):
    source, event_id = add_event(
        store, f"hidden-direct-{source_scope}-{source_role}", scope_id=source_scope, role_id=source_role,
    )
    if source_state == "tombstoned":
        store.put(replace(source, lifecycle=Lifecycle.TOMBSTONED))
    elif source_state == "invalidated":
        store.put(replace(source, invalid_at="2026-01-02T00:00:00Z"))
    elif source_state == "wrong_layer":
        with store.transaction() as tx:
            tx.execute("UPDATE memories SET layer='semantic' WHERE memory_id=?", (source.memory_id,))
    episode = MemoryRecord(
        memory_id=f"episode-hidden-direct-{source_scope}-{source_role}-{source_state}", scope_id="scope-a",
        content="hidden source", layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM,
        source="test.consolidation", entity_ids=("entity-a",),
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        lifecycle=Lifecycle.CONSOLIDATED, provenance={"source_event_ids": [event_id]}, role_id="role-a",
    )
    store.put(episode)
    now = "2026-02-01T00:00:00Z"

    assert store.schedule_due_promotion_jobs(role_id="role-a", now=now, threshold=1) == 0
    job_id = f"hidden-source:{episode.memory_id}"
    with store.transaction() as tx:
        tx.execute(
            """INSERT INTO memory_promotion_jobs(
                   job_id,episode_id,scope_id,role_key,status,attempts,available_at,created_at,updated_at
               ) VALUES(?,?,?,'role-a','pending',0,?,?,?)""",
            (job_id, episode.memory_id, episode.scope_id, now, now, now),
        )
    assert store.claim_promotion_jobs(role_id="role-a", now=now) == []

    with store.transaction() as tx:
        tx.execute(
            "UPDATE memory_promotion_jobs SET status='running',locked_at=? WHERE job_id=?",
            (now, job_id),
        )
    with pytest.raises(RuntimeError, match="promotion_episode_has_no_reachable_event"):
        store.save_episode_promotion(job_id, role_id="role-a", claim_token=now, outputs=(), now=now)


@pytest.mark.parametrize("provenance_key", ["source_event_id", "evidence_ids"])
def test_trace_accepts_legacy_event_provenance_shapes(store, provenance_key):
    source, event_id = add_event(store, "legacy-trace", occurred_at="2026-01-03T09:00:00Z")
    provenance = {provenance_key: [event_id] if provenance_key == "evidence_ids" else event_id}
    semantic = MemoryRecord(
        memory_id=f"semantic-legacy-{next(iter(provenance))}", scope_id="scope-a", content="legacy trace",
        layer=MemoryLayer.SEMANTIC, created_at="2026-01-03T09:00:00Z", updated_at="2026-01-03T09:00:00Z",
        provenance=provenance, role_id="role-a",
    )
    store.put(semantic)
    trace = store.get_memory_trace(semantic.memory_id, scope_id="scope-a", role_id="role-a")
    assert trace["complete"] is True
    assert trace["path_types"] == ["extraction"]
    assert trace["events"][0]["memory_id"] == source.memory_id


def test_promotion_uses_linked_event_time_when_episode_provenance_is_empty(store):
    occurred_at = "2026-01-01T09:00:00Z"
    source, _ = add_event(store, "linked-time", occurred_at=occurred_at)
    episode, _ = add_episode(store, "linked-time", occurred_at="2026-01-02T09:00:00Z")
    with store.transaction() as tx:
        tx.execute("UPDATE memories SET provenance_json='{}' WHERE memory_id=?", (episode.memory_id,))
        tx.execute(
            "INSERT INTO consolidation_sources(source_memory_id,summary_memory_id,job_id,linked_at) VALUES(?,?,?,?)",
            (source.memory_id, episode.memory_id, "legacy-link", occurred_at),
        )
    worker = make_worker(store, None)
    assert worker._episode_time(store.get(episode.memory_id)) == occurred_at


def test_fact_duplicate_lookup_does_not_cross_role_boundaries(store):
    existing = MemoryPipeline(store).remember_fact(
        "User likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="entity-a", predicate="likes", object_value="tea",
    )
    added = MemoryPipeline(store).remember_fact(
        "User likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-b",
        subject="entity-a", predicate="likes", object_value="tea",
    )
    assert added.memory_id != existing.memory_id
    assert added.role_id == "role-b"
    assert len(store.list_facts(memory_id=existing.memory_id)) == 1
    assert len(store.list_facts(memory_id=added.memory_id)) == 1


def test_event_fact_idempotency_conflict_never_silently_drops_requested_fact(store):
    first = MemoryRecord(
        memory_id="semantic-idem-first", scope_id="scope-a", content="same content",
        layer=MemoryLayer.SEMANTIC, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        role_id="role-a",
    )
    first_fact = FactRecord(
        fact_id="fact-semantic-idem-first", memory_id=first.memory_id, subject="entity-a",
        predicate="likes", object_value="tea", valid_from="2026-01-01T00:00:00Z",
    )
    store.save_event_with_fact(
        first, first_fact, event_id="event-idem-first", idempotency_key="same-key", content_hash="same-hash",
        occurred_at="2026-01-01T00:00:00Z", payload={},
    )
    second = replace(first, memory_id="semantic-idem-second")
    second_fact = replace(first_fact, fact_id="fact-semantic-idem-second", memory_id=second.memory_id, object_value="coffee")
    with pytest.raises(ValueError, match="different fact identity"):
        store.save_event_with_fact(
            second, second_fact, event_id="event-idem-second", idempotency_key="same-key", content_hash="same-hash",
            occurred_at="2026-01-01T00:00:00Z", payload={},
        )
    assert store.list_facts(subject="entity-a")[0].object_value == "tea"
    assert store.get("semantic-idem-second") is None
    assert store._ensure_open().execute("SELECT count(*) FROM events WHERE idempotency_key='same-key'").fetchone()[0] == 1


def test_remember_fact_idempotent_replay_rejects_changed_fact_fields(store):
    pipeline = MemoryPipeline(store)
    first = pipeline.remember_fact(
        "User likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="entity-a", predicate="likes", object_value="tea", valid_from="2026-01-01T00:00:00Z",
        idempotency_key="pipeline-idempotency-key", event_id="pipeline-event",
    )
    with pytest.raises(ValueError, match="different fact identity"):
        pipeline.remember_fact(
            "User likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
            subject="entity-a", predicate="likes", object_value="coffee", valid_from="2026-01-01T00:00:00Z",
            idempotency_key="pipeline-idempotency-key", event_id="pipeline-event",
        )
    assert store.list_facts(memory_id=first.memory_id)[0].object_value == "tea"


@pytest.mark.parametrize("idempotency_key", [None, "fact-atomic-key"])
def test_fact_extraction_rolls_back_memory_event_and_fact_together(store, monkeypatch, idempotency_key):
    pipeline = MemoryPipeline(store)

    def fail_fact_write(_tx, _fact):
        raise RuntimeError("simulated fact write failure")

    monkeypatch.setattr(store, "_save_fact_tx", fail_fact_write)
    with pytest.raises(RuntimeError, match="simulated fact write failure"):
        pipeline.remember_fact(
            "User likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
            subject="entity-a", predicate="likes", object_value="tea", idempotency_key=idempotency_key,
            event_id="fact-source-event",
        )
    assert store._ensure_open().execute("SELECT count(*) FROM memories WHERE layer='semantic'").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM events").fetchone()[0] == 0
    assert store._ensure_open().execute("SELECT count(*) FROM facts").fetchone()[0] == 0


def test_promotion_idle_schedule_works_below_threshold_before_and_after_first_completion(store):
    first, _ = add_episode(store, "idle-first", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    assert store.schedule_due_promotion_jobs(
        role_id="role-a", now="2026-01-01T23:59:59Z", threshold=2, interval_seconds=86_400,
    ) == 0
    assert store.schedule_due_promotion_jobs(
        role_id="role-a", now="2026-01-02T00:00:00Z", threshold=2, interval_seconds=86_400,
    ) == 1
    job = store.list_promotion_jobs(status="pending", role_id="role-a")[0]
    with store.transaction() as tx:
        tx.execute(
            "UPDATE memory_promotion_jobs SET status='completed',completed_at=?,updated_at=? WHERE job_id=?",
            ("2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z", job["job_id"]),
        )
        tx.execute(
            "INSERT INTO memory_promotion_scope_state(scope_id,role_key,last_promoted_at,updated_at) VALUES(?,?,?,?)",
            ("scope-a", "role-a", "2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z"),
        )
    second, _ = add_episode(store, "idle-second", occurred_at="2026-01-02T00:00:00Z", created_at="2026-01-02T00:00:00Z")
    assert store.schedule_due_promotion_jobs(
        role_id="role-a", now="2026-01-02T23:59:59Z", threshold=2, interval_seconds=86_400,
    ) == 0
    assert store.schedule_due_promotion_jobs(
        role_id="role-a", now="2026-01-03T00:00:00Z", threshold=2, interval_seconds=86_400,
    ) == 1
    assert second.memory_id != first.memory_id


def test_promotion_retry_delay_prevents_claim_until_available_at(store):
    add_episode(store, "retry-delay", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    worker = make_worker(store, FakeProvider(RuntimeError("provider unavailable")))
    start = "2026-02-01T00:00:00Z"
    assert worker.process_once(now=start)["retried"] == 1
    job = store.list_promotion_jobs(status="pending", role_id="role-a")[0]
    assert job["available_at"] == "2026-02-01T00:01:00Z"
    assert store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:00:59Z") == []
    assert len(store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:01:00Z")) == 1


def test_expired_promotion_lease_can_be_reclaimed_and_fences_old_claim(store):
    add_episode(store, "lease-expired", occurred_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z")
    now = "2026-02-01T00:00:00Z"
    store.schedule_due_promotion_jobs(role_id="role-a", now=now, threshold=1)
    first = store.claim_promotion_jobs(role_id="role-a", now=now, lease_seconds=60)[0]
    assert store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:00:59Z", lease_seconds=60) == []
    second = store.claim_promotion_jobs(role_id="role-a", now="2026-02-01T00:01:01Z", lease_seconds=60)[0]
    with pytest.raises(RuntimeError, match="not_claimed"):
        store.save_episode_promotion(
            first["job_id"], role_id="role-a", claim_token=first["locked_at"], outputs=(), now="2026-02-01T00:01:02Z",
        )
    assert store.save_episode_promotion(
        second["job_id"], role_id="role-a", claim_token=second["locked_at"], outputs=(), now="2026-02-01T00:01:02Z",
    ) == 0


def test_retention_worker_survives_diagnostic_sink_failure(store):
    record, _ = add_episode(store, "diagnostic-failure", occurred_at="2025-01-01T00:00:00Z", created_at="2025-01-01T00:00:00Z")

    def fail_diagnostic(*_args):
        raise RuntimeError("diagnostic sink unavailable")

    worker = RetentionWorker(
        store,
        config=RetentionConfig(interval_seconds=60),
        diagnostic_sink=fail_diagnostic,
    )

    async def exercise():
        await worker.start()
        await asyncio.sleep(0.05)
        running = worker.running
        await worker.stop()
        return running

    assert asyncio.run(exercise()) is True
    assert store.get(record.memory_id).content == "A deterministic episode summary diagnostic-failure"


def test_service_starts_and_stops_retention_and_promotion_workers():
    runtime = _LifecycleRuntime()
    service = StellaService(
        runtime,
        FakeProvider({"memories": []}),
        object(),
        config=StellaServiceConfig(
            model="test-model",
            role_package=load_role_package("shiroha"),
            memory_extraction_enabled=False,
            belief_extraction_enabled=False,
            consolidation_enabled=False,
            embedding_index_enabled=False,
        ),
        poller=_LifecyclePoller(),
    )

    async def exercise():
        await service.start()
        running_status = service.status()
        assert running_status["retention_worker_running"] is True
        assert running_status["promotion_worker_running"] is True
        assert running_status["mood_expression_worker_running"] is True
        await service.stop()
        stopped_status = service.status()
        assert stopped_status["retention_worker_running"] is False
        assert stopped_status["promotion_worker_running"] is False
        assert stopped_status["mood_expression_worker_running"] is False

    asyncio.run(exercise())
    assert runtime.retention_worker.running is False
    assert runtime.promotion_worker.running is False
    assert runtime.mood_expression_worker.running is False
    assert runtime.retention_config.enabled is True
    assert runtime.promotion_config.enabled is True
