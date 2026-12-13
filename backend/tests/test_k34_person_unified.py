"""K34 / D24 §10: one person scope through the real API and Core; fake bridge and fake upstream only."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app import person_scope
from app.main import create_app
from app.sidecar_runtime import build_service
from stella import person_migration
from stella.person_migration import BACKUP_NAME
from test_wechat_channel import (  # noqa: F401 (fixture)
    API_KEY, FRIEND, ROOM, _KEY, _activate_provider, _connect, env, inbound)

PRIVATE, GROUP = "wechatauto-private", "wechatauto-group"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _seed_split_scopes(runtime):
    """Data as v1.1.7 left it: one private and one group memory, bound under the two old scopes."""
    role = runtime.config.role_id
    runtime.pipeline.ingest_event("朋友喜欢喝乌龙茶", scope_id=PRIVATE, entity_ids=(FRIEND,), role_id=role)
    runtime.pipeline.ingest_event("群里约了周末爬山", scope_id=GROUP, entity_ids=(ROOM,), role_id=role)
    with runtime.store.transaction() as tx:
        for scope in ("desktop", PRIVATE, GROUP):
            tx.execute("INSERT OR IGNORE INTO role_scope_bindings(role_id, scope_id, bound_at) VALUES(?,?,?)",
                       (role, scope, _now()))


def _scopes(runtime, table):
    with sqlite3.connect(str(runtime.store.path)) as conn:
        return sorted({row[0] for row in conn.execute(f"SELECT scope_id FROM {table}")})


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY})


def _log_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def test_failed_upgrade_stops_role_data_and_channels_then_the_next_start_migrates(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    runtime = service.runtime
    try:
        _seed_split_scopes(runtime)

        def broken(conn):
            raise RuntimeError("injected")
        monkeypatch.setattr(person_migration, "_consolidated_origins", broken)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            assert state["state"] == "failed" and state["migration"] == "d24-person-unified"
            assert state["error_type"] == "RuntimeError" and state["failed_at"]
            for method, path in (("get", "/roles/shiroha/world-state"),
                                 ("get", "/memory?role_id=shiroha"),
                                 ("get", "/contacts/list?role_id=shiroha&scope_id=wechatauto-private"),
                                 ("post", "/channels/wechatauto/restart"),
                                 ("post", "/roles/shiroha/activate")):
                response = getattr(client, method)("/api/v1" + path)
                assert response.status_code == 503, (path, response.text)
                error = response.json()["error"]
                assert error["code"] == "SERVICE_UNAVAILABLE", path
                assert error["details"]["reason_code"] == "DATA_UPGRADE_FAILED", path
            # Settings, diagnostics and system state stay usable for exporting diagnostics.
            assert client.get("/api/v1/channels/wechatauto/settings").status_code == 200
            assert client.get("/api/v1/channels/wechatauto/status").json()["data"]["status"] != "connected"
            failed = _log_items(app, "d24_migration_failed")
            assert failed and failed[-1]["level"] == "error"
            assert failed[-1]["detail"]["error_type"] == "RuntimeError" and failed[-1]["detail"]["step"] == "transaction"
            assert "injected" not in str(app.state.runtime_log_buffer.snapshot())
        # Rolled back: the old scopes and bindings are untouched, the migration is not recorded.
        assert _scopes(runtime, "memories") == [GROUP, PRIVATE]
        assert "desktop" in _scopes(runtime, "role_scope_bindings")

        monkeypatch.undo()
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            assert _log_items(app, "d24_migration_completed")
            assert (data / person_scope.UPGRADE_BACKUP_DIR / BACKUP_NAME).is_file()
            assert _scopes(runtime, "memories") == ["wechatauto"]
            assert _scopes(runtime, "role_scope_bindings") == ["wechatauto"]
            contexts = client.get("/api/v1/roles/contexts").json()["data"]
            items = contexts["items"] if isinstance(contexts, dict) else contexts
            assert [item["scope_ids"] for item in items if item["role_id"] == "shiroha"] == [["wechatauto"]]
            # D24 §7.4: origins as labels; never a raw group ID or wxid.
            person_scope.ORIGIN_LABELS.clear()
            listed = client.get("/api/v1/memory", params={"role_id": "shiroha", "pageSize": 100})
            assert listed.status_code == 200, listed.text
            body = listed.json()["data"]
            memories = body["items"] if isinstance(body, dict) else body
            origins = {item["content"] if "content" in item else item.get("title"): item["origins"] for item in memories}
            assert [{"conversation_kind": "private", "label": "私聊"}] in origins.values()
            assert [{"conversation_kind": "group", "label": "一个群"}] in origins.values()
            assert ROOM not in str(list(origins.values())) and FRIEND not in str(list(origins.values()))
            assert all("origins" not in (item.get("metadata") or {}) for item in memories)
            # A second start finds the migration done and does nothing.
            completed = len(_log_items(app, "d24_migration_completed"))  # the buffer is shared per process
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            assert len(_log_items(app, "d24_migration_completed")) == completed
    finally:
        runtime.close()


def test_scope_may_be_omitted_and_old_values_read_as_wechatauto(env):
    person_scope._aliases_seen.clear()
    baseline = len(_log_items(env.app, "role_scope_alias_used"))  # the buffer may hold earlier tests' lines
    plain = env.get("/roles/shiroha/world-state")
    assert plain.status_code == 200, plain.text
    for alias in ("desktop", PRIVATE, GROUP, "wechatauto"):
        response = env.get(f"/roles/shiroha/scope/{alias}/world-state")
        assert response.status_code == 200, (alias, response.text)
    for path in ("companion-mood", "companion-bonding"):
        assert env.get(f"/roles/shiroha/{path}").status_code in {200, 404}, path
    omitted = env.get("/memory", params={"role_id": "shiroha"})
    aliased = env.get("/memory", params={"role_id": "shiroha", "scope_id": PRIVATE})
    assert omitted.status_code == aliased.status_code == 200
    assert omitted.json()["data"] == aliased.json()["data"]
    created = env.post("/memory", params={"role_id": "shiroha"}, json={"title": "t", "content": "朋友周五要考试"})
    assert created.status_code == 201, created.text
    assert created.json()["data"]["scope_id"] == "wechatauto"
    # Logged once per old value, with the value only.
    used = _log_items(env.app, "role_scope_alias_used")[baseline:]
    assert sorted(item["detail"]["scope_alias"] for item in used) == sorted(["desktop", PRIVATE, GROUP])
    # Anything else is still unbound.
    other = env.get("/memory", params={"role_id": "shiroha", "scope_id": "elsewhere"})
    assert other.status_code in {403, 404, 409, 422} and "ROLE_SCOPE_UNBOUND" in other.text


def test_private_reply_carries_what_the_person_said_in_a_group(env):
    requests = []
    original = env.provider.complete

    def complete(request):
        requests.append(request)
        return original(request)
    env.provider.complete = complete
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    # Not addressed to her: no reply, but kept in history under the speaker.
    env.inject(inbound("我下周去杭州出差", conversation=ROOM, sender=FRIEND, kind="group", message_id="g-1"))
    runtime = env.service.runtime
    env.wait(lambda: any("杭州" in str(row) for row in runtime.history.group_remarks(
        scope_id="wechatauto", sender_id=FRIEND, since="1970-01-01T00:00:00+00:00", limit=20,
        role_id=runtime.config.role_id)))
    assert adapter.sent == []
    env.inject(inbound("我刚在群里说了什么", conversation=FRIEND, message_id="p-1"))
    env.wait(lambda: len(adapter.sent) == 1)
    assert adapter.sent[0][1] == FRIEND
    replies = [str(item) for item in requests if "extraction" not in str(getattr(item, "purpose", ""))]
    assert replies and "我刚在群里说了什么" in replies[-1]
    assert "我下周去杭州出差" in replies[-1] and "测试群" in replies[-1]


def test_contacts_list_people_and_groups_apart(env):
    runtime = env.service.runtime
    role = runtime.config.role_id
    runtime.pipeline.ingest_event("群里约了周末爬山", scope_id="wechatauto", entity_ids=(ROOM,), role_id=role)
    runtime.pipeline.ingest_event("朋友喜欢喝乌龙茶", scope_id="wechatauto", entity_ids=(FRIEND,), role_id=role)
    listed = env.get("/contacts/list", params={"role_id": "shiroha"})
    assert listed.status_code == 200, listed.text
    body = listed.json()["data"]
    kinds = {item["entity_id"]: item["kind"] for item in body["contacts"]}
    assert kinds.get(ROOM) == "group" and kinds.get(FRIEND) == "person"
