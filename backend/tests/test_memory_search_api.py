from datetime import datetime, timedelta, timezone
import shutil
from types import SimpleNamespace

import pytest

from app.main import create_app as _create_app
from client_support import RoleAwareTestClient
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier, ScopeKind
from stella.memory.retrieval import HashEmbeddingProvider, HybridRetriever
from stella.memory.store import MemoryStore

TEST_API_KEY = "test-api-key-" + "x" * 40


def create_app(**kwargs):
    kwargs.setdefault("api_key", TEST_API_KEY)
    if "stella_runtime" in kwargs and "stella_service" not in kwargs:
        kwargs["stella_service"] = SimpleNamespace(runtime=kwargs["stella_runtime"])
    return _create_app(**kwargs)


def authorized_client(app, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("X-API-Key", TEST_API_KEY)
    return RoleAwareTestClient(app, headers=headers, default_query_params={"role_id": "test-role"}, **kwargs)


class Runtime:
    def __init__(self, path, *, embedding=True):
        self.config = type("Config", (), {"role_id": "test-role"})()
        self.store = MemoryStore(path, default_role_id="test-role").open()
        provider = HashEmbeddingProvider() if embedding else None
        self.retriever = HybridRetriever(self.store, embedding_provider=provider)
        self.diagnostics = []

    def record_diagnostic(self, *args):
        self.diagnostics.append(args)

    def close(self):
        self.store.close()


def add_memory(runtime, memory_id, scope, text, *, created, importance=0.7, confidence=0.8,
               layer=MemoryLayer.EVENT, lifecycle=Lifecycle.ACTIVE, invalid_at=None,
               expires_at=None, entity_ids=("user-1",), provenance=None):
    runtime.store.put(MemoryRecord(
        memory_id=memory_id,
        scope_id=scope,
        content=text,
        layer=layer,
        tier=MemoryTier.WARM,
        entity_ids=entity_ids,
        role_id="test-role",
        scope_kind=ScopeKind.USER_GLOBAL,
        created_at=created,
        updated_at=created,
        valid_at=created,
        invalid_at=invalid_at,
        importance=importance,
        confidence=confidence,
        lifecycle=lifecycle,
        expires_at=expires_at,
        provenance=provenance or {},
    ))


@pytest.fixture
def runtime(tmp_path, migrated_memory_database):
    path = tmp_path / "memories.sqlite3"
    shutil.copy2(migrated_memory_database("test-role"), path)
    instance = Runtime(path)
    yield instance
    instance.close()


def test_memory_search_requires_runtime_and_returns_documented_service_error():
    response = authorized_client(create_app(), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search", json={"scope_id": "scope-a", "query": "猫"}
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_memory_search_uses_hybrid_retriever_and_returns_provenance(runtime):
    now = datetime.now(timezone.utc)
    created = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    add_memory(runtime, "mem-cat", "scope-a", "用户喜欢橘猫", created=created,
               provenance={"source_event_ids": ["evt-cat"], "extractor_model": "extractor-v1"})
    runtime.retriever.rebuild_index()

    response = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search", json={"scope_id": "scope-a", "query": "橘猫", "layer": "event"}
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["search_status"] == "ready"
    assert body["fallback_used"] is False
    assert body["total"] == body["count"] == 1
    assert body["memories"][0]["provenance"] == {
        "source_event_id": "evt-cat",
        "extracted_by": "extractor-v1",
        "evidence_ids": ["evt-cat"],
    }
    assert runtime.store.get("mem-cat").access_count == 0
    assert runtime.diagnostics[-1][0] == "memory_search"


def test_memory_search_filters_and_paginates_with_correct_total(runtime):
    now = datetime.now(timezone.utc)
    for index in range(4):
        created = (now - timedelta(days=index)).isoformat(timespec="seconds").replace("+00:00", "Z")
        add_memory(runtime, f"mem-{index}", "scope-a", f"cat topic record {index}", created=created,
                   importance=0.9 if index < 3 else 0.2, confidence=0.9)

    response = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search",
            json={"scope_id": "scope-a", "query": "cat", "importance_min": 0.5, "limit": 1, "offset": 1},
    )

    data = response.json()["data"]
    assert response.status_code == 200
    assert data["total"] == 3
    assert data["count"] == 1
    assert data["offset"] == 1
    assert data["memories"][0]["memory_id"] != "mem-3"


def test_memory_search_can_browse_without_keyword_and_filters_superseded(runtime):
    now = datetime.now(timezone.utc)
    created = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    add_memory(runtime, "active", "scope-a", "active memory", created=created)
    add_memory(runtime, "superseded", "scope-a", "old memory", created=created,
               invalid_at=created)

    client = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1")
    active = client.post("/api/v1/memory/search", json={"scope_id": "scope-a"}).json()["data"]
    superseded = client.post(
        "/api/v1/memory/search", json={"scope_id": "scope-a", "lifecycle": ["superseded"]}
    ).json()["data"]

    assert active["fallback_used"] is True
    assert active["total"] == 1
    assert superseded["total"] == 1
    assert superseded["memories"][0]["lifecycle"] == "superseded"


def test_core_empty_query_contract_is_unchanged_but_api_browse_is_explicit(runtime):
    created = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    add_memory(runtime, "mem-visible", "scope-a", "browse target", created=created)

    legacy = runtime.retriever.search("", scope_id="scope-a")
    browse = runtime.retriever.search("", scope_id="scope-a", browse_without_query=True)

    assert legacy.status == "empty"
    assert legacy.diagnostic == "empty_query"
    assert browse.status == "ready"
    assert [item.record.memory_id for item in browse.items] == ["mem-visible"]


def test_memory_search_returns_source_event_time_and_remaining_ttl(runtime):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    created = now.isoformat().replace("+00:00", "Z")
    occurred = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    record = MemoryRecord(
        memory_id="mem-expiring",
        scope_id="scope-a",
        content="temporary note",
        layer=MemoryLayer.EVENT,
        entity_ids=("user-1",),
        role_id="test-role",
        created_at=created,
        updated_at=created,
        valid_at=created,
        expires_at=(now + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        provenance={"source_event_ids": ["evt-temporary"]},
    )
    runtime.store.put_event(
        record,
        event_id="evt-temporary",
        idempotency_key="test-temporary",
        scope_id="scope-a",
        content_hash="test-hash",
        occurred_at=occurred,
        payload={"kind": "test"},
    )

    response = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search", json={"scope_id": "scope-a"}
    )
    memory = response.json()["data"]["memories"][0]

    assert response.status_code == 200
    assert memory["event_occurred_at"] == occurred
    assert 7_190 <= memory["ttl_seconds"] <= 7_200


def test_extracted_memory_event_time_comes_from_provenance_source_event(runtime):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    source_time = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    derived_time = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    source = MemoryRecord(
        memory_id="source-memory",
        scope_id="scope-a",
        content="source message",
        layer=MemoryLayer.EVENT,
        entity_ids=("user-1",),
        created_at=derived_time,
        updated_at=derived_time,
        valid_at=derived_time,
    )
    runtime.store.put_event(
        source,
        event_id="evt-source",
        idempotency_key="source-idempotency",
        scope_id="scope-a",
        content_hash="source-hash",
        occurred_at=source_time,
        payload={"kind": "source"},
    )
    add_memory(runtime, "derived-memory", "scope-a", "extracted fact", created=derived_time,
               provenance={"source_event_ids": ["evt-source"]})

    response = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search", json={"scope_id": "scope-a", "keyword": "fact"}
    )

    assert response.status_code == 200
    assert response.json()["data"]["memories"][0]["event_occurred_at"] == source_time


def test_memory_search_scopes_are_isolated_and_multi_scope_is_explicit(runtime):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    add_memory(runtime, "a", "scope-a", "shared subject", created=now)
    add_memory(runtime, "b", "scope-b", "shared subject", created=now)
    client = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1")

    isolated = client.post("/api/v1/memory/search", json={"scope_id": "scope-a"}).json()["data"]
    combined = client.post("/api/v1/memory/search", json={
        "scope_id": "scope-a", "scope_ids": ["scope-a", "scope-b"]
    }).json()["data"]

    assert [item["memory_id"] for item in isolated["memories"]] == ["a"]
    assert combined["total"] == 2
    assert {item["memory_id"] for item in combined["memories"]} == {"a", "b"}


def test_memory_search_applies_time_entity_confidence_and_layer_filters(runtime):
    now = datetime.now(timezone.utc)
    recent = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    older = (now - timedelta(days=10)).isoformat(timespec="seconds").replace("+00:00", "Z")
    add_memory(runtime, "recent-target", "scope-a", "project update", created=recent,
               confidence=0.9, entity_ids=("user-1",), layer=MemoryLayer.SEMANTIC)
    add_memory(runtime, "old-target", "scope-a", "project archive", created=older,
               confidence=0.9, entity_ids=("user-1",), layer=MemoryLayer.SEMANTIC)
    add_memory(runtime, "other-entity", "scope-a", "project update", created=recent,
               confidence=0.9, entity_ids=("user-2",), layer=MemoryLayer.SEMANTIC)
    add_memory(runtime, "low-confidence", "scope-a", "project update", created=recent,
               confidence=0.2, entity_ids=("user-1",), layer=MemoryLayer.EVENT)

    response = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search",
        json={
            "scope_id": "scope-a",
            "keyword": "project",
            "layer": "semantic",
            "entity_ids": ["user-1"],
            "created_after": (now - timedelta(days=1)).isoformat(),
            "confidence_min": 0.8,
        },
    )

    data = response.json()["data"]
    assert response.status_code == 200
    assert data["total"] == 1
    assert data["memories"][0]["memory_id"] == "recent-target"


def test_multi_scope_pagination_uses_global_sorted_result(runtime):
    now = datetime.now(timezone.utc)
    for scope in ("scope-a", "scope-b"):
        for index in range(2):
            created = (now - timedelta(seconds=index)).isoformat(timespec="seconds").replace("+00:00", "Z")
            add_memory(runtime, f"{scope}-{index}", scope, f"shared topic {index}", created=created)

    response = authorized_client(create_app(stella_runtime=runtime), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search",
        json={"scope_id": "scope-a", "scope_ids": ["scope-a", "scope-b"], "keyword": "shared", "limit": 2, "offset": 1},
    )

    data = response.json()["data"]
    assert response.status_code == 200
    assert data["total"] == 4
    assert data["count"] == 2
    assert len({item["memory_id"] for item in data["memories"]}) == 2


@pytest.mark.parametrize("payload", [
    {"scope_id": "scope-a", "created_after": "2026-10-01T00:00:00"},
    {"scope_id": "scope-a", "importance_min": 0.8, "importance_max": 0.2},
    {"scope_id": "scope-a", "scope_ids": ["scope-b"]},
    {"scope_id": "scope-a", "unexpected": "field"},
])
def test_memory_search_rejects_invalid_or_ambiguous_filters(payload):
    response = authorized_client(create_app(), base_url="http://127.0.0.1").post(
        "/api/v1/memory/search", json=payload
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_INPUT"


