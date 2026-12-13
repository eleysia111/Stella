"""No WeChat is touched: process ownership, cancellation and readback barriers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from app.wechat_sender import NOT_SENT, ProcessWeChatSender, UNKNOWN, _close_job, _spawn_process, _send_with_uia, validate_database


class FakeProcess:
    def __init__(self, *, response=None, hang=False):
        self.response = response or {"status": "success", "verified": True}
        self.hang = hang
        self.entered = threading.Event()
        self.killed = threading.Event()
        self.release = threading.Event()
        self.sent = []
        self.returncode = None

    def communicate(self, payload, timeout):
        self.payload = json.loads(payload)
        self.entered.set()
        if self.hang and not self.killed.wait(timeout):
            raise subprocess.TimeoutExpired("private-worker", timeout)
        if self.killed.is_set():
            return b"", b""
        self.sent.append(self.payload["text"])
        self.returncode = 0
        return json.dumps(self.response).encode(), b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = 1
        self.killed.set()

    def wait(self, timeout):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("private-worker", timeout)
        return self.returncode


def held(*_args):
    """Reconciliation that cannot settle: the pre-K29 latch, for the barrier tests below."""
    return "held", "reconcile_failed"


def sender(tmp_path, process, *, timeout=0.5, reconciler=held):
    calls = []
    def factory(command, **kwargs):
        calls.append((command, kwargs))
        return process
    instance = ProcessWeChatSender(account="private-account", workdir=tmp_path / "sender", state_dir=tmp_path,
        sessions=("private-target",), account_wxid="private-wxid", process_factory=factory, timeout=timeout,
        reconciler=reconciler)
    return instance, calls


def test_success_requires_readback_and_private_pipe(tmp_path):
    process = FakeProcess()
    instance, calls = sender(tmp_path, process)
    assert instance.send_msg("private-message", who="private-target", verify=True) == {"status": "success", "verified": True}
    command, kwargs = calls[0]
    assert "private-" not in " ".join(command)
    assert kwargs["stdin"] == kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert process.payload["account"] == "private-account"
    assert process.sent == ["private-message"]
    # K29: rejected before any worker starts, so definitely not delivered.
    assert instance.send_msg("private-message", who="outsider", verify=True) == NOT_SENT
    assert instance.send_msg("private-message", who="private-target", verify=False) == NOT_SENT
    assert len(calls) == 1


def _seed_workdir(root: Path) -> None:
    (root / "db_storage").mkdir(parents=True)
    (root / "db_storage" / "message_0.db").write_bytes(b"decrypted")
    (root / "session.db").write_bytes(b"decrypted")
    (root / "keys.json").write_text("{}", encoding="utf-8")


def test_ocr_capture_does_not_outlive_a_send(tmp_path):
    from app.wechat_sender import OCR_CAPTURE_NAME
    (tmp_path / OCR_CAPTURE_NAME).write_bytes(b"stale")
    instance, _ = sender(tmp_path, FakeProcess())
    assert not (tmp_path / OCR_CAPTURE_NAME).exists()  # leftover from a crash
    (tmp_path / OCR_CAPTURE_NAME).write_bytes(b"chat window")
    assert instance.send_msg("text", who="private-target", verify=True)["verified"] is True
    assert not (tmp_path / OCR_CAPTURE_NAME).exists()
    killed, _ = sender(tmp_path / "killed", FakeProcess(hang=True), timeout=0.03)
    (tmp_path / "killed").mkdir(exist_ok=True)
    (tmp_path / "killed" / OCR_CAPTURE_NAME).write_bytes(b"chat window")
    assert killed.send_msg("text", who="private-target", verify=True) == UNKNOWN
    assert not (tmp_path / "killed" / OCR_CAPTURE_NAME).exists()


def test_decrypted_copies_do_not_outlive_a_send(tmp_path):
    # N8 §8: the listener owns the only persistent decrypted copy; the sender's is per send.
    instance, _ = sender(tmp_path, FakeProcess())
    _seed_workdir(tmp_path / "sender")
    assert instance.send_msg("text", who="private-target", verify=True)["verified"] is True
    assert sorted(item.name for item in (tmp_path / "sender").iterdir()) == ["keys.json"]
    killed, _ = sender(tmp_path / "killed", FakeProcess(hang=True), timeout=0.03)
    _seed_workdir(tmp_path / "killed" / "sender")
    assert killed.send_msg("text", who="private-target", verify=True) == UNKNOWN
    assert sorted(item.name for item in (tmp_path / "killed" / "sender").iterdir()) == ["keys.json"]


@pytest.mark.parametrize("response", [{"status": "success"}, {"verified": True}, {"status": "error", "reason": "secret"}])
def test_unconfirmed_response_latches_without_retry(tmp_path, response):
    instance, calls = sender(tmp_path, FakeProcess(response=response))
    assert instance.send_msg("text", who="private-target", verify=True) == UNKNOWN
    assert instance.send_msg("second", who="private-target", verify=True) == UNKNOWN
    assert len(calls) == 1


def test_timeout_kills_process_and_never_sends_after_release(tmp_path):
    process = FakeProcess(hang=True)
    instance, calls = sender(tmp_path, process, timeout=0.03)
    started = time.monotonic()
    assert instance.send_msg("text", who="private-target", verify=True) == UNKNOWN
    assert time.monotonic() - started < 0.5
    assert process.killed.is_set()
    process.release.set()
    assert instance.send_msg("retry", who="private-target", verify=True) == UNKNOWN
    assert process.sent == [] and len(calls) == 1


def test_revoke_while_sending_blocks_queued_caller(tmp_path):
    process = FakeProcess(hang=True)
    instance, calls = sender(tmp_path, process, timeout=3)
    results = []
    first = threading.Thread(target=lambda: results.append(instance.send_msg("first", who="private-target", verify=True)))
    second = threading.Thread(target=lambda: results.append(instance.send_msg("queued", who="private-target", verify=True)))
    first.start()
    assert process.entered.wait(1)
    second.start()
    assert instance.revoke()
    process.release.set()
    first.join(1)
    second.join(1)
    assert not first.is_alive() and not second.is_alive()
    assert results == [UNKNOWN, UNKNOWN]
    assert process.sent == [] and len(calls) == 1


@pytest.mark.parametrize("field,value", [("account", "other"), ("workdir", "other"), ("keys_file", "other"), ("account_dir", "other")])
def test_database_recovery_cannot_change_identity_or_directory(tmp_path, field, value):
    database = SimpleNamespace(account="selected", account_dir=tmp_path / "selected", workdir=tmp_path,
                               keys_file=tmp_path / "keys.json")
    validate_database(database, "selected", tmp_path)
    setattr(database, field, value)
    with pytest.raises(RuntimeError, match="^wechat_account_identity_unavailable$"):
        validate_database(database, "selected", tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_revocation_terminates_entire_process_tree():
    import psutil
    code = ("import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            "print(p.pid,flush=True); time.sleep(60)")
    process = _spawn_process([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    child = None
    try:
        child = psutil.Process(int(process.stdout.readline()))
        started = time.monotonic()
        assert ProcessWeChatSender._terminate(process, 1)
        assert time.monotonic() - started < 1.5
        child.wait(timeout=0.5)
        assert not child.is_running() or child.status() == psutil.STATUS_DEAD
    finally:
        ProcessWeChatSender._terminate(process, 1)
        _close_job(process)
        process.stdin.close()
        process.stdout.close()


def test_source_worker_rejects_invalid_request_without_importing_gui():
    from app.wechat_sender import parse_output
    result = subprocess.run(ProcessWeChatSender.command(), input=b"{}", capture_output=True, timeout=5)
    # K30: a progress line for the step it started, then the answer.
    assert result.returncode == 1 and parse_output(result.stdout) == (UNKNOWN, "prepare") and result.stderr == b""


def test_revoke_is_bounded_while_process_creation_is_blocked(tmp_path):
    entered, release = threading.Event(), threading.Event()
    process = FakeProcess()
    def factory(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return process
    instance, _ = sender(tmp_path, process)
    instance._process_factory = factory
    worker = threading.Thread(target=lambda: instance.send_msg("text", who="private-target", verify=True))
    worker.start()
    try:
        assert entered.wait(1)
        started = time.monotonic()
        assert instance.revoke(0.02) is False
        assert time.monotonic() - started < 0.2
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive() and process.killed.is_set() and not process.sent


@pytest.mark.parametrize("initial,opened,switched,readback,expected", [
    ("test", "test", False, True, True),
    ("test2", "test", False, True, True),
    ("test2", "test2", False, True, False),
    ("test", "test", True, True, False),
    ("test", "test", False, False, False),
])
def test_uia_requires_exact_target_and_readback(initial, opened, switched, readback, expected):
    class Engine:
        name = initial
        sent = 0
        def current_chat(self): return self.name
        def open_chat(self, label):
            assert self._resolve_search_keyword(label) == ["test"]
            self.name = opened
            return True
        def _read_edit_value(self, control):
            # K30: the sender reads the input box itself; the chat switches meanwhile.
            if switched:
                self.name = "test2"
            return self.pasted
        def send_text(self, value):
            self.pasted = value
            ok, _, _ = self._paste_landed(None, value)
            if ok:
                self.sent += 1
            return ok
    engine = Engine()
    gui = SimpleNamespace(_send_watermark=lambda who: {"username": who}, _get_uia=lambda: engine,
                          _wait_landed=lambda *args: readback)
    result = _send_with_uia(gui, target="room@chatroom", label="test", text="hello", check_identity=lambda: None)
    assert (result.get("verified") is True) == expected
    if switched or opened == "test2":
        assert engine.sent == 0


def test_uia_unavailable_never_uses_ocr():
    gui = SimpleNamespace(_send_watermark=lambda who: {"username": who}, _get_uia=lambda: None)
    # K27: the worker names the step it stopped at; the caller still only sees UNKNOWN.
    assert _send_with_uia(gui, target="id", label="test", text="hello", check_identity=lambda: None) == {**UNKNOWN, "step": "uia_unavailable"}


# _send_with_uia narrows these private bridge hooks at runtime (no source patch).
# If a bridge update renames one, the narrowing would silently stop applying, so
# the vendored source must still define every hook it replaces or wraps.
RUNTIME_HOOKS = {
    ("guia.py", "WeChatGUI"): {"_get_uia", "_verify_usernames", "_send_watermark", "_wait_landed",
                               # K46b: media sends (input box, paste, readback, window order).
                               "get_input_box", "_probe_input_box", "_update_render_rect", "_animated_sticker_frames",
                               "ensure_visible", "release_foreground", "_paste_attachment_and_send",
                               "_verify_attachment_sent", "_verify_sticker_sent"},
    ("uia_driver.py", "WeChatUIA"): {"current_chat", "_resolve_search_keyword", "open_chat", "send_text", "_paste_landed",
                                     # K29 reconciliation reads and clears the chat input box.
                                     "_chat_input", "_read_edit_value",
                                     # K30: Enter for our own pending text; the bridge's unknown-Enter flag.
                                     "_click_ctrl"},
}


def test_vendored_bridge_still_defines_every_runtime_hook():
    import ast
    root = Path(__file__).resolve().parents[1] / "vendor" / "wechatauto" / "wechatauto"
    for (module, cls), hooks in RUNTIME_HOOKS.items():
        tree = ast.parse((root / module).read_text(encoding="utf-8"))
        node = next(item for item in tree.body if isinstance(item, ast.ClassDef) and item.name == cls)
        defined = {item.name for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert hooks <= defined, (module, cls, hooks - defined)


def test_vendored_bridge_still_offers_what_the_k29_guard_uses():
    # app.wechat_channel.guard_undelivered clears the breaker under the bridge's own send lock.
    source = (Path(__file__).resolve().parents[1] / "vendor" / "wechatauto" / "wechatauto" / "stella_bridge.py").read_text(
        encoding="utf-8")
    assert "def clear_unknown_send(self) -> None:" in source
    assert "self._send_lock = threading.RLock()" in source
    assert "class BridgeError(RuntimeError):" in source and "class SendOutcomeUnknownError(SendError):" in source
