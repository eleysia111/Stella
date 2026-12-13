"""N9 model schedule: Core validation, cutoff merge, atomic commit and seed fixes."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from stella.memory.store import MemoryStore, WorldScheduleConflict
from stella.proactive.life_events import RoleLifeEventSource
from stella.proactive.schedule import (
    ScheduleCandidateError, commit_schedule, commit_seed_fallback, revalidate_committed_day,
    available_slots, occupied_slots, schedule_base, slot_start, validate_candidate,
)
from stella.proactive.world import RoleWorld
from stella.runtime import StellaConfig, StellaRuntime
from stella.timezone import get_timezone

SH = get_timezone("Asia/Shanghai")
DAY = "2026-11-14"  # Saturday, late autumn, wind: no restricted slots


def at(day: str, hm: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=SH)


@pytest.fixture
def store(tmp_path):
    value = MemoryStore(tmp_path / "state.sqlite3", default_role_id="shiroha").open()
    yield value
    value.close()


@pytest.fixture
def world(store):
    return RoleWorld.load("shiroha", store=store)


def temp(slot, material, place="home", **extra):
    return {"slot": slot, "activity_id": None, "material": material, "place": place,
            "share_value": 0.3, "tier_floor": "acquaintance", "mood_delta": 0.0, "tags": [], **extra}


def candidate(day, *entries):
    return {"day_key": day, "entries": list(entries)}


def stored_entries(store, day):
    with store.transaction() as tx:
        return tx.execute("SELECT entries_json FROM world_day_plan WHERE day_key=?", (day,)).fetchone()[0]


def test_model_plan_becomes_the_core_plan_and_feeds_state_and_context(tmp_path):
    runtime = StellaRuntime(StellaConfig(data_dir=tmp_path, role_id="shiroha", world_role_id="shiroha"))
    try:
        world = runtime.world
        cutoff = at(DAY, "04:00")
        base = schedule_base(world, DAY, cutoff)
        assert base.preserved == () and base.expected_plan_revision == 0
        new = validate_candidate(world, base.plan, candidate(
            DAY,
            temp("forenoon", "在房间整理明天要交的作业", tags=["study"]),
            {"slot": "noon", "activity_id": "cook_fried_rice", "material": "中午随手炒了一盘饭"},
            temp("afternoon", "和小鸠在小卖部门口说话", place="shop", participants=["kobato"]),
        ), cutoff=cutoff)
        revision = commit_schedule(world, base, new, source="model")
        assert revision == 1
        plan = world.plan_day(DAY)
        assert plan.source == "model" and plan.plan_revision == 1
        assert {entry.source for entry in plan.entries} == {"model"}
        assert any(entry.activity_id.startswith("model:") for entry in plan.entries)
        assert next(e for e in plan.entries if e.slot == "afternoon").participants == ("kobato",)
        # A fresh world (restart) reads the same committed plan, not a seed draw.
        again = RoleWorld.load("shiroha", store=runtime.store)
        assert again.plan_day(DAY).entries == plan.entries
        state = world.state_at(at(DAY, "10:00"))
        assert state.current_entry.material == "在房间整理明天要交的作业"
        context = runtime.world_state_context(scope_id="s", subject_entity_id=None, now=at(DAY, "10:00"))
        assert context["material"] == "在房间整理明天要交的作业"
        assert context["next_slot"] == "noon" and context["next_activity_id"] == "cook_fried_rice"
        assert "next_material" in context and "plan_source" not in context
        events = RoleLifeEventSource(world).matured_events(now=at(DAY, "13:00"))
        assert {event.entry_id for event in events} == {e.entry_id for e in plan.entries if e.slot in {"forenoon", "noon"}}
    finally:
        runtime.close()


def test_cutoff_preserves_started_entries_byte_for_byte(world, store):
    world.plan_day(DAY)  # provisional seed plan, read before generation
    before = json.loads(stored_entries(store, DAY))
    # Q2 draw for DAY: noon / afternoon (+evening) / night, so 13:00 splits it.
    cutoff = at(DAY, "13:00")
    base = schedule_base(world, DAY, cutoff)
    preserved_ids = {entry.entry_id for entry in base.preserved}
    assert preserved_ids and base.replaceable
    claimed = {event.event_id for event in RoleLifeEventSource(world).matured_events(now=cutoff)}
    new = validate_candidate(world, base.plan, candidate(DAY, temp("afternoon", "下午在家看书")), cutoff=cutoff)
    commit_schedule(world, base, new, source="model", generation=None)
    after = json.loads(stored_entries(store, DAY))
    kept = [row for row in after if row["entry_id"] in preserved_ids]
    assert kept == [row for row in before if row["entry_id"] in preserved_ids]
    assert not any(row["entry_id"] in {e.entry_id for e in base.replaceable} for row in after)
    # Already-claimed life events keep their IDs: mood is not counted twice.
    later = {event.event_id for event in RoleLifeEventSource(world).matured_events(now=cutoff)}
    assert claimed == later


def test_entries_before_cutoff_or_invalid_are_rejected_atomically(world, store):
    world.plan_day(DAY)
    original = stored_entries(store, DAY)
    cutoff = at(DAY, "12:30")
    base = schedule_base(world, DAY, cutoff)
    cases = [
        (candidate(DAY, temp("forenoon", "上午在家")), "MODEL_OUTPUT_INVALID", "entries[0].slot"),
        (candidate("2026-11-15", temp("night", "晚上")), "MODEL_OUTPUT_INVALID", "day_key"),
        (candidate(DAY, temp("night", "晚上", place="moon")), "WORLD_VALIDATION_FAILED", "entries[0].place"),
        (candidate(DAY, temp("night", "晚上", participants=["stranger_x"])), "WORLD_VALIDATION_FAILED", "entries[0].participants"),
        (candidate(DAY, temp("night", "晚上在海边", place="sea", tags=["sea"])), "WORLD_VALIDATION_FAILED", "entries[0]"),
        (candidate(DAY, {"slot": "afternoon", "activity_id": "ice_popsicle", "material": "买了冰棒"}), "WORLD_VALIDATION_FAILED", "entries[0]"),
        (candidate(DAY, temp("night", "在家待了一整天")), "ACTIVITY_TEXT_SLOT_MISMATCH", "entries[0].material"),
        (candidate(DAY, temp("night", "晚上"), temp("night", "又一个")), "MODEL_OUTPUT_INVALID", "entries[1].slot"),
        (candidate(DAY, {**temp("night", "晚上"), "weather": "clear"}), "MODEL_OUTPUT_INVALID", "entries[0]"),
        (candidate(DAY, temp("night", "晚上", at_minute=600)), "MODEL_OUTPUT_INVALID", "entries[0].at_minute"),
        ({"day_key": DAY, "entries": [], "note": "x"}, "MODEL_OUTPUT_INVALID", "$"),
    ]
    for value, code, field in cases:
        with pytest.raises(ScheduleCandidateError) as error:
            validate_candidate(world, base.plan, value, cutoff=cutoff)
        assert (error.value.reason_code, error.value.field) == (code, field), value
    assert stored_entries(store, DAY) == original


def test_primary_commitment_must_be_scheduled(world):
    cutoff = at(DAY, "04:00")
    base = schedule_base(world, DAY, cutoff)
    commitment = {"commitment_id": "c-1", "status": "accepted", "window": (DAY, DAY), "place": "shop",
                  "detail": {"slot": "afternoon"}}
    with pytest.raises(ScheduleCandidateError) as error:
        validate_candidate(world, base.plan, candidate(DAY, temp("afternoon", "在家")), cutoff=cutoff,
                           commitments=(commitment,))
    assert error.value.reason_code == "COMMITMENT_CONFLICT" and error.value.commitment_id == "c-1"
    ok = validate_candidate(world, base.plan, candidate(DAY, temp("afternoon", "按约好的去小卖部碰头", place="shop")),
                            cutoff=cutoff, commitments=(commitment,))
    assert ok[0].place == "shop"
    # Cancelled or other-day commitments are not requirements.
    for other in ({**commitment, "status": "cancelled"}, {**commitment, "window": ("2026-11-15", "2026-11-15")}):
        validate_candidate(world, base.plan, candidate(DAY, temp("afternoon", "在家")), cutoff=cutoff,
                           commitments=(other,))


def _midnight_world(store, *, places=("home", "park")):
    data = {
        "world_id": "mid", "role_id": "mid", "day_boundary_minute": 0,
        "slot_definition": [{"id": "late", "start": "00:00", "end": "06:00"},
                            {"id": "day", "start": "06:00", "end": "18:00"},
                            {"id": "night", "start": "18:00", "end": "00:00"}],
        "places": [{"id": item, "name": item} for item in places],
        "seasons": {"list": [{"id": "all", "months": list(range(1, 13))}]},
        "weather": {"seasonal_weights": {"all": {"clear": 1}}},
    }
    activities = {"activities": [
        {"id": "sleep", "place": "home", "slots": ["late"], "material": "睡觉", "weight": 99, "pinned": True},
        {"id": "walk", "place": places[-1], "slots": ["day"], "material": "散步", "weight": 1},
        {"id": "read", "place": "home", "slots": ["night"], "material": "看书", "weight": 1},
    ]}
    world = RoleWorld("mid", Path("."), data, activities, {"festivals": []}, {}, {"mates": []}, store=store)
    return world


def test_midnight_boundary_world_replaces_only_entries_from_four_oclock(store):
    world = _midnight_world(store)
    world.plan_day(DAY)
    before = {row["entry_id"]: row for row in json.loads(stored_entries(store, DAY))}
    cutoff = at(DAY, "04:00")
    base = schedule_base(world, DAY, cutoff)
    assert {entry.slot for entry in base.preserved} == {"late"}
    new = validate_candidate(world, base.plan, candidate(DAY, temp("day", "去公园", place="park")), cutoff=cutoff)
    commit_schedule(world, base, new, source="model")
    after = {row["entry_id"]: row for row in json.loads(stored_entries(store, DAY))}
    late_id = next(entry.entry_id for entry in base.preserved)
    assert after[late_id] == before[late_id]
    assert {row["slot"] for row in after.values()} == {"late", "day"}
    with pytest.raises(ScheduleCandidateError):
        validate_candidate(world, base.plan, candidate(DAY, temp("late", "半夜")), cutoff=cutoff)


def test_commit_is_atomic_versioned_and_recorded(world, store):
    cutoff = at(DAY, "04:00")
    status, row = store.begin_world_day_generation(
        role_id="shiroha", day_key=DAY, kind="day", operation_id="op-1", request_hash="h",
        cutoff_at=cutoff.isoformat(), input_revision="i", world_config_revision=world.config_revision,
        prompt_version="p1")
    assert status == "started" and row["status"] == "running"
    # A second day generation of the same day is the same single record.
    assert store.begin_world_day_generation(
        role_id="shiroha", day_key=DAY, kind="day", operation_id="op-2", request_hash="h",
        cutoff_at=cutoff.isoformat(), input_revision="i", world_config_revision="w", prompt_version="p1")[0] == "existing"
    with pytest.raises(WorldScheduleConflict) as busy:
        store.begin_world_day_generation(
            role_id="shiroha", day_key=DAY, kind="user_regenerate", operation_id="op-3", request_hash="h",
            cutoff_at=cutoff.isoformat(), input_revision="i", world_config_revision="w", prompt_version="p1", limit=3)
    assert busy.value.code == "SCHEDULE_GENERATION_IN_PROGRESS"
    base = schedule_base(world, DAY, cutoff)
    new = validate_candidate(world, base.plan, candidate(DAY, temp("night", "晚上在家")), cutoff=cutoff)
    stale = base.__class__(**{**base.__dict__, "expected_plan_revision": 7})
    before = stored_entries(store, DAY)
    with pytest.raises(WorldScheduleConflict) as conflict:
        commit_schedule(world, stale, new, source="model", generation={"kind": "day", "operation_id": "op-1"})
    assert conflict.value.code == "SCHEDULE_VERSION_CONFLICT"
    assert stored_entries(store, DAY) == before
    assert store.get_world_day_generation(role_id="shiroha", kind="day", operation_id="op-1")["status"] == "running"
    revision = commit_schedule(world, base, new, source="model", generation={"kind": "day", "operation_id": "op-1"})
    record = store.get_world_day_generation(role_id="shiroha", kind="day", operation_id="op-1")
    assert record["status"] == "model" and record["result_plan_revision"] == revision == 1
    # Another role's plans and records are untouched and invisible.
    assert store.list_world_day_generations(role_id="other", day_key=DAY) == []


def test_interrupted_running_record_is_failed_and_cannot_commit(world, store):
    cutoff = at(DAY, "10:00")
    store.begin_world_day_generation(
        role_id="shiroha", day_key=DAY, kind="day", operation_id="op-1", request_hash="h",
        cutoff_at=cutoff.isoformat(), input_revision="i", world_config_revision="w", prompt_version="p1")
    base = schedule_base(world, DAY, cutoff)
    before = stored_entries(store, DAY)
    assert store.recover_world_day_generations() == 1
    assert store.get_world_day_generation(role_id="shiroha", kind="day", operation_id="op-1")["status"] == "failed"
    with pytest.raises(WorldScheduleConflict) as error:
        commit_schedule(world, base, (), source="model", generation={"kind": "day", "operation_id": "op-1"})
    assert error.value.code == "SCHEDULE_WRITE_FAILED"
    assert stored_entries(store, DAY) == before


def test_user_regenerate_limit_counts_attempts(store):
    for index in range(3):
        store.begin_world_day_generation(
            role_id="shiroha", day_key=DAY, kind="user_regenerate", operation_id=f"u{index}", request_hash="h",
            cutoff_at="c", input_revision="i", world_config_revision="w", prompt_version="p1", limit=3)
        store.fail_world_day_generation(role_id="shiroha", day_key=DAY, kind="user_regenerate",
                                        operation_id=f"u{index}", reason_code="MODEL_OUTPUT_INVALID",
                                        error={"status": 422, "code": "SCHEDULE_OUTPUT_INVALID"})
        assert store.get_world_day_generation(role_id="shiroha", kind="user_regenerate",
                                              operation_id=f"u{index}")["error"]["status"] == 422
    with pytest.raises(WorldScheduleConflict) as error:
        store.begin_world_day_generation(
            role_id="shiroha", day_key=DAY, kind="user_regenerate", operation_id="u3", request_hash="h",
            cutoff_at="c", input_revision="i", world_config_revision="w", prompt_version="p1", limit=3)
    assert error.value.code == "SCHEDULE_REGENERATE_LIMIT_REACHED"


def test_seed_fallback_only_touches_future_entries(world, store):
    world.plan_day(DAY)
    before = {row["entry_id"]: row for row in json.loads(stored_entries(store, DAY))}
    cutoff = at(DAY, "13:00")  # Q2 draw: noon started, afternoon onward replaceable
    base = schedule_base(world, DAY, cutoff)
    assert base.preserved and base.replaceable
    commit_seed_fallback(world, base, "PROVIDER_TIMEOUT")
    plan = world.plan_day(DAY)
    assert plan.source == "seed_fallback" and plan.fallback_reason_code == "PROVIDER_TIMEOUT"
    after = {row["entry_id"]: row for row in json.loads(stored_entries(store, DAY))}
    for entry in base.preserved:
        assert after[entry.entry_id] == before[entry.entry_id]
    assert all(world.entry_start(entry, DAY) >= cutoff for entry in plan.entries if entry.entry_id not in
               {item.entry_id for item in base.preserved})


def test_world_change_revalidates_current_day_only(store):
    world = _midnight_world(store)
    past = "2026-11-13"
    for day in (past, DAY):
        base = schedule_base(world, day, at(day, "04:00"))
        new = validate_candidate(world, base.plan, candidate(day, temp("day", "去公园", place="park")),
                                 cutoff=at(day, "04:00"))
        commit_schedule(world, base, new, source="model")
    # Same places, different config: the plan passes and is kept.
    changed = _midnight_world(store, places=("home", "park", "lake"))
    assert changed.config_revision != world.config_revision
    assert revalidate_committed_day(changed, DAY, at(DAY, "05:00")) == "kept"
    assert store.get_world_day_plan(world_id="mid", day_key=DAY, role_id="mid")["world_config_revision"] == changed.config_revision
    assert revalidate_committed_day(changed, DAY, at(DAY, "05:00")) is None
    # The park disappears: future entries fall back to the new world's seed.
    removed = _midnight_world(store, places=("home", "lake"))
    past_before = stored_entries(store, past)
    assert revalidate_committed_day(removed, DAY, at(DAY, "05:00")) == "seed_fallback"
    row = store.get_world_day_plan(world_id="mid", day_key=DAY, role_id="mid")
    assert row["source"] == "seed_fallback" and row["fallback_reason_code"] == "WORLD_REVISION_CONFLICT"
    assert all(item["place"] != "park" for item in row["entries"])
    assert stored_entries(store, past) == past_before


def test_seed_never_writes_over_a_model_plan(world, store):
    base = schedule_base(world, DAY, at(DAY, "04:00"))
    new = validate_candidate(world, base.plan, candidate(DAY, temp("night", "晚上在家")), cutoff=at(DAY, "04:00"))
    commit_schedule(world, base, new, source="model")
    store.save_world_day_plan(world_id=world.world_id, day_key=DAY, season="autumn", weather="clear",
                              day_kind="weekend", festivals=(), entries=(), seed=1, role_id="shiroha",
                              config_revision=world.config_revision)
    assert store.get_world_day_plan(world_id=world.world_id, day_key=DAY, role_id="shiroha")["source"] == "model"


def test_shiroha_content_fixes(tmp_path):
    from stella.roles.world_validation import validate_world_directory
    world = RoleWorld.load("shiroha")
    assert validate_world_directory(world.root, strict=True, profile="shiroha-v1")["valid"]
    seasons = {row["id"]: row["months"] for row in world.data["seasons"]["list"]}
    assert seasons["early_autumn"] == [10] and seasons["autumn"] == [11]
    nothing = world._row_by_id("nothing_special")
    assert not world.text_slot_mismatch(nothing["material"], 1)
    start = datetime(2026, 10, 1)
    for offset in range(61):
        day = (start + timedelta(days=offset)).date().isoformat()
        plan = world.plan_day(day, persist=False)
        popsicle = [entry for entry in plan.entries if entry.activity_id == "ice_popsicle"]
        if plan.season == "autumn" or plan.weather in {"rain", "wind", "storm"}:
            assert not popsicle, (day, plan.weather)
        assert not any(world.text_slot_mismatch(entry.material, 1) for entry in plan.entries
                       if entry.source == "activity")


def test_seed_draw_skips_full_day_text_on_partial_slots(store):
    world = _midnight_world(store)
    world.activities["activities"].append({"id": "lazy", "place": "home", "slots": ["night"],
                                           "material": "在家躺了一整天", "weight": 1000, "pinned": True})
    assert not any(entry.activity_id == "lazy" for entry in world.seed_plan(DAY).entries)


def test_schema_migration_is_idempotent_on_reopen(tmp_path):
    path = tmp_path / "db.sqlite3"
    MemoryStore(path).open().close()
    MemoryStore(path).open().close()
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(world_day_plan)")}
        assert {"source", "plan_revision", "world_config_revision", "fallback_reason_code"} <= columns
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='world_day_generation'").fetchone()
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='world_day_generation_one_day'").fetchone()


def test_two_roles_keep_plans_and_records_apart(store):
    first = RoleWorld.load("shiroha", store=store)
    second = RoleWorld.load("shiroha", store=store)
    second.persistence_role_id = "other"
    cutoff = at(DAY, "04:00")
    for world, material, operation in ((first, "第一个角色的晚上", "a"), (second, "第二个角色的晚上", "b")):
        store.begin_world_day_generation(
            role_id=world.persistence_role_id if hasattr(world, "persistence_role_id") else "shiroha",
            day_key=DAY, kind="day", operation_id=operation, request_hash="h", cutoff_at=cutoff.isoformat(),
            input_revision="i", world_config_revision=world.config_revision, prompt_version="p")
        base = schedule_base(world, DAY, cutoff)
        new = validate_candidate(world, base.plan, candidate(DAY, temp("night", material)), cutoff=cutoff)
        commit_schedule(world, base, new, source="model", generation={"kind": "day", "operation_id": operation})
    assert [e.material for e in first.plan_day(DAY).entries] == ["第一个角色的晚上"]
    assert [e.material for e in second.plan_day(DAY).entries] == ["第二个角色的晚上"]
    assert [row["operation_id"] for row in store.list_world_day_generations(role_id="shiroha", day_key=DAY)] == ["a"]
    assert [row["operation_id"] for row in store.list_world_day_generations(role_id="other", day_key=DAY)] == ["b"]


def test_commitment_overlay_on_model_plan_keeps_provenance(tmp_path):
    from stella.proactive import Commitment
    runtime = StellaRuntime(StellaConfig(data_dir=tmp_path, role_id="shiroha", world_role_id="shiroha"))
    try:
        world = runtime.world
        base = schedule_base(world, DAY, at(DAY, "04:00"))
        new = validate_candidate(world, base.plan, candidate(DAY, temp("afternoon", "下午在家看书"), temp("night", "晚上在家")),
                                 cutoff=at(DAY, "04:00"))
        revision = commit_schedule(world, base, new, source="model")
        runtime.store.save_commitment(Commitment(
            "c-1", "meet", ("owner",), (DAY, DAY), "shop", 0.9, "event-1", status="accepted",
            created_at="2026-11-14T00:00:00Z", updated_at="2026-11-14T00:00:00Z",
            detail={"slot": "afternoon", "material": "约好在小卖部见面"}),
            scope_id="private", role_id="shiroha", subject_entity_id="owner")
        plan = runtime.plan_world_day(scope_id="private", subject_entity_id="owner", day_key=DAY)
        afternoon = [entry for entry in plan.entries if entry.slot == "afternoon"]
        assert [entry.entry_id for entry in afternoon] == ["commitment:c-1"]
        assert plan.source == "model" and plan.plan_revision == revision
    finally:
        runtime.close()


def test_removed_slot_is_preserved_and_future_falls_back(store):
    world = _midnight_world(store)
    base = schedule_base(world, DAY, at(DAY, "04:00"))
    new = validate_candidate(world, base.plan, candidate(DAY, temp("day", "去公园", place="park"), temp("night", "晚上看书")),
                             cutoff=at(DAY, "04:00"))
    commit_schedule(world, base, new, source="model")
    changed = _midnight_world(store)
    changed.data["slot_definition"] = [row for row in changed.data["slot_definition"] if row["id"] != "day"]
    changed.data["slot_definition"][-1] = {"id": "night", "start": "06:00", "end": "00:00"}
    changed.config_revision = "slot-removed"
    now = at(DAY, "05:00")
    changed.state_at(now)  # an entry in a removed slot occupies no time; nothing raises
    before = {row["entry_id"]: row for row in json.loads(stored_entries(store, DAY))}
    removed_id = next(key for key, row in before.items() if row["slot"] == "day")
    assert revalidate_committed_day(changed, DAY, now) == "seed_fallback"
    after = {row["entry_id"]: row for row in json.loads(stored_entries(store, DAY))}
    assert after[removed_id] == before[removed_id]
    assert all(row["source"] != "model" for key, row in after.items() if row["slot"] == "night")


def test_started_entries_block_their_slots(store):
    world = _midnight_world(store)
    world.activities["activities"].append({"id": "nap", "place": "home", "slots": ["day"], "duration_slots": 2,
                                           "material": "午后睡了很久", "weight": 1000, "pinned": True})
    world.plan_day(DAY)
    cutoff = at(DAY, "07:00")  # the day slot (06:00-18:00) has started
    base = schedule_base(world, DAY, cutoff)
    assert any(entry.activity_id == "nap" for entry in base.preserved)
    for value in (temp("day", "又去公园", place="park", at_minute=600), temp("night", "晚上看书")):
        with pytest.raises(ScheduleCandidateError) as error:
            validate_candidate(world, base.plan, candidate(DAY, value), cutoff=cutoff)
        assert (error.value.reason_code, error.value.slot) == ("MODEL_OUTPUT_INVALID", value["slot"])
    commit_seed_fallback(world, base, "PROVIDER_TIMEOUT")
    entries = world.plan_day(DAY).entries
    assert all(entry in base.preserved for entry in entries if entry.slot in {"day", "night"})


def test_seed_fallback_plan_is_revalidated_after_world_change(store):
    world = _midnight_world(store)
    commit_seed_fallback(world, schedule_base(world, DAY, at(DAY, "04:00")), "NO_ACTIVE_PROVIDER")
    assert any(entry.place == "park" for entry in world.plan_day(DAY).entries)
    removed = _midnight_world(store, places=("home", "lake"))
    assert revalidate_committed_day(removed, DAY, at(DAY, "05:00")) == "seed_fallback"
    row = store.get_world_day_plan(world_id="mid", day_key=DAY, role_id="mid")
    assert row["world_config_revision"] == removed.config_revision
    assert all(item["place"] != "park" for item in row["entries"] if item["slot"] != "late")


def test_memory_summaries_only_use_role_private_chat_memories(store):
    from stella.memory.models import MemoryRecord
    for memory_id, scope_id, role_id in (("own", "wechatauto-private", "shiroha"), ("ownerless", "wechatauto-private", None),
                                        ("group", "wechatauto-group", "shiroha"), ("other", "wechatauto-private", "other")):
        store.put(MemoryRecord(memory_id=memory_id, scope_id=scope_id, content=f"记忆 {memory_id}", layer="episodic",
                               entity_ids=("owner",), role_id=role_id, created_at="2026-11-14T00:00:00Z"))
    with store.transaction() as tx:  # legacy rows may carry no owner at all
        tx.execute("UPDATE memories SET role_id=NULL WHERE memory_id='ownerless'")
    rows = store.recent_subject_memory_summaries(role_id="shiroha", subject_entity_ids=("owner",), since="2026-11-10T00:00:00Z")
    assert [row["memory_id"] for row in rows] == ["own"]


def test_every_shiroha_row_passes_the_text_slot_check():
    world = RoleWorld.load("shiroha")
    rows = [*world.activities.get("activities", ()), *world.culture.get("activities", ())]
    rows += [item for festival in world.festivals.get("festivals", ()) for item in festival.get("inject", ())]
    rows += list(world.data.get("weather_events", ()))
    for row in rows:
        texts = [row.get("material", ""), *row.get("material_by_season", {}).values()]
        assert not any(world.text_slot_mismatch(text, int(row.get("duration_slots", 1) or 1)) for text in texts), row.get("id")
    assert not world.text_slot_mismatch("开学第一天去了学校", 1)
    assert world.text_slot_mismatch("在家待了一天", 1)


# ---- v1.1.2 D9: multi-slot activities, one entry per slot, regenerate cuts short -------

def test_seed_draw_keeps_one_entry_per_slot_and_spans_occupy_later_slots(world):
    """Q2: the random draw follows the model rule; a multi-slot activity takes the slots it runs into."""
    day = datetime(2026, 8, 1)
    for offset in range(60):
        plan = world.seed_plan((day + timedelta(days=offset)).date().isoformat())
        taken = []
        for entry in plan.entries:
            taken.extend(world.covered_slots(entry))
        assert len(taken) == len(set(taken)), (plan.day_key, [(e.slot, e.activity_id) for e in plan.entries])


def _fishing_day(world, store):
    """The 2026-11-24 failure: fishing from the evening runs into the night."""
    from dataclasses import replace
    plan = world.plan_day(DAY)
    fishing = replace(plan.entries[0], entry_id=f"{DAY}:fish_one:evening", activity_id="fish_one",
                      slot="evening", place="breakwater", at_minute=None)
    rows = [world.serialize_entry(fishing)]
    with store.transaction() as tx:
        tx.execute("UPDATE world_day_plan SET entries_json=? WHERE day_key=?", (json.dumps(rows, ensure_ascii=False), DAY))
    world.invalidate_day(DAY)
    return world.plan_day(DAY)


def test_state_at_shows_a_multi_slot_activity_still_going_on(world, store):
    plan = _fishing_day(world, store)
    evening = world.state_at(at(DAY, "18:00"), plan=plan)
    assert evening.current_entry.activity_id == "fish_one" and evening.continues_from is None
    night = world.state_at(at(DAY, "20:00"), plan=plan)
    assert night.current_entry.activity_id == "fish_one" and night.continues_from == "evening"
    assert world.state_at(at(DAY, "23:59") + timedelta(minutes=30), plan=plan).continues_from is None


def test_regenerate_cuts_a_started_multi_slot_activity_at_the_current_slot(world, store):
    """Q1: at 19:38 the night can be rearranged; fishing keeps only the evening."""
    plan = _fishing_day(world, store)
    cutoff = slot_start(world, DAY, "night")
    kept = schedule_base(world, DAY, cutoff)
    assert "night" in occupied_slots(world, DAY, kept.preserved)
    assert "night" not in available_slots(world, kept.plan, cutoff, kept.preserved)
    with pytest.raises(ScheduleCandidateError) as error:
        validate_candidate(world, plan, candidate(DAY, temp("night", "晚上在家看书")), cutoff=cutoff,
                           preserved=kept.preserved)
    assert error.value.details() == {"slot": "night", "field": "entries[0].slot"}
    cut = schedule_base(world, DAY, cutoff, truncate=True)
    fishing = next(entry for entry in cut.preserved if entry.activity_id == "fish_one")
    assert fishing.span_slots == 1 and world.covered_slots(fishing) == ["evening"]
    assert available_slots(world, cut.plan, cutoff, cut.preserved)[0] == "night"
    new = validate_candidate(world, plan, candidate(DAY, temp("night", "晚上在家看书")), cutoff=cutoff,
                             preserved=cut.preserved)
    commit_schedule(world, cut, new, source="model")
    stored = {row["activity_id"]: row for row in json.loads(stored_entries(store, DAY))}
    assert stored["fish_one"]["span_slots"] == 1 and stored["fish_one"]["slot"] == "evening"
    after = world.plan_day(DAY)
    night = world.state_at(at(DAY, "20:00"), plan=after)
    assert night.continues_from is None and night.current_entry.material == "晚上在家看书"
    # Truncation survives a reload and a later cut never extends it again.
    world.invalidate_day(DAY)
    assert next(e for e in world.plan_day(DAY).entries if e.activity_id == "fish_one").span_slots == 1
