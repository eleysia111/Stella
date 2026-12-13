"""Desktop K46b: images and animated stickers through the sender worker. No WeChat is touched:
fake processes, a fake GUI and a fake database only."""
from __future__ import annotations

import json
import logging
import subprocess
import threading
from types import SimpleNamespace

import pytest

from app import wechat_sender
from app.wechat_sender import (MEDIA_STEP_LIMITS, NOT_SENT, UNKNOWN, VERIFIED, ProcessWeChatSender, StepClock,
                               _check_media_input, _media_landed, _send_media_with_uia, media_path)


# ---- parent side -------------------------------------------------------------------------
class FakeProcess:
    def __init__(self, response=None, hang=False):
        self.response = response if response is not None else dict(VERIFIED)
        self.hang = hang
        self.killed = threading.Event()
        self.returncode = None
        self.payload = None

    def communicate(self, payload, timeout):
        if payload is not None:
            self.payload = json.loads(payload)
        if self.hang and not self.killed.wait(timeout):
            raise subprocess.TimeoutExpired("private-worker", timeout)
        if self.killed.is_set():
            return b"", b""
        self.returncode = 0 if self.response == VERIFIED else 1
        return json.dumps(self.response).encode(), b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = 1
        self.killed.set()

    def wait(self, timeout):
        return self.returncode


def make_sender(tmp_path, process, *, media_reconciler=None, media_timeout=0.5):
    spawned = []
    reconciled = []

    def factory(command, **kwargs):
        spawned.append(command)
        return process

    def reconcile(kind, who, since):
        reconciled.append((kind, who))
        return media_reconciler(kind, who, since) if media_reconciler else ("held", "reconcile_failed")

    instance = ProcessWeChatSender(account="private-account", workdir=tmp_path / "sender", state_dir=tmp_path,
                                   sessions=("private-target",), account_wxid="private-wxid",
                                   process_factory=factory, timeout=0.5, media_timeout=media_timeout,
                                   reconciler=lambda *a: ("held", "reconcile_failed"),
                                   media_reconciler=reconcile)
    audit = []
    instance.on_settled = lambda outcome, check, step, info: audit.append((outcome, check, step, info))
    return instance, spawned, reconciled, audit


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / "files" / "still.png"
    path.parent.mkdir()
    path.write_bytes(b"\x89PNG not really")
    return path


@pytest.fixture
def animation(tmp_path):
    path = tmp_path / "files" / "moving.gif"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"GIF89a not really")
    return path


def test_an_image_and_a_sticker_go_through_the_worker(tmp_path, picture, animation):
    process = FakeProcess()
    instance, spawned, reconciled, _ = make_sender(tmp_path, process)
    assert instance.send_image(str(picture), who="private-target", verify=True) == VERIFIED
    assert process.payload["kind"] == "image" and process.payload["path"] == str(picture.resolve())
    assert "text" not in process.payload and instance.last_outcome == "sent"
    process = FakeProcess()
    instance, spawned, reconciled, _ = make_sender(tmp_path, process)
    assert instance.send_sticker(str(animation), who="private-target", verify=True) == VERIFIED
    assert process.payload["kind"] == "sticker" and reconciled == []
    assert "private-" not in " ".join(spawned[0])  # nothing private on the command line


def test_the_bridge_finds_and_can_call_the_media_methods():
    import inspect
    for name in ("send_image", "send_sticker"):
        parameters = inspect.signature(getattr(ProcessWeChatSender, name)).parameters
        assert {"path", "who", "verify"} <= set(parameters)
        assert "custom_emoji_index" not in parameters  # only the paste path, never the native panel


def test_an_unusable_file_is_refused_before_any_worker(tmp_path, picture, animation):
    instance, spawned, _, audit = make_sender(tmp_path, FakeProcess())
    big = tmp_path / "files" / "big.png"
    big.write_bytes(b"x" * (wechat_sender.MAX_MEDIA_BYTES + 1))
    empty = tmp_path / "files" / "empty.png"
    empty.write_bytes(b"")
    for path, sender_call in ((tmp_path / "missing.png", instance.send_image),
                              ("relative.png", instance.send_image),
                              (big, instance.send_image),
                              (empty, instance.send_image),
                              (tmp_path / "files", instance.send_image),
                              (picture, instance.send_sticker),          # a sticker must be a GIF
                              (tmp_path / "files" / "x.exe", instance.send_image)):
        assert sender_call(str(path), who="private-target", verify=True) == NOT_SENT, path
    assert instance.send_image(str(picture), who="outsider", verify=True) == NOT_SENT
    assert instance.send_image(str(picture), who="private-target", verify=False) == NOT_SENT
    assert spawned == [] and not instance.held
    assert {step for _o, _c, step, _i in audit} == {"media_invalid", "target_invalid"}
    assert all(info == {"media": info["media"]} for *_rest, info in audit)
    assert media_path(str(animation), "sticker") and media_path(str(animation), "image")
    assert media_path(str(picture), "video") is None


@pytest.mark.parametrize("step", ["input_box_missing", "input_busy", "open_chat_failed", "chat_mismatch",
                                  "watermark_missing", "uia_unavailable", "media_invalid"])
def test_steps_before_the_paste_are_not_delivered_without_reconciling(tmp_path, picture, step):
    response = {**UNKNOWN, "step": step}
    instance, _, reconciled, audit = make_sender(tmp_path, FakeProcess(response))
    assert instance.send_image(str(picture), who="private-target", verify=True) == NOT_SENT
    assert reconciled == [] and not instance.held and instance.last_outcome == "not_sent"
    assert audit[-1][:3] == ("not_sent", "not_started", step) and audit[-1][3]["media"] == "image"


@pytest.mark.parametrize("step", ["paste_failed", "not_landed"])
def test_operated_but_not_confirmed_is_never_a_success(tmp_path, animation, step):
    """「表情已操作发送，但数据库未确认」: reconciled, and only the database can make it a success."""
    response = {**UNKNOWN, "step": step, "box": "uia"}
    held_sender, _, reconciled, audit = make_sender(tmp_path, FakeProcess(response))
    assert held_sender.send_sticker(str(animation), who="private-target", verify=True) == UNKNOWN
    assert reconciled == [("sticker", "private-target")]
    assert held_sender.held and held_sender.last_outcome == "held"  # the breaker: no later send slips through
    assert audit[-1][0] == "held" and audit[-1][3] == {"media": "sticker", "box": "uia"}
    assert held_sender.send_msg("next part", who="private-target", verify=True) == UNKNOWN  # circuit open

    gone, _, _, _ = make_sender(tmp_path / "gone", FakeProcess(response),
                                media_reconciler=lambda *a: ("not_sent", "input_empty"))
    assert gone.send_sticker(str(animation), who="private-target", verify=True) == NOT_SENT
    assert not gone.held and gone.last_outcome == "not_sent"

    late, _, _, _ = make_sender(tmp_path / "late", FakeProcess(response),
                                media_reconciler=lambda *a: ("landed", "readback"))
    assert late.send_sticker(str(animation), who="private-target", verify=True) == VERIFIED
    assert late.last_outcome == "sent"


def test_a_success_must_be_exactly_verified(tmp_path, picture):
    for response in ({"status": "success"}, {"verified": True}, {**VERIFIED, "box": "uia"}):
        instance, _, reconciled, _ = make_sender(tmp_path, FakeProcess(response))
        assert instance.send_image(str(picture), who="private-target", verify=True) == UNKNOWN
        assert reconciled == [("image", "private-target")]


def test_media_sends_have_their_own_time_budget(tmp_path, picture):
    instance, _, reconciled, audit = make_sender(tmp_path, FakeProcess(hang=True), media_timeout=0.05)
    assert instance.send_image(str(picture), who="private-target", verify=True) == UNKNOWN
    assert audit[-1][2] == "timeout" and reconciled == [("image", "private-target")]
    assert MEDIA_STEP_LIMITS["paste"] > wechat_sender.STEP_LIMITS["paste"]
    assert wechat_sender.MEDIA_SEND_TIMEOUT_SECONDS > wechat_sender.SEND_TIMEOUT_SECONDS


def test_the_unconfirmed_log_names_the_step_never_the_file(tmp_path, picture, caplog):
    instance, _, _, _ = make_sender(tmp_path, FakeProcess({**UNKNOWN, "step": "not_landed", "box": "pixel"}))
    with caplog.at_level(logging.INFO, logger="stella.channel.wechat_sender"):
        instance.send_image(str(picture), who="private-target", verify=True)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "wechat_send_unconfirmed reason=not_landed media=image box=pixel" in text
    assert "still.png" not in text and "private-target" not in text


# ---- worker side -------------------------------------------------------------------------
class FakeEngine:
    def __init__(self, *, chat="Label", value="", rect=(-125, 922, 415, 1001), opens=True):
        self.chat, self.value, self.rect, self.opens = chat, value, rect, opens
        self.enter_pressed = False

    def current_chat(self):
        return self.chat

    def open_chat(self, label):
        if self.opens:
            self.chat = label
        return self.opens

    def _chat_input(self):
        if self.rect is None:
            return None
        left, top, right, bottom = self.rect
        return SimpleNamespace(BoundingRectangle=SimpleNamespace(left=left, top=top, right=right, bottom=bottom),
                               SendKeys=lambda *a, **k: setattr(self, "enter_pressed", True))

    def _read_edit_value(self, control):
        return self.value

    def _click_ctrl(self, control):
        self.enter_pressed = True


class FakeGui:
    origin_x, origin_y, render_w, render_h = -445, 161, 880, 896

    def __init__(self, engine, *, landed=True, frames=3, submitted=True, probe=None):
        self.engine, self.landed, self.frames, self.submitted, self.probe = engine, landed, frames, submitted, probe
        self.pasted = []
        self.released = 0

    def _get_uia(self):
        return self.engine

    def _send_watermark(self, target):
        return {"username": target, "seq": 1}

    def _animated_sticker_frames(self, path):
        return self.frames

    def ensure_visible(self, keep_topmost=True):
        return True

    def release_foreground(self):
        self.released += 1

    def _probe_input_box(self):
        return self.probe

    def _update_render_rect(self):
        pass

    def get_input_box(self):  # the bridge's own: a guessed box in the message area
        return (193, 705, 880, 823)

    def _paste_attachment_and_send(self, path, box):
        self.pasted.append(box)
        return self.submitted

    def _verify_attachment_sent(self, path, who, mark):
        return self.landed

    def _verify_sticker_sent(self, who, mark):
        return self.landed


def send(gui, kind, path, **kwargs):
    return _send_media_with_uia(gui, kind=kind, target="wxid-target", label="Label", path=str(path),
                                check_identity=lambda: None, clock=StepClock(limits={}), **kwargs)


def test_the_worker_pastes_into_the_uia_box_and_requires_the_readback(picture, monkeypatch):
    monkeypatch.setattr(wechat_sender, "TITLE_READ_GAP_SECONDS", 0)
    gui = FakeGui(FakeEngine())
    assert send(gui, "image", picture) == VERIFIED
    assert gui.pasted == [(320, 761, 860, 840)] and gui.released == 1
    unconfirmed = FakeGui(FakeEngine(), landed=False)
    assert send(unconfirmed, "sticker", picture) == {**UNKNOWN, "step": "not_landed", "box": "uia"}
    not_submitted = FakeGui(FakeEngine(), submitted=False)
    assert send(not_submitted, "image", picture)["step"] == "paste_failed"


def test_without_a_located_box_nothing_is_pasted(picture, monkeypatch):
    monkeypatch.setattr(wechat_sender, "TITLE_READ_GAP_SECONDS", 0)
    monkeypatch.setattr("app.wechat_input_box.PIXEL_PROBE_PAUSE_SECONDS", 0)
    gui = FakeGui(FakeEngine(rect=None))
    assert send(gui, "image", picture)["step"] == "input_box_missing"
    assert gui.pasted == [] and gui.released == 1  # never the guessed (193, 705, 880, 823)
    # The control is there (its value is readable) but its rectangle is implausible: the pixel probe.
    pixel = FakeGui(FakeEngine(rect=(-445, 200, 435, 260)), probe=(193, 754, 880, 870))
    assert send(pixel, "image", picture) == VERIFIED and pixel.pasted == [(193, 754, 880, 870)]
    # No control at all: emptiness cannot be checked, so nothing is pasted even with a pixel box.
    blind = FakeGui(FakeEngine(rect=None), probe=(193, 754, 880, 870))
    assert send(blind, "image", picture)["step"] == "input_busy" and blind.pasted == []


def test_an_input_box_holding_anything_is_never_touched(picture, monkeypatch):
    monkeypatch.setattr(wechat_sender, "TITLE_READ_GAP_SECONDS", 0)
    for value in ("用户正在打的字", "￼", None):
        gui = FakeGui(FakeEngine(value=value))
        assert send(gui, "image", picture)["step"] == "input_busy"
        assert gui.pasted == []


def test_the_worker_checks_chat_and_sticker_frames(picture, monkeypatch):
    monkeypatch.setattr(wechat_sender, "TITLE_READ_GAP_SECONDS", 0)
    assert send(FakeGui(FakeEngine(chat="Other", opens=False)), "image", picture)["step"] == "open_chat_failed"
    assert send(FakeGui(FakeEngine(), frames=1), "sticker", picture)["step"] == "media_invalid"
    assert _send_media_with_uia(FakeGui(FakeEngine()), kind="image", target="t", label="Label", path=None,
                                check_identity=lambda: None)["step"] == "media_invalid"


class FakeDatabase:
    def __init__(self, rows):
        self.rows = rows

    def get_self_info(self):
        return {"username": "wxid-self"}

    def get_messages(self, target, limit=50):
        return self.rows


def row(kind, created, sender="wxid-self"):
    return {"type": kind, "create_time": created, "sender_username": sender}


def test_media_rows_count_only_from_this_account_after_the_send():
    since = 1_000_000.0
    assert _media_landed(FakeDatabase([row("图片", since + 2)]), "t", "image", since)
    assert _media_landed(FakeDatabase([row("动画表情", since)]), "t", "sticker", since)
    assert not _media_landed(FakeDatabase([row("图片", since + 2)]), "t", "sticker", since)
    assert not _media_landed(FakeDatabase([row("图片", since + 2, sender="wxid-friend")]), "t", "image", since)
    assert not _media_landed(FakeDatabase([row("图片", since - 60)]), "t", "image", since)
    assert not _media_landed(FakeDatabase([row("图片", since)]), "t", None, since)


def test_reconciling_a_media_send_never_presses_enter(monkeypatch):
    monkeypatch.setattr(wechat_sender, "TITLE_READ_GAP_SECONDS", 0)
    since = 1_000_000.0

    def check(value, rows):
        engine = FakeEngine(value=value)
        result = _check_media_input(FakeGui(engine), FakeDatabase(rows), target="t", label="Label", kind="image",
                                    since=since, check_identity=lambda: None, grace=0, foreign_wait=0)
        assert engine.enter_pressed is False
        return result["outcome"], result["check"]

    assert check("", [row("图片", since + 1)]) == ("landed", "readback")
    assert check("", []) == ("not_sent", "input_empty")
    assert check("￼", []) == ("held", "input_not_empty")  # a draft may still be ours: keep the breaker
    assert check("￼", [row("图片", since + 1)]) == ("landed", "readback")
    assert check(None, []) == ("held", "input_unreadable")


# ---- channel side ------------------------------------------------------------------------
class SendOutcomeUnknownError(RuntimeError):
    pass


class FakeAdapter:
    def __init__(self, sender):
        self.sender = sender
        self.calls = 0
        self.cleared = 0
        self._send_lock = threading.RLock()

    def send_sticker(self, scope_id, entity_id, sticker):
        self.calls += 1
        raise SendOutcomeUnknownError("send_sticker_not_confirmed")

    def clear_unknown_send(self):
        self.cleared += 1


def test_a_media_send_proved_undelivered_reopens_the_breaker_without_resending():
    from app.wechat_channel import NOT_DELIVERED, guard_media_undelivered
    sender = SimpleNamespace(last_outcome="not_sent")
    adapter = FakeAdapter(sender)
    guarded = guard_media_undelivered(adapter, sender, "send_sticker")
    with pytest.raises(Exception) as caught:
        guarded("wechatauto-private", "wxid-target", object())
    assert type(caught.value).__name__ == "BridgeError" and str(caught.value) == NOT_DELIVERED
    assert adapter.calls == 1 and adapter.cleared == 1

    sender.last_outcome = "held"
    with pytest.raises(SendOutcomeUnknownError):
        guarded("wechatauto-private", "wxid-target", object())
    assert adapter.calls == 2 and adapter.cleared == 1  # unknown: the breaker stays for K29
