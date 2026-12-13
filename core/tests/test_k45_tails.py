"""Desktop K45: user-facing text written by Core carries no English labels and reads naturally."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from stella import closure
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore

SHANGHAI = timezone(timedelta(hours=8))  # no tzdata needed on Windows


def test_belief_history_keeps_only_the_earlier_stance(tmp_path):
    store = MemoryStore(tmp_path / "k45.sqlite3", default_role_id="role-a").open()
    try:
        pipeline = MemoryPipeline(store)
        args = {"scope_id": "scope-a", "observer_role_id": "role-a", "subject_entity_id": "entity-a",
                "confidence": 0.6, "evidence_ids": ["ev-1"]}
        first = pipeline.update_belief(stance="对方觉得我这边很暖和", **args)
        assert first.history_summary == ""
        second = pipeline.update_belief(stance="对方知道我这边其实很冷", **args)
        assert second.history_summary == "对方觉得我这边很暖和"
        assert "previous" not in second.history_summary.casefold()
    finally:
        store.close()


def test_closure_summary_has_a_space_after_the_time():
    now = datetime(2026, 12, 6, 9, 0, tzinfo=SHANGHAI)
    assert closure.summary("sleep", datetime(2026, 12, 6, 8, 5, tzinfo=SHANGHAI), now=now) == "今天 08:05 对方去睡了"
    assert closure.summary("busy", datetime(2026, 12, 3, 14, 0, tzinfo=SHANGHAI), now=now) == "12月3日 14:00 对方去忙了"
