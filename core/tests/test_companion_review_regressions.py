from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from io import BytesIO
import json
import threading
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from stella.media import NormalizedInbound
from stella.proactive import DayPlanEntry, ProactiveTarget, detect_commitment_proposal
from stella.proactive.mood import project_role_mood
from stella.proactive.mood_expression import RoleMoodExpressionConfig
from stella.providers import OpenAICompatibleProvider
from stella.roles import load_role_package
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig
from test_role_lifecycle import _write_role


@pytest.fixture
def runtime(tmp_path):
    with StellaRuntime(StellaConfig(data_dir=tmp_path / "data", role_id="shiroha",
                                   world_role_id="shiroha")) as value:
        yield value


def test_festival_recursive_projection_never_persists_historical_plans(runtime):
    before = runtime.store._ensure_open().total_changes
    plan = runtime.world.plan_day("2026-10-09", persist=False)
    assert plan.entries
    assert runtime.store._ensure_open().total_changes == before
    with runtime.store.transaction() as tx:
        assert tx.execute("SELECT COUNT(*) FROM world_day_plan").fetchone()[0] == 0
    assert runtime.world.plan_day("2026-10-09", persist=True) == plan
    assert runtime.store.get_world_day_plan(world_id=runtime.world.world_id,
        role_id="shiroha", day_key="2026-10-09") is not None


def test_slot_intersections_match_state_and_keep_one_mood_claim_per_logical_day(runtime):
    world = runtime.world
    seen = {}
    for stamp in ("2026-10-14T06:59:00+08:00", "2026-10-14T07:00:00+08:00",
                  "2026-10-14T08:00:00+08:00", "2026-10-15T00:30:00+08:00",
                  "2026-10-15T06:59:00+08:00", "2026-10-15T07:00:00+08:00"):
        now = datetime.fromisoformat(stamp)
        day = world.day_key_of(now)
        entries = tuple(DayPlanEntry(f"{day}:{slot}", slot, "home", slot, slot,
            0.6, "stranger", delta, "confirmed", "activity")
            for slot, delta in (("early", 0.12), ("late", 0.03)))
        plan = replace(world.plan_day(day, persist=False), entries=entries)
        events = runtime.life_event_source.matured_events(now=now, plan=plan)
        state = world.state_at(now, plan=plan)
        current = next(event for event in events if event.entry_id == state.current_entry.entry_id)
        assert datetime.fromisoformat(current.occurred_at) <= now < datetime.fromisoformat(current.expires_at)
        if now.hour in {7, 8}:
            assert current.occurred_at == f"{day}T07:00:00+08:00"
        elif now.hour == 6:
            assert current.expires_at == stamp[:10] + "T07:00:00+08:00"
        inputs = tuple((event.event_id, event.mood_delta, event.entry_id, event.details) for event in events)
        snapshot = runtime.mood.snapshot(scope_id="scope", subject_entity_id="owner", day_key=day,
            relationship=None, material=1, world_events=inputs)
        claimed = seen.setdefault(day, {})
        for event in events:
            assert claimed.setdefault(event.entry_id, event.event_id) == event.event_id
            assert runtime.store.has_mood_event_claim(role_id="shiroha", kind="world",
                event_id=event.event_id, day_key=day)
        expected_delta = sum(0.12 if entry.endswith(":early") else 0.03 for entry in claimed)
        assert snapshot.components["world_event_delta"] == pytest.approx(expected_delta)


def test_normal_reply_supports_an_imported_role_without_world_slots(tmp_path):
    root = tmp_path / "roles" / "empty"
    _write_role(root, "empty")
    (root / "world/schedule.yaml").write_text("slot_definition: []\n", encoding="utf-8")
    package = load_role_package("empty", override_path=root)
    with StellaRuntime(StellaConfig(data_dir=tmp_path / "data", role_id="empty",
            world_role_id="empty", role_package=package, role_package_root=root)) as runtime:
        inbound = NormalizedInbound(message_id="inbound", scope_id="scope", entity_id="owner",
            text="你好", received_at="2026-11-13T08:00:00+08:00")
        context = runtime.handle_inbound(inbound)
        request = runtime.build_generation_request(inbound, context, model="fixture",
            role_prompt=package.build_prompt(conversation_kind="private"))
        assert "World context" not in request.messages[0]["content"]
        assert any("你好" in str(message["content"]) for message in request.messages)


def test_at_risk_commitment_is_recorded_by_real_proactive_snapshot(runtime):
    proposal = detect_commitment_proposal("明天一起去港口吧", source_event_id="risk",
        role_id="shiroha", subject_entity_id="owner",
        now=datetime.fromisoformat("2026-10-10T12:00:00+00:00"))
    runtime.propose_commitment(proposal, scope_id="scope", subject_entity_id="owner")
    runtime.transition_commitment(proposal.commitment_id, "accepted", scope_id="scope", subject_entity_id="owner")
    runtime.transition_commitment(proposal.commitment_id, "at_risk", scope_id="scope", subject_entity_id="owner")
    result = runtime.proactive_snapshots(targets=(ProactiveTarget("scope", "owner", "owner"),),
        now=datetime.fromisoformat("2026-10-11T15:00:00+00:00"))
    assert result
    assert any(event.event_id == f"commitment:{proposal.commitment_id}:2026-10-11"
               for event in result[0].share_events)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_previous_mood_is_rejected_before_clamping(value):
    with pytest.raises(ValueError, match="non_finite"):
        project_role_mood(role_id="shiroha", day_key="2026-11-13",
            previous={"mood": value}, material=1)


class Response(BytesIO):
    status = 200


@pytest.mark.parametrize("failure", ["500", "truncated", "timeout", "wrapped_timeout", "late_timeout"])
def test_expression_budget_limits_real_adapter_transport_calls(runtime, monkeypatch, failure):
    calls = []
    threads, release = [], threading.Event()
    def transport(request, *, timeout):
        calls.append(request)
        threads.append(threading.current_thread())
        if failure == "late_timeout":
            assert release.wait(3)
            raise TimeoutError("fixture secret")
        if failure == "500":
            raise HTTPError(request.full_url, 500, "fixture secret", {}, None)
        if failure == "timeout":
            raise TimeoutError("fixture secret")
        if failure == "wrapped_timeout":
            raise URLError(TimeoutError("fixture secret"))
        return Response(json.dumps({"choices": [{"finish_reason": "length",
            "message": {"content": "不完整"}}]}).encode())
    monkeypatch.setattr("stella.providers.urlopen", transport)
    provider = OpenAICompatibleProvider("https://fixture.invalid/v1", "fixture-secret",
        retry_attempts=2, retry_backoff_seconds=0)
    worker = runtime.create_role_mood_expression_worker(provider, model="fixture-model",
        role_package=load_role_package("shiroha"), config=RoleMoodExpressionConfig(timeout_seconds=0.2))
    for index in range(3):
        events = ((f"event-{index}", 0.1, f"entry-{index}", "沿海边走了一段"),)
        monkeypatch.setattr(runtime, "role_mood_inputs", lambda **kwargs: (1, events))
        assert worker.process_once(now="2026-11-13T08:00:00+08:00")["status"] == "failed"
    assert len(calls) == 2
    release.set()
    for thread in set(threads):
        thread.join(1)
        assert not thread.is_alive()
    assert len(calls) == 2
    assert provider.retry_attempts == 2
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key="2026-11-13") == 2


def test_effective_role_prompt_override_matches_worker_read_identity_and_refresh(runtime, monkeypatch):
    requests = []
    provider = SimpleNamespace(complete=lambda request: requests.append(request) or "沿海边走了一段，我觉得很平静。")
    events = (("event", 0.1, "entry", "沿海边走了一段"),)
    monkeypatch.setattr(runtime, "role_mood_inputs", lambda **kwargs: (1, events))
    service = StellaService(runtime, provider, None, poller=SimpleNamespace(),
        config=StellaServiceConfig(model="fixture-model", role_prompt="  我是明确覆盖的人格。  ",
            memory_extraction_enabled=False, belief_extraction_enabled=False,
            consolidation_enabled=False, retention_enabled=False,
            promotion_enabled=False, embedding_index_enabled=False))
    worker = service._mood_expression_worker
    assert worker.process_once(now="2026-11-13T08:00:00+08:00")["status"] == "ready"
    projection = runtime.mood.role_daily_projection(day_key="2026-11-13", material=1, world_events=events)
    first = runtime.current_role_mood_expression_input(day_key="2026-11-13", projection=projection, world_events=events)
    assert requests[0].messages[0]["content"].startswith("我是明确覆盖的人格。\n")
    assert runtime.store.get_role_mood_expression(role_id="shiroha", day_key=first.day_key,
        fingerprint=first.fingerprint, prompt_version=first.prompt_version)["status"] == "ready"
    assert runtime.store.get_role_mood_expression(role_id="other", day_key=first.day_key,
        fingerprint=first.fingerprint, prompt_version=first.prompt_version) is None
    service.config = replace(service.config, role_prompt="我是更新后的覆盖人格。")
    service.set_active_text_provider(provider, "fixture-model", "fixture-provider")
    second = runtime.current_role_mood_expression_input(day_key=first.day_key, projection=projection, world_events=events)
    assert second.fingerprint != first.fingerprint
    assert worker.process_once(now="2026-11-13T08:00:00+08:00")["status"] == "ready"
    assert requests[-1].messages[0]["content"].startswith("我是更新后的覆盖人格。\n")
