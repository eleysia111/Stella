"""K4 / N8: wechatauto channel through the real API and Core with a fake bridge only.

No real WeChat, no network: the bridge is replaced through ``app.state.wechat_bridge``
and every data directory is a temporary one.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.channel_host import DesktopFullService
from app.main import create_app
from app.sidecar_runtime import DesktopLocalService, build_service
from app.wechat_channel import LOCAL_CAPABILITIES, RISK_TEXT_VERSION, ChannelError, RealWeChatBridge
from stella.capabilities import CapabilityStatus
from stella.media import NormalizedInbound

API_KEY = "wechat-channel-" + "k" * 40
PRIMARY, FRIEND, STRANGER, ROOM = "wxid_primary0001", "wxid_friend0002", "wxid_stranger03", "1234567@chatroom"
NICK = "测试小号"
SH = timezone(timedelta(hours=8))


class SendOutcomeUnknownError(RuntimeError):
    """Same class name as the bridge's: Core reports it by type name."""


class UnsupportedCapabilityError(RuntimeError):
    """Same class name as the bridge's: refused before anything reached WeChat (N8 D3)."""


class FakeAdapter:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.unconfirmed = False
        self.delay = 0.0
        self.refuse = 0  # the next N sends are refused before reaching WeChat

    def normalize_sync_event(self, payload, *, scope_prefix):
        return tuple(payload["inbounds"])

    def send_text(self, scope_id, entity_id, text):
        if self.delay:
            time.sleep(self.delay)
        if self.unconfirmed:
            raise SendOutcomeUnknownError("send_outcome_unknown_response")
        if self.refuse:
            self.refuse -= 1
            raise UnsupportedCapabilityError("sender_text_method_missing")
        self.sent.append((scope_id, entity_id, text))
        return "wechatauto-send:" + uuid4().hex

    def send_sticker(self, *args, **kwargs):
        raise RuntimeError("sticker_unsupported")

    def capability_status(self):
        return {name: CapabilityStatus(name, "ready") for name in ("normalize", "send_text")}


class FakeListener:
    task_name = "stella-wechatauto-listener"

    def __init__(self, fail_start: bool = False) -> None:
        self.fail_start = fail_start
        self.on_event = None
        self.ready = asyncio.Event()
        self.runs = 0
        self.stopped = 0

    def capability_status(self):
        return {name: CapabilityStatus(name, "ready") for name in ("receive", "reconnect", "stop")}

    async def run_forever(self, on_event, *, stop_event):
        self.runs += 1
        if self.fail_start:
            raise RuntimeError("listener_boom")
        self.on_event = on_event
        self.ready.set()
        await stop_event.wait()

    async def wait_until_ready(self, *, timeout_seconds: float = 20.0):
        for _ in range(int(timeout_seconds / 0.01)):
            if self.ready.is_set():
                return
            if self.fail_start and self.runs:
                raise RuntimeError("wechatauto_listener_start_failed")
            await asyncio.sleep(0.01)
        raise RuntimeError("wechatauto_listener_start_timeout")

    async def stop(self):
        self.stopped += 1


class FakeBridge:
    revision = "eb502a43d9b2362d30434220b188274619ce7880"

    def __init__(self) -> None:
        self.mode = "ok"
        self.accounts = [{"account": "wxid_self_account_ab12", "wxid": "wxid_self_account", "nickname": NICK}]
        self.created: list[dict] = []
        self.components: list[SimpleNamespace] = []
        self.fail_listener = False
        self.gate: threading.Event | None = None
        self.removed: list[str] = []
        # K36: the accounts the fake WeChat window is logged in to (None: unreadable).
        self.logged_in: frozenset[str] | None = frozenset({"wxid_self_account"})
        self.login_reads = 0

    def logged_in_wxids(self):
        self.login_reads += 1
        return self.logged_in

    def remove_account_state(self, account):
        self.removed.append(account)

    def discover(self):
        if self.mode != "ok":
            raise ChannelError(self.mode, step="discover", retryable=self.mode == "WECHAT_NOT_RUNNING",
                               client_version="4.0.0.1" if self.mode == "WECHAT_VERSION_UNSUPPORTED" else None)
        return {"client_version": "4.1.15.55", "logged_in": True, "accounts": list(self.accounts),
                "uia_available": True, "database_key_available": True}

    def list_conversations(self, account):
        return [{"id": PRIMARY, "kind": "private", "name": "我自己", "last_active_at": None},
                {"id": FRIEND, "kind": "private", "name": "朋友", "last_active_at": None},
                {"id": ROOM, "kind": "group", "name": "测试群", "last_active_at": None}]

    def create_components(self, *, account, sessions, interval_seconds, client_version):
        if self.gate is not None:
            assert self.gate.wait(5)
        self.created.append({"account": account, "sessions": sessions})
        closed = []
        components = SimpleNamespace(adapter=FakeAdapter(), listener=FakeListener(self.fail_listener),
                                     account_nickname=NICK, closed=closed, close=lambda: closed.append(True))
        self.components.append(components)
        return components


class FakeProvider:
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        return "你好"

    def capability_status(self):
        return {"text_generation": CapabilityStatus("text_generation", "ready")}


def inbound(text, *, conversation=PRIMARY, sender=None, message_id=None, kind="private"):
    sender = sender or (conversation if kind == "private" else FRIEND)
    return NormalizedInbound(
        message_id=message_id or "msg-" + uuid4().hex[:12], scope_id=f"wechatauto-{kind}",
        entity_id=conversation, text=text, received_at=datetime.now(timezone.utc).isoformat(),
        sender_id=sender, conversation_kind=kind, metadata={"conversation_id": conversation})


class Env(SimpleNamespace):
    def get(self, path, **kwargs):
        return self.client.get("/api/v1" + path, **kwargs)

    def post(self, path, **kwargs):
        return self.client.post("/api/v1" + path, **kwargs)

    def patch(self, path, **kwargs):
        return self.client.patch("/api/v1" + path, **kwargs)

    def call(self, function, *args):
        return self.client.portal.call(function, *args)

    def inject(self, *items):
        listener = self.bridge.components[-1].listener
        self.call(listener.on_event, {"inbounds": list(items)})

    def wait(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        raise AssertionError("condition not reached")

    def wait_job(self, job_id):
        result = {}

        def done():
            result.update(self.get(f"/system/jobs/{job_id}").json()["data"])
            return result["status"] in {"succeeded", "failed"}
        self.wait(done)
        return result

    def events(self, *, role_id="shiroha", cursor=None, limit=1, scope_id=None, deadline=3.0):
        self.app.state.event_stream_limit = limit
        self.app.state.event_stream_deadline_seconds = deadline
        headers = {"Last-Event-ID": cursor} if cursor else {}
        params = {"role_id": role_id, **({"scope_id": scope_id} if scope_id else {})}
        response = self.get("/events/stream", params=params, headers=headers)
        if response.status_code != 200:
            return response, []
        frames = []
        for block in response.text.split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
            if "event" in lines:
                frames.append({"id": lines.get("id"), "event": lines["event"], **json.loads(lines["data"])})
        return response, frames

    def configure(self, *, wizard=None, skip_primary=False):
        query = {"params": {"wizard_id": wizard}} if wizard else {}
        found = self.post("/channels/wechatauto/discover", **query).json()["data"]
        account_ref = found["account_candidates"][0]["account_ref"]
        assert self.patch("/channels/wechatauto/settings", json={"account_ref": account_ref}, **query).status_code == 200
        items = self.post("/channels/wechatauto/discover/conversations",
                          json={"account_ref": account_ref}).json()["data"]["items"]
        refs = {item["label"]: item for item in items}
        allow = [{"conversation_ref": refs[name]["conversation_ref"], "kind": refs[name]["kind"], "label": name}
                 for name in ("我自己", "朋友", "测试群")]
        assert self.patch("/channels/wechatauto/settings", json={"allowlist": allow}, **query).status_code == 200
        primary = refs["我自己"]["conversation_ref"]
        response = self.patch("/channels/wechatauto/settings", json={
            "primary_users": [] if skip_primary else [primary], "advanced": {"turn_quiet_seconds": 0.05, "turn_active_seconds": 0.05,
                                                     "turn_continuation_seconds": 0.05, "turn_max_seconds": 0.2,
                                                     "memory_extraction_enabled": False}}, **query)
        assert response.status_code == 200, response.text
        return refs


def _env(tmp_path, *, autostart=False, data_dir=None, bridge=None):
    data = data_dir or (tmp_path / "data")
    data.mkdir(exist_ok=True)
    service = build_service(data)
    asyncio.run(service.start())
    app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY,
                     channel_autostart=autostart)
    app.state.wechat_bridge = bridge or FakeBridge()
    return app, service


_KEY = Fernet.generate_key()


@pytest.fixture
def env(tmp_path):
    app, service = _env(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        provider = FakeProvider()
        client.portal.call(lambda: _activate_provider(service, provider))
        yield Env(app=app, client=client, service=service, bridge=app.state.wechat_bridge, provider=provider,
                  data=tmp_path / "data")
        client.portal.call(app.state.channel_manager.shutdown, 3.0)
    service.runtime.close()


async def _activate_provider(service, provider):
    service.set_active_text_provider(provider, "fake-model", "fake")


def test_unconfigured_discovery_and_settings_validation(env):
    status = env.get("/channels/wechatauto/status").json()["data"]
    assert status["status"] == "disconnected" and status["capabilities"] == LOCAL_CAPABILITIES
    assert env.bridge.created == [] and isinstance(env.service, DesktopLocalService)

    for code, http in (("WECHAT_NOT_RUNNING", 409), ("WECHAT_NOT_LOGGED_IN", 409),
                       ("WECHAT_VERSION_UNSUPPORTED", 422)):
        env.bridge.mode = code
        response = env.post("/channels/wechatauto/discover")
        assert response.status_code == http and response.json()["error"]["code"] == code
        details = response.json()["error"]["details"]
        assert details["bridge_revision"] == FakeBridge.revision and details["step"] == "discover"
        if code == "WECHAT_VERSION_UNSUPPORTED":
            assert details["client_version"] == "4.0.0.1"
        if code == "WECHAT_NOT_RUNNING":
            assert details["retryable"] is True
    env.bridge.mode = "ok"
    env.bridge.accounts.append({"account": "wxid_other_account_cd34", "wxid": "wxid_other_account", "nickname": "另一个"})
    found = env.post("/channels/wechatauto/discover").json()["data"]
    assert found["selection_required"] is True and len(found["account_candidates"]) == 2
    assert env.get("/channels/wechatauto/settings").json()["data"]["account"]["configured"] is False
    forged = env.patch("/channels/wechatauto/settings", json={"account_ref": "acct_" + "0" * 24})
    assert forged.json()["error"]["code"] == "WECHAT_ACCOUNT_SELECTION_REQUIRED"
    env.bridge.accounts.pop()

    unknown = env.patch("/channels/wechatauto/settings", params={"wizard_id": "wiz_" + "0" * 24},
                        json={"proactive_enabled": True})
    assert unknown.status_code == 404
    refs = env.configure()
    assert env.get("/channels/wechatauto/settings").json()["data"]["proactive_enabled"] is False
    group_target = env.patch("/channels/wechatauto/settings",
                             json={"proactive_targets": [refs["测试群"]["conversation_ref"]]})
    assert group_target.status_code == 422
    probe = {"conversation_ref": refs["我自己"]["conversation_ref"], "probe_text": "测试", "confirm_send": True}
    not_connected = env.post("/channels/wechatauto/test", json=probe)
    assert not_connected.status_code == 503 and not_connected.json()["error"]["code"] == "CHANNEL_CAPABILITY_DEGRADED"
    empty = env.patch("/channels/wechatauto/settings", json={"allowlist": []})
    assert empty.status_code == 422 and empty.json()["error"]["code"] == "ALLOWLIST_REQUIRED"
    group_primary = env.patch("/channels/wechatauto/settings",
                              json={"primary_users": [refs["测试群"]["conversation_ref"]]})
    assert group_primary.json()["error"]["code"] == "PRIMARY_USER_SCOPE_INVALID"
    fake_ref = env.patch("/channels/wechatauto/settings", json={"allowlist": [
        {"conversation_ref": "conv_" + "1" * 24, "kind": "private", "label": "x"}]})
    assert fake_ref.json()["error"]["code"] == "WECHAT_SESSION_NOT_RESOLVED"

    response = env.get("/channels/wechatauto/settings")
    settings = response.json()["data"]
    assert len(settings["allowlist"]) == 3 and settings["pending_restart"] is True
    assert settings["account"] == {"configured": True, "label": NICK, "last4": "ount",
                                   "account_ref": settings["account"]["account_ref"]}
    assert settings["primary_user"]["label"] == "我自己" and settings["proactive_enabled"] is False
    for secret in (PRIMARY, FRIEND, ROOM, "wxid_self_account", str(env.data)):
        assert secret not in response.text
    # Not enabling without a risk acknowledgement; nothing listened yet.
    restart = env.post("/channels/wechatauto/restart")
    job = env.wait_job(restart.json()["data"]["job_id"])
    assert restart.status_code == 202 and job["status"] == "succeeded" and "已停止" in job["stage_label"]
    assert env.bridge.created == []


def test_wizard_activation_first_message_and_event_stream(env):
    wizard = env.post("/channels/wechatauto/wizard").json()["data"]
    wid = wizard["wizard_id"]
    assert wizard["step"] == "discover"
    env.bridge.mode = "WECHAT_NOT_RUNNING"
    env.post("/channels/wechatauto/discover", params={"wizard_id": wid})
    again = env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]
    assert again["step"] == "discover" and again["error"]["reason_code"] == "WECHAT_NOT_RUNNING"
    env.bridge.mode = "ok"
    refs = env.configure(wizard=wid)
    assert env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]["step"] == "risk_ack"
    blocked = env.post(f"/channels/wechatauto/wizard/{wid}/activate")
    assert blocked.status_code == 422 and blocked.json()["error"]["code"] == "RISK_ACK_REQUIRED"
    assert env.bridge.created == []
    stale = env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack", json={"text_version": "old-version"})
    assert stale.status_code == 422 and stale.json()["error"]["code"] == "RISK_ACK_REQUIRED"
    assert env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack",
                    json={"text_version": RISK_TEXT_VERSION}).json()["data"]["step"] == "activate"

    _, ready = env.events(limit=0, deadline=0.1)
    cursor = ready[0]["cursor"] if ready and ready[0].get("cursor") else None
    job = env.post(f"/channels/wechatauto/wizard/{wid}/activate").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded"
    status = env.get("/channels/wechatauto/status").json()["data"]
    caps = status["capabilities"]
    assert caps["mode"] == "desktop-full" and caps["channels"] is True and caps["proactive"] is False
    assert caps["channel_status"] == "connected" and caps["channel_kinds"] == ["wechatauto"]
    assert isinstance(env.service, DesktopFullService)
    assert env.service.config.primary_user_ids == (PRIMARY,)
    assert env.service.config.inbound_allowed_conversation_ids == (PRIMARY, FRIEND, ROOM)
    assert env.service.poller.config.enabled is False
    role_name = env.app.state.role_registry.require_role("shiroha")["name"]
    assert env.service.config.group_trigger_names == (role_name, NICK)
    other_role = env.call(_import_second_role, env.service)
    jobs_before = env.get("/system/state").json()["data"]["current_task"]
    switch = env.post(f"/roles/{other_role}/activate")
    assert switch.status_code == 409 and switch.json()["error"]["code"] == "ROLE_SWITCH_UNSUPPORTED"
    assert env.get("/system/state").json()["data"]["current_task"] == jobs_before is None
    assert env.get("/channels/wechatauto/settings").json()["data"]["pending_restart"] is False
    assert env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]["step"] == "first_message"
    adapter = env.bridge.components[-1].adapter
    assert adapter.sent == [], "the guide never sends on its own"

    first = inbound("在吗", message_id="msg-first")
    env.inject(first)
    env.wait(lambda: len(adapter.sent) == 1)
    response, frames = env.events(cursor=cursor, limit=8, deadline=0.25)
    names = [frame["event"] for frame in frames]
    inbound_at = names.index("wechat.inbound_message")
    reply_at = names.index("wechat.reply_sent")
    assert inbound_at < reply_at
    sent = frames[reply_at]["data"]
    assert sent["verified"] is True and sent["message_id"] == "msg-first" and sent["text_preview"] == "你好"
    got = frames[inbound_at]
    assert got["scope_id"] == "wechatauto-private" and got["data"]["sender_label"] == "我自己"
    assert got["data"]["entity_id"] == refs["我自己"]["conversation_ref"]
    assert PRIMARY not in response.text and FRIEND not in response.text
    mood = next(f for f in frames if f["event"] == "mood.changed")
    assert mood["data"]["entity_id"] == refs["我自己"]["conversation_ref"] and mood["data"]["label"]
    assert env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]["step"] == "completed"
    env.call(lambda: _emit(env.service, "memory_written", {
        "scope_id": "wechatauto-private", "memory_id": "mem-1", "kind": "semantic", "entity_id": PRIMARY,
        "source_event_id": "msg-first"}))
    _, memory = env.events(cursor=frames[reply_at]["id"], limit=1, deadline=0.25)
    written = next(f for f in memory if f["event"] == "memory.written")
    assert written["data"] == {"memory_id": "mem-1", "kind": "semantic", "source_event_id": "msg-first",
                               "entity_id": refs["我自己"]["conversation_ref"]}
    other, _ = env.events(role_id=other_role, limit=1, deadline=0.25)
    assert other.status_code == 200 and "msg-first" not in other.text and "mem-1" not in other.text
    assert "msg-first" not in env.call(_history_ids, env.service, other_role)

    # Diagnostic probe: confirmation, allowlist, unknown outcome and timeout.
    adapter = env.bridge.components[-1].adapter
    probe = {"conversation_ref": refs["朋友"]["conversation_ref"], "probe_text": "测试", "confirm_send": False}
    assert env.post("/channels/wechatauto/test", json=probe).status_code == 422
    probe.update(confirm_send=True, conversation_ref="conv_" + "2" * 24)
    assert env.post("/channels/wechatauto/test", json=probe).json()["error"]["code"] == "WECHAT_SESSION_NOT_RESOLVED"
    assert len(adapter.sent) == 1

    # Duplicate provider event: no second reply, no second event.
    env.inject(first)
    long_text = "长" * 700
    env.inject(inbound(long_text, message_id="msg-long"))
    env.wait(lambda: len(adapter.sent) == 2)
    _, resumed = env.events(cursor=frames[reply_at]["id"], limit=10, deadline=0.25)
    inbound_ids = [f["data"]["message_id"] for f in resumed if f["event"] == "wechat.inbound_message"]
    assert inbound_ids == ["msg-long"]
    long_event = next(f for f in resumed if f["event"] == "wechat.inbound_message")
    assert len(long_event["data"]["text"]) == 500 and long_event["data"]["truncated"] is True

    # Outside the allowlist: nothing replied, recorded or published.
    env.inject(inbound("hi", conversation=STRANGER, message_id="msg-stranger"))
    # Group: an ordinary message is recorded but not answered; a mention is answered.
    env.inject(inbound("今天吃什么", conversation=ROOM, kind="group", message_id="msg-group-plain"))
    env.inject(inbound(f"@{NICK} 你在吗", conversation=ROOM, kind="group", message_id="msg-group-at"))
    env.wait(lambda: len(adapter.sent) == 3)
    time.sleep(0.2)
    assert len(adapter.sent) == 3 and adapter.sent[-1][1] == ROOM
    history = env.call(_history_ids, env.service)
    assert "msg-group-plain" in history and "msg-stranger" not in history
    _, later = env.events(cursor=frames[reply_at]["id"], limit=30, deadline=0.25)
    assert "msg-stranger" not in json.dumps(later)

    # Isolation: another role and another scope see none of these events.
    other, _ = env.events(role_id="nobody", limit=1, deadline=0.2)
    assert other.status_code == 404
    _, group_only = env.events(cursor=frames[reply_at]["id"], scope_id="wechatauto-group", limit=30, deadline=0.25)
    assert group_only and all(f["scope_id"] in {"wechatauto-group", None} for f in group_only)

    # Repeat restart while a job runs: one job, one listener.
    env.bridge.gate = threading.Event()
    one = env.post("/channels/wechatauto/restart").json()["data"]
    two = env.post("/channels/wechatauto/restart").json()["data"]
    assert two["job_id"] == one["job_id"] and two["reused"] is True
    env.bridge.gate.set()
    assert env.wait_job(one["job_id"])["status"] == "succeeded"
    env.bridge.gate = None
    assert len(env.bridge.created) == 2 and env.bridge.components[0].closed == [True]

    # Unconfirmed read-back: error event, degraded status, no further sends.
    adapter = env.bridge.components[-1].adapter
    adapter.unconfirmed = True
    env.inject(inbound("再来", message_id="msg-unconfirmed"))
    env.wait(lambda: env.get("/channels/wechatauto/status").json()["data"]["status"] == "degraded")
    assert env.get("/channels/wechatauto/status").json()["data"]["reason_code"] == "WECHAT_SEND_UNCONFIRMED"
    probe = {"conversation_ref": refs["朋友"]["conversation_ref"], "probe_text": "测试", "confirm_send": True}
    assert env.post("/channels/wechatauto/test", json=probe).json()["error"]["code"] == "CHANNEL_CAPABILITY_DEGRADED"
    # A probe timeout is an unknown outcome as well.
    job = env.post("/channels/wechatauto/restart").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded"
    adapter = env.bridge.components[-1].adapter
    adapter.delay = 0.3
    env.app.state.channel_manager.PROBE_TIMEOUT_SECONDS = 0.05
    timed_out = env.post("/channels/wechatauto/test", json=probe)
    assert timed_out.status_code == 502 and timed_out.json()["error"]["code"] == "WECHAT_SEND_UNCONFIRMED"
    assert env.get("/channels/wechatauto/status").json()["data"]["status"] == "degraded"
    adapter.delay = 0.0

    # Disable: immediate stop, back to desktop-local, settings and history kept.
    listener = env.bridge.components[-1].listener
    disabled = env.patch("/channels/wechatauto/settings", json={"enabled": False}).json()["data"]
    assert disabled["enabled"] is False and disabled["status"] == "disconnected"
    assert len(disabled["allowlist"]) == 3 and listener.stopped >= 1
    assert isinstance(env.service, DesktopLocalService)
    assert env.bridge.removed == ["wxid_self_account_ab12"], "the account workdir is removed when disabled"
    assert env.get("/channels/wechatauto/status").json()["data"]["capabilities"] == LOCAL_CAPABILITIES
    assert "msg-first" in env.call(_history_ids, env.service)


async def _history_ids(service, role_id="shiroha"):
    def read():
        history = service.runtime.history
        with history._lock:
            return {row[0] for row in history._conn.execute(
                "SELECT message_id FROM conversation_messages WHERE role_id=? UNION "
                "SELECT message_id FROM conversation_inbox WHERE role_id=?", (role_id, role_id)).fetchall()}
    return await asyncio.to_thread(read)


async def _emit(service, name, data):
    service._emit(name, data)


async def _import_second_role(service):
    """A second real role, registered like a user import (no channel binding)."""
    def run():
        from app.api.v1.routes.roles import _decode_registry_archive
        from app.role_registry import RoleRegistryStore
        from test_sidecar import smoke

        registry = RoleRegistryStore(service.runtime)
        avatar = registry.package_files("shiroha")["assets/avatar.png"]
        manifest, files, _ = _decode_registry_archive(smoke.imported_role(avatar))
        registry.upsert_import(manifest, files)
        service.runtime.store.register_role_scope(role_id=manifest["role_id"], scope_id="desktop")
        return manifest["role_id"]
    return await asyncio.to_thread(run)


def test_listener_failure_falls_back_and_first_message_times_out(env):
    now = [datetime(2026, 11, 15, 12, 0, tzinfo=SH)]
    env.app.state.channel_clock = lambda: now[0]
    wid = env.post("/channels/wechatauto/wizard").json()["data"]["wizard_id"]
    env.configure(wizard=wid)
    env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack", json={"text_version": RISK_TEXT_VERSION})
    env.bridge.fail_listener = True
    job = env.post(f"/channels/wechatauto/wizard/{wid}/activate").json()["data"]
    result = env.wait_job(job["job_id"])
    assert result["status"] == "failed" and result["error"]["code"] == "CHANNEL_START_FAILED"
    activate = env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]
    assert activate["step"] == "activate" and activate["error"]["reason_code"] == "CHANNEL_START_FAILED"
    status = env.get("/channels/wechatauto/status").json()["data"]
    assert status["capabilities"] == LOCAL_CAPABILITIES and status["reason_code"] == "CHANNEL_START_FAILED"
    assert isinstance(env.service, DesktopLocalService) and env.bridge.components[-1].closed == [True]

    env.bridge.fail_listener = False
    job = env.post("/channels/wechatauto/restart").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded"
    env.post(f"/channels/wechatauto/wizard/{wid}/first-message/retry")
    env.inject(inbound("大家好", conversation=ROOM, kind="group", message_id="msg-group-unanswered"))
    env.wait(lambda: env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]["first_message"]["received"])
    now[0] += timedelta(minutes=11)
    view = env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]
    assert view["step"] == "first_message"
    assert view["error"] == {"step": "first_message", "reason_code": "WECHAT_FIRST_MESSAGE_TIMEOUT", "retryable": True}
    retried = env.post(f"/channels/wechatauto/wizard/{wid}/first-message/retry").json()["data"]
    assert retried["error"] is None and isinstance(env.service, DesktopFullService)


def test_saved_settings_start_desktop_full_without_stella_environment(tmp_path, monkeypatch):
    app, service = _env(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        e = Env(app=app, client=client, service=service, bridge=app.state.wechat_bridge, data=tmp_path / "data")
        e.configure()
        e.patch("/channels/wechatauto/settings", json={"enabled": True})
        client.portal.call(app.state.channel_manager.acknowledge_risk, RISK_TEXT_VERSION)
    service.runtime.close()

    monkeypatch.setenv("STELLA_PROACTIVE_ENABLED", "1")
    monkeypatch.setenv("STELLA_PRIMARY_USER_IDS", "wxid_env_injected")
    app, service = _env(tmp_path, autostart=True, data_dir=tmp_path / "data")
    assert not any(name.startswith("STELLA_") for name in os.environ)
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        manager = app.state.channel_manager
        caps = manager.capabilities()
        assert caps["mode"] == "desktop-full" and caps["channels"] is True and caps["proactive"] is False
        assert service.config.primary_user_ids == (PRIMARY,)
        e = Env(app=app, client=client, service=service, bridge=app.state.wechat_bridge)
        client.portal.call(lambda: _activate_provider(service, FakeProvider()))
        e.inject(inbound("早", message_id="msg-before-restart"))
        e.wait(lambda: len(e.bridge.components[-1].adapter.sent) == 1)
        listener = app.state.wechat_bridge.components[-1].listener
        started = time.monotonic()
        client.portal.call(manager.shutdown, 9.0)
        assert time.monotonic() - started < 10 and listener.stopped >= 1
        assert app.state.wechat_bridge.components[-1].closed == [True]
    service.runtime.close()

    # After a restart the same provider event is not answered again.
    app, service = _env(tmp_path, autostart=True, data_dir=tmp_path / "data")
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        e = Env(app=app, client=client, service=service, bridge=app.state.wechat_bridge)
        client.portal.call(lambda: _activate_provider(service, FakeProvider()))
        e.inject(inbound("早", message_id="msg-before-restart"))
        time.sleep(0.3)
        assert e.bridge.components[-1].adapter.sent == []
        client.portal.call(app.state.channel_manager.shutdown, 3.0)
    service.runtime.close()

    # The real sidecar supervisor: ready reports desktop-full, shutdown stops the listener.
    import queue as queue_module

    from app import main as main_module, sidecar

    bridge, original_create = FakeBridge(), main_module.create_app

    def create(**kwargs):
        application = original_create(**kwargs, desktop_encryption_key=_KEY)
        application.state.wechat_bridge = bridge
        return application
    monkeypatch.setattr(main_module, "create_app", create)
    frames, sent = queue_module.Queue(), []
    frames.put(b'{"type":"init","protocol":1,"api_key":"' + API_KEY.encode() + b'"}\n')

    class Writer:
        def send(self, kind, **fields):
            sent.append({"type": kind, **fields})
            if kind == "ready":
                frames.put(b'{"type":"shutdown","protocol":1}\n')
    deadline = SimpleNamespace(arm=lambda *args: None, cancel=lambda: None)
    assert asyncio.run(sidecar.supervise(str(tmp_path / "data"), frames, Writer(), deadline)) == 0
    ready = sent[0]
    assert ready["type"] == "ready" and ready["capabilities"]["mode"] == "desktop-full"
    assert ready["capabilities"]["channels"] is True and ready["capabilities"]["channel_status"] == "connected"
    assert bridge.components[-1].listener.stopped >= 1 and bridge.components[-1].closed == [True]


def test_event_feed_cursor_expiry_and_role_filter(env, monkeypatch):
    from app.api.v1.routes import events as events_route

    feed = env.app.state.event_feed
    # A snapshot taken before channel_events existed stays restorable.
    snapshot = env.data / "before-events.sqlite3"
    env.call(lambda: asyncio.to_thread(env.service.runtime.store.backup, snapshot))
    feed.submit("run.log", role_id="shiroha", scope_id=None, data={"level": "info", "code": "A", "message": "a", "job_id": None})
    feed.submit("run.log", role_id="other", scope_id=None, data={"level": "info", "code": "B", "message": "b", "job_id": None})
    env.call(feed.flush)
    items, cursor = env.call(lambda: asyncio.to_thread(feed.read, role_id="shiroha", scope_id=None, after=0))
    assert [item["data"]["code"] for item in items] == ["A"]
    bad = env.get("/events/stream", params={"role_id": "shiroha"}, headers={"Last-Event-ID": "nonsense"})
    assert bad.status_code == 422
    ahead, _ = env.events(cursor="evt_999999", limit=1, deadline=0.2)
    assert ahead.status_code == 410 and ahead.json()["error"]["code"] == "EVENT_CURSOR_EXPIRED"

    # A failed write keeps the batch for the next flush.
    original, calls = feed.write_batch, []

    def flaky(items):
        calls.append(len(items))
        if len(calls) == 1:
            raise RuntimeError("database maintenance")
        return original(items)
    monkeypatch.setattr(feed, "write_batch", flaky)
    feed.submit("run.log", role_id="shiroha", scope_id=None, data={"level": "info", "code": "R", "message": "r", "job_id": None})
    feed.submit("run.log", role_id="shiroha", scope_id=None, data={"bad": object()})
    env.call(feed.flush)
    env.call(feed.flush)
    monkeypatch.setattr(feed, "write_batch", original)
    items, _ = env.call(lambda: asyncio.to_thread(feed.read, role_id="shiroha", scope_id=None, after=cursor))
    assert [item["data"]["code"] for item in items] == ["R"] and calls == [1, 1]

    monkeypatch.setattr(events_route, "HEARTBEAT_SECONDS", 0.0)
    beat, _ = env.events(limit=1, deadline=0.15)
    assert ": heartbeat" in beat.text

    def expire():
        with env.service.runtime.store.transaction() as tx:
            tx.execute("UPDATE channel_events SET created_epoch=0")
    env.call(lambda: asyncio.to_thread(expire))
    feed.submit("run.log", role_id="shiroha", scope_id=None, data={"level": "info", "code": "C", "message": "c", "job_id": None})
    env.call(feed.flush)
    expired, _ = env.events(cursor="evt_1", limit=1, deadline=0.2)
    assert expired.status_code == 410 and expired.json()["error"]["code"] == "EVENT_CURSOR_EXPIRED"
    env.call(env.service.restore_database_backup, snapshot)
    # The feed recreates its table on the restored database.
    feed.submit("run.log", role_id="shiroha", scope_id=None, data={"level": "info", "code": "D", "message": "d", "job_id": None})
    env.call(feed.flush)
    items, _ = env.call(lambda: asyncio.to_thread(feed.read, role_id="shiroha", scope_id=None, after=0))
    assert [item["data"]["code"] for item in items] == ["D"]

def test_disable_timeout_keeps_host_and_resources_until_stop_finishes(env, monkeypatch):
    import app.wechat_channel as channel_module
    wid = env.post('/channels/wechatauto/wizard').json()['data']['wizard_id']
    env.configure(wizard=wid)
    env.post(f'/channels/wechatauto/wizard/{wid}/risk-ack', json={'text_version': RISK_TEXT_VERSION})
    job = env.post(f'/channels/wechatauto/wizard/{wid}/activate').json()['data']
    assert env.wait_job(job['job_id'])['status'] == 'succeeded'
    components = env.bridge.components[-1]
    original_stop = env.service.stop
    gate = asyncio.Event()
    calls = []
    async def blocked_stop():
        calls.append(True)
        await gate.wait()
        await original_stop()
    env.service.stop = blocked_stop
    monkeypatch.setattr(channel_module, 'STOP_BUDGET_SECONDS', 0.05)
    try:
        started = time.monotonic()
        response = env.patch('/channels/wechatauto/settings', json={'enabled': False})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'CHANNEL_CAPABILITY_DEGRADED'
        assert time.monotonic() - started < 0.6
        assert isinstance(env.service, DesktopFullService)
        assert not components.closed and not env.bridge.removed
        assert env.get('/channels/wechatauto/status').json()['data']['status'] == 'failed'
        env.call(gate.set)
        monkeypatch.setattr(channel_module, 'STOP_BUDGET_SECONDS', 2)
        response = env.patch('/channels/wechatauto/settings', json={'enabled': False})
        assert response.status_code == 200
        assert response.json()['data']['status'] == 'disconnected'
        assert calls == [True] and components.closed == [True]
        assert isinstance(env.service, DesktopLocalService)
    finally:
        env.call(gate.set)


def test_account_candidate_recovery_is_rejected_and_closed(tmp_path):
    bridge = RealWeChatBridge(tmp_path)
    closed = []
    database = SimpleNamespace(account='other', workdir=tmp_path/'wrong', keys_file=tmp_path/'wrong'/'keys.json',
                               account_dir=tmp_path/'other', close=lambda: closed.append(True))
    module = SimpleNamespace(WeChatDB=lambda **kwargs: database)
    with pytest.raises(ChannelError) as error:
        bridge._open(module, 'selected')
    assert error.value.code == 'WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE'
    assert closed == [True]


def test_component_close_waits_for_source_threads_and_keeps_timed_out_close():
    from app.wechat_channel import ChannelManager
    release_thread, release_close = threading.Event(), threading.Event()
    thread = threading.Thread(target=lambda: release_thread.wait(3))
    closed = []
    def close():
        assert release_close.wait(3)
        closed.append(True)
    components = SimpleNamespace(source_listener=SimpleNamespace(_thread=thread, _worker_threads={}), close=close)
    manager = object.__new__(ChannelManager)
    manager._components, manager._component_close_task = components, None
    thread.start()
    async def run():
        try:
            with pytest.raises(ChannelError):
                await manager._close_components(0.01)
            assert manager._components is components and manager._component_close_task is None and not closed
            release_thread.set()
            await asyncio.to_thread(thread.join, 1)
            with pytest.raises(ChannelError):
                await manager._close_components(0.01)
            pending = manager._component_close_task
            assert pending is not None and not pending.done() and manager._components is components
            release_close.set()
            await manager._close_components(1)
            assert closed == [True] and manager._components is None and pending.done()
        finally:
            release_thread.set()
            release_close.set()
            await asyncio.to_thread(thread.join, 1)
    asyncio.run(run())


def test_pending_probe_is_retained_until_worker_finishes():
    from app.wechat_channel import ChannelManager
    async def run():
        manager = object.__new__(ChannelManager)
        release = asyncio.Event()
        task = asyncio.create_task(release.wait())
        manager._probe_tasks = {task}
        try:
            assert not await manager._finish_probes(0.01)
            assert not task.cancelled() and not task.done() and manager._probe_tasks == {task}
        finally:
            release.set()
            assert await manager._finish_probes(1)
    asyncio.run(run())


# ---- N8 third draft: D1 skip 「这就是我」, D4 risk re-acknowledgement, D3 retry one reply ----

def _connect(env, *, skip_primary=False):
    wid = env.post("/channels/wechatauto/wizard").json()["data"]["wizard_id"]
    refs = env.configure(wizard=wid, skip_primary=skip_primary)
    acked = env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack", json={"text_version": RISK_TEXT_VERSION})
    assert acked.status_code == 200 and acked.json()["data"]["step"] == "activate", acked.text
    job = env.post(f"/channels/wechatauto/wizard/{wid}/activate").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded"
    assert env.get("/channels/wechatauto/status").json()["data"]["status"] == "connected"
    return wid, refs


def _world_state(env):
    response = env.get("/roles/shiroha/scope/wechatauto-private/world-state")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_skipped_primary_user_still_replies_and_world_state_marks_it(env):
    wid = env.post("/channels/wechatauto/wizard").json()["data"]["wizard_id"]
    refs = env.configure(wizard=wid, skip_primary=True)
    settings = env.get("/channels/wechatauto/settings").json()["data"]
    assert settings["primary_users"] == [] and settings["primary_user_skipped"] is True
    assert env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]["step"] == "risk_ack"
    assert env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack", json={"text_version": RISK_TEXT_VERSION}).status_code == 200
    job = env.post(f"/channels/wechatauto/wizard/{wid}/activate").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded"
    assert env.service.config.primary_user_ids == ()
    assert _world_state(env)["primary_user_configured"] is False
    adapter = env.bridge.components[-1].adapter
    env.inject(inbound("在吗", message_id="msg-skip"))
    env.wait(lambda: len(adapter.sent) == 1)
    assert adapter.sent[0][:2] == ("wechatauto", PRIMARY)  # D24: the bridge sends by entity; one person scope
    # Choosing someone later undoes the skip; the same account needs no new risk acknowledgement.
    chosen = env.patch("/channels/wechatauto/settings", json={"primary_users": [refs["我自己"]["conversation_ref"]]})
    assert chosen.status_code == 200
    assert chosen.json()["data"]["primary_user_skipped"] is False and chosen.json()["data"]["pending_restart"] is True
    job = env.post("/channels/wechatauto/restart").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded"
    assert env.service.config.primary_user_ids == (PRIMARY,)
    assert _world_state(env)["primary_user_configured"] is True
    # Neither chosen nor skipped still blocks enabling (an allowlist edit drops every primary user).
    allow = [{"conversation_ref": refs["朋友"]["conversation_ref"], "kind": "private", "label": "朋友"}]
    assert env.patch("/channels/wechatauto/settings", json={"allowlist": allow}).status_code == 200
    assert env.app.state.channel_manager.blocking_code() == "PRIMARY_USER_REQUIRED"


def test_risk_ack_is_renewed_only_for_a_new_account_or_text(env, monkeypatch):
    from app import wechat_channel
    wid, _refs = _connect(env)
    manager = env.app.state.channel_manager
    ack = env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"]
    assert ack["version"] == RISK_TEXT_VERSION and ack["account_ref"]
    # Restart and reconnect keep the acknowledgement.
    job = env.post("/channels/wechatauto/restart").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded" and manager.blocking_code() is None
    # A newer risk text asks again.
    monkeypatch.setattr(wechat_channel, "RISK_TEXT_VERSION", "n8-2099-01-01")
    assert manager.blocking_code() == "RISK_ACK_REQUIRED"
    assert env.get(f"/channels/wechatauto/wizard/{wid}").json()["data"]["step"] == "risk_ack"
    monkeypatch.undo()
    assert manager.blocking_code() is None
    # Another account drops it, and switching back does not bring it back.
    env.bridge.accounts.append({"account": "wxid_second_account_cd34", "wxid": "wxid_second_account",
                                "nickname": "第二个号"})
    found = env.post("/channels/wechatauto/discover").json()["data"]["account_candidates"]
    second = next(item["account_ref"] for item in found if item["account_ref"] != ack["account_ref"])
    switched = env.patch("/channels/wechatauto/settings", json={"account_ref": second})
    assert switched.status_code == 200 and switched.json()["data"]["risk_ack"] is None
    env.configure()  # back to the first account, with allowlist and primary user again
    settings = env.get("/channels/wechatauto/settings").json()["data"]
    assert settings["account"]["account_ref"] == ack["account_ref"] and settings["risk_ack"] is None
    assert manager.blocking_code() == "RISK_ACK_REQUIRED"


def _failure(env, cursor, message_id):
    """The run.log failure event of one inbound turn, read from the event stream."""
    def found():
        _, frames = env.events(cursor=cursor, limit=50, deadline=0.2)
        return next((f["data"] for f in frames if f["event"] == "run.log"
                     and f["data"].get("message_id") == message_id), None)
    result = {}
    env.wait(lambda: result.update(found() or {}) or bool(result))
    return result


def _cursor(env):
    _, ready = env.events(limit=0, deadline=0.1)
    return ready[0]["cursor"] if ready and ready[0].get("cursor") else None


def test_failed_reply_is_retried_once_within_limits(env):
    _wid, refs = _connect(env)
    manager = env.app.state.channel_manager
    adapter = env.bridge.components[-1].adapter
    retry = lambda failure_id: env.post(f"/channels/wechatauto/replies/{failure_id}/retry")  # noqa: E731
    cursor = _cursor(env)

    # Refused before reaching WeChat: retryable, and later sends stay allowed.
    adapter.refuse = 1
    env.inject(inbound("在吗", message_id="msg-r1"))
    failed = _failure(env, cursor, "msg-r1")
    assert failed["code"] == "WECHAT_SEND_FAILED" and failed["retryable"] is True
    assert failed["failure_id"].startswith("rfail_") and "你好" not in json.dumps(failed, ensure_ascii=False)
    assert adapter.sent == [] and env.get("/channels/wechatauto/status").json()["data"]["status"] == "connected"
    assert retry("rfail_" + "0" * 24).json()["error"]["code"] == "REPLY_RETRY_NOT_FOUND"
    adapter.refuse = 1
    again = retry(failed["failure_id"])
    assert again.status_code == 502 and again.json()["error"]["code"] == "WECHAT_SEND_FAILED"
    assert again.json()["error"]["details"]["retryable"] is True and adapter.sent == []
    done = retry(failed["failure_id"])
    assert done.status_code == 200, done.text
    assert done.json()["data"] == {"verified": True, "reply_id": done.json()["data"]["reply_id"],
                                   "failure_id": failed["failure_id"], "attempts": 2}
    assert adapter.sent == [("wechatauto", PRIMARY, "你好")]  # the same text, no model call (D24 scope)
    _, frames = env.events(cursor=cursor, limit=50, deadline=0.2)
    sent = [f["data"] for f in frames if f["event"] == "wechat.reply_sent"]
    assert sent[-1]["retried"] is True and sent[-1]["verified"] is True and sent[-1]["message_id"] == "msg-r1"
    assert sent[-1]["entity_id"] == refs["我自己"]["conversation_ref"]
    assert f"outbound:{sent[-1]['turn_id']}:0" in env.call(_history_ids, env.service, "shiroha")
    assert retry(failed["failure_id"]).json()["error"]["code"] == "REPLY_RETRY_NOT_FOUND"

    # A later reply delivered in the same conversation supersedes an older failure.
    adapter.refuse = 1
    env.inject(inbound("第二条", message_id="msg-r2"))
    older = _failure(env, cursor, "msg-r2")["failure_id"]
    env.inject(inbound("第三条", message_id="msg-r3"))
    # The send lands before Core reports it; the reported reply is what supersedes the failure.
    env.wait(lambda: any(f["event"] == "wechat.reply_sent" and f["data"]["message_id"] == "msg-r3"
                         for f in env.events(cursor=cursor, limit=50, deadline=0.2)[1]))
    assert len(adapter.sent) == 2
    assert retry(older).json()["error"]["code"] == "REPLY_RETRY_NOT_FOUND"

    # Three attempts at most; outside the running allowlist nothing is sent.
    adapter.refuse = 4
    env.inject(inbound("第四条", message_id="msg-r4", conversation=FRIEND))
    limited = _failure(env, cursor, "msg-r4")["failure_id"]
    for attempt in (1, 2, 3):
        response = retry(limited)
        assert response.json()["error"]["code"] == "WECHAT_SEND_FAILED"
        assert response.json()["error"]["details"]["retryable"] is (attempt < 3)
    assert retry(limited).json()["error"]["code"] == "REPLY_RETRY_LIMIT_REACHED"
    adapter.refuse = 1
    env.inject(inbound("第五条", message_id="msg-r5", conversation=FRIEND))
    outside = _failure(env, cursor, "msg-r5")["failure_id"]
    running = dict(manager._running_ids)
    manager._running_ids = {ref: item for ref, item in running.items() if item["id"] != FRIEND}
    assert retry(outside).json()["error"]["code"] == "WECHAT_SESSION_NOT_RESOLVED"
    manager._running_ids = running
    assert len(adapter.sent) == 2

    # An unknown outcome is never offered for retry and stops every later send.
    adapter.unconfirmed = True
    env.inject(inbound("第六条", message_id="msg-r6"))
    unknown = _failure(env, cursor, "msg-r6")
    assert unknown["code"] == "WECHAT_SEND_UNCONFIRMED" and "failure_id" not in unknown
    env.wait(lambda: env.get("/channels/wechatauto/status").json()["data"]["status"] == "degraded")
    assert retry(outside).json()["error"]["code"] == "CHANNEL_CAPABILITY_DEGRADED"

    # Stopping the channel forgets every failure of this process.
    assert env.patch("/channels/wechatauto/settings", json={"enabled": False}).status_code == 200
    assert retry(outside).json()["error"]["code"] == "REPLY_RETRY_NOT_FOUND"
    assert len(adapter.sent) == 2
