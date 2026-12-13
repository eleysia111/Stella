from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as _TestClient

from app.main import create_app
from stella.memory.models import MemoryLayer, MemoryRecord, RelationshipEvidence, RelationshipState
from stella.memory.retrieval import HashEmbeddingProvider, HybridRetriever
from stella.memory.store import MemoryStore
from stella.profile.contacts import ContactProfileService


API_KEY = "role-scope-contract-" + "x" * 40


class Runtime:
    def __init__(self, path):
        self.config = SimpleNamespace(role_id="role-a")
        self.store = MemoryStore(path, default_role_id="role-a").open()
        self.retriever = HybridRetriever(self.store, embedding_provider=HashEmbeddingProvider())
        self.profiles = ContactProfileService(self.store, role_id="role-a")

    def get_contact_profile(self, **kwargs):
        return self.profiles.get_contact_profile(**kwargs)

    def list_contact_profiles(self, **kwargs):
        return self.profiles.list_contact_profiles(**kwargs)


def add_memory(runtime: Runtime, memory_id: str, role_id: str, content: str, *, scope_id: str = "scope-a"):
    runtime.store.put(MemoryRecord(
        memory_id=memory_id,
        scope_id=scope_id,
        role_id=role_id,
        content=content,
        layer=MemoryLayer.SEMANTIC,
        entity_ids=("entity-a",),
    ))


@pytest.fixture
def runtime(tmp_path, migrated_memory_database):
    path = tmp_path / "role-scope.sqlite3"
    shutil.copyfile(migrated_memory_database("role-a"), path)
    value = Runtime(path)
    add_memory(value, "memory-a", "role-a", "role A private memory")
    add_memory(value, "memory-b", "role-b", "role B private memory")
    value.store.save_relationship(RelationshipState(
        "role-a", "entity-a", trust=0.2, affection=0.1,
    ), scope_id="scope-a")
    value.store.save_relationship(RelationshipState(
        "role-b", "entity-a", trust=0.8, affection=0.7,
    ), scope_id="scope-a")
    value.store.save_emotion(
        scope_id="scope-a", role_id="role-a", subject_entity_id="entity-a",
        state={"joy": 0.1, "updated_at": "2026-11-01T00:00:00Z"},
        updated_at="2026-11-01T00:00:00Z",
    )
    value.store.save_emotion(
        scope_id="scope-a", role_id="role-b", subject_entity_id="entity-a",
        state={"joy": 0.9, "updated_at": "2026-11-01T00:00:00Z"},
        updated_at="2026-11-01T00:00:00Z",
    )
    yield value
    value.store.close()


@pytest.fixture
def client(runtime):
    app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY)
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as value:
        yield value


def params(role_id: str, scope_id: str = "scope-a") -> dict[str, str]:
    return {"role_id": role_id, "scope_id": scope_id}


def test_same_scope_memory_relationship_emotion_and_contacts_are_role_isolated(client):
    role_a = client.get("/api/v1/memory", params=params("role-a")).json()["data"]
    role_b = client.get("/api/v1/memory", params=params("role-b")).json()["data"]
    assert [item["id"] for item in role_a["items"]] == ["memory-a"]
    assert [item["id"] for item in role_b["items"]] == ["memory-b"]
    assert all(item["role_id"] == "role-a" for item in role_a["items"])
    assert all(item["role_id"] == "role-b" for item in role_b["items"])

    relation_a = client.get("/api/v1/contacts/entity-a/relationship", params=params("role-a")).json()["data"]
    relation_b = client.get("/api/v1/contacts/entity-a/relationship", params=params("role-b")).json()["data"]
    assert relation_a["dimensions"]["trust"] == 0.2
    assert relation_b["dimensions"]["trust"] == 0.8
    emotion_a = client.get("/api/v1/contacts/entity-a/emotion", params=params("role-a")).json()["data"]
    emotion_b = client.get("/api/v1/contacts/entity-a/emotion", params=params("role-b")).json()["data"]
    assert emotion_a["current_emotion"]["joy"] == 0.1
    assert emotion_b["current_emotion"]["joy"] == 0.9

    assert client.post("/api/v1/contacts", params=params("role-a"),
                       json={"id": "shared-id", "name": "A contact"}).status_code == 201
    assert client.post("/api/v1/contacts", params=params("role-b"),
                       json={"id": "shared-id", "name": "B contact"}).status_code == 201
    contact_a = client.get("/api/v1/contacts/shared-id", params=params("role-a")).json()["data"]
    contact_b = client.get("/api/v1/contacts/shared-id", params=params("role-b")).json()["data"]
    assert contact_a["name"] == "A contact"
    assert contact_b["name"] == "B contact"

    assert client.post(
        "/api/v1/contacts", params=params("role-b"),
        json={"id": "role-b-only", "name": "B only"},
    ).status_code == 201
    for method in ("get", "put", "delete"):
        response = getattr(client, method)(
            "/api/v1/contacts/role-b-only",
            params=params("role-a"),
            **({"json": {"name": "forbidden"}} if method == "put" else {}),
        )
        assert (response.status_code, response.json()["error"]["code"]) == (
            403, "CROSS_ROLE_ACCESS_DENIED",
        )


def test_unknown_unbound_cross_role_and_missing_role_have_stable_errors(client, runtime):
    unknown = client.get("/api/v1/memory", params=params("unknown-role"))
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "ROLE_NOT_FOUND")
    assert unknown.json()["error"]["message"] == "请求的角色不存在"

    runtime.store.register_role("unbound-role")
    unbound = client.get("/api/v1/memory", params=params("unbound-role"))
    assert (unbound.status_code, unbound.json()["error"]["code"]) == (409, "ROLE_SCOPE_UNBOUND")
    assert unbound.json()["error"]["message"] == "角色与指定范围未绑定"

    cross_role = client.get("/api/v1/memory/memory-b", params=params("role-a"))
    assert (cross_role.status_code, cross_role.json()["error"]["code"]) == (
        403, "CROSS_ROLE_ACCESS_DENIED",
    )
    assert cross_role.json()["error"]["message"] == "无法访问其他角色的数据"

    missing = client.get("/api/v1/memory", params={"scope_id": "scope-a"})
    assert (missing.status_code, missing.json()["error"]["code"]) == (422, "INVALID_INPUT")


def test_multi_scope_validation_is_atomic_and_contexts_are_persisted(client, runtime, monkeypatch):
    runtime.store.register_role_scope(role_id="role-b", scope_id="scope-b")
    called = False

    def fail_search(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("business query ran before context validation")

    monkeypatch.setattr(runtime.retriever, "search", fail_search)
    response = client.post(
        "/api/v1/memory/search",
        params={"role_id": "role-a"},
        json={"scope_id": "scope-a", "scope_ids": ["scope-a", "scope-b"]},
    )
    assert (response.status_code, response.json()["error"]["code"]) == (409, "ROLE_SCOPE_UNBOUND")
    assert called is False

    contexts = client.get("/api/v1/roles/contexts").json()["data"]["items"]
    by_role = {item["role_id"]: item["scope_ids"] for item in contexts}
    assert by_role["role-a"] == ["scope-a"]
    assert by_role["role-b"] == ["scope-a", "scope-b"]


def test_non_runtime_role_search_and_memory_create_use_requested_owner(client, runtime):
    search = client.post(
        "/api/v1/memory/search",
        params={"role_id": "role-b"},
        json={"scope_id": "scope-a", "keyword": "role B private memory"},
    )
    assert search.status_code == 200, search.text
    search_ids = {item["id"] for item in search.json()["data"]["memories"]}
    assert "memory-b" in search_ids
    assert "memory-a" not in search_ids

    created = client.post(
        "/api/v1/memory",
        params={"role_id": "role-b"},
        json={"scope_id": "scope-a", "title": "B owned", "content": "created for role B"},
    )
    assert created.status_code == 201, created.text
    memory_id = created.json()["data"]["id"]
    assert runtime.store.get(memory_id).role_id == "role-b"
    role_a_ids = {
        item["id"] for item in client.get("/api/v1/memory", params=params("role-a")).json()["data"]["items"]
    }
    role_b_ids = {
        item["id"] for item in client.get("/api/v1/memory", params=params("role-b")).json()["data"]["items"]
    }
    assert memory_id not in role_a_ids
    assert memory_id in role_b_ids


def test_relationship_direct_reads_deny_sibling_role_projection(client, runtime):
    runtime.store.save_relationship(
        RelationshipState("role-b", "entity-b", trust=0.7), scope_id="scope-a",
    )
    runtime.store.save_relationship_evidence(RelationshipEvidence(
        evidence_id="evidence-b", signal_id="signal-b", scope_id="scope-a",
        observer_role_id="role-b", subject_entity_id="entity-b", valence=0.6,
        importance=0.5, occurred_at="2026-11-01T00:00:00Z",
    ))
    runtime.store.save_emotion(
        scope_id="scope-a", role_id="role-b", subject_entity_id="entity-b",
        state={"joy": 0.8}, updated_at="2026-11-01T00:00:00Z",
    )

    for suffix in ("relationship", "relationship-evidence", "emotion"):
        response = client.get(f"/api/v1/contacts/entity-b/{suffix}", params=params("role-a"))
        assert (response.status_code, response.json()["error"]["code"]) == (
            403, "CROSS_ROLE_ACCESS_DENIED",
        )


def test_legacy_four_column_desktop_documents_migrate_to_role_owner(tmp_path):
    value = Runtime(tmp_path / "legacy-desktop.sqlite3")
    value.store.register_role_scope(role_id="role-a", scope_id="scope-a")
    with value.store.transaction() as tx:
        tx.execute("""CREATE TABLE desktop_documents (
            kind TEXT NOT NULL, scope_id TEXT NOT NULL, id TEXT NOT NULL,
            payload_json TEXT NOT NULL, PRIMARY KEY(kind,scope_id,id))""")
        tx.execute(
            "INSERT INTO desktop_documents VALUES(?,?,?,?)",
            ("contact", "scope-a", "legacy-contact", json.dumps({"id": "legacy-contact", "name": "Legacy"})),
        )
        tx.execute(
            "INSERT INTO desktop_documents VALUES(?,?,?,?)",
            ("settings", "desktop", "settings", json.dumps({"api": {}})),
        )
    app = create_app(stella_service=SimpleNamespace(runtime=value), api_key=API_KEY)
    try:
        with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as legacy_client:
            response = legacy_client.get(
                "/api/v1/contacts/legacy-contact", params=params("role-a"),
            )
            assert response.status_code == 200, response.text
            assert response.json()["data"]["name"] == "Legacy"
        with value.store.transaction() as tx:
            columns = {row[1] for row in tx.execute("PRAGMA table_info(desktop_documents)").fetchall()}
            owners = {
                (row["kind"], row["role_id"])
                for row in tx.execute("SELECT kind,role_id FROM desktop_documents").fetchall()
            }
        assert "role_id" in columns
        assert owners == {("contact", "role-a"), ("settings", "")}
    finally:
        value.store.close()
