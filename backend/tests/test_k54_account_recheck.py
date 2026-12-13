"""K54 (Q29): after "another account is logged in", the channel re-reads the login every
10 seconds and comes back by itself on exactly the selected account, keeping the risk
acknowledgement; ``POST /channels/wechatauto/account/recheck`` reads it once, now."""
from __future__ import annotations

import asyncio
import logging

import pytest

from app.wechat_channel import ChannelManager
from test_k36_account_check import OTHER, SELF, _activate, _status
from test_wechat_channel import _connect, env, inbound  # noqa: F401 (fixture)

THIRD = "wxid_someone_else"
LOGGER = "stella.channel.wechatauto"


def _risk_ack(env):
    return env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"]


def _recheck(env):
    response = env.post("/channels/wechatauto/account/recheck")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _rechecks(caplog):
    return [(record.trigger, record.result) for record in caplog.records
            if record.getMessage().startswith("wechat_account_recheck")]


@pytest.fixture
def mismatched(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WAIT_SECONDS", 0.05)
    env.bridge.logged_in = frozenset({OTHER})
    job = _activate(env)
    assert job["status"] == "failed" and job["error"]["code"] == "WECHAT_ACCOUNT_MISMATCH"
    return env


def test_switching_back_resumes_by_itself_and_keeps_the_risk_ack(mismatched, caplog):
    env = mismatched
    reads = env.bridge.login_reads
    env.wait(lambda: env.bridge.login_reads >= reads + 2)  # it keeps re-reading
    assert (_status(env)["status"], _status(env)["reason_code"]) == ("awaiting_account", "WECHAT_ACCOUNT_MISMATCH")
    assert env.bridge.created == []  # zero sends while waiting
    env.bridge.logged_in = frozenset({SELF})
    env.wait(lambda: _status(env)["status"] == "connected")
    assert _status(env)["reason_code"] is None and len(env.bridge.created) == 1
    assert _risk_ack(env) is not None
    # The 10-second loop logs only when its answer changes: one mismatch, one matched.
    assert _rechecks(caplog) == [("auto", "mismatch"), ("auto", "matched")]
    assert SELF not in caplog.text and OTHER not in caplog.text


def test_a_third_account_keeps_it_stopped(mismatched):
    env = mismatched
    env.bridge.logged_in = frozenset({THIRD})
    reads = env.bridge.login_reads
    env.wait(lambda: env.bridge.login_reads >= reads + 2)
    assert (_status(env)["status"], _status(env)["reason_code"]) == ("awaiting_account", "WECHAT_ACCOUNT_MISMATCH")
    env.bridge.logged_in = frozenset({SELF, THIRD})  # two logged in at once is not "exactly" hers
    reads = env.bridge.login_reads
    env.wait(lambda: env.bridge.login_reads >= reads + 2)
    assert _status(env)["status"] == "awaiting_account" and env.bridge.created == []
    assert _risk_ack(env) is not None


def test_unreadable_then_readable_moves_between_the_two_waits(mismatched):
    env = mismatched
    env.bridge.logged_in = None
    env.wait(lambda: _status(env)["reason_code"] == "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE")
    env.bridge.logged_in = frozenset({OTHER})
    env.wait(lambda: _status(env)["reason_code"] == "WECHAT_ACCOUNT_MISMATCH")
    env.bridge.logged_in = frozenset({SELF})
    env.wait(lambda: _status(env)["status"] == "connected")


def test_the_manual_recheck(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WAIT_SECONDS", 3600.0)  # only the button reads
    env.bridge.logged_in = frozenset({OTHER})
    _activate(env)
    reads = env.bridge.login_reads
    view = _recheck(env)
    assert env.bridge.login_reads == reads + 1
    assert set(view) == set(_status(env))  # the same view as GET /status
    assert (view["status"], view["reason_code"]) == ("awaiting_account", "WECHAT_ACCOUNT_MISMATCH")
    env.bridge.logged_in = None
    view = _recheck(env)
    assert view["reason_code"] == "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
    env.bridge.logged_in = frozenset({SELF})
    view = _recheck(env)
    assert view["status"] == "connected" and _risk_ack(env) is not None
    assert _rechecks(caplog) == [("manual", "mismatch"), ("manual", "unavailable"), ("manual", "matched")]
    # Not waiting for the account any more: the button reads nothing.
    reads = env.bridge.login_reads
    assert _recheck(env)["status"] == "connected" and env.bridge.login_reads == reads
    assert SELF not in caplog.text and OTHER not in caplog.text


def test_a_recheck_while_one_is_running_does_not_queue(env, monkeypatch):
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WAIT_SECONDS", 3600.0)
    env.bridge.logged_in = frozenset({OTHER})
    _activate(env)
    manager = env.app.state.channel_manager

    async def both():
        manager._account_checking = True  # a read is in flight
        try:
            return await manager.recheck_account()
        finally:
            manager._account_checking = False
    reads = env.bridge.login_reads
    view = env.call(both)
    assert view["reason_code"] == "WECHAT_ACCOUNT_MISMATCH" and env.bridge.login_reads == reads


def test_two_concurrent_rechecks_read_once(env, monkeypatch):
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WAIT_SECONDS", 3600.0)
    env.bridge.logged_in = frozenset({OTHER})
    _activate(env)
    manager = env.app.state.channel_manager

    async def together():
        return await asyncio.gather(manager.recheck_account(), manager.recheck_account())
    reads = env.bridge.login_reads
    first, second = env.call(together)
    assert first["reason_code"] == second["reason_code"] == "WECHAT_ACCOUNT_MISMATCH"
    assert env.bridge.login_reads == reads + 1


def test_only_changing_the_selected_account_drops_the_risk_ack(env, monkeypatch):
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WATCH_SECONDS", 3600.0)
    _connect(env)
    assert _risk_ack(env) is not None
    env.bridge.logged_in = frozenset({OTHER})
    env.inject(inbound("在吗", message_id="msg-k54"))
    env.wait(lambda: _status(env)["status"] == "awaiting_account")
    assert _risk_ack(env) is not None  # a mismatch alone keeps it (N8 §5 D4 after Q29)
