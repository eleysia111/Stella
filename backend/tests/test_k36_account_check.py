"""K36: the channel only runs while the WeChat window is logged in to the selected account."""
from __future__ import annotations

import logging

import pytest

from app import wechat_channel
from app.wechat_channel import RISK_TEXT_VERSION, ChannelManager
from app.wechat_identity import login_check
from test_wechat_channel import _connect, env, inbound  # noqa: F401 (fixture)

SELF = "wxid_self_account"
OTHER = "wxid_user_personal"


def _status(env):
    return env.get("/channels/wechatauto/status").json()["data"]


def _activate(env):
    wid = env.post("/channels/wechatauto/wizard").json()["data"]["wizard_id"]
    env.configure(wizard=wid)
    acked = env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack", json={"text_version": RISK_TEXT_VERSION})
    assert acked.status_code == 200, acked.text
    job = env.post(f"/channels/wechatauto/wizard/{wid}/activate").json()["data"]
    return env.wait_job(job["job_id"])


@pytest.mark.parametrize("logged_in", [frozenset({OTHER}), frozenset({SELF, OTHER})])
def test_another_account_logged_in_never_starts_and_keeps_the_risk_ack(env, caplog, logged_in, monkeypatch):
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WAIT_SECONDS", 3600.0)  # K54's re-read: not here
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    env.bridge.logged_in = logged_in
    job = _activate(env)
    assert job["status"] == "failed" and job["error"]["code"] == "WECHAT_ACCOUNT_MISMATCH"
    assert _status(env)["status"] == "awaiting_account"
    assert _status(env)["reason_code"] == "WECHAT_ACCOUNT_MISMATCH"
    assert env.bridge.created == []  # no listener, no sender, nothing typed
    # K54 (Q29, N8 §5 D4 revised): another account no longer drops the acknowledgement.
    assert env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"] is not None
    assert "wechat_account_mismatch step=start" in caplog.text and OTHER not in caplog.text
    env.bridge.logged_in = frozenset({SELF})
    job = env.post("/channels/wechatauto/restart").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded" and _status(env)["status"] == "connected"


def test_autostart_checks_the_account_too(env, monkeypatch):
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WATCH_SECONDS", 3600.0)
    _connect(env)
    manager = env.app.state.channel_manager
    env.bridge.logged_in = frozenset({OTHER})
    created = len(env.bridge.created)
    env.call(manager.startup)
    assert (manager.status, manager.reason_code) == ("awaiting_account", "WECHAT_ACCOUNT_MISMATCH")
    assert len(env.bridge.created) == created


def test_unreadable_login_fails_closed_but_keeps_the_acknowledgement(env, caplog):
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    env.bridge.logged_in = None
    job = _activate(env)
    assert job["status"] == "failed" and job["error"]["code"] == "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
    # K42: waiting for a readable account, not a one-shot failure.
    assert _status(env)["status"] == "awaiting_account"
    assert env.bridge.created == []
    assert env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"] is not None
    assert "wechat_account_unverified step=start" in caplog.text
    env.bridge.logged_in = frozenset({SELF})
    job = env.post("/channels/wechatauto/restart").json()["data"]
    assert env.wait_job(job["job_id"])["status"] == "succeeded" and _status(env)["status"] == "connected"


def test_switch_while_running_refuses_the_next_send_and_stops(env, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WATCH_SECONDS", 3600.0)  # only the send check acts
    _connect(env)
    components = env.bridge.components[-1]
    adapter = components.adapter
    env.inject(inbound("在吗", message_id="msg-before"))
    env.wait(lambda: len(adapter.sent) == 1)

    env.bridge.logged_in = frozenset({OTHER})
    env.inject(inbound("还在吗", message_id="msg-after"))
    env.wait(lambda: _status(env)["status"] == "awaiting_account")
    assert _status(env)["reason_code"] == "WECHAT_ACCOUNT_MISMATCH"
    assert len(adapter.sent) == 1  # the reply after the switch was never typed
    assert components.closed and components.listener.stopped
    assert env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"] is not None  # K54
    assert "wechat_account_mismatch step=send" in caplog.text
    # Every GUI send of the stopped components stays refused.
    with pytest.raises(Exception) as refused:
        adapter.send_sticker("wechatauto", "x", object())
    assert type(refused.value).__name__ == "BridgeError"
    assert len(adapter.sent) == 1


def test_switch_while_idle_is_caught_by_the_watch(env, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WATCH_SECONDS", 0.05)
    _connect(env)
    components = env.bridge.components[-1]
    reads = env.bridge.login_reads
    env.wait(lambda: env.bridge.login_reads > reads)  # the watch is polling
    assert _status(env)["status"] == "connected"
    env.bridge.logged_in = frozenset({OTHER})
    env.wait(lambda: _status(env)["status"] == "awaiting_account")
    assert components.closed and components.adapter.sent == []
    assert env.app.state.channel_manager._proactive is False
    assert "wechat_account_mismatch step=watch" in caplog.text


def test_unreadable_login_at_send_refuses_that_send_only(env, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WATCH_SECONDS", 3600.0)
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    env.bridge.logged_in = None
    env.inject(inbound("在吗", message_id="msg-unread"))
    env.wait(lambda: "wechat_account_unverified step=send" in caplog.text)
    assert adapter.sent == [] and _status(env)["status"] == "connected"
    env.bridge.logged_in = frozenset({SELF})
    env.inject(inbound("还在吗", message_id="msg-read"))
    env.wait(lambda: len(adapter.sent) == 1)


def test_login_check_rules():
    account = {"account": "wxid_self_account_ab12", "wxid": SELF}
    assert login_check(account, frozenset({SELF})) is None
    assert login_check(account, frozenset({"wxid_self_account_ab12"})) is None
    assert login_check({"account": "wxid_self_account_ab12"}, frozenset({SELF})) is None
    assert login_check(account, frozenset({OTHER})) == "WECHAT_ACCOUNT_MISMATCH"
    assert login_check(account, frozenset({SELF, OTHER})) == "WECHAT_ACCOUNT_MISMATCH"
    assert login_check({"account": "wxid_self_account_ab12"}, frozenset({"wxid_self"})) == "WECHAT_ACCOUNT_MISMATCH"
    assert login_check(account, None) == "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
    assert login_check(account, frozenset()) == "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
    assert wechat_channel._STATUS_CODES["WECHAT_ACCOUNT_MISMATCH"] == 409
