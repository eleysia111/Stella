"""K44 through the API: the backfill runs without the channel and its progress is readable.

Real API and Core on a temporary data directory; the chat model is a fake that never leaves
the process; no channel."""
from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from app.api.v1.routes.memory import NARRATIVE_BACKFILL_MAX_ATTEMPTS
from app.main import create_app
from app.sidecar_runtime import build_service
from stella.capabilities import CapabilityStatus
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.narrative import ConsolidationNarrativeGenerator
from test_wechat_channel import API_KEY, _KEY

ROLE = "shiroha"


class FakeModel:
    """Writes a story, except for excerpts with 「坏」, which always fail."""

    def complete(self, request):
        excerpt = json.loads(request.messages[1]["content"])["event_excerpt"]
        if "坏" in excerpt:
            raise RuntimeError("upstream failed")
        return f"那天聊到了{excerpt[:4]}。"

    def capability_status(self):
        return {"text_generation": CapabilityStatus("text_generation", "ready")}


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY})


def _episodes(runtime):
    """65 episodes shaped like the real copy: 33 of the oldest batch (no metadata), 26 old
    timeouts, 3 never tried, 3 already generated; every 11th one cannot be written."""
    kinds = ["oldest"] * 33 + ["timeout"] * 26 + ["old"] * 3 + ["generated"] * 3
    for index, kind in enumerate(kinds, start=1):
        source, lifecycle, metadata = "stella.consolidation", Lifecycle.CONSOLIDATED, {}
        if kind == "oldest":
            source, lifecycle = "consolidation", Lifecycle.ACTIVE
        elif kind == "timeout":
            metadata = {"consolidation": {"narrative_status": "unavailable", "narrative_reason": "deadline"}}
        elif kind == "generated":
            metadata = {"consolidation": {"narrative_status": "generated", "narrative": "写好了。",
                                          "narrative_kind": "llm_micro_story_v1"}}
        else:
            metadata = {"consolidation": {}}
        at = f"2026-11-{1 + index % 28:02d}T00:{index % 60:02d}:00Z"
        runtime.store.put(MemoryRecord(
            memory_id=f"ep-{index:03d}", scope_id="wechatauto", role_id=ROLE, layer=MemoryLayer.EPISODIC,
            content=f"第{index}件事{'，坏掉了' if index % 11 == 0 else ''}", tier=MemoryTier.WARM, source=source,
            entity_ids=("friend",), lifecycle=lifecycle, metadata=metadata, created_at=at, updated_at=at))
    return sum(1 for index, kind in enumerate(kinds, start=1) if index % 11 == 0 and kind != "generated")


def test_local_service_has_a_backfill_worker_without_the_channel(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    try:
        worker = service._narrative_backfill_worker
        assert worker is not None and worker.backfill_only
    finally:
        service.runtime.close()


def test_65_episodes_end_generated_or_failed_and_the_status_route_follows(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        failing = _episodes(runtime)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            def status():
                response = client.get("/api/v1/memory/episodes/narrative-status", params={"role_id": ROLE})
                assert response.status_code == 200, response.text
                return response.json()["data"]
            assert status() == {"pending": 62, "generated": 3, "failed": 0, "running": 0, "rate_per_hour": 0}

            worker = service._narrative_backfill_worker
            worker.narrative_generator = ConsolidationNarrativeGenerator(FakeModel(), model="fake", timeout_seconds=2.0)
            assert worker.config.narrative_backfill_max_attempts == NARRATIVE_BACKFILL_MAX_ATTEMPTS
            for _ in range(300):
                worker.backfill_narratives()
                if status()["pending"] == 0:
                    break
            # K47: the 3 stories written before do not count as this hour's backfill.
            assert status() == {"pending": 0, "generated": 65 - failing, "failed": failing, "running": 0,
                                "rate_per_hour": 62 - failing}

            assert client.get("/api/v1/memory/episodes/narrative-status").status_code == 422
            other = client.get("/api/v1/memory/episodes/narrative-status", params={"role_id": "nobody"})
            assert other.status_code in (403, 404)
    finally:
        asyncio.run(service.stop())
        runtime.close()
