from __future__ import annotations

from datetime import datetime

import pytest

from stella.memory.store import MemoryStore
from stella.proactive.life_events import RoleLifeEventSource
from stella.proactive.mood import MoodEngine, project_role_mood, role_mood_band
from stella.proactive.world import RoleWorld


def test_role_response_reward_is_capped_and_deduplicated_across_contacts_and_scopes(tmp_path):
    store = MemoryStore(tmp_path / "mood-cap.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        day_key = "2026-10-15"
        store.save_role_mood_daily(
            role_id="shiroha", day_key=day_key, mood=0.0,
            components={"material": 0.0, "response_reward": 0.0},
        )
        engine.snapshot(scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key, relationship=None)

        def mood(scope_id, subject):
            return store.get_mood_daily(
                scope_id=scope_id, role_id="shiroha", subject_entity_id=subject, day_key=day_key,
            )

        before_a = mood("scope-a", "contact-a")
        engine.record_response(scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key, event_id="reply-1")
        after_a = mood("scope-a", "contact-a")
        assert after_a["mood"] - before_a["mood"] == pytest.approx(0.2)
        engine.record_response(scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key, event_id="reply-1")
        assert mood("scope-a", "contact-a") == after_a

        engine.snapshot(scope_id="scope-b", subject_entity_id="contact-b", day_key=day_key, relationship=None)
        before_b = mood("scope-b", "contact-b")
        engine.record_response(scope_id="scope-b", subject_entity_id="contact-b", day_key=day_key, event_id="reply-1")
        after_b = mood("scope-b", "contact-b")
        assert after_b["mood"] - before_b["mood"] == pytest.approx(0.2)
        assert after_b["components"]["response_reward"] == 0.2
        role_after_duplicate = store.get_role_mood_daily(role_id="shiroha", day_key=day_key)
        assert role_after_duplicate["mood"] == pytest.approx(0.2)
        assert role_after_duplicate["components"]["response_reward"] == pytest.approx(0.2)

        engine.snapshot(scope_id="scope-b", subject_entity_id="contact-c", day_key=day_key, relationship=None)
        before_c = mood("scope-b", "contact-c")
        engine.record_response(scope_id="scope-b", subject_entity_id="contact-c", day_key=day_key, event_id="reply-2")
        after_c = mood("scope-b", "contact-c")
        assert after_c["mood"] - before_c["mood"] == pytest.approx(0.2)
        assert after_c["components"]["response_reward"] == 0.2

        engine.snapshot(scope_id="scope-a", subject_entity_id="contact-d", day_key=day_key, relationship=None)
        before_d = mood("scope-a", "contact-d")
        engine.record_response(scope_id="scope-a", subject_entity_id="contact-d", day_key=day_key, event_id="reply-3")
        after_d = mood("scope-a", "contact-d")
        assert after_d["mood"] - before_d["mood"] == pytest.approx(0.2)
        role = store.get_role_mood_daily(role_id="shiroha", day_key=day_key)
        assert role["mood"] == pytest.approx(0.4)
        assert role["components"]["response_reward"] == pytest.approx(0.4)
    finally:
        store.close()


def test_delivery_keeps_contact_penalty_and_role_daily_usage_unchanged(tmp_path):
    store = MemoryStore(tmp_path / "mood-delivery-adjustment.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        day_key = "2026-10-15"
        store.save_role_mood_daily(
            role_id="shiroha", day_key=day_key, mood=0.5,
            components={"delivery_cost": 0.0, "response_reward": 0.0},
        )
        engine.snapshot(
            scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key,
            relationship=None,
        )

        before_contact = store.get_mood_daily(
            scope_id="scope-a", role_id="shiroha", subject_entity_id="contact-a", day_key=day_key,
        )
        engine.record_delivery(
            scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key,
            event_id="delivery-1",
        )
        after_contact = store.get_mood_daily(
            scope_id="scope-a", role_id="shiroha", subject_entity_id="contact-a", day_key=day_key,
        )
        role_after_delivery = store.get_role_mood_daily(role_id="shiroha", day_key=day_key)

        assert after_contact["mood"] - before_contact["mood"] == pytest.approx(-0.15)
        assert after_contact["sent"] == before_contact["sent"] + 1
        assert after_contact["components"]["delivery_cost"] == pytest.approx(0.15)
        assert role_after_delivery["mood"] == pytest.approx(0.35)
        assert role_after_delivery["components"]["delivery_cost"] == pytest.approx(0.15)

        engine.record_delivery(
            scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key,
            event_id="delivery-1",
        )
        assert store.get_mood_daily(
            scope_id="scope-a", role_id="shiroha", subject_entity_id="contact-a", day_key=day_key,
        ) == after_contact
    finally:
        store.close()


def test_legacy_over_cap_response_reward_is_normalized_without_rewriting_mood(tmp_path):
    store = MemoryStore(tmp_path / "mood-legacy-cap.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        day_key = "2026-10-15"
        store.save_role_mood_daily(
            role_id="shiroha", day_key=day_key, mood=0.9,
            components={"response_reward": 1.2},
        )
        engine.snapshot(
            scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key,
            relationship=None,
        )

        engine.record_response(
            scope_id="scope-a", subject_entity_id="contact-a", day_key=day_key,
            event_id="reply-after-cap-change",
        )

        role = store.get_role_mood_daily(role_id="shiroha", day_key=day_key)
        assert role["mood"] == pytest.approx(0.9)
        assert role["components"]["response_reward"] == pytest.approx(0.4)
    finally:
        store.close()


def test_read_projection_and_snapshot_share_exact_role_daily_calculation(tmp_path):
    store = MemoryStore(tmp_path / "mood-projection.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        store.save_role_mood_daily(
            role_id="shiroha", day_key="2026-10-14", mood=0.72,
            components={"rho_carryover": 0.216, "response_reward": 0.0},
        )
        events = (
            ("world-event-1", 0.12, "2026-10-15:walk:afternoon", "沿着海边走了一段"),
            ("world-event-2", 0.0, "2026-10-15:tea:evening", "泡了茶"),
            ("world-event-1", 0.12, "2026-10-15:walk:afternoon", "沿着海边走了一段"),
        )
        projected = engine.role_daily_projection(day_key="2026-10-15", material=1.0, world_events=events)
        assert projected.source == "projected"
        assert [item.entry_id for item in projected.drivers] == ["2026-10-15:walk:afternoon"]
        assert projected.drivers[0].material == "沿着海边走了一段"
        before = _mood_table_snapshot(store)

        snapshot = engine.snapshot(
            scope_id="scope-a", subject_entity_id="contact-a", day_key="2026-10-15",
            relationship=None, material=1.0, world_events=events,
        )
        persisted = engine.role_daily_projection(day_key="2026-10-15", material=0.0, world_events=events)
        assert persisted.source == "persisted"
        assert snapshot.role_mood == projected.mood == persisted.mood
        assert persisted.components == projected.components
        assert role_mood_band(persisted.mood) == role_mood_band(projected.mood)
        assert persisted.drivers == projected.drivers
        assert _mood_table_snapshot(store) != before
    finally:
        store.close()


def test_role_mood_projection_is_read_only(tmp_path):
    store = MemoryStore(tmp_path / "mood-read-only.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        before = _mood_table_snapshot(store)
        engine.role_daily_projection(
            day_key="2026-10-15", material=1.0,
            world_events=(("world-event", 0.1, "entry", "detail"),),
        )
        assert _mood_table_snapshot(store) == before
    finally:
        store.close()


def test_persisted_role_mood_projection_is_read_only(tmp_path):
    store = MemoryStore(tmp_path / "mood-persisted-read-only.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        events = (("world-event", 0.1, "entry", "detail"),)
        engine.snapshot(
            scope_id="scope-a", subject_entity_id="contact-a", day_key="2026-10-15",
            relationship=None, world_events=events,
        )
        before = _mood_table_snapshot(store)

        engine.role_daily_projection(day_key="2026-10-15", world_events=events)

        assert _mood_table_snapshot(store) == before
    finally:
        store.close()


def test_role_projection_reads_rows_and_claims_in_one_sqlite_snapshot(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "mood-read-snapshot.sqlite3", default_role_id="shiroha").open()
    try:
        engine = MoodEngine(store, role_id="shiroha")
        for name in ("get_role_mood_daily", "get_previous_role_mood_daily", "has_mood_event_claim"):
            original = getattr(store, name)

            def check_snapshot(*args, _original=original, **kwargs):
                assert store._conn.in_transaction
                return _original(*args, **kwargs)

            monkeypatch.setattr(store, name, check_snapshot)

        engine.role_daily_projection(
            day_key="2026-10-15", world_events=(("world-event", 0.1, "entry", "detail"),),
        )
    finally:
        store.close()


def test_role_projection_rejects_missing_or_non_finite_world_event_delta():
    with pytest.raises(ValueError, match="missing_role_mood_world_event_delta"):
        project_role_mood(role_id="shiroha", day_key="2026-10-15", world_events=({"event_id": "missing"},))
    with pytest.raises(ValueError, match="invalid_role_mood_world_event_delta"):
        project_role_mood(role_id="shiroha", day_key="2026-10-15", world_events=(("nan", float("nan")),))


def test_role_mood_bands_use_shared_thresholds():
    assert role_mood_band(0.55) == "positive"
    assert role_mood_band(-0.45) == "low"
    assert role_mood_band(0.549999) == "neutral"
    assert role_mood_band(-0.449999) == "neutral"


def test_fourteen_day_material_calibration_keeps_positive_band_bounded(tmp_path):
    world = RoleWorld.load("shiroha")
    life_events = RoleLifeEventSource(world)
    results = {}
    for mode in ("zero", "regular"):
        store = MemoryStore(tmp_path / f"mood-calibration-{mode}.sqlite3", default_role_id="shiroha").open()
        try:
            engine = MoodEngine(store, role_id="shiroha")
            store.save_role_mood_daily(
                role_id="shiroha", day_key="2026-09-30", mood=1.0,
                components={"rho_carryover": 0.3, "material": 0.0},
            )
            moods = []
            materials = []
            for day in range(1, 15):
                day_key = f"2026-10-{day:02d}"
                now = datetime.fromisoformat(f"{day_key}T23:59:00+08:00")
                plan = world.plan_day(day_key, persist=False)
                matured = life_events.matured_events(now=now, plan=plan)
                material = 0.0 if mode == "zero" else sum(
                    1.0 for item in matured if item.share_value >= 0.35
                )
                materials.append(material)
                snapshot = engine.snapshot(
                    scope_id="scope-a", subject_entity_id="owner", day_key=day_key,
                    relationship=None, material=material, world_events=(),
                )
                moods.append(snapshot.role_mood)
            bands = [role_mood_band(value) for value in moods]
            positive_runs = [len(run) for run in "".join(
                "+" if band == "positive" else "." for band in bands
            ).split(".") if run]
            results[mode] = {"bands": bands, "materials": materials, "max_positive_run": max(positive_runs or [0])}
            assert bands.count("neutral") >= 7
            assert results[mode]["max_positive_run"] <= 3
        finally:
            store.close()


def _mood_table_snapshot(store):
    with store.transaction() as tx:
        return {
            table: tuple(tuple(row) for row in tx.execute(f"SELECT * FROM {table} ORDER BY rowid"))
            for table in ("mood_role_daily", "mood_daily", "world_day_plan", "service_checkpoints")
        }
