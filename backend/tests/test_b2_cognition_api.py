from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as _TestClient

from app.main import create_app
from stella.memory.models import BeliefState
from stella.memory.pipeline import MemoryPipeline
from stella.memory.retrieval import HashEmbeddingProvider, HybridRetriever
from stella.memory.store import MemoryStore
from stella.profile.contacts import ContactProfileService


API_KEY = "b2-cognition-" + "x" * 40


class Runtime:
    def __init__(self, path):
        self.config = SimpleNamespace(role_id="role-a")
        self.store = MemoryStore(path, default_role_id="role-a").open()
        self.pipeline = MemoryPipeline(self.store)
        self.retriever = HybridRetriever(self.store, embedding_provider=HashEmbeddingProvider())
        self.profiles = ContactProfileService(self.store, role_id="role-a")

    def get_contact_profile(self, **kwargs):
        return self.profiles.get_contact_profile(**kwargs)

    def list_contact_profiles(self, **kwargs):
        return self.profiles.list_contact_profiles(**kwargs)


@pytest.fixture
def runtime(tmp_path, migrated_memory_database):
    path = tmp_path / "b2-cognition.sqlite3"
    shutil.copyfile(migrated_memory_database("role-a"), path)
    value = Runtime(path)
    value.store.save_belief(
        BeliefState(
            "role-a", "entity-a", {"stance": "world A"},
            updated_at="2026-11-01T00:00:00Z",
        ), scope_id="scope-a",
    )
    value.store.save_belief(
        BeliefState(
            "role-a", "entity-c", {"stance": "world C"},
            updated_at="2026-11-01T00:00:00Z",
        ), scope_id="scope-a",
    )
    value.store.save_belief(
        BeliefState("role-b", "entity-b", {"stance": "world B"}), scope_id="scope-a",
    )
    value.tea_memory_ids = []
    value.tea_fact_ids = []
    # Rows as written before K55 (no write-side merge): the read side still groups old twins.
    value.store.merge_same_object_fact = lambda **_kwargs: None
    for content, subject, predicate, object_value, valid_from in (
        ("first tea source", " User ", " LIKES ", "  Green   Tea ", "2026-10-30T00:00:00Z"),
        ("second tea source", "user", "likes", "green tea", "2026-11-01T00:00:00Z"),
        ("coffee source", "user", "likes", "coffee", "2026-10-31T00:00:00Z"),
    ):
        record = value.pipeline.remember_fact(
            content,
            scope_id="scope-a",
            entity_ids=("entity-a",),
            role_id="role-a",
            subject=subject,
            predicate=predicate,
            object_value=object_value,
            valid_from=valid_from,
        )
        if "tea source" in content:
            value.tea_memory_ids.append(record.memory_id)
            value.tea_fact_ids.append(value.store.list_facts(memory_id=record.memory_id)[0].fact_id)
    for content, object_value in (
        ("json source one", {"b": 2, "a": 1}),
        ("json source two", {"a": 1, "b": 2}),
        ("json source distinct", {"a": 1, "b": 3}),
    ):
        value.pipeline.remember_fact(
            content,
            scope_id="scope-a",
            entity_ids=("entity-json",),
            role_id="role-a",
            subject="user",
            predicate="settings",
            object_value=object_value,
            valid_from="2026-11-02T00:00:00Z",
        )
    value.pipeline.remember_fact(
        "role B only",
        scope_id="scope-a",
        entity_ids=("entity-b-only",),
        role_id="role-b",
        subject="user",
        predicate="likes",
        object_value="hidden tea",
    )
    value.pipeline.remember_fact(
        "scope B only",
        scope_id="scope-b",
        entity_ids=("entity-a",),
        role_id="role-a",
        subject="user",
        predicate="likes",
        object_value="scope-b-only",
    )
    value.pipeline.remember_fact(
        "other scope sibling",
        scope_id="scope-b",
        entity_ids=("entity-other-scope",),
        role_id="role-b",
        subject="user",
        predicate="likes",
        object_value="other-scope-hidden",
    )
    del value.store.merge_same_object_fact
    yield value
    value.store.close()


@pytest.fixture
def client(runtime):
    app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY)
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as value:
        yield value


def _params(role_id="role-a", scope_id="scope-a"):
    return {"role_id": role_id, "scope_id": scope_id}


def test_beliefs_are_exact_role_scope_and_paginated(client):
    pages = []
    for page in (1, 2):
        response = client.get(
            "/api/v1/beliefs", params={**_params(), "page": page, "pageSize": 1},
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["total"] == 2
        assert data["role_id"] == "role-a"
        pages.extend(item["subject_entity_id"] for item in data["items"])
        assert all(item["observer_role_id"] == "role-a" for item in data["items"])
    assert pages == ["entity-a", "entity-c"]
    first = client.get("/api/v1/beliefs", params=_params()).json()["data"]["items"][0]
    assert first == {
        "observer_role_id": "role-a",
        "subject_entity_id": "entity-a",
        "current": {"stance": "world A"},
        "previous": None,
        "history_summary": "",
        "updated_at": "2026-11-01T00:00:00Z",
        # D25 §3.4: who the belief is about (no name known here → masked ID, no avatar).
        "subject": {"entity_id": "entity-a", "display_name": "微信用户 ··ty-a", "display_name_source": "masked_id",
                    "kind": "person", "avatar": None},
    }
    repeated = [
        client.get(
            "/api/v1/beliefs", params={**_params(), "page": page, "pageSize": 1},
        ).json()["data"]["items"][0]["subject_entity_id"]
        for page in (1, 2)
    ]
    assert repeated == pages

    role_b = client.get("/api/v1/beliefs", params=_params("role-b")).json()["data"]
    assert [item["subject_entity_id"] for item in role_b["items"]] == ["entity-b"]

    runtime = client.app.state.stella_runtime
    runtime.store.register_role_scope(role_id="role-a", scope_id="scope-empty")
    empty = client.get("/api/v1/beliefs", params=_params(scope_id="scope-empty"))
    assert empty.status_code == 200, empty.text
    assert empty.json()["data"]["items"] == []
    assert empty.json()["data"]["total"] == 0


def test_contact_facts_deduplicate_by_semantics_before_pagination(client, runtime):
    response = client.get(
        "/api/v1/contacts/entity-a/facts",
        params={**_params(), "pageSize": 1},
    )
    assert response.status_code == 200, response.text
    first_page = response.json()["data"]
    assert first_page["total"] == 2
    assert len(first_page["items"]) == 1
    tea = first_page["items"][0]
    assert tea["object"] == "green tea"
    assert tea["subject"] == "user"
    assert tea["predicate"] == "likes"
    assert tea["confidence"] == 0.9
    assert tea["valid_from"] == "2026-11-01T00:00:00Z"
    assert tea["duplicate_count"] == 2
    assert set(tea["fact_ids"]) == set(runtime.tea_fact_ids)
    assert set(tea["memory_ids"]) == set(runtime.tea_memory_ids)

    second = client.get(
        "/api/v1/contacts/entity-a/facts",
        params={**_params(), "page": 2, "pageSize": 1},
    ).json()["data"]
    assert second["items"][0]["object"] == "coffee"

    role_b = client.get(
        "/api/v1/contacts/entity-b-only/facts", params=_params("role-b"),
    )
    assert role_b.status_code == 200, role_b.text
    assert [item["object"] for item in role_b.json()["data"]["items"]] == ["hidden tea"]


def test_contact_facts_are_exact_scope_and_sibling_check_does_not_cross_scope(client):
    scope_a = client.get("/api/v1/contacts/entity-a/facts", params=_params()).json()["data"]
    assert "scope-b-only" not in {item["object"] for item in scope_a["items"]}

    scope_b = client.get(
        "/api/v1/contacts/entity-a/facts", params=_params(scope_id="scope-b"),
    )
    assert scope_b.status_code == 200, scope_b.text
    assert [item["object"] for item in scope_b.json()["data"]["items"]] == ["scope-b-only"]

    other_scope_only = client.get(
        "/api/v1/contacts/entity-other-scope/facts", params=_params(),
    )
    assert other_scope_only.status_code == 200, other_scope_only.text
    assert other_scope_only.json()["data"]["items"] == []


def test_contact_facts_normalize_json_and_have_stable_tie_breakers(client):
    first_run = []
    for page in (1, 2):
        response = client.get(
            "/api/v1/contacts/entity-json/facts",
            params={**_params(), "page": page, "pageSize": 1},
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["total"] == 2
        first_run.extend(data["items"])
    assert sorted(item["duplicate_count"] for item in first_run) == [1, 2]
    assert [item["fact_id"] for item in first_run] == sorted(
        (item["fact_id"] for item in first_run), reverse=True,
    )
    second_run = [
        client.get(
            "/api/v1/contacts/entity-json/facts",
            params={**_params(), "page": page, "pageSize": 1},
        ).json()["data"]["items"][0]["fact_id"]
        for page in (1, 2)
    ]
    assert second_run == [item["fact_id"] for item in first_run]


def test_contact_facts_deny_sibling_role_and_allow_true_empty(client):
    denied = client.get("/api/v1/contacts/entity-b-only/facts", params=_params())
    assert (denied.status_code, denied.json()["error"]["code"]) == (
        403, "CROSS_ROLE_ACCESS_DENIED",
    )
    assert "hidden tea" not in denied.text

    empty = client.get("/api/v1/contacts/nobody/facts", params=_params())
    assert empty.status_code == 200, empty.text
    assert empty.json()["data"]["items"] == []
    assert empty.json()["data"]["total"] == 0


@pytest.mark.parametrize("path", ["/api/v1/beliefs", "/api/v1/contacts/entity-a/facts"])
def test_b2_endpoints_keep_b1_context_errors(client, runtime, path):
    runtime.store.register_role("unbound-role")
    for params, expected in (
        ({"scope_id": "scope-a"}, (422, "INVALID_INPUT")),
        (_params("unknown-role"), (404, "ROLE_NOT_FOUND")),
        (_params("unbound-role"), (409, "ROLE_SCOPE_UNBOUND")),
    ):
        response = client.get(path, params=params)
        assert (response.status_code, response.json()["error"]["code"]) == expected


def test_b2_returns_stable_503_for_old_core(client, runtime, monkeypatch):
    monkeypatch.setattr(runtime.store, "list_beliefs", None)
    belief = client.get("/api/v1/beliefs", params=_params())
    assert (belief.status_code, belief.json()["error"]["code"]) == (
        503, "SERVICE_UNAVAILABLE",
    )

    monkeypatch.setattr(runtime.store, "list_visible_facts", None)
    facts = client.get("/api/v1/contacts/entity-a/facts", params=_params())
    assert (facts.status_code, facts.json()["error"]["code"]) == (
        503, "SERVICE_UNAVAILABLE",
    )


def test_b2_rejects_non_finite_persisted_values_without_echo(client, runtime):
    with runtime.store.transaction() as tx:
        belief = json.loads(tx.execute(
            "SELECT state_json FROM beliefs WHERE observer_role_id='role-a' AND subject_entity_id='entity-a'"
        ).fetchone()[0])
        belief["current"]["score"] = float("nan")
        tx.execute(
            "UPDATE beliefs SET state_json=? WHERE observer_role_id='role-a' AND subject_entity_id='entity-a'",
            (json.dumps(belief),),
        )
        tx.execute(
            """UPDATE facts SET object_json='NaN' WHERE fact_id=(
                   SELECT f.fact_id FROM facts f
                   JOIN memory_entities me ON me.memory_id=f.memory_id
                   WHERE me.entity_id='entity-a' LIMIT 1
               )"""
        )

    belief_response = client.get("/api/v1/beliefs", params=_params())
    assert (belief_response.status_code, belief_response.json()["error"]["code"]) == (
        503, "COGNITION_DATA_INVALID",
    )
    assert "nan" not in belief_response.text.casefold()

    fact_response = client.get("/api/v1/contacts/entity-a/facts", params=_params())
    assert (fact_response.status_code, fact_response.json()["error"]["code"]) == (
        503, "COGNITION_DATA_INVALID",
    )
    assert "nan" not in fact_response.text.casefold()

    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE beliefs SET state_json='not-json' "
            "WHERE observer_role_id='role-a' AND subject_entity_id='entity-a'"
        )
        tx.execute(
            """UPDATE facts SET confidence='NaN' WHERE fact_id=(
                   SELECT f.fact_id FROM facts f
                   JOIN memory_entities me ON me.memory_id=f.memory_id
                   WHERE me.entity_id='entity-a' LIMIT 1
               )"""
        )

    malformed_belief = client.get("/api/v1/beliefs", params=_params())
    assert (malformed_belief.status_code, malformed_belief.json()["error"]["code"]) == (
        503, "COGNITION_DATA_INVALID",
    )
    malformed_fact = client.get("/api/v1/contacts/entity-a/facts", params=_params())
    assert (malformed_fact.status_code, malformed_fact.json()["error"]["code"]) == (
        503, "COGNITION_DATA_INVALID",
    )


class ImpressionProvider:
    def __init__(self, *, result=None, error=None):
        self.result = result or "我记得她总会认真分享自己喜欢的事，也会把那些细节告诉我。" * 7
        self.error = error
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return self.result


def _configure_impression_service(client, runtime, provider, *, persona="role-a"):
    runtime.world = SimpleNamespace(role_id="role-a")
    client.app.state.stella_service = SimpleNamespace(
        runtime=runtime,
        provider=provider,
        text_provider_snapshot=lambda: SimpleNamespace(provider=provider, model="fake-model", provider_id="fake"),
        role_package=SimpleNamespace(role_id=persona),
        config=SimpleNamespace(model="fake-model", role_prompt="Current role voice"),
    )


def test_contact_impression_get_is_read_only_refresh_persists_and_stales(client, runtime):
    provider = ImpressionProvider()
    _configure_impression_service(client, runtime, provider)
    params = _params()

    missing = client.get("/api/v1/contacts/entity-a/impression", params=params)
    assert missing.status_code == 200, missing.text
    assert missing.json()["data"]["reason"] == "not_generated"
    assert missing.json()["data"]["impression"] is None
    assert provider.requests == []

    no_facts = client.get("/api/v1/contacts/nobody/impression", params=params)
    assert no_facts.status_code == 200, no_facts.text
    assert no_facts.json()["data"]["reason"] == "insufficient_facts"
    assert no_facts.json()["data"]["impression"] is None
    assert provider.requests == []

    refreshed = client.post("/api/v1/contacts/entity-a/impression/refresh", params=params)
    assert refreshed.status_code == 200, refreshed.text
    data = refreshed.json()["data"]
    assert 80 <= sum("\u3400" <= char <= "\u9fff" for char in data["impression"]) <= 200
    visible_facts = runtime.store.list_visible_facts(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )
    assert set(data["source_fact_ids"]) == {fact.fact_id for fact in visible_facts}
    assert data["stale"] is False
    assert data["max_valid_from"] == max(fact.valid_from for fact in visible_facts)
    assert len(provider.requests) == 1
    assert "Current role voice" in provider.requests[0].messages[0]["content"]
    submitted_facts = json.loads(provider.requests[0].messages[1]["content"].split("\n", 1)[1])
    assert submitted_facts == [
        {
            "fact_id": fact.fact_id,
            "subject": fact.subject,
            "predicate": fact.predicate,
            "object": fact.object_value,
            "valid_from": fact.valid_from,
        }
        for fact in visible_facts
    ]

    cached = client.get("/api/v1/contacts/entity-a/impression", params=params)
    assert cached.status_code == 200, cached.text
    assert cached.json()["data"]["impression"] == data["impression"]
    assert cached.json()["data"]["stale"] is False
    assert len(provider.requests) == 1

    runtime.pipeline.remember_fact(
        "A new source fact", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="user", predicate="shares", object_value="new source", valid_from="2026-11-02T00:00:00Z",
    )
    changed = client.get("/api/v1/contacts/entity-a/impression", params=params)
    assert changed.json()["data"]["stale"] is True
    assert len(provider.requests) == 1

    visible_ids = [fact.fact_id for fact in runtime.store.list_visible_facts(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )]
    with runtime.store.transaction() as tx:
        tx.executemany("UPDATE facts SET valid_to='2026-11-03T00:00:00Z' WHERE fact_id=?",
                       [(fact_id,) for fact_id in visible_ids])
    invalidated = client.get("/api/v1/contacts/entity-a/impression", params=params)
    assert invalidated.json()["data"]["reason"] == "insufficient_facts"
    assert invalidated.json()["data"]["impression"] is None
    assert invalidated.json()["data"]["stale"] is True
    assert set(invalidated.json()["data"]["source_fact_ids"]) == set(data["source_fact_ids"])
    assert len(provider.requests) == 1


def test_contact_impression_refresh_fails_closed_for_persona_or_provider(client, runtime):
    provider = ImpressionProvider()
    _configure_impression_service(client, runtime, provider, persona="role-b")
    mismatch = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert (mismatch.status_code, mismatch.json()["error"]["code"]) == (503, "NO_ACTIVE_PROVIDER")
    assert provider.requests == []

    provider = ImpressionProvider(error=RuntimeError("synthetic provider failure"))
    _configure_impression_service(client, runtime, provider)
    failed = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert (failed.status_code, failed.json()["error"]["code"]) == (502, "UPSTREAM_UNREACHABLE")
    assert "synthetic provider failure" not in failed.text

    invalid_provider = ImpressionProvider(result="该联系人很优秀。" * 20)
    _configure_impression_service(client, runtime, invalid_provider)
    invalid = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert (invalid.status_code, invalid.json()["error"]["code"]) == (502, "UPSTREAM_INVALID_RESPONSE")
    assert "该联系人" not in invalid.text

    short_provider = ImpressionProvider(result="我" * 20)
    _configure_impression_service(client, runtime, short_provider)
    short = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert (short.status_code, short.json()["error"]["code"]) == (502, "UPSTREAM_INVALID_RESPONSE")
    assert short_provider.requests
    unchanged = client.get("/api/v1/contacts/entity-a/impression", params=_params())
    assert unchanged.json()["data"]["reason"] == "not_generated"


def test_contact_impression_refresh_detects_facts_changed_during_provider_call(client, runtime):
    class MutatingProvider(ImpressionProvider):
        def complete(self, request):
            result = super().complete(request)
            runtime.pipeline.remember_fact(
                "Fact added while impression generation is in flight",
                scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
                subject="user", predicate="shares", object_value="concurrent update",
                valid_from="2026-11-04T00:00:00Z",
            )
            return result

    provider = MutatingProvider()
    _configure_impression_service(client, runtime, provider)
    refreshed = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert refreshed.status_code == 200, refreshed.text
    data = refreshed.json()["data"]
    assert data["stale"] is True
    all_fact_ids = {fact.fact_id for fact in runtime.store.list_visible_facts(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )}
    assert set(data["source_fact_ids"]) < all_fact_ids
    cached = client.get("/api/v1/contacts/entity-a/impression", params=_params())
    assert cached.json()["data"]["stale"] is True


def test_contact_impression_facts_input_is_bounded_and_auditable(client, runtime):
    oversized = runtime.pipeline.remember_fact(
        "Oversized synthetic fact", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="user", predicate="owns", object_value="x" * 25_000,
        valid_from="2026-11-04T00:00:00Z",
    )
    provider = ImpressionProvider()
    _configure_impression_service(client, runtime, provider)
    response = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    submitted = json.loads(provider.requests[0].messages[1]["content"].split("\n", 1)[1])
    oversized_fact_id = runtime.store.list_facts(memory_id=oversized.memory_id)[0].fact_id
    assert len(provider.requests[0].messages[1]["content"]) < 24_100
    assert set(data["source_fact_ids"]) == {item["fact_id"] for item in submitted}
    assert oversized_fact_id not in data["source_fact_ids"]
    assert data["stale"] is False


def test_contact_impression_cache_is_role_and_scope_isolated(client, runtime):
    provider = ImpressionProvider()
    _configure_impression_service(client, runtime, provider)
    refreshed = client.post("/api/v1/contacts/entity-a/impression/refresh", params=_params())
    assert refreshed.status_code == 200, refreshed.text

    other_role = client.get("/api/v1/contacts/entity-a/impression", params=_params("role-b"))
    assert (other_role.status_code, other_role.json()["error"]["code"]) == (
        403, "CROSS_ROLE_ACCESS_DENIED",
    )

    other_scope = client.get("/api/v1/contacts/entity-a/impression", params=_params(scope_id="scope-b"))
    assert other_scope.status_code == 200, other_scope.text
    assert other_scope.json()["data"]["reason"] == "not_generated"
