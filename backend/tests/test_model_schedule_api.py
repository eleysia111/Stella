"""N9 model schedule through the real API and Core; fake upstream and fixed clock only."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import model_schedule
from app.main import create_app
from stella.proactive import Commitment
from stella.runtime import StellaConfig, StellaRuntime
from stella.timezone import get_timezone
from test_role_ai_stream import SECRET, activate

API_KEY = "model-schedule-" + "x" * 40
SH = get_timezone("Asia/Shanghai")
DAY = "2026-11-14"  # Saturday: Shiroha has no restricted slots


def at(day, hm):
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=SH)


def entry(slot, material, place="home", **extra):
    return {"slot": slot, "activity_id": None, "material": material, "place": place,
            "share_value": 0.3, "tier_floor": "acquaintance", "mood_delta": 0.0, "tags": [], **extra}


def reply(day, *entries):
    return {"day_key": day, "entries": list(entries)}


@pytest.fixture
def env(tmp_path, empty_memory_database):
    data = tmp_path / "core"
    data.mkdir()
    empty_memory_database(data / "stella.sqlite3", "shiroha")
    runtime = StellaRuntime(StellaConfig(data_dir=data, role_id="shiroha", world_role_id="shiroha"))
    runtime.store.register_role_scope(role_id="shiroha", scope_id="desktop")
    service = SimpleNamespace(runtime=runtime, config=SimpleNamespace(primary_user_ids=()))
    app = create_app(stella_service=service, api_key=API_KEY)
    state = SimpleNamespace(now=at(DAY, "04:00"), replies=[], calls=[])

    def upstream(request):
        state.calls.append(json.loads(request.content))
        value = state.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    app.state.schedule_clock = lambda: state.now
    app.state.role_ai_transport = httpx.MockTransport(upstream)
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        state.client, state.app, state.runtime, state.service = client, app, runtime, service
        state.tick = lambda: client.portal.call(model_schedule.schedule_tick, app)
        state.plan = lambda day=DAY: runtime.store.get_world_day_plan(world_id=runtime.world.world_id, day_key=day, role_id="shiroha")
        state.world_state = lambda: client.get("/api/v1/roles/shiroha/scope/desktop/world-state")
        # The runtime log ring buffer is process-wide: only this test's records count.
        first_id = app.state.runtime_log_buffer.latest_id
        state.logs = lambda: [item for item in app.state.runtime_log_buffer.snapshot()
                              if item["id"] > first_id and item["message"].startswith("schedule_")]
        yield state
    runtime.close()


def test_four_oclock_generates_once_and_reads_never_generate(env):
    activate(env.app)
    env.replies.append(reply(DAY, entry("forenoon", "在房间整理明天要交的作业", tags=["study"]),
                             {"slot": "noon", "activity_id": "cook_fried_rice", "material": "中午炒了一盘饭"}))
    outcome = env.tick()
    assert outcome == [{"day_key": DAY, "kind": "day", "outcome": "model", "plan_revision": 1}]
    row = env.plan()
    assert row["source"] == "model" and row["plan_revision"] == 1
    assert len(env.calls) == 1 and "max_tokens" not in env.calls[0]
    assert env.tick() == [] and len(env.calls) == 1  # idempotent: one day record per day
    # 04:00-06:59 still belongs to D-1 (Shiroha's boundary is 07:00); reading generates nothing.
    env.now = at(DAY, "05:00")
    data = env.world_state().json()["data"]
    assert data["day_key"] == "2026-11-13" and data["plan_source"] == "seed"
    env.now = at(DAY, "10:30")
    data = env.world_state().json()["data"]
    assert data["day_key"] == DAY and data["plan_source"] == "model" and data["plan_revision"] == 1
    assert data["regenerate_remaining"] == 3 and data["fallback_reason_code"] is None
    assert data["current_entry"]["material"] == "在房间整理明天要交的作业"
    assert len(env.calls) == 1
    logs = env.logs()
    assert [item["message"] for item in logs] == ["schedule_generated"]
    assert logs[0]["detail"] == {"role_id": "shiroha", "day_key": DAY, "kind": "day", "source": "model"}
    dumped = json.dumps(env.app.state.runtime_log_buffer.snapshot(), ensure_ascii=False)
    assert SECRET not in dumped and "整理明天" not in dumped and "n9-schedule" not in dumped


def test_catch_up_starts_at_now_and_nothing_before_four(env):
    activate(env.app)
    env.now = at(DAY, "03:30")
    assert env.tick() == [] and env.calls == []
    env.now = at(DAY, "13:00")  # v1.1.2 Q2 draw for DAY starts at noon
    world = env.runtime.world
    early = {item.entry_id: world.serialize_entry(item) for item in world.plan_day(DAY).entries
             if world.entry_start(item, DAY) < env.now}  # the provisional seed plan, already started
    assert early
    env.replies.append(reply(DAY, entry("afternoon", "下午在家看书"), entry("night", "晚上早早睡了")))
    assert env.tick()[0]["outcome"] == "model"
    stored = {item["entry_id"]: item for item in env.plan()["entries"]}
    for key, value in early.items():
        assert stored[key] == value  # started entries are kept exactly
    assert {item["slot"] for item in stored.values() if item["source"] == "model"} == {"afternoon", "night"}
    assert "13:00" in env.calls[0]["messages"][1]["content"]


@pytest.mark.parametrize("failure, reason", [
    (None, "NO_ACTIVE_PROVIDER"),
    (httpx.ReadTimeout("slow"), "PROVIDER_TIMEOUT"),
    (reply(DAY, entry("night", "晚上去月亮上", place="moon")), "WORLD_VALIDATION_FAILED"),
    ("```json\n{}\n```", "MODEL_OUTPUT_INVALID"),
    (json.dumps({"day_key": DAY, "entries": [], "pad": "x" * 70_000}), "MODEL_OUTPUT_INVALID"),  # > 64 KB
], ids=["no-provider", "timeout", "unknown-place", "fenced", "over-64kb"])
def test_background_failures_degrade_to_seed(env, failure, reason):
    if failure is not None:
        activate(env.app)
        env.replies.append(failure)
    env.now = at(DAY, "10:00")
    assert env.tick()[0] == {"day_key": DAY, "kind": "day", "outcome": "seed_fallback",
                             "reason_code": reason, "plan_revision": 1}
    data = env.world_state().json()["data"]
    assert data["plan_source"] == "seed_fallback" and data["fallback_reason_code"] == reason
    logs = env.logs()
    assert [item["detail"] for item in logs] == [{"role_id": "shiroha", "day_key": DAY, "kind": "day",
                                                  "source": "seed_fallback", "reason_code": reason}]
    assert SECRET not in json.dumps(env.app.state.runtime_log_buffer.snapshot())


def regenerate(env, operation_id, expected, day=DAY):
    return env.client.post("/api/v1/roles/shiroha/schedule/regenerate",
                           json={"operation_id": operation_id, "day_key": day, "expected_plan_revision": expected})


def test_user_regenerate_contract(env):
    # v1.1.2 Q2 draw for DAY: noon / afternoon (+evening) / night.
    env.now = at(DAY, "15:00")
    assert regenerate(env, "op-0", 0).json()["error"]["code"] == "NO_ACTIVE_PROVIDER"  # 503, no attempt used
    activate(env.app)
    assert env.world_state().json()["data"]["regenerate_remaining"] == 3
    env.replies.append(reply(DAY, entry("afternoon", "下午在家看书")))
    first = regenerate(env, "op-1", 0)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["plan_source"] == "model" and data["plan_revision"] == 1 and data["regenerate_remaining"] == 2
    # N9 third draft D2: 15:00 lies in the afternoon (14:30–17:30), so the afternoon is rewritten too.
    assert data["preserved_entry_ids"] and all(item.endswith("noon") for item in data["preserved_entry_ids"])
    replay = regenerate(env, "op-1", 0)
    assert replay.status_code == 200 and replay.json()["data"]["replayed"] is True and len(env.calls) == 1
    assert regenerate(env, "op-1", 1).json()["error"]["code"] == "SCHEDULE_OPERATION_CONFLICT"
    assert regenerate(env, "op-2", 0).json()["error"]["code"] == "SCHEDULE_VERSION_CONFLICT"
    wrong_day = regenerate(env, "op-3", 1, day="2026-11-13")
    assert wrong_day.status_code == 409 and wrong_day.json()["error"]["details"]["current_day_key"] == DAY
    before = env.plan()
    env.replies.append(reply(DAY, entry("night", "晚上去月亮上", place="moon")))
    invalid = regenerate(env, "op-4", 1)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "SCHEDULE_OUTPUT_INVALID"
    assert invalid.json()["error"]["details"] == {"slot": "night", "field": "entries[0].place"}
    env.replies.append(reply(DAY, entry("night", "在家待了一整天")))
    mismatch = regenerate(env, "op-5", 1)
    assert mismatch.status_code == 422 and mismatch.json()["error"]["code"] == "ACTIVITY_TEXT_SLOT_MISMATCH"
    assert env.plan()["entries"] == before["entries"] and env.plan()["plan_revision"] == 1  # nothing written
    limit = regenerate(env, "op-6", 1)
    assert limit.status_code == 409 and limit.json()["error"]["code"] == "SCHEDULE_REGENERATE_LIMIT_REACHED"
    assert env.world_state().json()["data"]["regenerate_remaining"] == 0
    assert [item["message"] for item in env.logs()] == ["schedule_generated", "schedule_regenerate_failed",
                                                       "schedule_regenerate_failed"]
    assert len(env.calls) == 3


def test_user_regenerate_starts_at_the_current_slot(env):
    """N9 third draft D2: a 15:20 click rewrites from the afternoon slot start (14:30), finished slots stay."""
    activate(env.app)
    env.now = at(DAY, "10:00")
    env.replies.append(reply(DAY, entry("noon", "中午在家吃了碗面"), entry("afternoon", "下午在家睡午觉")))
    assert regenerate(env, "op-d2-1", 0).status_code == 200
    before = {item["entry_id"]: item for item in env.plan()["entries"]}
    env.now = at(DAY, "15:20")
    env.replies.append(reply(DAY, entry("afternoon", "下午在家整理旧照片")))
    response = regenerate(env, "op-d2-2", 1)
    assert response.status_code == 200, response.text
    preserved = set(response.json()["data"]["preserved_entry_ids"])
    assert any(item.endswith("noon") for item in preserved)
    assert not any(item.endswith("afternoon") for item in preserved)
    after = {item["entry_id"]: item for item in env.plan()["entries"]}
    assert all(after[item] == before[item] for item in preserved)  # finished slots byte for byte
    assert [item["material"] for item in after.values() if item["slot"] == "noon"] == ["中午在家吃了碗面"]
    assert [item["material"] for item in after.values() if item["slot"] == "afternoon"] == ["下午在家整理旧照片"]
    # The model is told the slot start, not the click time.
    prompt = json.dumps(env.calls[-1], ensure_ascii=False)
    assert f"{DAY}T14:30:00+08:00" in prompt and f"{DAY}T15:20:00+08:00" not in prompt


def test_generation_is_serialized_with_lifecycle_and_other_generations(env):
    activate(env.app)
    env.now = at(DAY, "12:30")
    lock = model_schedule._lock(env.app, "shiroha")
    env.client.portal.call(lock.acquire)
    try:
        busy = regenerate(env, "op-1", 0)
        assert busy.status_code == 409 and busy.json()["error"]["code"] == "SCHEDULE_GENERATION_IN_PROGRESS"
        assert env.tick() == []
    finally:
        lock.release()
    # A role switch/reload/restore holds the lifecycle lock: the pass waits for the next tick.
    async def make_lock():
        value = asyncio.Lock()
        await value.acquire()
        return value
    env.service._lifecycle_lock = env.client.portal.call(make_lock)
    assert env.tick() == [] and env.calls == []
    env.service._lifecycle_lock.release()
    env.replies.append(reply(DAY, entry("afternoon", "下午在家看书")))
    assert env.tick()[0]["outcome"] == "model"


def test_interrupted_generation_is_failed_and_not_rerun(env):
    activate(env.app)
    env.now = at(DAY, "10:00")
    env.runtime.store.begin_world_day_generation(
        role_id="shiroha", day_key=DAY, kind="day", operation_id="crashed", request_hash="background",
        cutoff_at=env.now.isoformat(), input_revision="i", world_config_revision="w", prompt_version="p")
    assert env.client.portal.call(model_schedule.recover, env.app) == 1
    record = env.runtime.store.get_world_day_generation(role_id="shiroha", kind="day", operation_id="crashed")
    assert record["status"] == "failed" and record["reason_code"] == "SCHEDULE_WRITE_FAILED"
    assert env.tick() == [] and env.calls == []
    assert env.plan() is None or env.plan()["source"] == "seed"


def test_primary_commitment_reschedules_once(env):
    activate(env.app)
    env.service.config.primary_user_ids = ("owner-1",)
    env.runtime.store.register_role_scope(role_id="shiroha", scope_id="private-owner")
    env.now = at(DAY, "10:00")
    env.replies.append(reply(DAY, entry("afternoon", "下午在家看书")))
    assert env.tick()[0]["outcome"] == "model"

    def promise(commitment_id, slot):
        env.runtime.store.save_commitment(Commitment(
            commitment_id, "meet", ("owner-1",), (DAY, DAY), "shop", 0.9, f"event-{commitment_id}",
            status="accepted", created_at="2026-11-14T02:00:00Z", updated_at="2026-11-14T02:00:00Z",
            detail={"slot": slot, "material": "约好在小卖部见面"}),
            scope_id="private-owner", role_id="shiroha", subject_entity_id="owner-1")

    promise("c-1", "evening")
    env.now = at(DAY, "11:00")
    env.replies.append(reply(DAY, entry("evening", "去小卖部赴约", place="shop")))
    assert env.tick()[0] == {"day_key": DAY, "kind": "commitment_reschedule", "outcome": "model", "plan_revision": 2}
    model_input = json.loads(env.calls[-1]["messages"][1]["content"])
    assert model_input["commitments"][0]["commitment_id"] == "c-1"
    evening = [item for item in env.plan()["entries"] if item["slot"] == "evening"]
    assert evening[0]["place"] == "shop"
    assert env.tick() == []  # covered commitments do not trigger again
    promise("c-2", "night")
    assert env.tick() == [{"day_key": DAY, "kind": "commitment_reschedule", "outcome": "skipped"}]
    assert env.tick() == [{"day_key": DAY, "kind": "commitment_reschedule", "outcome": "skipped"}]
    assert [item["message"] for item in env.logs()].count("schedule_reschedule_skipped") == 1
    assert len(env.calls) == 2


def test_world_change_revalidation_falls_back_for_future_entries(env):
    activate(env.app)
    env.now = at(DAY, "10:00")
    env.replies.append(reply(DAY, entry("night", "晚上去小卖部", place="shop")))
    assert env.tick()[0]["outcome"] == "model"
    world = env.runtime.world
    world._places_by_id.pop("shop")
    world.config_revision = "changed-world"
    world.invalidate_day(DAY)
    assert env.tick() == [{"day_key": DAY, "outcome": "seed_fallback", "reason_code": "WORLD_REVISION_CONFLICT"}]
    row = env.plan()
    assert row["source"] == "seed_fallback" and row["fallback_reason_code"] == "WORLD_REVISION_CONFLICT"
    assert all(item["place"] != "shop" for item in row["entries"] if item["slot"] == "night")


def test_user_regenerate_failures_are_recorded_and_replayed_verbatim(env):
    activate(env.app)
    env.service.config.primary_user_ids = ("owner-1",)
    env.runtime.store.register_role_scope(role_id="shiroha", scope_id="private-owner")
    env.now = at(DAY, "12:30")
    env.replies.append(httpx.ReadTimeout("slow"))
    timeout = regenerate(env, "op-1", 0)
    assert (timeout.status_code, timeout.json()["error"]["code"]) == (504, "UPSTREAM_TIMEOUT")
    assert env.world_state().json()["data"]["regenerate_remaining"] == 2  # the attempt counts
    again = regenerate(env, "op-1", 0)
    assert (again.status_code, again.json()["error"]) == (504, timeout.json()["error"]) and len(env.calls) == 1
    env.runtime.store.save_commitment(Commitment(
        "c-1", "meet", ("owner-1",), (DAY, DAY), "shop", 0.9, "event-c-1", status="accepted",
        created_at="2026-11-14T02:00:00Z", updated_at="2026-11-14T02:00:00Z",
        detail={"slot": "evening", "material": "约好在小卖部见面"}),
        scope_id="private-owner", role_id="shiroha", subject_entity_id="owner-1")
    env.replies.append(reply(DAY, entry("evening", "傍晚在家")))
    conflict = regenerate(env, "op-2", 0)
    assert conflict.status_code == 422
    assert conflict.json()["error"]["code"] == "SCHEDULE_COMMITMENT_CONFLICT"
    assert conflict.json()["error"]["details"] == {"slot": "evening", "commitment_id": "c-1"}
    replayed = regenerate(env, "op-2", 0)
    assert (replayed.status_code, replayed.json()["error"]) == (422, conflict.json()["error"])
    env.replies.append(json.dumps({"day_key": DAY, "entries": [], "pad": "x" * 70_000}))
    oversized = regenerate(env, "op-3", 0)
    assert (oversized.status_code, oversized.json()["error"]["code"]) == (422, "SCHEDULE_OUTPUT_INVALID")
    assert env.plan() is None or env.plan()["source"] == "seed"


def test_lifespan_recovers_running_records_and_runs_the_scheduler(tmp_path, empty_memory_database):
    data = tmp_path / "core"
    data.mkdir()
    empty_memory_database(data / "stella.sqlite3", "shiroha")
    runtime = StellaRuntime(StellaConfig(data_dir=data, role_id="shiroha", world_role_id="shiroha"))
    try:
        runtime.store.begin_world_day_generation(
            role_id="shiroha", day_key=DAY, kind="day", operation_id="crashed", request_hash="background",
            cutoff_at="c", input_revision="i", world_config_revision="w", prompt_version="p")
        service = SimpleNamespace(runtime=runtime, config=SimpleNamespace(primary_user_ids=()))
        app = create_app(stella_service=service, api_key=API_KEY, schedule_tasks=True)
        app.state.schedule_clock = lambda: at(DAY, "03:30")  # before 04:00: the pass does nothing
        app.state.schedule_tick_seconds = 3600

        async def scheduler_task():
            return next(task for task in asyncio.all_tasks() if task.get_name() == "stella-schedule-scheduler")

        with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            task = client.portal.call(scheduler_task)
            assert not task.done()
            record = runtime.store.get_world_day_generation(role_id="shiroha", kind="day", operation_id="crashed")
            assert record["status"] == "failed"
        assert task.done()
    finally:
        runtime.close()


def test_saved_primary_user_reaches_schedule_while_channel_is_stopped(env):
    """K8/D6: 「这就是我」 is read from the saved channel settings. A stopped channel
    (desktop-local) still applies the saved primary's commitments to the schedule."""
    from app.wechat_channel import ChannelSettingsStore, _empty_settings

    activate(env.app)
    assert env.service.config.primary_user_ids == ()  # the running Core knows no primary
    before = env.world_state().json()["data"]
    assert before["primary_user_configured"] is False and before["channel_running"] is False
    store = ChannelSettingsStore(env.app.state.desktop)
    settings = {**_empty_settings(), "enabled": False, "primary_users": ["ref-owner"]}
    store.save(settings, {"ids": {"ref-owner": {"id": "owner-1", "kind": "private"}}}, mark_pending=False)
    env.runtime.store.register_role_scope(role_id="shiroha", scope_id="private-owner")
    env.runtime.store.save_commitment(Commitment(
        "c-1", "meet", ("owner-1",), (DAY, DAY), "shop", 0.9, "event-c-1", status="accepted",
        created_at="2026-11-14T02:00:00Z", updated_at="2026-11-14T02:00:00Z",
        detail={"slot": "evening", "material": "约好在小卖部见面"}),
        scope_id="private-owner", role_id="shiroha", subject_entity_id="owner-1")

    data = env.world_state().json()["data"]
    assert data["primary_user_configured"] is True and data["channel_running"] is False
    env.replies.append(reply(DAY, entry("evening", "去小卖部赴约", place="shop")))
    assert env.tick()[0]["outcome"] == "model"
    model_input = json.loads(env.calls[-1]["messages"][1]["content"])
    assert [item["commitment_id"] for item in model_input["commitments"]] == ["c-1"]
    evening = [item for item in env.plan()["entries"] if item["slot"] == "evening"]
    assert evening[0]["place"] == "shop"


def _fishing_evening(env):
    """The 2026-11-24 failure: fishing from the evening (duration_slots 2) runs into the night."""
    world = env.runtime.world
    plan = world.plan_day(DAY)
    rows = [world.serialize_entry(item) for item in plan.entries if item.slot in {"noon", "afternoon"}]
    rows.append({**world.serialize_entry(plan.entries[0]), "entry_id": f"{DAY}:fish_one:evening",
                 "activity_id": "fish_one", "slot": "evening", "place": "breakwater", "at_minute": None})
    with env.runtime.store.transaction() as tx:
        tx.execute("UPDATE world_day_plan SET entries_json=? WHERE day_key=?", (json.dumps(rows, ensure_ascii=False), DAY))
    world.invalidate_day(DAY)


def test_regenerate_at_night_cuts_a_running_evening_activity_and_repairs_slots(env):
    """D9 replay: 19:38, fishing still covers the night. Q1 frees the night; a candidate
    that picks a taken slot gets one concrete repair hint inside the same attempt."""
    activate(env.app)
    _fishing_evening(env)
    env.now = at(DAY, "19:38")
    state = env.world_state().json()["data"]
    assert state["current_entry"]["activity_id"] == "fish_one" and state["current_entry"]["continues_from"] == "evening"
    assert {"slot": "night", "entry_id": f"{DAY}:fish_one:evening", "continues_from": "evening"} in state["continuations"]
    env.replies.append(reply(DAY, entry("evening", "傍晚又去钓了一次")))        # already started: repaired
    env.replies.append(reply(DAY, entry("night", "收了鱼竿回家，泡了一杯热茶")))
    result = regenerate(env, "op-night", state["plan_revision"])
    assert result.status_code == 200, result.text
    assert len(env.calls) == 2
    model_input = json.loads(env.calls[0]["messages"][1]["content"])
    assert model_input["day"]["available_slots"][0] == "night" and "night" not in model_input["day"]["occupied_slots"]
    repair = env.calls[1]["messages"][-1]["content"]
    assert "evening 已被占用或已经开始" in repair and "只能用 night" in repair
    data = result.json()["data"]
    assert data["regenerate_remaining"] == 2  # the repair retry is not another attempt
    fishing = next(item for item in env.plan()["entries"] if item["activity_id"] == "fish_one")
    assert fishing["span_slots"] == 1 and fishing["slot"] == "evening"
    state = env.world_state().json()["data"]
    assert state["current_entry"]["material"] == "收了鱼竿回家，泡了一杯热茶"
    assert state["current_entry"]["continues_from"] is None and state["continuations"] == []


def test_second_slot_error_after_repair_is_reported(env):
    activate(env.app)
    _fishing_evening(env)
    env.now = at(DAY, "19:38")
    revision = env.world_state().json()["data"]["plan_revision"]
    env.replies.extend([reply(DAY, entry("afternoon", "下午看书")), reply(DAY, entry("evening", "傍晚散步"))])
    failed = regenerate(env, "op-twice", revision)
    assert (failed.status_code, failed.json()["error"]["code"]) == (422, "SCHEDULE_OUTPUT_INVALID")
    assert failed.json()["error"]["details"]["slot"] == "evening" and len(env.calls) == 2


def test_nothing_left_to_regenerate_is_409_and_uses_no_attempt(env, monkeypatch):
    activate(env.app)
    env.now = at(DAY, "15:00")
    monkeypatch.setattr(model_schedule.core_schedule, "available_slots", lambda *args, **kwargs: [])
    refused = regenerate(env, "op-none", 0)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "SCHEDULE_NOTHING_TO_REGENERATE")
    assert env.calls == [] and env.world_state().json()["data"]["regenerate_remaining"] == 3
