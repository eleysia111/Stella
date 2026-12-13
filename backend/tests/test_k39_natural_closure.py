"""K39 (D26) through the API: settings, the relationship view's closure, migration, diagnostics.

Real API and Core, fake bridge and fake model only; temporary data directory."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import person_scope
from app.data_import import IMPORTED_TABLES
from app.main import create_app
from app.runtime_logs import _SAFE_EVENT_NAMES
from app.sidecar_runtime import build_service
from stella import closure_migration
from stella.history import ConversationMessage
from test_wechat_channel import API_KEY, PRIMARY, _KEY, _connect, env, inbound  # noqa: F401 (fixture)

SCOPE = "wechatauto"
EVENTS = ("reply_skipped_natural_end", "reply_closure_linger", "reply_closure_overridden",
          "closures_migration_completed", "closures_migration_failed")


def _log_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def _relationship(env, entity=PRIMARY):
    response = env.get(f"/contacts/{entity}/relationship", params={"scope_id": SCOPE, "role_id": "shiroha"})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_settings_have_the_three_closure_items_with_defaults_and_limits(env):
    env.configure()
    advanced = env.get("/channels/wechatauto/settings").json()["data"]["advanced"]
    assert advanced["natural_end_enabled"] is True
    assert advanced["natural_end_gap_hours"] == 6
    assert advanced["natural_end_busy_cooldown_hours"] == 3
    changed = env.patch("/channels/wechatauto/settings", json={"advanced": {
        "natural_end_enabled": False, "natural_end_gap_hours": 8, "natural_end_busy_cooldown_hours": 2}})
    assert changed.status_code == 200, changed.text
    advanced = changed.json()["data"]["advanced"]
    assert (advanced["natural_end_enabled"], advanced["natural_end_gap_hours"],
            advanced["natural_end_busy_cooldown_hours"]) == (False, 8, 2)
    for bad in ({"natural_end_gap_hours": 0.5}, {"natural_end_gap_hours": 25},
                {"natural_end_busy_cooldown_hours": 0}, {"natural_end_busy_cooldown_hours": 13}):
        assert env.patch("/channels/wechatauto/settings", json={"advanced": bad}).status_code == 422
    _connect(env)
    config = env.service.config
    assert (config.natural_end_enabled, config.natural_end_gap_hours,
            config.natural_end_busy_cooldown_hours) == (False, 8.0, 2.0)


def test_relationship_shows_closure_null_then_the_latest_record(env):
    env.configure()
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    env.inject(inbound("在吗", message_id="msg-k39-hello"))
    env.wait(lambda: len(adapter.sent) == 1)
    assert _relationship(env)["closure"] is None
    history = env.service.runtime.history
    history.save_closure(scope_id=SCOPE, conversation_id=PRIMARY, entity_id=PRIMARY, state="closed",
                         reason="goodnight", summary="今晚 23:40 双方道了晚安",
                         decided_at="2026-12-06T15:40:00+00:00", proactive_hold_until="2026-12-06T23:00:00+00:00")
    assert _relationship(env)["closure"] == {
        "state": "closed", "reason": "goodnight", "summary": "今晚 23:40 双方道了晚安",
        "decided_at": "2026-12-06T15:40:00+00:00", "proactive_hold_until": "2026-12-06T23:00:00+00:00"}


def test_a_goodnight_close_is_not_sent_and_is_logged_without_text(env):
    env.configure()
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    env.provider.complete = lambda request: "晚安，好梦[closure:close:goodnight]"
    env.inject(inbound("晚安", message_id="msg-k39-night"))
    env.wait(lambda: _log_items(env.app, "reply_skipped_natural_end"))
    assert adapter.sent == []
    item = _log_items(env.app, "reply_skipped_natural_end")[-1]
    assert item["detail"]["reason"] == "goodnight" and item["detail"]["decided_by"] == "model"
    assert "好梦" not in str(item)
    assert _relationship(env)["closure"]["state"] == "closed"


def test_a_question_overrides_the_close_and_is_answered(env):
    env.configure()
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    env.provider.complete = lambda request: "明天见，你几点起？[closure:close:goodnight]"
    env.inject(inbound("那明天几点出门呀？", message_id="msg-k39-question"))
    env.wait(lambda: len(adapter.sent) == 1)
    env.wait(lambda: _log_items(env.app, "reply_closure_overridden"))
    item = _log_items(env.app, "reply_closure_overridden")[-1]["detail"]
    assert (item["from"], item["to"], item["guard"]) == ("close", "continue", "G1")
    assert "[closure" not in str(adapter.sent)


def test_startup_creates_the_closures_table_once_with_a_backup(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        runtime.history.append(ConversationMessage(
            message_id="m-k39-seed", scope_id=SCOPE, conversation_id=PRIMARY, entity_id=PRIMARY, role="user",
            text="在吗", occurred_at=datetime.now(timezone.utc).isoformat()))
        conn = runtime.store._ensure_open()
        conn.execute("DELETE FROM role_scope_contract_migrations WHERE version=?", (closure_migration.VERSION,))
        conn.commit()
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            assert _log_items(app, "closures_migration_completed")
        assert (data / person_scope.UPGRADE_BACKUP_DIR / closure_migration.BACKUP_NAME).is_file()
        assert closure_migration.ready(runtime.store)
    finally:
        runtime.close()


def test_a_failed_closures_migration_stops_like_d24(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        def broken(store, *, backup_dir=None, dry_run=False):
            raise RuntimeError("injected")
        monkeypatch.setattr(closure_migration, "migrate", broken)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            assert state["state"] == "failed" and state["migration"] == closure_migration.VERSION
            assert client.get("/api/v1/memory?role_id=shiroha").status_code == 503
            failed = _log_items(app, "closures_migration_failed")
            assert failed and failed[-1]["detail"]["step"] == "transaction"
    finally:
        runtime.close()


@pytest.mark.parametrize("event", EVENTS)
def test_new_events_are_safe_log_names(event):
    assert event in _SAFE_EVENT_NAMES


def test_data_import_carries_closure_records():
    assert "conversation_closures" in IMPORTED_TABLES


def test_closure_audit_details_survive_the_diagnostics_filter():
    from app.api.v1.routes.diagnostics import safe_log
    item = safe_log({"audit_id": 1, "occurred_at": "2026-12-06T00:00:00Z", "action": "reply_closure_overridden",
                     "detail": {"from": "close", "to": "continue", "guard": "G1", "text": "晚安呀"}})
    assert item["action"] == "reply_closure_overridden"
    assert item["detail"] == {"from": "close", "to": "continue", "guard": "G1"}
    skipped = safe_log({"audit_id": 2, "occurred_at": "2026-12-06T00:00:00Z", "action": "reply_skipped_natural_end",
                        "detail": {"reason": "goodnight", "decided_by": "model"}})
    assert skipped["detail"] == {"reason": "goodnight", "decided_by": "model"}
