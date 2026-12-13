"""Desktop K44: every episode, the oldest batch included, ends with a story or with its tries used up."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from types import SimpleNamespace

from stella.capabilities import CapabilityStatus
from stella.memory.consolidation import ConsolidationConfig, ConsolidationWorker
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.narrative import ConsolidationNarrativeGenerator
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore

MAX_ATTEMPTS = 3
QUIET = {"memory_extraction_enabled": False, "belief_extraction_enabled": False, "retention_enabled": False,
         "promotion_enabled": False, "embedding_index_enabled": False}


@pytest.fixture
def store(tmp_path):
    value = MemoryStore(tmp_path / "k44.sqlite3", default_role_id="role-a").open()
    yield value
    value.close()


class Provider:
    """Writes a story, except for excerpts containing 「坏」, which always fail."""

    def __init__(self, state="ready") -> None:
        self.calls = 0
        self.state = state

    def complete(self, request):
        self.calls += 1
        excerpt = json.loads(request.messages[1]["content"])["event_excerpt"]
        if "坏" in excerpt:
            raise RuntimeError("upstream failed")
        return f"那天她们聊到了{excerpt[:6]}，语气很轻。"

    def capability_status(self):
        return {"text_generation": CapabilityStatus("text_generation", self.state)}


def episode(store, index, *, kind):
    """Episodes shaped like the real copy: the oldest batch, old timeouts and pre-K37 ones."""
    metadata: dict = {}
    source, lifecycle = "stella.consolidation", Lifecycle.CONSOLIDATED
    if kind == "oldest":
        source, lifecycle = "consolidation", Lifecycle.ACTIVE  # no consolidation metadata at all
    elif kind == "timeout":
        metadata = {"consolidation": {"source_memory_ids": [f"e{index}"], "narrative_status": "unavailable",
                                      "narrative_reason": "deadline", "narrative_kind": "unavailable"}}
    elif kind == "generated":
        metadata = {"consolidation": {"narrative_status": "generated", "narrative": "早就写好的故事。",
                                      "narrative_kind": "llm_micro_story_v1"}}
    else:
        metadata = {"consolidation": {"source_memory_ids": [f"e{index}"]}}
    text = f"第{index}件事{'，坏掉了' if index % 11 == 0 else ''}；她说今天很冷"
    at = f"2026-11-{1 + index % 28:02d}T00:{index % 60:02d}:00Z"
    store.put(MemoryRecord(memory_id=f"ep-{index:03d}", scope_id="scope-a", content=text, layer=MemoryLayer.EPISODIC,
                           tier=MemoryTier.WARM, source=source, entity_ids=("entity-a",), role_id="role-a",
                           lifecycle=lifecycle, metadata=metadata, created_at=at, updated_at=at))


def worker_for(store, provider, *, backfill_only=True):
    return ConsolidationWorker(
        MemoryPipeline(store),
        config=ConsolidationConfig(min_age_seconds=0, narrative_backfill_per_pass=2,
                                   narrative_backfill_max_attempts=MAX_ATTEMPTS),
        narrative_generator=ConsolidationNarrativeGenerator(provider, model="m", timeout_seconds=2.0),
        backfill_only=backfill_only)


def test_the_oldest_batch_is_backfilled_from_its_own_text(store):
    episode(store, 1, kind="oldest")
    worker = worker_for(store, Provider())
    assert [item.memory_id for item in store.list_narrative_backfill(limit=5)] == ["ep-001"]
    assert worker.backfill_narratives()["generated"] == 1
    consolidation = store.get("ep-001").metadata["consolidation"]
    assert consolidation["narrative_status"] == "generated" and consolidation["narrative_backfill_attempts"] == 1
    assert store.list_narrative_backfill(limit=5) == []


def test_no_chat_model_spends_no_try(store):
    episode(store, 1, kind="oldest")
    provider = Provider(state="disabled")
    result = worker_for(store, provider).backfill_narratives()
    assert result["attempted"] == 0 and provider.calls == 0
    assert store.narrative_status_counts(role_id="role-a", max_attempts=MAX_ATTEMPTS) == {
        "pending": 1, "generated": 0, "failed": 0}


def test_65_episodes_all_end_generated_or_failed(store):
    kinds = ["oldest"] * 33 + ["timeout"] * 26 + ["old"] * 3 + ["generated"] * 3
    for index, kind in enumerate(kinds, start=1):
        episode(store, index, kind=kind)
    assert sum(store.narrative_status_counts(role_id="role-a", max_attempts=MAX_ATTEMPTS).values()) == 65
    worker = worker_for(store, Provider())
    for _ in range(200):  # 2 per pass; failing ones need 3 tries each
        worker.backfill_narratives()
        if store.narrative_status_counts(role_id="role-a", max_attempts=MAX_ATTEMPTS)["pending"] == 0:
            break
    counts = store.narrative_status_counts(role_id="role-a", max_attempts=MAX_ATTEMPTS)
    failing = sum(1 for index in range(1, 66) if index % 11 == 0 and kinds[index - 1] != "generated")
    assert counts == {"pending": 0, "generated": 65 - failing, "failed": failing}
    assert store.list_narrative_backfill(limit=100, max_attempts=MAX_ATTEMPTS) == []


def test_a_backfill_only_worker_never_consolidates_events(store):
    event = MemoryRecord(memory_id="ev-1", scope_id="scope-a", content="去看海", layer=MemoryLayer.EVENT,
                         tier=MemoryTier.HOT, source="user_message", entity_ids=("entity-a",), role_id="role-a",
                         created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    store.put(event)
    episode(store, 1, kind="oldest")
    worker = worker_for(store, Provider())

    async def run():
        await worker.start()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if store.get("ep-001").metadata.get("consolidation", {}).get("narrative_status") == "generated":
                break
        await worker.stop()
    worker.config = ConsolidationConfig(interval_seconds=0.01, min_age_seconds=0, narrative_backfill_per_pass=2)
    asyncio.run(run())
    assert store.get("ep-001").metadata["consolidation"]["narrative_status"] == "generated"
    assert store.get("ev-1").lifecycle is Lifecycle.ACTIVE  # not consolidated without the channel


def test_the_service_runs_the_backfill_without_consolidation(tmp_path):
    from stella.runtime import StellaConfig, StellaRuntime
    from stella.service import StellaService, StellaServiceConfig

    runtime = StellaRuntime(StellaConfig(data_dir=Path(tmp_path), role_id="shiroha", world_role_id="shiroha"))
    try:
        provider = Provider()
        poller = SimpleNamespace()
        off = StellaService(runtime, provider, object(), poller=poller, config=StellaServiceConfig(
            model="m", consolidation_enabled=False, **QUIET))
        assert off._narrative_backfill_worker is None
        on = StellaService(runtime, provider, object(), poller=poller, config=StellaServiceConfig(
            model="m", consolidation_enabled=False, narrative_backfill_enabled=True, **QUIET))
        assert on._narrative_backfill_worker is not None and on._narrative_backfill_worker.backfill_only
        assert on.narrative_backfill_running() == 0
        full = StellaService(runtime, provider, object(), poller=poller, config=StellaServiceConfig(
            model="m", narrative_backfill_enabled=True, **QUIET))
        assert full._narrative_backfill_worker is None  # consolidation already backfills
    finally:
        runtime.close()
