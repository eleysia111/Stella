"""K49 (D27) through the API: migration, settings reader, final URL, import, log filters.

Real API and Core, fake HTTP and fake model only; temporary data directory. Addresses are made up."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import data_import, person_scope, surfing
from app.api.v1.routes.diagnostics import safe_log
from app.main import create_app
from app.runtime_logs import _SAFE_EVENT_NAMES, RuntimeLogBuffer
from app.sidecar_runtime import build_service
from stella.history import ConversationMessage
from stella.surfing import migration as thought_pool_migration
from test_k48_link_fetch import PUBLIC, html, page, reader
from test_wechat_channel import API_KEY, _KEY

EVENTS = ("thought_pool_migration_completed", "thought_pool_migration_failed", "thought_pool_added",
          "thought_generation_failed", "thought_shared", "thought_pool_expired", "thought_url_cleaned",
          "thought_url_unresolved", "surfing_settings_read_failed", "surfing_read_links_failed",
          "thought_pool_expire_failed", "proactive_delivery_hook_failed")


def _log_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def _seed(runtime):
    from datetime import datetime, timezone
    runtime.history.append(ConversationMessage(
        message_id="m-k49-seed", scope_id="wechatauto", conversation_id="wxid_a", entity_id="wxid_a", role="user",
        text="在吗", occurred_at=datetime.now(timezone.utc).isoformat()))
    conn = runtime.store._ensure_open()
    conn.execute("DROP TABLE IF EXISTS thought_pool")
    conn.execute("DELETE FROM role_scope_contract_migrations WHERE version=?", (thought_pool_migration.VERSION,))
    conn.commit()


def test_startup_creates_the_thought_pool_once_with_a_backup(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        _seed(runtime)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            assert _log_items(app, "thought_pool_migration_completed")
        assert (data / person_scope.UPGRADE_BACKUP_DIR / thought_pool_migration.BACKUP_NAME).is_file()
        assert thought_pool_migration.ready(runtime.store)
    finally:
        runtime.close()


def test_a_failed_thought_pool_migration_stops_like_d24(tmp_path, monkeypatch):
    from stella.person_migration import MigrationError
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        _seed(runtime)

        def broken(store, *, backup_dir=None, dry_run=False):
            raise MigrationError("backup_failed")
        monkeypatch.setattr(thought_pool_migration, "migrate", broken)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            assert state["state"] == "failed" and state["migration"] == thought_pool_migration.VERSION
            assert client.get("/api/v1/memory?role_id=shiroha").status_code == 503
            failed = _log_items(app, "thought_pool_migration_failed")
            assert failed and failed[-1]["detail"]["step"] == "backup_failed"
    finally:
        runtime.close()


def test_the_thought_pool_is_never_imported():
    assert "thought_pool" in data_import.NOT_IMPORTED
    assert "thought_pool" not in data_import.IMPORTED_TABLES


class Desktop:
    def __init__(self, value=None, error=None):
        self.value, self.error, self.calls = value, error, []

    def get(self, kind, scope, item_id, *, role_id):
        self.calls.append((kind, scope, item_id, role_id))
        if self.error is not None:
            raise self.error
        return self.value


def test_settings_default_to_off_and_bad_values_fall_back():
    # K50 adds the stored Bilibili part (D27 §6.2); it is off by default too.
    bilibili = {"enabled": False, "zones": [], "up_uids": [], "daily_read_limit": 5, "watch_frames": True,
                "native_video": False, "native_video_daily_limit": 3, "watch": dict(surfing.WATCH_DEFAULTS)}
    assert surfing.load(Desktop(error=HTTPException(404)), "shiroha") == {
        "enabled": False, "daily_share_limit": 2, "sources": {"user_shared": {"enabled": True}, "bilibili": bilibili}}
    desktop = Desktop({"enabled": True, "daily_share_limit": 0, "sources": {"user_shared": {"enabled": False}}})
    assert surfing.load(desktop, "shiroha") == {
        "enabled": True, "daily_share_limit": 0, "sources": {"user_shared": {"enabled": False}, "bilibili": bilibili}}
    assert desktop.calls == [("surfing", "desktop", "surfing:shiroha", "shiroha")]
    for bad in ({"enabled": "yes"}, {"daily_share_limit": 6}, {"daily_share_limit": True}, {"sources": []}, []):
        normalized = surfing.normalize(bad)
        assert normalized["enabled"] is False or bad == {"daily_share_limit": 6}
        assert normalized["daily_share_limit"] == 2
    with pytest.raises(HTTPException):
        surfing.load(Desktop(error=HTTPException(500)), "shiroha")


def test_the_settings_provider_never_raises_and_logs_only_the_error_type(caplog):
    class App:
        class state:
            desktop = Desktop(error=RuntimeError("boom secret"))
    with caplog.at_level(logging.WARNING, logger="stella_desktop_api"):
        assert surfing.make_settings_provider(App)("shiroha")["enabled"] is False
    assert "surfing_settings_read_failed" in caplog.text and "secret" not in caplog.text


def test_the_settings_reach_the_full_service():
    from app import channel_host, wechat_channel
    assert "surfing_settings" in inspect.signature(channel_host.build_full_service).parameters
    assert "service.set_surfing_settings(surfing_settings)" in inspect.getsource(channel_host.build_full_service)
    assert "make_settings_provider(self.app)" in inspect.getsource(wechat_channel)


def test_the_reader_reports_where_a_short_link_landed_but_never_caches_it(tmp_path):
    routes = {("b23.example.test", "/abc"): httpx.Response(302, headers={"location": "https://www.example.test/v/1?s=x"}),
              ("www.example.test", "/v/1"): html(page("视频标题", "<p>简介</p>"))}
    read, _server = reader(tmp_path, routes, {"b23.example.test": PUBLIC, "www.example.test": PUBLIC})
    first = read("https://b23.example.test/abc#frag")
    assert first["final_url"] == "https://www.example.test/v/1?s=x"
    (cached,) = (tmp_path / "links").iterdir()
    assert set(json.loads(cached.read_text(encoding="utf-8"))) == {"status", "title", "text", "fetched_at"}
    assert "final_url" not in read("https://b23.example.test/abc#frag")  # a cache hit carries no address
    failed, _ = reader(tmp_path / "x", {("b23.example.test", "/abc"): html("", status=404)}, {"b23.example.test": PUBLIC})
    assert "final_url" not in failed("https://b23.example.test/abc")


@pytest.mark.parametrize("event", EVENTS)
def test_new_events_are_safe_log_names(event):
    assert event in _SAFE_EVENT_NAMES


def test_runtime_log_keeps_codes_hosts_and_counts_only():
    buffer = RuntimeLogBuffer()
    for event, fields, leak in (
            ("thought_url_cleaned", {"role_id": "shiroha", "host": "www.bilibili.com", "rule": "allowlist",
                                     "removed_params": 3, "kept_params": 1},
             {"url": "https://www.bilibili.com/video/BV0000000000/"}),
            ("thought_url_unresolved", {"host": "b23.tv", "status": "short_link"}, {"title": "猫"}),
            ("thought_shared", {"source": "user_shared", "via": "asked"}, {"entity_id": "wxid_secret"})):
        # Exactly how Core's ``Surfing._record`` logs; ``leak`` stands for a field Core must never add.
        record = logging.LogRecord("stella.surfing", logging.INFO, __file__, 1, event + " %s",
                                   (" ".join(f"{k}={v}" for k, v in fields.items()),), None)
        record.__dict__.update({**fields, **leak})
        buffer.append_record(record)
    items = buffer.snapshot()
    assert [item["message"] for item in items] == ["thought_url_cleaned", "thought_url_unresolved", "thought_shared"]
    assert items[0]["detail"] == {"role_id": "shiroha", "host": "www.bilibili.com", "rule": "allowlist",
                                  "removed_params": 3, "kept_params": 1}
    assert items[1]["detail"] == {"host": "b23.tv", "status": "short_link"}
    assert items[2]["detail"] == {"source": "user_shared", "via": "asked"}


def test_audit_details_keep_codes_and_drop_addresses_titles_and_people():
    item = safe_log({"audit_id": 1, "occurred_at": "2026-12-10T00:00:00Z", "action": "thought_url_cleaned",
                     "detail": {"role_id": "shiroha", "host": "www.bilibili.com", "rule": "denylist",
                                "removed_params": 2, "kept_params": 0, "url": "https://example.test/?a=1"}})
    assert item["detail"] == {"role_id": "shiroha", "host": "www.bilibili.com", "rule": "denylist",
                              "removed_params": 2, "kept_params": 0}
    item = safe_log({"audit_id": 2, "occurred_at": "2026-12-10T00:00:00Z", "action": "thought_shared",
                     "detail": {"role_id": "shiroha", "source": "bilibili", "via": "proactive", "title": "猫",
                                "entity_id": "wxid_secret"}})
    assert item["detail"] == {"role_id": "shiroha", "source": "bilibili", "via": "proactive"}
    item = safe_log({"audit_id": 3, "occurred_at": "2026-12-10T00:00:00Z", "action": "thought_url_unresolved",
                     "detail": {"host": "Example.test/path", "status": "short_link"}})
    assert item["detail"] == {"status": "short_link"}
