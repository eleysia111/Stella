"""K30 (v1.1.7): paste check, step timeouts, reconciliation table, automatic resend, audit.

No WeChat: fake UIA engines, scripted worker answers, a fake database. No message text or
contact name may reach a log line or an audit row.
"""
from __future__ import annotations

import json
import subprocess
import time
from types import SimpleNamespace

import pytest

import app.wechat_channel as channel
import app.wechat_sender as sender_module
from app.wechat_channel import NOT_DELIVERED, guard_undelivered
from app.wechat_sender import (NOT_SENT, SEND_TIMEOUT_SECONDS, STEP_LIMITS, UNKNOWN, VERIFIED, ProcessWeChatSender,
                               StepClock, _check_input, _send_with_uia, normalize_for_compare, parse_output,
                               similarity)
from test_k29_send_circuit import BridgeLike, Worker, _install, _runtime_logs, make_sender, not_landed
from test_wechat_channel import PRIMARY, SendOutcomeUnknownError, _connect, _cursor, _failure, env, inbound  # noqa: F401

SECRET = "私密正文：明天下午三点见"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(sender_module, "TITLE_READ_GAP_SECONDS", 0.0)
    monkeypatch.setattr(channel, "AUTO_RESEND_DELAY_SECONDS", 0.0)


# ---- 2. the comparison ------------------------------------------------------------------------
@pytest.mark.parametrize("want,got", [
    ("好的，明天见！", "好的,明天见!"),                        # full-width vs half-width punctuation
    ("第一行\r\n第二行\n", "第一行\n第二行"),                   # line endings and trailing whitespace
    ("  前后空白  ", "前后空白"),
    ("晚安[月亮]😴", "晚安￼"),                             # sticker code and emoji shown as objects
    ("👨‍👩‍👧 一家人", "￼一家人"),                              # a ZWJ emoji sequence is one object
    ("他说“好”。", '他说"好".'),                                 # CJK quotes and full stop
    ("长" * 3000 + "尾", "长" * 3000 + "尾"),                     # long text
], ids=["fullwidth", "newlines", "whitespace", "sticker_emoji", "zwj", "cjk_quotes", "long"])
def test_normalised_text_matches_what_the_input_box_shows(want, got):
    assert normalize_for_compare(want) == normalize_for_compare(got)
    assert similarity(want, got) == 1.0


def test_different_text_stays_different():
    assert similarity("今天去看电影吧", "我还在加班") < 0.6
    assert similarity("今天去看电影吧", "") == 0.0
    assert 0.6 <= similarity("今天去看电影吧，好不好", "今天去看电影吧") < 1.0


# ---- 1. paste_failed names its check ------------------------------------------------------------
class Engine:
    """Fake bridge UIA engine: ``titles`` are what current_chat() returns, one per read."""

    def __init__(self, *, titles=("好友",), box=None, enter_unknown=False, no_input=False):
        self.titles = list(titles)
        self.box_value = box  # None: read back exactly what was pasted
        self.enter_unknown = enter_unknown
        self.no_input = no_input
        self.entered = []
        self._send_outcome_unknown = False

    def current_chat(self):
        return self.titles.pop(0) if len(self.titles) > 1 else self.titles[0]

    def open_chat(self, label):
        return True

    def _read_edit_value(self, control):
        return self.pasted if self.box_value is None else self.box_value

    def send_text(self, text):
        if self.no_input:
            return False
        self.pasted = text
        ok, _, _ = self._paste_landed(object(), text)
        if not ok:
            return False
        if self.enter_unknown:
            self._send_outcome_unknown = True
            return False
        self.entered.append(text)
        return True


def gui(engine, readback=True):
    return SimpleNamespace(_send_watermark=lambda who: {"username": who}, _get_uia=lambda: engine,
                           _wait_landed=lambda *args: readback)


def send(engine, text="你好[微笑]，在吗？", **kwargs):
    return _send_with_uia(gui(engine), target="wxid_t", label="好友", text=text, check_identity=lambda: None, **kwargs)


def test_paste_check_passes_through_normalisation():
    engine = Engine(box="你好￼,在吗?")
    assert send(engine) == VERIFIED and engine.entered


def test_content_mismatch_names_the_similarity():
    result = send(Engine(box="完全不是这句话"))
    assert result == {**UNKNOWN, "step": "paste_failed", "detail": "content_mismatch", "similarity": 0.0}


def test_title_is_read_again_before_giving_up():
    # One odd read (open_chat check passes, then the paste check reads a wrong title once).
    engine = Engine(titles=("好友", "好友", "别的窗口", "好友"))
    assert send(engine) == VERIFIED
    engine = Engine(titles=("好友", "好友", "别的窗口", "别的窗口", "别的窗口"))
    assert send(engine) == {**UNKNOWN, "step": "paste_failed", "detail": "chat_title_mismatch"}
    assert not engine.entered


def test_no_input_box_and_unknown_enter_are_named():
    assert send(Engine(no_input=True))["detail"] == "readback_unavailable"
    assert send(Engine(enter_unknown=True))["detail"] == "enter_unknown"


def test_steps_are_reported_in_order():
    seen = []
    send(Engine(titles=("别人", "好友")), clock=StepClock(seen.append))
    assert [item["progress"] for item in seen] == ["activate", "search", "open_chat", "paste", "readback"]


# ---- 3. time limits ---------------------------------------------------------------------------
def test_total_limit_is_45_seconds_and_every_step_has_its_own():
    assert SEND_TIMEOUT_SECONDS == 45.0
    assert set(STEP_LIMITS) == {"prepare", "activate", "search", "open_chat", "paste", "readback"}
    clock = StepClock(limits={"search": 0.01})
    clock.enter("search")
    time.sleep(0.03)
    assert clock.overdue() == "search"
    clock.enter("paste")  # no limit given here
    assert clock.overdue() is None


def test_parse_output_keeps_the_last_step():
    raw = b'{"progress": "activate"}\n{"progress": "search"}\n'
    assert parse_output(raw) == ({}, "search")
    raw += json.dumps({**UNKNOWN, "step": "timeout", "last_step": "search"}).encode()
    assert parse_output(raw) == ({**UNKNOWN, "step": "timeout", "last_step": "search"}, "search")
    assert parse_output(b"x" * 5000) == ({}, None)


def test_a_timeout_says_where_the_worker_stopped(tmp_path, caplog):
    class Stuck(Worker):
        calls = 0

        def communicate(self, payload, timeout):
            Stuck.calls += 1
            if Stuck.calls == 1:
                raise subprocess.TimeoutExpired("worker", timeout)
            return b'{"progress": "activate"}\n{"progress": "search"}\n', b""

    outcomes = [("not_sent", "input_empty")]
    settled = []
    instance = ProcessWeChatSender(account="acct", workdir=tmp_path / "s", state_dir=tmp_path, sessions=("t",),
                                   account_wxid="wxid", process_factory=lambda *a, **k: Stuck(None, []),
                                   timeout=0.05, reconciler=lambda *a: outcomes.pop(0))
    instance.on_settled = lambda *args: settled.append(args)
    with caplog.at_level("INFO", logger="stella.channel.wechat_sender"):
        assert instance.send_msg(SECRET, who="t", verify=True) == NOT_SENT
    assert "wechat_send_unconfirmed reason=timeout last_step=search" in caplog.text
    assert settled == [("not_sent", "input_empty", "timeout", {"last_step": "search"})]
    assert SECRET not in caplog.text


def test_watchdog_answer_from_the_worker_carries_the_step(tmp_path):
    answer = {**UNKNOWN, "step": "timeout", "last_step": "open_chat"}
    settled = []
    instance, _, _ = make_sender(tmp_path, [answer], [("not_sent", "input_empty")])
    instance.on_settled = lambda *args: settled.append(args)
    assert instance.send_msg("x", who="target", verify=True) == NOT_SENT
    assert settled[0][2:] == ("timeout", {"last_step": "open_chat"})


def test_paste_detail_reaches_the_audit_callback(tmp_path):
    answer = {**UNKNOWN, "step": "paste_failed", "detail": "content_mismatch", "similarity": 0.534}
    settled = []
    instance, _, _ = make_sender(tmp_path, [answer], [("landed", "sent_from_input")])
    instance.on_settled = lambda *args: settled.append(args)
    assert instance.send_msg("x", who="target", verify=True) == VERIFIED
    assert settled == [("landed", "sent_from_input", "paste_failed",
                        {"sub_reason": "content_mismatch", "similarity": 0.53})]


# ---- 4. reconciliation table ------------------------------------------------------------------
class Database:
    def __init__(self, *, lands_after=None):
        self.lands_after = lands_after  # number of reads before our text appears; None: never
        self.reads = 0

    def get_self_info(self):
        return {"username": "wxid_self"}

    def get_messages(self, target, limit):
        self.reads += 1
        if self.lands_after is not None and self.reads > self.lands_after:
            return [{"content": SECRET, "create_time": 2_000_000, "sender_username": "wxid_self"}]
        return []


class Box:
    def __init__(self, engine):
        self.engine = engine

    def SendKeys(self, keys, waitTime=0):  # noqa: N802 (uiautomation name)
        self.engine.keys.append(keys)
        if keys == "{Enter}":
            self.engine.values = [""]
            self.engine.on_enter()


class InputEngine:
    def __init__(self, values, *, on_enter=lambda: None):
        self.values = list(values)  # what the input box shows on each read
        self.keys, self.clicked = [], 0
        self.on_enter = on_enter

    def current_chat(self):
        return "好友"

    def open_chat(self, label):
        return True

    def _chat_input(self):
        return Box(self)

    def _read_edit_value(self, box):
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]

    def _click_ctrl(self, box):
        self.clicked += 1


def check(engine, database, **waits):
    waits = {"grace": 0, "foreign_wait": 0, "enter_wait": 0, **waits}
    result = _check_input(SimpleNamespace(_get_uia=lambda: engine), database, target="t", label="好友", text=SECRET,
                          since=2_000_000.0, check_identity=lambda: None, **waits)
    return result["outcome"], result["check"]


def test_empty_box_and_no_readback_is_not_sent():
    engine = InputEngine([""])
    assert check(engine, Database()) == ("not_sent", "input_empty") and engine.keys == []


def test_empty_box_and_late_readback_is_sent():
    assert check(InputEngine([""]), Database(lands_after=0)) == ("landed", "readback")


def test_our_own_text_in_the_box_is_sent_with_enter():
    database = Database()
    engine = InputEngine([SECRET.replace("：", ":")], on_enter=lambda: setattr(database, "lands_after", 0))
    assert check(engine, database) == ("landed", "sent_from_input")
    assert engine.keys == ["{Enter}"] and engine.clicked == 1


def test_enter_that_never_reads_back_keeps_the_breaker():
    engine = InputEngine([SECRET])
    assert check(engine, Database()) == ("held", "enter_unconfirmed") and engine.keys == ["{Enter}"]


def test_someone_elses_text_is_never_touched():
    engine = InputEngine(["我自己在打的字"])
    assert check(engine, Database()) == ("held", "foreign_input")
    assert engine.keys == [] and engine.clicked == 0


def test_someone_elses_text_then_our_text_lands_meanwhile():
    assert check(InputEngine(["我自己在打的字"]), Database(lands_after=0)) == ("landed", "readback")


def test_someone_elses_text_that_the_user_then_sends_is_not_ours():
    engine = InputEngine(["我自己在打的字", ""])
    assert check(engine, Database()) == ("not_sent", "input_empty") and engine.keys == []


def test_unreadable_box_keeps_the_breaker():
    assert check(InputEngine([None]), Database()) == ("held", "input_unreadable")


# ---- 4. automatic resend, order kept ----------------------------------------------------------
def test_undelivered_part_is_resent_once_before_the_next_part(tmp_path, caplog):
    instance, requests, _ = make_sender(tmp_path, [not_landed(), VERIFIED, VERIFIED],
                                        [("not_sent", "input_empty")])
    adapter = BridgeLike(instance)
    adapter.send_text = guard_undelivered(adapter, instance)
    with caplog.at_level("INFO", logger="stella.channel.wechatauto"):
        assert adapter.send_text("wechatauto-private", "target", "第一段").startswith("wechatauto-send:")
        assert adapter.send_text("wechatauto-private", "target", "第二段").startswith("wechatauto-send:")
    assert [item["text"] for item in requests] == ["第一段", "第一段", "第二段"]
    assert [item[2] for item in adapter.sent] == ["第一段", "第二段"]
    assert "wechat_send_auto_resent outcome=sent" in caplog.text and "第一段" not in caplog.text


def test_resend_happens_only_once(tmp_path):
    instance, requests, _ = make_sender(tmp_path, [not_landed(), not_landed(), VERIFIED],
                                        [("not_sent", "input_empty"), ("not_sent", "input_empty")])
    adapter = BridgeLike(instance)
    adapter.send_text = guard_undelivered(adapter, instance)
    with pytest.raises(Exception) as caught:
        adapter.send_text("wechatauto-private", "target", "第一段")
    assert type(caught.value).__name__ == "BridgeError" and str(caught.value) == NOT_DELIVERED
    assert len(requests) == 2 and channel.resend_key("target", "第一段") in instance.auto_resent
    assert adapter.send_text("wechatauto-private", "target", "第二段").startswith("wechatauto-send:")


# ---- the running channel: run.log, audit row, hold reason ----------------------------------------
def test_failed_resend_is_marked_and_audited(env, tmp_path):
    _connect(env)
    _install(env, tmp_path, [{**UNKNOWN, "step": "paste_failed", "detail": "chat_title_mismatch"},
                             {**UNKNOWN, "step": "chat_mismatch"}, VERIFIED],
             [("not_sent", "input_empty")])
    env.app.state.channel_manager._install_send_audit(env.bridge.components[-1], env.app.state.stella_runtime,
                                                      "shiroha")
    cursor = _cursor(env)
    env.inject(inbound("在吗", message_id="msg-k30-a"))
    failed = _failure(env, cursor, "msg-k30-a")
    assert failed["code"] == "WECHAT_SEND_FAILED" and failed["auto_resent"] is True and failed["retryable"] is True
    exported = env.get("/diagnostics/export", params={"source": "audit"})
    rows = [item for item in exported.json()["data"]["items"] if item.get("message") == "wechat_send_reconciled"
            or item.get("action") == "wechat_send_reconciled"]
    details = [row["detail"] for row in rows]
    first = {"outcome": "not_sent", "reason": "input_empty", "step": "paste_failed", "sub_reason": "chat_title_mismatch"}
    assert any(first.items() <= d.items() for d in details), details
    assert any(d.get("reason") == "not_started" and d.get("step") == "chat_mismatch" for d in details), details
    assert "你好" not in exported.text and PRIMARY not in exported.text
    logs = _runtime_logs(env)
    assert "wechat_send_auto_resent" in logs and "你好" not in logs


def test_hold_reason_is_in_the_status(env, tmp_path):
    _connect(env)
    sender, bridge, _ = _install(env, tmp_path, [not_landed()], [("held", "foreign_input")])
    env.app.state.channel_manager._install_send_audit(env.bridge.components[-1], env.app.state.stella_runtime,
                                                      "shiroha")
    assert env.get("/channels/wechatauto/status").json()["data"]["send_hold_reason"] is None
    assert env.get("/channels/wechatauto/settings").json()["data"]["send_hold_reason"] is None
    env.inject(inbound("在吗", message_id="msg-k30-b"))
    env.wait(lambda: env.get("/channels/wechatauto/status").json()["data"]["status"] == "degraded")
    status = env.get("/channels/wechatauto/status").json()["data"]
    assert status["reason_code"] == "WECHAT_SEND_UNCONFIRMED" and status["send_hold_reason"] == "foreign_input"
    # The channel page reads settings first: same reason there (K30 fix, V1.1.7 §6).
    settings = env.get("/channels/wechatauto/settings").json()["data"]
    assert settings["reason_code"] == "WECHAT_SEND_UNCONFIRMED" and settings["send_hold_reason"] == "foreign_input"
    resumed = env.post("/channels/wechatauto/sends/resume").json()["data"]
    assert resumed["resumed"] is True and resumed["send_hold_reason"] is None
    assert env.get("/channels/wechatauto/settings").json()["data"]["send_hold_reason"] is None
