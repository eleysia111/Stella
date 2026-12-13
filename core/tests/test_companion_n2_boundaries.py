from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading

from stella.memory.store import MemoryStore
from stella.proactive.mood import MoodEngine
from stella.proactive.world import RoleWorld
from stella.proactive.mood_expression import RoleMoodExpressionConfig
from stella.runtime import StellaConfig, StellaRuntime
from stella.roles import load_role_package
from stella.service import _SwitchableTextProvider


def test_unpersisted_world_cache_is_saved_under_its_role_only(tmp_path):
    with MemoryStore(tmp_path / "world.sqlite3", default_role_id="alpha").open() as store:
        first = RoleWorld.load("shiroha", store=store)
        second = RoleWorld.load("shiroha", store=store)
        first.persistence_role_id = "alpha"
        second.persistence_role_id = "beta"
        assert first.world_id == second.world_id
        first_plan = first.plan_day("2026-11-13", persist=False)
        second_plan = second.plan_day("2026-11-13", persist=False)
        assert store.get_world_day_plan(world_id=first.world_id, day_key=first_plan.day_key, role_id="alpha") is None
        assert first.plan_day(first_plan.day_key) == first_plan
        assert store.get_world_day_plan(world_id=second.world_id, day_key=second_plan.day_key, role_id="beta") is None
        assert second.plan_day(second_plan.day_key) == second_plan
        with store.transaction() as tx:
            rows = tx.execute("SELECT DISTINCT role_id FROM world_day_plan").fetchall()
        assert {row[0] for row in rows} == {"alpha", "beta"}


def test_first_role_mood_without_history_or_events_is_neutral(tmp_path):
    with MemoryStore(tmp_path / "mood.sqlite3", default_role_id="alpha").open() as store:
        store.save_role_mood_daily(role_id="beta", day_key="2026-11-12", mood=0.9, components={})
        mood = MoodEngine(store, role_id="alpha")
        projection = mood.role_daily_projection(day_key="2026-11-13", material=0)
        assert projection.mood == 0
        assert projection.drivers == ()
        assert store.get_role_mood_daily(role_id="alpha", day_key="2026-11-13") is None
        saved = mood.snapshot(scope_id="desktop", subject_entity_id="owner", day_key="2026-11-13", relationship=None, material=0)
        assert saved.role_mood == projection.mood


def test_expression_uses_one_provider_model_snapshot_and_rejects_late_binding(tmp_path):
    class Provider:
        def __init__(self, blocked=False):
            self.entered, self.release = threading.Event(), threading.Event()
            self.blocked, self.requests = blocked, []

        def complete(self, request):
            self.requests.append(request)
            self.entered.set()
            if self.blocked:
                assert self.release.wait(3)
            return "今天沿着海边走了一段，我觉得很平静。"

    with StellaRuntime(StellaConfig(data_dir=tmp_path / "core", role_id="shiroha")) as runtime:
        first, second = Provider(True), Provider()
        router = _SwitchableTextProvider(first, "first-model")
        worker = runtime.create_role_mood_expression_worker(router, model="ignored-stale-model",
            role_package=load_role_package("shiroha"), config=RoleMoodExpressionConfig(timeout_seconds=2))
        now = datetime(2026, 11, 13, 15, tzinfo=timezone.utc)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(worker.process_once, now=now)
            assert first.entered.wait(2)
            router.activate(second, "second-model", "second-provider")
            worker.invalidate()
            first.release.set()
            assert future.result(timeout=3)["discarded"] is True
        assert first.requests[0].model == "first-model"
        assert worker.process_once(now=now)["status"] == "ready"
        assert second.requests[0].model == "second-model"
        with runtime.store.transaction() as tx:
            rows = tx.execute("SELECT model,status FROM mood_role_expressions ORDER BY rowid").fetchall()
        assert [tuple(row) for row in rows] == [("first-model", "failed"), ("second-model", "ready")]
        asyncio.run(worker.stop())
