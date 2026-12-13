"""Desktop K47: 401/403 pause the backfill without spending tries; per-episode state; speed."""
from __future__ import annotations

import json

import pytest

from stella.capabilities import CapabilityStatus
from stella.memory.consolidation import ConsolidationConfig, ConsolidationWorker
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.narrative import ConsolidationNarrativeGenerator, narrative_state
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore

MAX_ATTEMPTS = 3


@pytest.fixture
def store(tmp_path):
    value = MemoryStore(tmp_path / "k47.sqlite3", default_role_id="role-a").open()
    yield value
    value.close()


class Provider:
    """Fails with ``error`` (a code such as llm_http_403) while it is set, then writes stories."""

    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        if self.error:
            raise RuntimeError(self.error)
        return "那天她们聊到了天气，语气很轻。" + json.loads(request.messages[1]["content"])["event_excerpt"][:2]

    def capability_status(self):
        return {"text_generation": CapabilityStatus("text_generation", "ready")}


def episode(store, index):
    at = f"2026-11-01T00:{index:02d}:00Z"
    store.put(MemoryRecord(memory_id=f"ep-{index}", scope_id="scope-a", content=f"第{index}件事；她说今天很冷",
                           layer=MemoryLayer.EPISODIC, tier=MemoryTier.WARM, source="stella.consolidation",
                           entity_ids=("entity-a",), role_id="role-a", lifecycle=Lifecycle.CONSOLIDATED,
                           metadata={"consolidation": {}}, created_at=at, updated_at=at))


def worker_for(store, provider, diagnostics):
    return ConsolidationWorker(
        MemoryPipeline(store),
        config=ConsolidationConfig(min_age_seconds=0, narrative_backfill_per_pass=2,
                                   narrative_backfill_max_attempts=MAX_ATTEMPTS,
                                   narrative_backfill_rate_limit_seconds=600),
        narrative_generator=ConsolidationNarrativeGenerator(provider, model="m", timeout_seconds=2.0),
        diagnostic_sink=lambda action, subject, detail: diagnostics.append((action, detail)),
        backfill_only=True)


@pytest.mark.parametrize("code", ["llm_http_401", "llm_http_403"])
def test_auth_refusals_pause_without_spending_tries(store, code):
    episode(store, 1)
    diagnostics: list = []
    provider = Provider(code)
    worker = worker_for(store, provider, diagnostics)
    times = ["2026-12-07T10:00:00Z", "2026-12-07T10:10:00Z", "2026-12-07T10:20:00Z"]
    for now in times:
        result = worker.backfill_narratives(now=now)
        assert result["paused"] == 1 and result["attempted"] == 1
        # Paused: a pass inside the pause does not call the provider.
        calls = provider.calls
        worker.backfill_narratives(now=now.replace(":00:00Z", ":05:00Z").replace(":10:00Z", ":15:00Z")
                                   .replace(":20:00Z", ":25:00Z"))
        assert provider.calls == calls
    consolidation = store.get("ep-1").metadata["consolidation"]
    assert "narrative_backfill_attempts" not in consolidation  # no try spent
    assert store.narrative_status_counts(role_id="role-a", max_attempts=MAX_ATTEMPTS)["pending"] == 1
    paused = [detail for action, detail in diagnostics if action == "memory_narrative_backfill_paused"]
    assert paused == [{"reason": code, "consecutive": 3, "retry_at": "2026-12-07T10:30:00Z"}]
    assert all(detail["status"] == "paused" for action, detail in diagnostics if action == "memory_narrative_backfill")

    provider.error = None
    assert worker.backfill_narratives(now="2026-12-07T10:31:00Z")["generated"] == 1
    assert store.get("ep-1").metadata["consolidation"]["narrative_backfill_attempts"] == 1


def test_the_paused_diagnostic_comes_once_per_streak(store):
    for index in range(1, 5):  # 2 are written when the streak ends, 2 stay for the next one
        episode(store, index)
    diagnostics: list = []
    provider = Provider("llm_http_403")
    worker = worker_for(store, provider, diagnostics)
    for minute in range(0, 60, 10):  # six refusals in a row
        worker.backfill_narratives(now=f"2026-12-07T11:{minute:02d}:00Z")
    assert sum(1 for action, _ in diagnostics if action == "memory_narrative_backfill_paused") == 1
    provider.error = None
    worker.backfill_narratives(now="2026-12-07T12:00:00Z")  # success ends the streak
    provider.error = "llm_http_403"
    for minute in range(10, 40, 10):
        worker.backfill_narratives(now=f"2026-12-07T12:{minute:02d}:00Z")
    assert sum(1 for action, _ in diagnostics if action == "memory_narrative_backfill_paused") == 2


def test_other_errors_still_spend_a_try(store):
    episode(store, 1)
    worker = worker_for(store, Provider("llm_http_500"), [])
    worker.backfill_narratives(now="2026-12-07T10:00:00Z")
    assert store.get("ep-1").metadata["consolidation"]["narrative_backfill_attempts"] == 1


def test_narrative_state_matches_the_counts():
    assert narrative_state({"narrative_status": "generated", "narrative_backfill_attempts": 5}, max_attempts=3) == "generated"
    assert narrative_state({"narrative_status": "timeout", "narrative_backfill_attempts": 3}, max_attempts=3) == "failed"
    assert narrative_state({"narrative_backfill_attempts": 2}, max_attempts=3) == "pending"
    assert narrative_state({}, max_attempts=3, running=True) == "running"
    assert narrative_state(None, max_attempts=3) == "pending"
    assert narrative_state({"narrative_backfill_attempts": "x"}, max_attempts=3) == "pending"


def test_running_id_is_set_only_while_writing(store):
    episode(store, 1)
    seen = []

    class Watching(Provider):
        def complete(self, request):
            seen.append(worker.backfill_running_id)
            return super().complete(request)
    worker = worker_for(store, Watching(), [])
    worker.backfill_narratives(now="2026-12-07T10:00:00Z")
    assert seen == ["ep-1"] and worker.backfill_running_id is None


def test_backfilled_since_counts_only_recent_backfilled_stories(store):
    for index in range(1, 5):
        episode(store, index)
    worker = worker_for(store, Provider(), [])
    worker.backfill_narratives(now="2026-12-07T09:00:00Z")  # ep-1, ep-2
    worker.backfill_narratives(now="2026-12-07T10:30:00Z")  # ep-3, ep-4
    assert store.narrative_backfilled_since(since="2026-12-07T10:00:00Z", role_id="role-a") == 2
    assert store.narrative_backfilled_since(since="2026-12-07T08:00:00Z") == 4
    assert store.narrative_backfilled_since(since="2026-12-07T10:00:00Z", role_id="role-b") == 0
