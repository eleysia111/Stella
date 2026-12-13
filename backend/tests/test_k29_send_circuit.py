"""K29 (v1.1.6, Q15 = B): an unconfirmed send is reconciled, then sending resumes or stays held.

No WeChat and no real worker: scripted worker results, scripted reconciliation, fake GUI objects.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.wechat_channel as channel
from app.wechat_channel import NOT_DELIVERED, guard_undelivered
from app.wechat_sender import NOT_SENT, UNKNOWN, VERIFIED, ProcessWeChatSender, _landed
from test_wechat_channel import (FRIEND, PRIMARY, SendOutcomeUnknownError, _connect, _cursor, _failure,  # noqa: F401
                                 env, inbound)


@pytest.fixture(autouse=True)
def no_resend_pause(monkeypatch):
    # K30 resends an undelivered part once after 3 s; no pause in tests.
    monkeypatch.setattr(channel, "AUTO_RESEND_DELAY_SECONDS", 0.0)


class Worker:
    """One scripted worker process: answers once with ``response``."""

    def __init__(self, response, log):
        self.response = response
        self.log = log
        self.returncode = None

    def communicate(self, payload, timeout):
        request = json.loads(payload)
        self.log.append(request)
        self.returncode = 0 if self.response == VERIFIED else 1
        return json.dumps(self.response).encode(), b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = 1

    def wait(self, timeout):
        return self.returncode


def make_sender(tmp_path, responses, outcomes, *, sessions=("target",)):
    """``responses``: send-worker answers in order; ``outcomes``: reconciliation results in order."""
    requests, reconciled = [], []

    def factory(command, **kwargs):
        return Worker(responses.pop(0), requests)

    def reconciler(text, who, since):
        reconciled.append((who, since))
        return outcomes.pop(0)

    instance = ProcessWeChatSender(account="acct", workdir=tmp_path / "sender", state_dir=tmp_path, sessions=sessions,
                                   account_wxid="wxid", process_factory=factory, timeout=1, reconciler=reconciler)
    return instance, requests, reconciled


def not_landed():
    return {**UNKNOWN, "step": "not_landed"}


# ---- the sender ------------------------------------------------------------------------------
def test_slow_readback_that_lands_counts_as_sent(tmp_path, caplog):
    instance, requests, reconciled = make_sender(tmp_path, [not_landed(), VERIFIED], [("landed", "readback")])
    with caplog.at_level("INFO", logger="stella.channel.wechat_sender"):
        assert instance.send_msg("hello", who="target", verify=True) == VERIFIED
    assert instance.last_outcome == "sent" and not instance.held
    assert reconciled and reconciled[0][0] == "target" and reconciled[0][1] <= time.time()
    assert instance.send_msg("next", who="target", verify=True) == VERIFIED  # not held
    assert "wechat_send_unconfirmed reason=not_landed" in caplog.text
    assert "wechat_send_reconciled outcome=landed reason=readback" in caplog.text
    assert "hello" not in caplog.text


@pytest.mark.parametrize("check", ["input_empty", "not_started"])
def test_empty_input_box_means_not_sent_and_sending_continues(tmp_path, caplog, check):
    instance, requests, _ = make_sender(tmp_path, [{**UNKNOWN, "step": "paste_failed"}, VERIFIED], [("not_sent", check)])
    with caplog.at_level("INFO", logger="stella.channel.wechat_sender"):
        assert instance.send_msg("hello", who="target", verify=True) == NOT_SENT
    assert instance.last_outcome == "not_sent" and not instance.held
    assert instance.send_msg("later", who="target", verify=True) == VERIFIED
    assert [item["text"] for item in requests] == ["hello", "later"]
    assert f"wechat_send_reconciled outcome=not_sent reason={check}" in caplog.text


def test_residual_text_that_cannot_be_cleared_keeps_the_breaker(tmp_path, caplog):
    instance, requests, _ = make_sender(tmp_path, [not_landed(), VERIFIED], [("held", "foreign_input")])
    with caplog.at_level("INFO", logger="stella.channel.wechat_sender"):
        assert instance.send_msg("hello", who="target", verify=True) == UNKNOWN
        assert instance.held and instance.last_outcome == "held"
        assert instance.send_msg("later", who="target", verify=True) == UNKNOWN
    assert len(requests) == 1  # nothing spawned while held
    assert "wechat_send_reconciled outcome=held reason=foreign_input" in caplog.text
    assert "wechat_send_unconfirmed reason=circuit_open" in caplog.text
    # 「我已核对，继续发送」
    assert instance.resume() is True and not instance.held
    assert instance.send_msg("later", who="target", verify=True) == VERIFIED


def test_steps_before_the_input_box_skip_reconciliation(tmp_path):
    instance, _, reconciled = make_sender(tmp_path, [{**UNKNOWN, "step": "contact_ambiguous"}], [])
    assert instance.send_msg("hello", who="target", verify=True) == NOT_SENT
    assert reconciled == [] and not instance.held


def test_timeout_is_reconciled_after_the_worker_is_killed(tmp_path):
    class Hung(Worker):
        def communicate(self, payload, timeout):
            raise subprocess.TimeoutExpired("worker", timeout)
    killed = []

    class Tracked(Hung):
        def kill(self):
            killed.append(True)
            self.returncode = 1

    outcomes = [("not_sent", "input_empty")]
    instance = ProcessWeChatSender(account="acct", workdir=tmp_path / "sender", state_dir=tmp_path, sessions=("target",),
                                   account_wxid="wxid", process_factory=lambda *a, **k: Tracked(None, []), timeout=0.05,
                                   reconciler=lambda *a: outcomes.pop(0))
    assert instance.send_msg("hello", who="target", verify=True) == NOT_SENT
    assert killed == [True] and not instance.held


def test_default_reconciler_runs_a_worker_and_trusts_only_known_answers(tmp_path):
    requests = []
    answers = [{"status": "reconciled", "outcome": "not_sent", "check": "input_empty"},
               {"status": "reconciled", "outcome": "sent", "check": "input_empty"}]
    instance = ProcessWeChatSender(account="acct", workdir=tmp_path / "sender", state_dir=tmp_path, sessions=("target",),
                                   account_wxid="wxid", process_factory=lambda *a, **k: Worker(answers.pop(0), requests))
    assert instance._reconcile_in_worker("hello", "target", 1234.0) == ("not_sent", "input_empty")
    assert requests[0]["mode"] == "reconcile" and requests[0]["since"] == 1234.0 and requests[0]["target"] == "target"
    assert instance._reconcile_in_worker("hello", "target", 1234.0) == ("held", "reconcile_failed")


def test_external_revoke_during_a_send_is_never_reopened_by_reconciliation(tmp_path):
    instance, requests, reconciled = make_sender(tmp_path, [not_landed()], [("not_sent", "input_empty")])
    instance.revoke()
    assert instance.send_msg("hello", who="target", verify=True) == UNKNOWN
    assert requests == [] and reconciled == [] and instance.held


# ---- the worker's checks -----------------------------------------------------------------------
class Database:
    def __init__(self, rows):
        self.rows = rows

    def get_self_info(self):
        return {"username": "wxid_self"}

    def get_messages(self, target, limit):
        return self.rows


def row(text, created, sender="wxid_self"):
    return {"content": text, "create_time": created, "sender_username": sender}


def test_readback_needs_own_exact_text_after_the_send_started():
    since = 1_000_000.0
    assert _landed(Database([row("hello", since + 2)]), "t", "hello", since)
    assert not _landed(Database([row("hello", since - 3600)]), "t", "hello", since)  # an older identical message
    assert not _landed(Database([row("hello!", since + 2)]), "t", "hello", since)
    assert not _landed(Database([row("hello", since + 2, sender="wxid_other")]), "t", "hello", since)


# The input-box checks moved to tests/test_k30_send_reliability.py (K30 replaced 「先清空」).


# ---- the bridge guard --------------------------------------------------------------------------
class BridgeLike:
    """The vendored bridge's behaviour that matters here: any unconfirmed send latches."""

    def __init__(self, sender):
        self._sender = sender
        self._send_lock = threading.RLock()
        self.blocked = ""
        self.sent = []

    def send_text(self, scope_id, entity_id, text):
        with self._send_lock:
            if self.blocked:
                raise SendOutcomeUnknownError(self.blocked)
            if self._sender.send_msg(text, who=entity_id, verify=True) != VERIFIED:
                self.blocked = "send_text_not_confirmed"
                raise SendOutcomeUnknownError(self.blocked)
            self.sent.append((scope_id, entity_id, text))
            return "wechatauto-send:" + uuid4().hex

    def clear_unknown_send(self):
        with self._send_lock:
            self.blocked = ""


def guarded(sender):
    adapter = BridgeLike(sender)
    adapter.send_text = guard_undelivered(adapter, sender)
    return adapter


def test_guard_turns_not_sent_into_a_definite_failure_and_reopens_the_bridge(tmp_path):
    # K30: one automatic resend first; only when that is undelivered too does the caller see it.
    sender, _, _ = make_sender(tmp_path, [not_landed(), not_landed(), VERIFIED],
                               [("not_sent", "input_empty"), ("not_sent", "input_empty")])
    adapter = guarded(sender)
    with pytest.raises(Exception) as caught:
        adapter.send_text("wechatauto-private", "target", "part one")
    assert type(caught.value).__name__ == "BridgeError" and str(caught.value) == NOT_DELIVERED
    assert adapter.blocked == ""
    # The next part of the same reply goes out.
    assert adapter.send_text("wechatauto-private", "target", "part two").startswith("wechatauto-send:")


def test_guard_keeps_an_unknown_outcome_unknown(tmp_path):
    sender, _, _ = make_sender(tmp_path, [not_landed()], [("held", "foreign_input")])
    adapter = guarded(sender)
    with pytest.raises(SendOutcomeUnknownError):
        adapter.send_text("wechatauto-private", "target", "part one")
    assert adapter.blocked
    with pytest.raises(SendOutcomeUnknownError):
        adapter.send_text("wechatauto-private", "target", "part two")


# ---- the running channel -------------------------------------------------------------------------
def _install(env, tmp_path, responses, outcomes):
    """Give the running fake channel the real sender and guard, with a bridge-like adapter."""
    component = env.bridge.components[-1]
    sender, requests, _ = make_sender(tmp_path, responses, outcomes, sessions=(PRIMARY, FRIEND))
    adapter = component.adapter
    bridge = BridgeLike(sender)
    adapter.send_text = guard_undelivered(bridge, sender)
    adapter.clear_unknown_send = bridge.clear_unknown_send
    component.sender = sender
    return sender, bridge, requests


def _runtime_logs(env) -> str:
    return env.get("/diagnostics/logs", params={"pageSize": 100, "source": "runtime"}).text


def test_channel_resumes_by_itself_when_the_input_box_was_empty(env, tmp_path):
    _connect(env)
    sender, bridge, _ = _install(env, tmp_path, [not_landed(), not_landed(), VERIFIED, VERIFIED],
                                 [("not_sent", "input_empty"), ("not_sent", "input_empty")])
    cursor = _cursor(env)
    env.inject(inbound("在吗", message_id="msg-k29-a"))
    failed = _failure(env, cursor, "msg-k29-a")
    # 「需要处理的回复」: a definite, retryable failure; the channel stays connected.
    assert failed["code"] == "WECHAT_SEND_FAILED" and failed["retryable"] is True
    assert env.get("/channels/wechatauto/status").json()["data"]["status"] == "connected"
    retried = env.post(f"/channels/wechatauto/replies/{failed['failure_id']}/retry")
    assert retried.status_code == 200, retried.text
    env.inject(inbound("还在吗", message_id="msg-k29-b"))
    env.wait(lambda: len(bridge.sent) == 2)
    logs = _runtime_logs(env)
    assert "wechat_send_unconfirmed" in logs and "wechat_send_reconciled" in logs


def test_channel_holds_then_resumes_on_confirmation(env, tmp_path):
    _connect(env)
    sender, bridge, requests = _install(env, tmp_path, [not_landed(), VERIFIED], [("held", "foreign_input")])
    cursor = _cursor(env)
    assert env.post("/channels/wechatauto/sends/resume").json()["data"]["resumed"] is False  # nothing held
    env.inject(inbound("在吗", message_id="msg-k29-c"))
    unknown = _failure(env, cursor, "msg-k29-c")
    assert unknown["code"] == "WECHAT_SEND_UNCONFIRMED" and "failure_id" not in unknown
    env.wait(lambda: env.get("/channels/wechatauto/status").json()["data"]["status"] == "degraded")
    assert sender.held and bridge.blocked
    resumed = env.post("/channels/wechatauto/sends/resume")
    assert resumed.status_code == 200, resumed.text
    data = resumed.json()["data"]
    assert data["resumed"] is True and data["status"] == "connected" and data["reason_code"] is None
    assert not sender.held and not bridge.blocked
    env.inject(inbound("还在吗", message_id="msg-k29-d"))
    env.wait(lambda: len(bridge.sent) == 1)
    # The held text was never sent again by itself: one attempt for it, one for the new reply.
    assert len(requests) == 2
    logs = _runtime_logs(env)
    assert "wechat_send_reconciled" in logs and "wechat_send_resumed" in logs
