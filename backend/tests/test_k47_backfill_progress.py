"""K47 through the API: every episode carries its micro-story state; progress has a speed.

Real API and Core on a temporary data directory; no model, no channel."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.api.v1.routes.diagnostics import safe_log
from app.main import create_app
from app.sidecar_runtime import build_service
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from test_wechat_channel import API_KEY, _KEY

ROLE = "shiroha"


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY})


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _episode(runtime, key, consolidation, minute):
    at = f"2026-12-07T01:{minute:02d}:00Z"
    runtime.store.put(MemoryRecord(
        memory_id=f"ep-{key}", scope_id="wechatauto", role_id=ROLE, layer=MemoryLayer.EPISODIC,
        content=f"{key} 那天很冷", tier=MemoryTier.WARM, source="stella.consolidation", entity_ids=("friend",),
        lifecycle=Lifecycle.CONSOLIDATED, metadata={"consolidation": consolidation}, created_at=at, updated_at=at))


def test_episodes_carry_the_state_and_the_status_route_has_a_speed(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    now = datetime.now(timezone.utc)
    story = {"narrative_status": "generated", "narrative": "那天她说冷。", "narrative_kind": "llm_micro_story_v1"}
    try:
        _episode(runtime, "recent", {**story, "narrative_backfilled_at": _iso(now - timedelta(minutes=5))}, 1)
        _episode(runtime, "older", {**story, "narrative_backfilled_at": _iso(now - timedelta(hours=3))}, 2)
        _episode(runtime, "chat-time", dict(story), 3)  # written at consolidation, not by the backfill
        _episode(runtime, "failed", {"narrative_status": "timeout", "narrative_backfill_attempts": 3}, 4)
        _episode(runtime, "waiting", {"narrative_status": "unavailable", "narrative_backfill_attempts": 1}, 5)
        _episode(runtime, "writing", {}, 6)
        service.narrative_backfill_running_ids = lambda: frozenset({"ep-writing"})
        service.narrative_backfill_running = lambda: 1
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            items = client.get("/api/v1/memory/episodes", params={"scope_id": "wechatauto", "role_id": ROLE,
                                                                  "limit": 20}).json()["data"]["items"]
            states = {item["id"]: item["narrative_status"] for item in items}
            assert states == {"ep-recent": "generated", "ep-older": "generated", "ep-chat-time": "generated",
                              "ep-failed": "failed", "ep-waiting": "pending", "ep-writing": "running"}
            status = client.get("/api/v1/memory/episodes/narrative-status", params={"role_id": ROLE}).json()["data"]
            assert status == {"pending": 2, "generated": 3, "failed": 1, "running": 1, "rate_per_hour": 1}
            # The list agrees with the counts (running is part of pending).
            assert sum(1 for value in states.values() if value in ("pending", "running")) == status["pending"]
    finally:
        asyncio.run(service.stop())
        runtime.close()


def test_a_broken_running_reader_only_drops_the_hint(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        _episode(runtime, "writing", {}, 1)

        def broken():
            raise RuntimeError("reader failed")
        service.narrative_backfill_running_ids = broken
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            items = client.get("/api/v1/memory/episodes", params={"scope_id": "wechatauto", "role_id": ROLE}).json()
            assert [item["narrative_status"] for item in items["data"]["items"]] == ["pending"]
    finally:
        asyncio.run(service.stop())
        runtime.close()


def test_the_paused_diagnostic_passes_the_log_allowlist():
    row = {"audit_id": 1, "occurred_at": "2026-12-07T02:00:00Z", "action": "memory_narrative_backfill_paused",
           "detail": {"reason": "llm_http_403", "consecutive": 3, "retry_at": "2026-12-07T02:10:00Z",
                      "api_key": "sk-should-not-pass"}}
    view = safe_log(row)
    assert view["action"] == "memory_narrative_backfill_paused"
    assert view["detail"] == {"reason": "llm_http_403", "consecutive": 3, "retry_at": "2026-12-07T02:10:00Z"}
    paused = safe_log({**row, "action": "memory_narrative_backfill",
                       "detail": {"status": "paused", "reason": "llm_http_401", "attempts": 0}})
    assert paused["detail"] == {"status": "paused", "reason": "llm_http_401", "attempts": 0}
