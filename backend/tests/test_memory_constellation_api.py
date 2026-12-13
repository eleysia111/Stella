from __future__ import annotations

import copy
import hashlib
import json
import shutil
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as _TestClient

from app.main import create_app
from stella.memory import constellation as constellation_module
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.retrieval import HashEmbeddingProvider, HybridRetriever
from stella.memory.store import MemoryStore


API_KEY = "memory-constellation-" + "x" * 40


class Runtime:
    def __init__(self, path):
        self.config = SimpleNamespace(role_id="role-a")
        self.store = MemoryStore(path, default_role_id="role-a").open()
        self.retriever = HybridRetriever(self.store, embedding_provider=HashEmbeddingProvider())


def _record(
    memory_id: str,
    layer: MemoryLayer,
    *,
    role_id: str = "role-a",
    scope_id: str = "scope-a",
    content: str | None = None,
    importance: float = 0.7,
    confidence: float = 0.8,
    provenance: dict | None = None,
    metadata: dict | None = None,
) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id,
        scope_id=scope_id,
        role_id=role_id,
        content=content or f"Visible {memory_id}",
        layer=layer,
        tier=MemoryTier.HOT if layer is MemoryLayer.EVENT else MemoryTier.WARM,
        source="test",
        entity_ids=("entity-a",),
        created_at="2026-10-31T00:00:00Z",
        updated_at="2026-10-31T00:00:00Z",
        valid_at="2026-10-31T00:00:00Z",
        importance=importance,
        confidence=confidence,
        lifecycle=Lifecycle.CONSOLIDATED if layer is MemoryLayer.EPISODIC else Lifecycle.ACTIVE,
        provenance=provenance or {},
        metadata=metadata or {},
    )


def _event(runtime: Runtime, memory_id: str, event_id: str, **kwargs) -> MemoryRecord:
    record = _record(memory_id, MemoryLayer.EVENT, **kwargs)
    runtime.store.put_event(
        record,
        event_id=event_id,
        idempotency_key=f"api-constellation:{record.role_id}:{record.scope_id}:{event_id}",
        scope_id=record.scope_id,
        content_hash=hashlib.sha256(record.content.encode()).hexdigest(),
        occurred_at=record.created_at,
        payload={"source": "test"},
    )
    return record


def _seed_graph(runtime: Runtime):
    event = _event(
        runtime,
        "event-a",
        "event-id-a",
        content="Event label " + "x" * 200 + " evidence-body-secret",
    )
    episode = _record(
        "episode-a",
        MemoryLayer.EPISODIC,
        provenance={"source_memory_ids": [event.memory_id]},
    )
    runtime.store.put(episode)
    promoted = _record(
        "semantic-a",
        MemoryLayer.SEMANTIC,
        provenance={"source_memory_ids": [event.memory_id], "promotion_schema": "v1"},
    )
    runtime.store.put(promoted)
    extracted = _record(
        "procedural-a",
        MemoryLayer.PROCEDURAL,
        provenance={"source_event_ids": ["event-id-a"], "extraction_schema": "v1"},
        metadata={"extraction": {"schema": "v1"}},
    )
    runtime.store.put(extracted)
    for layer in (MemoryLayer.CORE_PROFILE, MemoryLayer.SESSION, MemoryLayer.BELIEF):
        runtime.store.put(_record(f"{layer.value}-a", layer))
    with runtime.store.transaction() as tx:
        tx.execute(
            "INSERT INTO consolidation_sources VALUES(?,?,?,?)",
            (event.memory_id, episode.memory_id, "job-a", "2026-11-01T00:00:00Z"),
        )
        tx.execute(
            "INSERT INTO memory_promotions VALUES(?,?,?)",
            (promoted.memory_id, episode.memory_id, "2026-11-01T00:00:00Z"),
        )
    return event, episode, promoted, extracted


@pytest.fixture
def runtime(tmp_path, migrated_memory_database):
    path = tmp_path / "constellation.sqlite3"
    shutil.copyfile(migrated_memory_database("role-a"), path)
    value = Runtime(path)
    yield value
    value.store.close()


@pytest.fixture
def client(runtime):
    app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY)
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as value:
        yield value


def _params(role_id="role-a", scope_id="scope-a", **extra):
    return {"role_id": role_id, "scope_id": scope_id, **extra}


def test_constellation_returns_strict_seven_layer_graph_without_evidence_body(client, runtime):
    event, episode, promoted, extracted = _seed_graph(runtime)
    response = client.get("/api/v1/memory/constellation", params=_params())
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"success", "data", "error", "meta"}
    data = body["data"]
    assert set(data) == {
        "nodes", "edges", "total_estimate", "truncated", "edge_total_estimate",
        "edges_truncated", "layout",
    }
    assert data["layout"] == {"version": "stable_hash_v1", "semantic_proximity": False}
    assert data["total_estimate"] == 7
    assert data["truncated"] is False
    nodes = {node["id"]: node for node in data["nodes"]}
    assert set(nodes) == {
        "event-a", "episode-a", "semantic-a", "procedural-a",
        "core_profile-a", "session-a", "belief-a",
    }
    assert {node["layer"]: node["visual_kind"] for node in nodes.values()} == {
        "event": "dust", "episodic": "planet", "semantic": "star",
        "procedural": "star", "core_profile": "star", "session": "dust", "belief": "star",
    }
    required = {
        "id", "layer", "visual_kind", "x", "y", "z", "glow_weight", "importance",
        "confidence", "retention_score", "retention", "dormant", "entity_ids",
        "occurred_at", "label", "drilldown",
    }
    assert all(set(node) == required for node in nodes.values())
    assert all(-1 <= node[axis] <= 1 for node in nodes.values() for axis in ("x", "y", "z"))
    assert all("content" not in node and "provenance" not in node for node in nodes.values())
    assert "evidence-body-secret" not in response.text
    assert {(edge["kind"], edge["source"], edge["target"]) for edge in data["edges"]} == {
        ("consolidation", event.memory_id, episode.memory_id),
        ("promotion", episode.memory_id, promoted.memory_id),
        ("extraction", event.memory_id, extracted.memory_id),
    }
    assert all(edge["source"] in nodes and edge["target"] in nodes for edge in data["edges"])


def test_constellation_dto_rejects_coercion_extra_fields_and_bad_timestamp(
    client, runtime, monkeypatch,
):
    runtime.store.put(_record("strict-node", MemoryLayer.SEMANTIC))
    snapshot = runtime.store.constellation_snapshot(scope_id="scope-a", role_id="role-a")
    valid = constellation_module.build_constellation(
        snapshot, role_id="role-a", scope_id="scope-a",
    )
    invalid_payloads = []
    numeric_string = copy.deepcopy(valid)
    numeric_string["nodes"][0]["importance"] = "0.7"
    invalid_payloads.append(numeric_string)
    integer_boolean = copy.deepcopy(valid)
    integer_boolean["layout"]["semantic_proximity"] = 0
    invalid_payloads.append(integer_boolean)
    extra_field = copy.deepcopy(valid)
    extra_field["nodes"][0]["private_extra"] = "must-not-pass"
    invalid_payloads.append(extra_field)
    bad_timestamp = copy.deepcopy(valid)
    bad_timestamp["nodes"][0]["occurred_at"] = "private-bad-time"
    invalid_payloads.append(bad_timestamp)

    for projected in invalid_payloads:
        monkeypatch.setattr(
            constellation_module,
            "build_constellation",
            lambda *_args, _projected=projected, **_kwargs: _projected,
        )
        response = client.get("/api/v1/memory/constellation", params=_params())
        assert (response.status_code, response.json()["error"]["code"]) == (
            503, "CONSTELLATION_DATA_INVALID",
        )
        assert "private" not in response.text


def test_constellation_is_deterministic_and_reading_changes_no_database_state(client, runtime):
    _seed_graph(runtime)
    before_database = tuple(runtime.store._ensure_open().iterdump())
    first = client.get("/api/v1/memory/constellation", params=_params(limit=7)).json()["data"]
    second = client.get("/api/v1/memory/constellation", params=_params(limit=7)).json()["data"]
    assert first == second
    assert tuple(runtime.store._ensure_open().iterdump()) == before_database

    runtime.store.put(_record("low-priority", MemoryLayer.SEMANTIC, importance=0.01))
    third = client.get("/api/v1/memory/constellation", params=_params(limit=7)).json()["data"]
    assert [node["id"] for node in third["nodes"]] == [node["id"] for node in first["nodes"]]
    assert {
        node["id"]: (node["x"], node["y"], node["z"])
        for node in third["nodes"]
    } == {
        node["id"]: (node["x"], node["y"], node["z"])
        for node in first["nodes"]
    }
    assert third["edges"] == first["edges"]
    assert third["total_estimate"] == 8 and third["truncated"] is True


def test_constellation_dormant_empty_and_limit_behaviors(client, runtime):
    runtime.store.register_role_scope(role_id="role-a", scope_id="empty-scope")
    empty = client.get("/api/v1/memory/constellation", params=_params(scope_id="empty-scope"))
    assert empty.status_code == 200
    assert empty.json()["data"] == {
        "nodes": [], "edges": [], "total_estimate": 0, "truncated": False,
        "edge_total_estimate": 0, "edges_truncated": False,
        "layout": {"version": "stable_hash_v1", "semantic_proximity": False},
    }

    active = _record("active", MemoryLayer.EPISODIC, importance=0.9)
    dormant = _record("dormant", MemoryLayer.EPISODIC, importance=0.8)
    runtime.store.put(active)
    runtime.store.put(dormant)
    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE memory_retention SET dormant_at=? WHERE memory_id=?",
            ("2026-11-01T00:00:00Z", dormant.memory_id),
        )
    default = client.get("/api/v1/memory/constellation", params=_params()).json()["data"]
    assert [node["id"] for node in default["nodes"]] == [active.memory_id]
    included = client.get(
        "/api/v1/memory/constellation",
        params=_params(limit=1, include_dormant="true"),
    ).json()["data"]
    assert included["total_estimate"] == 2
    assert included["truncated"] is True
    assert included["nodes"][0]["id"] == active.memory_id

    for limit in (0, 501):
        invalid = client.get("/api/v1/memory/constellation", params=_params(limit=limit))
        assert (invalid.status_code, invalid.json()["error"]["code"]) == (422, "INVALID_INPUT")


def test_constellation_never_leaks_sibling_role_or_scope_and_keeps_b1_errors(client, runtime):
    runtime.store.put(_record("visible", MemoryLayer.SEMANTIC, content="visible-label"))
    runtime.store.put(_record(
        "hidden-role", MemoryLayer.SEMANTIC, role_id="role-b", content="hidden-role-secret",
    ))
    runtime.store.put(_record(
        "hidden-scope", MemoryLayer.SEMANTIC, scope_id="scope-b", content="hidden-scope-secret",
    ))
    response = client.get("/api/v1/memory/constellation", params=_params())
    assert response.status_code == 200
    assert [node["id"] for node in response.json()["data"]["nodes"]] == ["visible"]
    assert "hidden-role" not in response.text and "hidden-scope" not in response.text
    assert "secret" not in response.text

    runtime.store.register_role("unbound-role")
    cases = (
        ({"scope_id": "scope-a"}, (422, "INVALID_INPUT")),
        (_params("unknown-role"), (404, "ROLE_NOT_FOUND")),
        (_params("unbound-role"), (409, "ROLE_SCOPE_UNBOUND")),
    )
    for params, expected in cases:
        error = client.get("/api/v1/memory/constellation", params=params)
        assert (error.status_code, error.json()["error"]["code"]) == expected


def test_constellation_old_core_and_corrupt_data_fail_closed(client, runtime, monkeypatch):
    runtime.store.put(_record("corrupt", MemoryLayer.SEMANTIC, content="private-content"))
    original = runtime.store.constellation_snapshot
    monkeypatch.setattr(runtime.store, "constellation_snapshot", None)
    unavailable = client.get("/api/v1/memory/constellation", params=_params())
    assert (unavailable.status_code, unavailable.json()["error"]["code"]) == (
        503, "SERVICE_UNAVAILABLE",
    )
    monkeypatch.setattr(runtime.store, "constellation_snapshot", original)

    with runtime.store.transaction() as tx:
        tx.execute("UPDATE memories SET provenance_json='not-json' WHERE memory_id='corrupt'")
    malformed = client.get("/api/v1/memory/constellation", params=_params())
    assert (malformed.status_code, malformed.json()["error"]["code"]) == (
        503, "CONSTELLATION_DATA_INVALID",
    )
    assert "private-content" not in malformed.text and "not-json" not in malformed.text

    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE memories SET provenance_json=?,importance='NaN' WHERE memory_id='corrupt'",
            (json.dumps({}),),
        )
    non_finite = client.get("/api/v1/memory/constellation", params=_params())
    assert (non_finite.status_code, non_finite.json()["error"]["code"]) == (
        503, "CONSTELLATION_DATA_INVALID",
    )
    assert "nan" not in non_finite.text.casefold()

    corruptions = (
        ("UPDATE memories SET importance=0.7,layer='private-bad-layer' WHERE memory_id='corrupt'", {}),
        ("UPDATE memories SET layer='semantic',valid_at='private-bad-time' WHERE memory_id='corrupt'", {}),
        (
            "UPDATE memories SET valid_at='2026-10-31T00:00:00Z' WHERE memory_id='corrupt';"
            "UPDATE memory_retention SET dormant_at='private-bad-dormant' WHERE memory_id='corrupt'",
            {"include_dormant": "true"},
        ),
    )
    for sql, extra_params in corruptions:
        with runtime.store.transaction() as tx:
            tx.executescript(sql)
        corrupted = client.get(
            "/api/v1/memory/constellation",
            params=_params(**extra_params),
        )
        assert (corrupted.status_code, corrupted.json()["error"]["code"]) == (
            503, "CONSTELLATION_DATA_INVALID",
        )
        assert "private-bad" not in corrupted.text


def test_constellation_unexpected_fault_is_not_reported_as_persisted_corruption(
    client, runtime, monkeypatch,
):
    runtime.store.put(_record("visible", MemoryLayer.SEMANTIC))

    def fail_unexpectedly(**_kwargs):
        raise RuntimeError("unexpected service fault")

    monkeypatch.setattr(runtime.store, "constellation_snapshot", fail_unexpectedly)
    with pytest.raises(RuntimeError, match="unexpected service fault"):
        client.get("/api/v1/memory/constellation", params=_params())
