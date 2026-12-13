from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from stella.proactive import Commitment, DayPlanEntry, ProactiveTarget
from stella.runtime import StellaConfig, StellaRuntime


API_KEY = "world-schedule-" + "x" * 40


@pytest.fixture
def world_client(tmp_path):
    runtime = StellaRuntime(StellaConfig(
        data_dir=tmp_path / "core",
        role_id="shiroha",
        world_role_id="shiroha",
    ))
    runtime.store.register_role_scope(role_id="shiroha", scope_id="scope-a")
    runtime.store.register_role_scope(role_id="default", scope_id="scope-a")
    service = SimpleNamespace(
        runtime=runtime,
        config=SimpleNamespace(primary_user_ids=("owner-1",)),
    )
    app = create_app(stella_service=service, api_key=API_KEY)
    with TestClient(app, base_url="http://127.0.0.1",
                    headers={"X-API-Key": API_KEY}) as client:
        client.runtime = runtime
        client.service = service
        yield client
    runtime.close()


def _world_path(role_id="shiroha"):
    return f"/api/v1/roles/{role_id}/scope/scope-a/world-state"


def test_world_state_is_stable_ordered_complete_and_uses_runtime_plan(world_client):
    response = world_client.get(_world_path())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    repeated = world_client.get(_world_path()).json()["data"]

    assert data["role_id"] == "shiroha"
    assert data["scope_id"] == "scope-a"
    assert data["commitments_applied"] is True
    assert data["commitment_subject"] == "owner-1"
    assert data["now"].endswith("+08:00")
    assert data["day_key"] == world_client.runtime.world.day_key_of(
        datetime.fromisoformat(data["now"])
    )
    assert data["entries"] == repeated["entries"]
    assert [item["entry_id"] for item in data["entries"]] == [
        item["entry_id"] for item in repeated["entries"]
    ]
    order = {row["id"]: index for index, row in enumerate(data["slot_definition"])}
    assert all({"id", "start", "end"}.issubset(row) for row in data["slot_definition"])
    assert [order[item["slot"]] for item in data["entries"]] == sorted(
        order[item["slot"]] for item in data["entries"]
    )
    assert data["entries"]
    assert all(item["place_name"] for item in data["entries"])
    assert "tier_floor" not in response.text
    assert "provenance" not in response.text
    assert data["slot_definition"] == [dict(row) for row in world_client.runtime.world.data["slot_definition"]]
    current_utc = datetime.now(timezone.utc)
    returned_now = datetime.fromisoformat(data["now"]).astimezone(timezone.utc)
    assert abs((current_utc - returned_now).total_seconds()) < 5
    assert world_client.runtime.store.get_world_day_plan(
        world_id=world_client.runtime.world.world_id, day_key=data["day_key"],
    ) is None
    with world_client.runtime.store.transaction() as tx:
        persisted_world_days = tx.execute("SELECT COUNT(*) FROM world_day_plan").fetchone()[0]
    assert persisted_world_days == 0

    current_key = data["day_key"]
    runtime_plan = world_client.runtime.plan_world_day(
        scope_id="scope-a", subject_entity_id="owner-1", day_key=current_key,
    )
    metadata = world_client.runtime.world.day_kind_metadata(runtime_plan)
    assert data["restricted_slots"] == metadata["restricted_slots"]
    assert data["restricted_label"] == metadata["restricted_label"]
    ordered_runtime_entries = sorted(
        runtime_plan.entries,
        key=lambda item: (world_client.runtime.world.slot_order(item.slot), item.entry_id),
    )
    assert [item.entry_id for item in ordered_runtime_entries] == [
        item["entry_id"] for item in data["entries"]
    ]
    now = datetime.fromisoformat(data["now"]).astimezone(timezone.utc)
    snapshot = world_client.runtime.proactive_snapshots(
        targets=(ProactiveTarget("scope-a", "owner-1", "owner-1"),), now=now,
    )[0]
    shared_context = world_client.runtime.world_state_context(
        scope_id="scope-a", subject_entity_id="owner-1", now=now, plan=runtime_plan,
    )
    assert snapshot.world_context == shared_context
    expected_activity = data["current_entry"]["activity_id"] if data["current_entry"] else ""
    assert shared_context["activity_id"] == expected_activity


def test_world_state_keeps_future_entries(world_client, monkeypatch):
    runtime = world_client.runtime
    original = runtime.plan_world_day
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    base = original(scope_id="scope-a", subject_entity_id="owner-1", day_key=day_key,
                    persist_conflicts=False)
    definition = runtime.world.data["slot_definition"]
    current_slot = runtime.world.state_at(datetime.now(timezone.utc), plan=base).slot
    current_index = next(index for index, row in enumerate(definition) if row["id"] == current_slot)
    future = definition[(current_index + 1) % len(definition)]["id"]
    extra = DayPlanEntry("future-entry", "future-activity", "kitchen", future,
                         "future material", 0.5, "stranger", 0.0, "confirmed", "activity")

    def with_future(**kwargs):
        plan = original(**kwargs)
        return replace(plan, entries=(*plan.entries, extra))

    monkeypatch.setattr(runtime, "plan_world_day", with_future)
    response = world_client.get(_world_path())
    assert response.status_code == 200, response.text
    assert any(item["entry_id"] == "future-entry" for item in response.json()["data"]["entries"])


def test_world_state_does_not_persist_followup_history_plans(world_client, monkeypatch):
    world = world_client.runtime.world
    activities = world.activities["activities"]
    first = activities[0]
    monkeypatch.setitem(first, "followups", [{
        "after": activities[-1]["id"], "within_days": 3, "add_weight": 0.25,
    }])

    response = world_client.get(_world_path())
    assert response.status_code == 200, response.text
    with world_client.runtime.store.transaction() as tx:
        persisted_plans = tx.execute("SELECT day_key FROM world_day_plan").fetchall()
    assert persisted_plans == []


def test_world_state_enforces_persona_identity_pair_and_day_assertion(world_client):
    mismatch = world_client.get(_world_path("default"))
    assert (mismatch.status_code, mismatch.json()["error"]["code"]) == (
        404, "WORLD_NOT_CONFIGURED",
    )

    unbound = world_client.get(
        "/api/v1/roles/shiroha/scope/unbound/world-state",
    )
    assert (unbound.status_code, unbound.json()["error"]["code"]) == (
        409, "ROLE_SCOPE_UNBOUND",
    )

    wrong_day = world_client.get(_world_path(), params={"day_key": "2000-01-01"})
    assert wrong_day.status_code == 409, wrong_day.text
    error = wrong_day.json()["error"]
    assert error["code"] == "WORLD_DAY_KEY_MISMATCH"
    assert error["details"]["current_day_key"] == world_client.runtime.world.day_key_of(
        datetime.now(timezone.utc)
    )

    invalid_day = world_client.get(_world_path(), params={"day_key": "2026-02-30"})
    assert (invalid_day.status_code, invalid_day.json()["error"]["code"]) == (
        422, "INVALID_INPUT",
    )

    invalid_subject = world_client.get(
        _world_path(), params={"subject_entity_id": "not-visible"},
    )
    assert (invalid_subject.status_code, invalid_subject.json()["error"]["code"]) == (
        404, "NOT_FOUND",
    )


@pytest.mark.parametrize(
    ("primary_user_ids", "expected_subject"),
    [((), None), (("owner-a", "owner-b"), {"status": "ambiguous", "configured_count": 2})],
)
def test_world_state_degrades_to_base_plan_visibly_without_primary_user(
    world_client, monkeypatch, primary_user_ids, expected_subject,
):
    world_client.service.config.primary_user_ids = primary_user_ids
    calls = []
    original = world_client.runtime.plan_world_day

    def observe_plan(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(world_client.runtime, "plan_world_day", observe_plan)
    response = world_client.get(_world_path())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["commitments_applied"] is False
    assert data["commitment_subject"] == expected_subject
    assert calls and calls[-1]["subject_entity_id"] is None
    assert calls[-1]["persist_conflicts"] is False
    assert calls[-1]["persist_plan"] is False


def test_world_state_commitment_conflict_is_projected_without_writing(world_client, monkeypatch):
    runtime = world_client.runtime
    today = runtime.world.day_key_of(datetime.now(timezone.utc))
    commitment = Commitment(
        commitment_id="synthetic-conflict",
        kind="meet",
        participants=("shiroha", "owner-1"),
        window=(today, today),
        place="port",
        certainty=0.9,
        source_event_id="synthetic-event",
        status="accepted",
        detail={"slot": "afternoon", "material": "synthetic meeting"},
    )
    runtime.store.save_commitment(
        commitment, scope_id="scope-a", role_id="shiroha", subject_entity_id="owner-1",
    )
    monkeypatch.setattr(runtime.world, "commitment_conflicts",
                        lambda plan, value: (plan.entries[0],))

    def unexpected_write(*args, **kwargs):
        raise AssertionError("read-only world-state attempted to transition a commitment")

    monkeypatch.setattr(runtime, "transition_commitment", unexpected_write)
    response = world_client.get(_world_path())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    projected = next(item for item in data["entries"]
                     if item["entry_id"] == "commitment:synthetic-conflict")
    assert projected["source"] == "commitment_at_risk"
    stored = runtime.store.list_commitments(
        scope_id="scope-a", role_id="shiroha", subject_entity_id="owner-1",
        statuses=("accepted", "at_risk"),
    )
    assert stored[0]["commitment"]["status"] == "accepted"


def test_optional_subject_override_is_role_and_scope_bounded(world_client):
    runtime = world_client.runtime
    runtime.pipeline.remember_fact(
        "Visible synthetic fact", scope_id="scope-a", entity_ids=("contact-a",),
        role_id="shiroha", subject="user", predicate="likes", object_value="tea",
    )
    response = world_client.get(_world_path(), params={"subject_entity_id": "contact-a"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["commitments_applied"] is True
    assert response.json()["data"]["commitment_subject"] == "contact-a"

    runtime.store.register_role_scope(role_id="default", scope_id="scope-a")
    runtime.pipeline.remember_fact(
        "Other role fact", scope_id="scope-a", entity_ids=("other-contact",),
        role_id="default", subject="user", predicate="likes", object_value="coffee",
    )
    hidden = world_client.get(_world_path(), params={"subject_entity_id": "other-contact"})
    assert (hidden.status_code, hidden.json()["error"]["code"]) == (404, "NOT_FOUND")


def test_world_schedule_day_assertion_tracks_0700_boundary(world_client):
    world = world_client.runtime.world
    before = datetime.fromisoformat("2026-10-14T22:59:00+00:00")
    after = datetime.fromisoformat("2026-10-14T23:00:00+00:00")
    assert world.day_key_of(before) == "2026-10-14"
    assert world.day_key_of(after) == "2026-10-15"
    assert world.state_at(before).day_key == "2026-10-14"
    assert world.state_at(after).day_key == "2026-10-15"
