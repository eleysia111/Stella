"""K37 through the API: old turn events retired at startup; micro-story diagnostics are readable."""
from __future__ import annotations

import asyncio
import json
import sqlite3

from fastapi.testclient import TestClient

from app import person_scope
from app.api.v1.routes.diagnostics import safe_log
from app.data_import import stage_person_scope
from app.main import create_app
from app.sidecar_runtime import build_service
from stella import turn_event_migration
from test_wechat_channel import API_KEY, FRIEND, _KEY


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY})


def _log_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def _seed_turn_event(runtime, key="abc"):
    role = runtime.config.role_id
    runtime.pipeline.ingest_event("去看海", scope_id="wechatauto", entity_ids=(FRIEND,), role_id=role,
                                  source="user_message", event_id=f"m-{key}", idempotency_key=f"source-event:m-{key}")
    return runtime.pipeline.ingest_event("去看海", scope_id="wechatauto", entity_ids=(FRIEND,), role_id=role,
                                         source="user_message", event_id=f"turn:{key}",
                                         idempotency_key=f"source-event:turn:{key}")


def test_startup_retires_old_turn_events_once_with_a_backup(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        turn = _seed_turn_event(runtime)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            done = _log_items(app, "turn_events_migration_completed")
            assert done and done[-1]["detail"]["count"] == 1
        assert (data / person_scope.UPGRADE_BACKUP_DIR / turn_event_migration.BACKUP_NAME).is_file()
        kept = runtime.store.get(turn.memory_id)
        assert kept is not None and kept.metadata["consolidation_excluded"] == "k37_duplicate_turn"
        count = len(_log_items(app, "turn_events_migration_completed"))
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app):
            assert len(_log_items(app, "turn_events_migration_completed")) == count  # done: nothing again
    finally:
        runtime.close()


def test_a_failed_marking_stops_like_d24(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        _seed_turn_event(runtime)

        def broken(conn):
            raise RuntimeError("injected")
        monkeypatch.setattr(turn_event_migration, "mark", broken)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            assert state["state"] == "failed" and state["migration"] == turn_event_migration.VERSION
            assert client.get("/api/v1/memory?role_id=shiroha").status_code == 503
            failed = _log_items(app, "turn_events_migration_failed")
            assert failed and failed[-1]["detail"]["step"] == "transaction"
    finally:
        runtime.close()


def test_import_staging_marks_old_turn_events_like_the_startup_migration(tmp_path):
    data = tmp_path / "src"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        turn = _seed_turn_event(runtime)
        source = sqlite3.connect(str(runtime.store.path))
        staged, _mapping = stage_person_scope(source, {"wechatauto": "wechatauto"})
        metadata = json.loads(staged.execute("SELECT metadata_json FROM memories WHERE memory_id=?",
                                             (turn.memory_id,)).fetchone()[0])
        assert metadata["consolidation_excluded"] == "k37_duplicate_turn"
        staged.close()
        source.close()
    finally:
        runtime.close()


def test_micro_story_diagnostics_show_status_and_reason():
    row = {"audit_id": 1, "occurred_at": "2026-12-05T01:00:00Z", "action": "memory_episode_narrative",
           "detail": {"status": "timeout", "kind": "unavailable", "timeout_seconds": 30.0, "reason": "deadline",
                      "summary_memory_id": "episodic_x", "narrative": "不应出现"}}
    view = safe_log(row)
    assert view["action"] == "memory_episode_narrative"
    assert view["detail"] == {"status": "timeout", "kind": "unavailable", "timeout_seconds": 30.0, "reason": "deadline"}
    backfill = safe_log({"audit_id": 2, "occurred_at": "2026-12-05T01:00:00Z", "action": "memory_narrative_backfill",
                         "detail": {"status": "rate_limited", "reason": "llm_http_429", "attempts": 0,
                                    "retry_at": "2026-12-05T01:10:00Z"}})
    assert backfill["detail"] == {"status": "rate_limited", "reason": "llm_http_429", "attempts": 0,
                                  "retry_at": "2026-12-05T01:10:00Z"}
