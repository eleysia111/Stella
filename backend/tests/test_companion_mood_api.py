from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import shutil
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.api.v1.routes import companion as role_routes
from stella.proactive import DayPlanEntry, ShareEvent
from stella.proactive.mood import role_mood_band
from stella.proactive.mood_expression import RoleMoodExpressionConfig
from stella.roles import load_role_package
from stella.runtime import StellaConfig, StellaRuntime
from stella.timezone import get_timezone


API_KEY = "companion-mood-" + "x" * 40


@pytest.fixture
def mood_client(tmp_path, migrated_memory_database):
    # Projection/cache contracts own fresh business data, not schema migration.
    directory = tmp_path / "core"
    directory.mkdir()
    shutil.copyfile(migrated_memory_database("shiroha"), directory / "stella.sqlite3")
    runtime = StellaRuntime(StellaConfig(
        data_dir=directory,
        role_id="shiroha",
        world_role_id="shiroha",
    ))
    runtime.store.register_role_scope(role_id="shiroha", scope_id="scope-a")
    runtime.store.register_role_scope(role_id="default", scope_id="scope-a")
    service = SimpleNamespace(runtime=runtime, config=SimpleNamespace(primary_user_ids=()))
    app = create_app(stella_service=service, api_key=API_KEY)
    with TestClient(app, base_url="http://127.0.0.1",
                    headers={"X-API-Key": API_KEY}) as client:
        client.runtime = runtime
        yield client
    runtime.close()


def _path(scope_id="scope-a", role_id="shiroha"):
    return f"/api/v1/roles/{role_id}/scope/{scope_id}/companion-mood"


def _table_snapshot(store):
    with store.transaction() as tx:
        return {
            table: tuple(tuple(row) for row in tx.execute(f"SELECT * FROM {table} ORDER BY rowid"))
            for table in (
                "mood_role_daily", "mood_daily", "world_day_plan", "service_checkpoints",
                "mood_role_expressions", "mood_role_expression_budget",
            )
        }


def _freeze_api_time(monkeypatch, value):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(role_routes, "datetime", FrozenDateTime)


def _events(day_key):
    return (
        ShareEvent(
            title="walk", details="沿着海边走了一段", event_id=f"world:{day_key}:walk",
            share_value=0.6, mood_delta=0.12, entry_id=f"{day_key}:walk:afternoon",
        ),
        ShareEvent(
            title="tea", details="泡了一杯茶", event_id=f"world:{day_key}:tea",
            share_value=0.4, mood_delta=0.0, entry_id=f"{day_key}:tea:evening",
        ),
    )


class _Provider:
    def __init__(self, output="沿海边走了一段，心里安静了一会儿。"):
        self.output = output
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        if isinstance(self.output, BaseException):
            raise self.output
        return self.output


def _expression_worker(runtime, provider):
    return runtime.create_role_mood_expression_worker(
        provider, model="mock-model", role_package=load_role_package("shiroha"),
        config=RoleMoodExpressionConfig(timeout_seconds=0.5),
    )


def test_projected_mood_is_read_only_and_matches_the_next_snapshot(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    before = _table_snapshot(runtime.store)

    response = mood_client.get(_path())
    assert response.status_code == 200, response.text
    projected = response.json()["data"]
    assert projected["role_id"] == "shiroha"
    assert projected["day_key"] == day_key
    assert projected["source"] == "projected"
    assert projected["band"] == role_mood_band(projected["mood"])
    assert all(isinstance(value, (int, float)) for value in projected["components"].values())
    assert projected["drivers"] == [{
        "entry_id": f"{day_key}:walk:afternoon",
        "material": "沿着海边走了一段",
        "delta": 0.12,
    }]
    assert _table_snapshot(runtime.store) == before

    material, world_events = runtime.role_mood_inputs(
        now=datetime.now(timezone.utc), day_key=day_key,
    )
    snapshot = runtime.mood.snapshot(
        scope_id="scope-a", subject_entity_id="owner", day_key=day_key,
        relationship=None, material=material, world_events=world_events,
    )
    assert snapshot.role_mood == projected["mood"]

    persisted_response = mood_client.get(_path())
    assert persisted_response.status_code == 200, persisted_response.text
    persisted = persisted_response.json()["data"]
    assert persisted["source"] == "persisted"
    assert persisted["mood"] == projected["mood"]
    assert persisted["band"] == projected["band"]
    assert persisted["components"] == projected["components"]
    assert persisted["drivers"] == projected["drivers"]


def test_persisted_mood_uses_only_claimed_nonzero_world_drivers_across_scopes(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    runtime.store.save_role_mood_daily(
        role_id="shiroha", day_key=day_key, mood=0.72,
        components={"rho_carryover": 0.2, "world_event_delta": 0.1},
    )
    before = _table_snapshot(runtime.store)
    response = mood_client.get(_path())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["mood"] == 0.72
    assert response.json()["data"]["source"] == "persisted"
    assert response.json()["data"]["drivers"] == []
    assert _table_snapshot(runtime.store) == before

    runtime.mood.snapshot(
        scope_id="scope-a", subject_entity_id="owner", day_key=day_key,
        relationship=None, material=0.0,
        world_events=((events[0].event_id, events[0].mood_delta,
                       events[0].entry_id, events[0].details),),
    )
    runtime.store.register_role_scope(role_id="shiroha", scope_id="scope-b")
    scope_a = mood_client.get(_path("scope-a")).json()["data"]
    scope_b = mood_client.get(_path("scope-b")).json()["data"]
    assert scope_a["mood"] == scope_b["mood"] == runtime.store.get_role_mood_daily(
        role_id="shiroha", day_key=day_key,
    )["mood"]
    assert scope_a["drivers"] == scope_b["drivers"] == [{
        "entry_id": f"{day_key}:walk:afternoon",
        "material": "沿着海边走了一段",
        "delta": 0.12,
    }]
    assert "scope_id" not in scope_a


def test_pair_validation_happens_before_any_mood_lookup(mood_client, monkeypatch):
    calls = []

    def unexpected_lookup(**kwargs):
        calls.append(kwargs)
        raise AssertionError("mood query ran before role/scope validation")

    monkeypatch.setattr(mood_client.runtime.store, "get_role_mood_daily", unexpected_lookup)
    monkeypatch.setattr(mood_client.runtime.store, "get_role_mood_expression", unexpected_lookup)
    monkeypatch.setattr(mood_client.runtime.store, "role_mood_expression_started_calls", unexpected_lookup)
    response = mood_client.get(_path("unbound"))
    assert (response.status_code, response.json()["error"]["code"]) == (409, "ROLE_SCOPE_UNBOUND")
    assert calls == []


def test_world_role_mismatch_uses_world_not_configured_error_without_mood_reads(mood_client, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("mood service was read for a mismatched world role")

    monkeypatch.setattr(mood_client.runtime, "role_mood_inputs", unexpected)
    monkeypatch.setattr(mood_client.runtime.mood, "role_daily_projection", unexpected)
    response = mood_client.get(_path(role_id="default"))
    assert (response.status_code, response.json()["error"]["code"]) == (
        404, "WORLD_NOT_CONFIGURED",
    )


def test_missing_mood_service_is_reported_as_unavailable(mood_client):
    mood_client.runtime.mood = None
    response = mood_client.get(_path())
    assert (response.status_code, response.json()["error"]["code"]) == (
        503, "SERVICE_UNAVAILABLE",
    )


@pytest.mark.parametrize(
    ("now", "expected_day"),
    [
        (datetime(2026, 10, 14, 22, 59, tzinfo=timezone.utc), "2026-10-14"),
        (datetime(2026, 10, 14, 23, 0, tzinfo=timezone.utc), "2026-10-15"),
    ],
)
def test_companion_mood_uses_the_world_logical_day_boundary(mood_client, monkeypatch, now, expected_day):
    _freeze_api_time(monkeypatch, now)
    response = mood_client.get(_path())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["day_key"] == expected_day


def test_companion_mood_openapi_declares_the_success_dto(mood_client):
    path = "/api/v1/roles/{role_id}/scope/{scope_id}/companion-mood"
    operation = mood_client.app.openapi()["paths"][path]["get"]
    response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    envelope_name = response_schema["$ref"].rsplit("/", 1)[-1]
    schemas = mood_client.app.openapi()["components"]["schemas"]
    data_name = schemas[envelope_name]["properties"]["data"]["$ref"].rsplit("/", 1)[-1]
    data_fields = schemas[data_name]["properties"]
    assert set(data_fields) == {
        "role_id", "day_key", "mood", "band", "components", "source", "drivers",
        "expression_status", "expression",
    }
    assert {"404", "503"}.issubset(operation["responses"])


def test_invalid_persisted_mood_returns_service_unavailable(mood_client):
    day_key = mood_client.runtime.world.day_key_of(datetime.now(timezone.utc))
    mood_client.runtime.store.save_role_mood_daily(
        role_id="shiroha", day_key=day_key, mood=float("inf"), components={"safe": 0.2},
    )
    response = mood_client.get(_path())
    assert (response.status_code, response.json()["error"]["code"]) == (
        503, "SERVICE_UNAVAILABLE",
    )


def test_unrepresentable_component_does_not_break_mood_response(mood_client):
    day_key = mood_client.runtime.world.day_key_of(datetime.now(timezone.utc))
    mood_client.runtime.store.save_role_mood_daily(
        role_id="shiroha", day_key=day_key, mood=0.2,
        components={"safe": 0.1, "too_large": 10 ** 400},
    )
    response = mood_client.get(_path())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["components"] == {"safe": 0.1}


def test_projected_mood_excludes_future_activity_drivers(mood_client, monkeypatch):
    runtime = mood_client.runtime
    world = runtime.world
    now = datetime(2026, 10, 15, 4, 0, tzinfo=timezone.utc).astimezone(get_timezone(world.timezone_name))
    _freeze_api_time(monkeypatch, now)
    day_key = world.day_key_of(now)
    original_plan_day = world.plan_day
    plan = original_plan_day(day_key, persist=False)
    current_slot = world.state_at(now, plan=plan).slot
    future_slot = next(
        row["id"] for row in world.data["slot_definition"]
        if datetime.combine(now.date(), datetime.fromisoformat(f"2000-01-01T{row['start']}").time(),
                            tzinfo=now.tzinfo) > now
    )
    assert world.slot_order(future_slot) > world.slot_order(current_slot)
    future = DayPlanEntry(
        "future-entry", "future-activity", "kitchen", future_slot,
        "还没有发生的事", 0.8, "stranger", 0.3, "confirmed", "activity",
    )

    baseline_response = mood_client.get(_path())
    assert baseline_response.status_code == 200, baseline_response.text
    baseline = baseline_response.json()["data"]

    def with_future(day, *, persist=True):
        plan = original_plan_day(day, persist=persist)
        return replace(plan, entries=(*plan.entries, future))

    monkeypatch.setattr(world, "plan_day", with_future)
    response = mood_client.get(_path())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    drivers = data["drivers"]
    assert all(item["entry_id"] != "future-entry" for item in drivers)
    assert data["mood"] == baseline["mood"]
    assert data["components"] == baseline["components"]


def test_expression_without_mature_evidence_is_insufficient_and_read_only(mood_client, monkeypatch):
    runtime = mood_client.runtime
    provider = _Provider()
    _expression_worker(runtime, provider)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: ())
    before = _table_snapshot(runtime.store)
    response = mood_client.get(_path())
    assert response.status_code == 200, response.text
    assert response.json()["data"]["expression_status"] == "insufficient_evidence"
    assert response.json()["data"]["expression"] is None
    assert provider.calls == 0
    assert _table_snapshot(runtime.store) == before


def test_ready_expression_get_is_read_only_and_never_calls_provider(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    provider = _Provider()
    worker = _expression_worker(runtime, provider)
    assert worker.process_once()["status"] == "ready"
    before = _table_snapshot(runtime.store)
    calls = provider.calls
    first = mood_client.get(_path())
    second = mood_client.get(_path())
    assert first.status_code == second.status_code == 200
    expression = first.json()["data"]["expression"]
    assert first.json()["data"]["expression_status"] == "ready"
    assert expression["source"] == "llm"
    assert expression["source_event_ids"] == sorted(item.event_id for item in events)
    assert second.json()["data"]["expression"] == expression
    assert provider.calls == calls
    assert _table_snapshot(runtime.store) == before


def test_reloaded_persona_same_id_and_version_hides_previous_expression(mood_client, monkeypatch, tmp_path):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: _events(day_key))
    provider = _Provider()
    first = _expression_worker(runtime, provider)
    assert first.process_once()["status"] == "ready"
    assert mood_client.get(_path()).json()["data"]["expression_status"] == "ready"
    prompt = tmp_path / "new-persona.txt"
    prompt.write_text("我是新的人格正文，包版本保持不变。", encoding="utf-8")
    changed = load_role_package("shiroha", override_path=prompt)
    assert changed.version == load_role_package("shiroha").version
    runtime.configure_role_mood_expression(role_package=changed, model="mock-model",
        prompt_version=first.config.prompt_version)
    before, calls = _table_snapshot(runtime.store), provider.calls
    data = mood_client.get(_path()).json()["data"]
    assert data["expression_status"] == "not_generated" and data["expression"] is None
    assert _table_snapshot(runtime.store) == before and provider.calls == calls


def test_expression_cache_miss_pending_failed_and_invalidation_states(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    worker = _expression_worker(runtime, _Provider())
    assert mood_client.get(_path()).json()["data"]["expression_status"] == "not_generated"

    material, raw_events = runtime.role_mood_inputs(now=datetime.now(timezone.utc), day_key=day_key)
    projection = runtime.mood.role_daily_projection(day_key=day_key, material=material, world_events=raw_events)
    pending_input = runtime.current_role_mood_expression_input(
        day_key=day_key, projection=projection, world_events=raw_events,
    )
    assert runtime.store.claim_role_mood_expression(pending_input)
    pending = mood_client.get(_path()).json()["data"]
    assert (pending["expression_status"], pending["expression"]) == ("pending", None)
    runtime.store.finish_role_mood_expression(
        pending_input, status="failed", text=None, generated_at=None,
    )
    failed = mood_client.get(_path()).json()["data"]
    assert (failed["expression_status"], failed["expression"]) == ("failed", None)

    changed = (ShareEvent(
        title="ship", details="看船靠岸", event_id=f"world:{day_key}:ship",
        share_value=0.7, mood_delta=0.1, entry_id=f"{day_key}:ship:evening",
    ),)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: changed)
    invalidated = mood_client.get(_path()).json()["data"]
    assert invalidated["expression_status"] == "not_generated"
    assert invalidated["expression"] is None


def test_failed_provider_keeps_band_and_hides_raw_output(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: _events(day_key))
    raw = "SHOULD-NOT-LEAK"
    worker = _expression_worker(runtime, _Provider(RuntimeError(raw)))
    assert worker.process_once()["status"] == "failed"
    response = mood_client.get(_path())
    data = response.json()["data"]
    assert response.status_code == 200
    assert data["band"] in {"positive", "neutral", "low"}
    assert data["expression_status"] == "failed"
    assert data["expression"] is None
    assert raw not in response.text
    diagnostics = runtime.diagnostics()
    assert any(
        item["action"] == "role_mood_expression_failed"
        and item["detail"].get("reason") == "provider_error"
        for item in diagnostics
    )
    assert raw not in str(diagnostics)


def test_changed_input_after_daily_budget_is_exhausted_fails_closed(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    initial = _events(day_key)
    provider = _Provider()
    worker = _expression_worker(runtime, provider)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: initial)
    assert worker.process_once()["status"] == "ready"

    second = (ShareEvent(
        title="ship", details="看船靠岸", event_id=f"world:{day_key}:ship",
        share_value=0.7, mood_delta=0.1, entry_id=f"{day_key}:ship:evening",
    ),)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: second)
    assert worker.process_once()["status"] == "ready"
    assert provider.calls == 2

    third = (ShareEvent(
        title="wind", details="沿着海边走了一会儿", event_id=f"world:{day_key}:wind",
        share_value=0.6, mood_delta=-0.05, entry_id=f"{day_key}:wind:evening",
    ),)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: third)
    data = mood_client.get(_path()).json()["data"]
    assert data["expression_status"] == "failed"
    assert data["expression"] is None
    assert provider.calls == 2


def test_expression_api_rejects_cached_timestamp_without_utc_timezone(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    worker = _expression_worker(runtime, _Provider())
    assert worker.process_once()["status"] == "ready"

    material, world_events = runtime.role_mood_inputs(now=datetime.now(timezone.utc), day_key=day_key)
    projection = runtime.mood.role_daily_projection(
        day_key=day_key, material=material, world_events=world_events,
    )
    expression_input = runtime.current_role_mood_expression_input(
        day_key=day_key, projection=projection, world_events=world_events,
    )
    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE mood_role_expressions SET generated_at='2026-11-07T10:00:00' WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=?",
            (expression_input.role_id, day_key, expression_input.fingerprint, expression_input.prompt_version),
        )

    data = mood_client.get(_path()).json()["data"]
    assert data["expression_status"] == "failed"
    assert data["expression"] is None


@pytest.mark.parametrize("malformed_text", ["**心里安静了一会儿。**", "calm and quiet today"])
def test_expression_api_rejects_malformed_cached_text_without_hiding_mood(
    mood_client, monkeypatch, malformed_text,
):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    worker = _expression_worker(runtime, _Provider())
    assert worker.process_once()["status"] == "ready"

    material, world_events = runtime.role_mood_inputs(now=datetime.now(timezone.utc), day_key=day_key)
    projection = runtime.mood.role_daily_projection(
        day_key=day_key, material=material, world_events=world_events,
    )
    expression_input = runtime.current_role_mood_expression_input(
        day_key=day_key, projection=projection, world_events=world_events,
    )
    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE mood_role_expressions SET text=? WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=?",
            (malformed_text, expression_input.role_id, day_key,
             expression_input.fingerprint, expression_input.prompt_version),
        )

    response = mood_client.get(_path())
    data = response.json()["data"]
    assert response.status_code == 200, response.text
    assert isinstance(data["mood"], float)
    assert data["band"] in {"positive", "neutral", "low"}
    assert data["expression_status"] == "failed"
    assert data["expression"] is None


def test_malformed_cached_source_event_ids_leave_mood_available(mood_client, monkeypatch):
    runtime = mood_client.runtime
    day_key = runtime.world.day_key_of(datetime.now(timezone.utc))
    events = _events(day_key)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    worker = _expression_worker(runtime, _Provider())
    assert worker.process_once()["status"] == "ready"

    material, world_events = runtime.role_mood_inputs(now=datetime.now(timezone.utc), day_key=day_key)
    projection = runtime.mood.role_daily_projection(
        day_key=day_key, material=material, world_events=world_events,
    )
    expression_input = runtime.current_role_mood_expression_input(
        day_key=day_key, projection=projection, world_events=world_events,
    )
    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE mood_role_expressions SET source_event_ids_json='{' WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=?",
            (expression_input.role_id, day_key,
             expression_input.fingerprint, expression_input.prompt_version),
        )

    response = mood_client.get(_path())
    data = response.json()["data"]
    assert response.status_code == 200, response.text
    assert isinstance(data["mood"], float)
    assert data["band"] in {"positive", "neutral", "low"}
    assert data["expression_status"] == "failed"
    assert data["expression"] is None
