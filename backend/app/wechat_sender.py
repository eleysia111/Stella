"""Bounded, revocable GUI text, image and sticker sends over anonymous private subprocess pipes.

Only this disposable process imports/initializes the GUI. Neither account IDs nor
message text enter argv, logs, or a public listener. The vendored bridge remains
the authority for database readback and unknown-outcome circuit breaking.

K29 (v1.1.6, Q15 = B): an unconfirmed send is reconciled before the breaker
stays open. A second worker reads the local database for up to 30 seconds, then
looks at the chat's input box: empty (or emptied) means the text never left, so
sending resumes and that part can be resent; text that cannot be cleared keeps
the breaker open until the user confirms (N8 §7).

K30 (v1.1.7): the paste check compares normalised text (NFKC, CJK punctuation,
whitespace, emoji and sticker codes) and re-reads the chat title up to three
times; ``paste_failed`` names which check failed. The worker reports each step
as it starts, so a timeout says where it stopped, and every step has its own
limit inside the 45-second total. Reconciliation presses Enter when the input
box still holds exactly our text and never touches text the user typed.

K46b (v1.2): images and animated stickers go through the same worker, lock, breaker and
reconciliation. The worker opens the chat by UI Automation, finds the input box from the
chat input control (``app.wechat_input_box``; never the bridge's guessed fallback), refuses
to touch an input box that already holds something, pastes the file, and counts it as sent
only when the local database shows one new image / animated-sticker row from this account.
「已操作发送，但数据库未确认」 is never a success: it is reconciled like text (database
first, then the input box; a leftover draft keeps the breaker, it is never re-sent).
"""
from __future__ import annotations

import difflib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata

WORKER_ARGUMENT = "--internal-wechat-sender"
# K30: 25 s was too short when WeChat had to be woken up first.
SEND_TIMEOUT_SECONDS = 45.0
KILL_TIMEOUT_SECONDS = 1.0
MAX_REQUEST_BYTES = 65536
MAX_OUTPUT_BYTES = 4096
UNKNOWN = {"status": "error", "reason": "send_outcome_unknown"}
# K29: definitely not delivered (nothing reached WeChat, or the input box was empty
# after the readback grace). The caller resends it once, then reports a retryable failure.
NOT_SENT = {"status": "error", "reason": "send_not_delivered"}
VERIFIED = {"status": "success", "verified": True}
# Worker steps that stop before any text is pasted into the chat input box.
NOT_STARTED_STEPS = frozenset({"target_invalid", "identity_mismatch", "label_missing", "contact_ambiguous",
                               "watermark_missing", "uia_unavailable", "open_chat_failed", "chat_mismatch",
                               # K46b: an unusable file, no input box found, or the box already holds something.
                               "media_invalid", "input_box_missing", "input_busy"})
# K46b: what a media send may carry, and how WeChat names the row it writes for it.
MEDIA_KINDS = {"image": "图片", "sticker": "动画表情"}
MEDIA_SUFFIXES = {"image": frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}),
                  "sticker": frozenset({".gif"})}
MAX_MEDIA_BYTES = 20 * 1024 * 1024
# K46b: where the input box came from (diagnostics only).
BOX_SOURCES = frozenset({"uia", "pixel"})
# K30: the worker's steps in order, each with its own limit (seconds). A step that runs
# over ends the worker with ``timeout`` and names the step.
STEP_LIMITS = {"prepare": 15.0, "activate": 10.0, "search": 10.0, "open_chat": 6.0, "paste": 8.0,
               "readback": 12.0}
LAST_STEPS = frozenset(STEP_LIMITS)
# K46b: a media paste waits for the draft thumbnail (the bridge tries up to 3 times, 6 s each)
# and the sticker readback polls 10 s, so media sends get longer steps and a longer total.
MEDIA_STEP_LIMITS = {**STEP_LIMITS, "open_chat": 10.0, "paste": 26.0, "readback": 14.0}
MEDIA_SEND_TIMEOUT_SECONDS = 75.0
# K30: why the paste check refused to press Enter.
PASTE_DETAILS = frozenset({"content_mismatch", "chat_title_mismatch", "readback_unavailable", "enter_unknown",
                           # K46b: the bridge's paste routine gave up (focus or clipboard).
                           "media_not_submitted"})
PASTE_RATIO = 0.6            # same default as the bridge's SEND_CONTENT_RATIO
PENDING_MATCH_RATIO = 0.9    # K30: the input box holds our own pending text
TITLE_READS = 3
TITLE_READ_GAP_SECONDS = 0.5
READBACK_GRACE_SECONDS = 30.0
FOREIGN_WAIT_SECONDS = 30.0  # K30: someone else's text in the box: wait, never touch it
ENTER_READBACK_SECONDS = 12.0
RECONCILE_TIMEOUT_SECONDS = 100.0
# WeChat's create_time is whole seconds on the same machine; allow a little skew.
SINCE_SLACK_SECONDS = 10
RECONCILE_OUTCOMES = frozenset({"landed", "not_sent", "held"})
RECONCILE_CHECKS = frozenset({"readback", "sent_from_input", "input_empty", "foreign_input", "enter_unconfirmed",
                              # K46b: a media draft (or anything) is still in the input box; never re-sent.
                              "input_not_empty",
                              "input_unreadable", "chat_unavailable", "uia_unavailable", "identity_mismatch",
                              "reconcile_failed", "not_started", "busy", "circuit_open"})
# v1.1.6 K27: which step of the worker gave up. Fixed codes only, never text or names.
SEND_STEPS = frozenset({"target_invalid", "identity_mismatch", "label_missing", "contact_ambiguous",
                        "watermark_missing", "uia_unavailable", "open_chat_failed", "chat_mismatch",
                        "paste_failed", "not_landed", "timeout",
                        "media_invalid", "input_box_missing", "input_busy"})
logger = logging.getLogger("stella.channel.wechat_sender")

# ---- K30 text comparison ----------------------------------------------------------------
_STICKER_CODE = re.compile(r"\[[^\[\]]{1,10}\]")
_OBJECT = "\ufffc"
# Punctuation NFKC leaves alone; both sides are mapped the same way, so only equality matters.
_PUNCTUATION = str.maketrans({"。": ".", "、": ",", "“": '"', "”": '"', "‘": "'", "’": "'",
                              "「": '"', "」": '"', "『": '"', "』": '"', "—": "-", "–": "-", "·": "."})
_INVISIBLE = {"\u200b", "\u200c", "\u200d", "\ufe0e", "\ufe0f"}


def normalize_for_compare(text: str) -> str:
    """What the input box shows, reduced to what a comparison can trust.

    NFKC folds full-width letters and punctuation; CJK punctuation NFKC keeps is mapped
    by a fixed table; all whitespace (including any line break style) is dropped; a
    sticker code ``[微笑]`` and any emoji become one object character, because the input
    box shows them as U+FFFC; runs of object characters count once.
    """
    value = unicodedata.normalize("NFKC", text or "").translate(_PUNCTUATION)
    value = _STICKER_CODE.sub(_OBJECT, value)
    out: list[str] = []
    for char in value:
        if char in _INVISIBLE or char.isspace():
            continue
        if unicodedata.category(char) in {"So", "Cs", "Co"} or 0x1F000 <= ord(char) <= 0x1FAFF:
            char = _OBJECT
        if char == _OBJECT and out and out[-1] == _OBJECT:
            continue
        out.append(char)
    return "".join(out)


def similarity(want: str, got: str) -> float:
    left, right = normalize_for_compare(want), normalize_for_compare(got)
    if not left:
        return 1.0 if not right else 0.0
    return difflib.SequenceMatcher(None, left, right, autojunk=False).ratio()


def _unknown(step: str, **extra) -> dict:
    return {**UNKNOWN, "step": step, **extra}


def _info(result: dict, last_step: str | None) -> dict:
    """Only fixed codes and one rounded number leave the worker's answer."""
    info: dict = {}
    if last_step in LAST_STEPS:
        info["last_step"] = last_step
    if isinstance(result, dict):
        if result.get("last_step") in LAST_STEPS:
            info["last_step"] = result["last_step"]
        if result.get("detail") in PASTE_DETAILS:
            info["sub_reason"] = result["detail"]
        value = result.get("similarity")
        if type(value) in (int, float) and 0 <= value <= 1:
            info["similarity"] = round(float(value), 2)
        if result.get("box") in BOX_SOURCES:
            info["box"] = result["box"]
    return info


def media_path(path, kind: str) -> str | None:
    """K46b: an absolute path to a regular, non-empty file of an allowed type and size, else None."""
    if kind not in MEDIA_KINDS:
        return None
    try:
        candidate = Path(str(path or ""))
        if not candidate.is_absolute() or candidate.is_symlink() or not candidate.is_file():
            return None
        size = candidate.stat().st_size
    except (OSError, ValueError):
        return None
    if candidate.suffix.casefold() not in MEDIA_SUFFIXES[kind] or not 0 < size <= MAX_MEDIA_BYTES:
        return None
    return str(candidate.resolve())


def _log_unconfirmed(step: str, info: dict | None = None) -> None:
    info = info or {}
    suffix = "".join(f" {key}={info[key]}" for key in ("media", "sub_reason", "last_step", "similarity", "box")
                     if key in info)
    logger.warning("wechat_send_unconfirmed reason=%s%s", step, suffix, extra={"reason": step, **info})


def _log_reconciled(outcome: str, check: str, step: str, info: dict | None = None) -> None:
    """K29: how an unconfirmed send ended. Fixed codes only, never text or names."""
    level = logging.WARNING if outcome == "held" else logging.INFO
    logger.log(level, "wechat_send_reconciled outcome=%s reason=%s", outcome, check,
               extra={"outcome": outcome, "reason": check, "step": step, **(info or {})})


def parse_output(raw: bytes) -> tuple[dict, str | None]:
    """The worker writes ``{"progress": step}`` lines, then its answer. (answer, last step)."""
    if len(raw) > MAX_OUTPUT_BYTES:
        return {}, None
    result: dict = {}
    last_step = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            return {}, last_step
        if isinstance(item, dict) and set(item) == {"progress"}:
            if item["progress"] in LAST_STEPS:
                last_step = item["progress"]
            continue
        result = item if isinstance(item, dict) else {}
    return result, last_step


def _spawn_process(*args, **kwargs):
    """Bind before running any code, including a onefile bootloader's descendants."""
    if os.name != "nt":
        return subprocess.Popen(*args, **kwargs)
    import ctypes
    import win32job
    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x00000004  # CREATE_SUSPENDED
    process = None
    try:
        process = subprocess.Popen(*args, **kwargs)
        win32job.AssignProcessToJobObject(job, int(process._handle))
        process._sender_job = job
        # Undocumented but long-stable ntdll export: the child must not run any
        # code (a onefile bootloader spawns a grandchild) before the job owns it.
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes, resume.restype = [ctypes.c_void_p], ctypes.c_long
        if resume(int(process._handle)) != 0:
            raise OSError("sender_resume_failed")
        return process
    except BaseException:
        if process is not None:
            process.kill()
            process.wait(timeout=KILL_TIMEOUT_SECONDS)
        job.Close()
        raise


def _job_empty(process) -> bool:
    job = getattr(process, "_sender_job", None)
    if job is None:
        return process.poll() is not None
    import win32job
    return win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"] == 0


def _close_job(process) -> None:
    job = getattr(process, "_sender_job", None)
    if job is not None:
        job.Close()
        process._sender_job = None


# The vendored GUI writes its OCR screenshot here (patch 0002); it can show the
# chat window, so it must not outlive the send that took it.
OCR_CAPTURE_NAME = "wechatauto_ocr_tmp.png"


def remove_ocr_capture(state_dir) -> None:
    capture = Path(state_dir) / OCR_CAPTURE_NAME
    try:
        if capture.is_file() and not capture.is_symlink():
            capture.unlink()
    except OSError:
        pass


def purge_workdir(workdir) -> None:
    """Remove the sender's decrypted database copies; keep only ``keys.json``.

    The running listener owns the one persistent decrypted copy of the account
    (N8 §8); the sender's copy exists only while a send runs. ``keys.json`` is
    kept so a later send does not scan WeChat's process memory again.
    """
    root = Path(workdir)
    if not root.is_dir() or root.is_symlink():
        return
    for entry in root.iterdir():
        if entry.name == "keys.json":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                pass


def validate_database(database, account: str, workdir: Path) -> None:
    """Reject the vendor's automatic account/directory recovery."""
    expected = Path(workdir).resolve()
    if (getattr(database, "account", None) != account
            or Path(str(getattr(database, "workdir", ""))).resolve() != expected
            or Path(str(getattr(database, "keys_file", ""))).resolve() != expected / "keys.json"
            or Path(str(getattr(database, "account_dir", ""))).name != account):
        raise RuntimeError("wechat_account_identity_unavailable")


class ProcessWeChatSender:
    def __init__(self, *, account: str, workdir: Path, state_dir: Path, sessions: tuple[str, ...],
                 account_wxid: str, process_factory=None, timeout: float = SEND_TIMEOUT_SECONDS,
                 reconciler=None, reconcile_timeout: float = RECONCILE_TIMEOUT_SECONDS, media_reconciler=None,
                 media_timeout: float = MEDIA_SEND_TIMEOUT_SECONDS):
        self._request = {"account": account, "workdir": str(workdir), "state_dir": str(state_dir),
                         "account_wxid": account_wxid, "sessions": list(sessions)}
        self._sessions = frozenset(sessions)
        self._process_factory = process_factory or _spawn_process
        self._timeout = timeout
        self._media_timeout = media_timeout
        self._state_lock = threading.Lock()
        self._termination_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._process = None
        self._revoked = threading.Event()
        # K29: ``reconciler(text, who, since) -> (outcome, check)``; the default runs a worker.
        self._reconciler = reconciler or self._reconcile_in_worker
        # K46b: ``media_reconciler(kind, who, since) -> (outcome, check)``.
        self._media_reconciler = media_reconciler or self._reconcile_media_in_worker
        self._reconcile_timeout = reconcile_timeout
        # How the last send ended: "sent", "not_sent" or "held" (read by the channel under the bridge lock).
        self.last_outcome = ""
        # K30: ``on_settled(outcome, check, step, info)`` writes the audit row; set by the channel.
        self.on_settled = None
        # Do not let Adapter._get_sender bind the listener's DB into this object.
        self._cached_db = True
        # A crash of an earlier sidecar may have left a capture behind.
        remove_ocr_capture(state_dir)

    @staticmethod
    def command() -> list[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable, WORKER_ARGUMENT]
        return [sys.executable, "-m", "app.wechat_sender", WORKER_ARGUMENT]

    @staticmethod
    def _terminate(process, timeout: float) -> bool:
        if process is None:
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            job = getattr(process, "_sender_job", None)
            if job is not None:
                import win32job
                win32job.TerminateJobObject(job, 1)
            elif process.poll() is None:
                process.kill()
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
            while not _job_empty(process):
                if time.monotonic() >= deadline:
                    return False
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
        except (OSError, subprocess.TimeoutExpired):
            return False
        return True

    def revoke(self, timeout: float = KILL_TIMEOUT_SECONDS) -> bool:
        """Permanent: queued callers can never spawn after this barrier."""
        self._revoked.set()
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._termination_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            if not self._state_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return False
            try:
                process = self._process
            finally:
                self._state_lock.release()
            if not self._terminate(process, max(0.0, deadline - time.monotonic())):
                return False
            if process is not None:
                _close_job(process)
                # A killed worker cannot clean up after itself.
                purge_workdir(self._request["workdir"])
                remove_ocr_capture(self._request["state_dir"])
            if not self._state_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return False
            try:
                if self._process is process:
                    self._process = None
            finally:
                self._state_lock.release()
            return True
        finally:
            self._termination_lock.release()

    @property
    def held(self) -> bool:
        return self._revoked.is_set()

    def resume(self) -> bool:
        """K29 「我已核对，继续发送」: reopen after the user checked WeChat. False while a worker runs."""
        with self._termination_lock, self._state_lock:
            if self._process is not None:
                return False
            self._revoked.clear()
            self.last_outcome = ""
            return True

    def _spawn(self, request: dict):
        """Start one worker under the state lock; None after a revoke."""
        with self._state_lock:
            if self._revoked.is_set():
                return None
            payload = json.dumps({**self._request, **request}, ensure_ascii=False).encode("utf-8")
            if len(payload) > MAX_REQUEST_BYTES:
                raise ValueError("request_too_large")
            environment = {k: v for k, v in os.environ.items() if not k.startswith("STELLA_")}
            environment["WECHATAUTO_STATE_DIR"] = self._request["state_dir"]
            backend = str(Path(__file__).resolve().parents[1])
            environment["PYTHONPATH"] = os.pathsep.join(filter(None, (backend, environment.get("PYTHONPATH"))))
            process = self._process_factory(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._process = process
            return process, payload

    def _release(self, process) -> bool:
        """End a worker (killing it if still running) and remove what it left. False if it would not die."""
        if process is None:
            return True
        with self._termination_lock:
            if not self._terminate(process, KILL_TIMEOUT_SECONDS):
                return False
            _close_job(process)
            with self._state_lock:
                if self._process is process:
                    self._process = None
            purge_workdir(self._request["workdir"])
            remove_ocr_capture(self._request["state_dir"])
            return True

    def _reconcile_media_in_worker(self, kind: str, who: str, since: float) -> tuple[str, str]:
        return self._reconcile_request({"mode": "reconcile", "kind": kind, "target": who, "since": since})

    def _reconcile_in_worker(self, text: str, who: str, since: float) -> tuple[str, str]:
        return self._reconcile_request({"mode": "reconcile", "target": who, "text": text, "since": since})

    def _reconcile_request(self, request: dict) -> tuple[str, str]:
        process = None
        try:
            spawned = self._spawn(request)
            if spawned is None:
                return "held", "circuit_open"
            process, payload = spawned
            raw, _ = process.communicate(payload, timeout=max(0.001, self._reconcile_timeout))
            result, _last = parse_output(raw)
            if (not self._revoked.is_set() and isinstance(result, dict) and result.get("status") == "reconciled"
                    and result.get("outcome") in RECONCILE_OUTCOMES and result.get("check") in RECONCILE_CHECKS):
                return result["outcome"], result["check"]
            return "held", "reconcile_failed"
        except Exception:
            return "held", "reconcile_failed"
        finally:
            if not self._release(process):
                self._revoked.set()

    def send_msg(self, text: str, who: str | None = None, verify: bool = False) -> dict:
        self.last_outcome = ""
        if verify is not True or who not in self._sessions or not text.strip():
            _log_unconfirmed("target_invalid")
            return self._settled("not_sent", "not_started", "target_invalid")
        return self._run({"target": who, "text": text}, lambda since: self._reconciler(text, who, since), {})

    def send_image(self, path, who: str | None = None, verify: bool = False) -> dict:
        """K46b: one image message (a static sticker goes out this way, N11 Q5 = C)."""
        return self._send_media("image", path, who, verify)

    def send_sticker(self, path, who: str | None = None, verify: bool = False) -> dict:
        """K46b: one animated sticker (a multi-frame GIF pasted into the chat)."""
        return self._send_media("sticker", path, who, verify)

    def _send_media(self, kind: str, path, who, verify) -> dict:
        self.last_outcome = ""
        base = {"media": kind}
        if verify is not True or who not in self._sessions:
            _log_unconfirmed("target_invalid", base)
            return self._settled("not_sent", "not_started", "target_invalid", base)
        checked = media_path(path, kind)
        if checked is None:
            _log_unconfirmed("media_invalid", base)
            return self._settled("not_sent", "not_started", "media_invalid", base)
        return self._run({"target": who, "kind": kind, "path": checked},
                         lambda since: self._media_reconciler(kind, who, since), base)

    def _run(self, request: dict, reconcile, base: dict) -> dict:
        """K46b: one worker send (text or media) under the send lock, then K29/K30 settling."""
        budget = self._media_timeout if "kind" in request else self._timeout
        deadline = time.monotonic() + budget
        # A send may be reconciling (up to the readback grace plus the input check): wait for it.
        longest = max(self._timeout, self._media_timeout)
        if not self._send_lock.acquire(timeout=max(0.0, longest + self._reconcile_timeout)):
            # Nothing was started for this text; the send holding the lock settles its own outcome.
            _log_unconfirmed("busy", base)
            return self._settled("not_sent", "busy", "busy", base)
        step = "worker_failed"
        process = None
        try:
            since = time.time()
            try:
                spawned = self._spawn(request)
            except ValueError:
                _log_unconfirmed("target_invalid", base)
                return self._settled("not_sent", "not_started", "target_invalid", base)
            if spawned is None:
                # N8 §7: held until the user confirms (or the channel restarts).
                _log_unconfirmed("circuit_open", base)
                return self._settled("held", "circuit_open", "circuit_open", base, latch=False)
            process, payload = spawned
            result, last_step = {}, None
            try:
                if self._revoked.is_set():
                    raise RuntimeError("revoked_before_send")
                raw, _ = process.communicate(payload, timeout=max(0.001, deadline - time.monotonic()))
                result, last_step = parse_output(raw)
            except subprocess.TimeoutExpired:
                step = "timeout"
                # K30: what the worker said before it was stopped tells where it was.
                if self._terminate(process, KILL_TIMEOUT_SECONDS):
                    try:
                        raw, _ = process.communicate(None, timeout=KILL_TIMEOUT_SECONDS)
                        _result, last_step = parse_output(raw or b"")
                    except Exception:
                        last_step = None  # nothing more to read: the step stays unknown
            except Exception:
                # Broken pipe, bad JSON, a revoke before the write: the step stays
                # "worker_failed" and the outcome is reconciled below, never assumed.
                step = "worker_failed"
            if isinstance(result, dict) and result.get("step") in SEND_STEPS:
                step = result["step"]
            info = {**base, **_info(result, last_step if step == "timeout" else None)}
            with self._state_lock:
                success = (not self._revoked.is_set() and process.returncode == 0 and result == VERIFIED
                           and _job_empty(process))
            released = self._release(process)
            process = None
            if success and released:
                self.last_outcome = "sent"
                return dict(VERIFIED)
            _log_unconfirmed(step, info)
            if self._revoked.is_set():
                # Revoked from outside (channel stopping) while this send ran.
                return self._settled("held", "circuit_open", step, info, latch=False)
            if not released:
                # The worker would not die: it may still type into WeChat.
                return self._settled("held", "reconcile_failed", step, info)
            if step in NOT_STARTED_STEPS:
                return self._settled("not_sent", "not_started", step, info)
            outcome, check = reconcile(since)
            return self._settled(outcome, check, step, info)
        finally:
            try:
                if process is not None and not self._release(process):
                    self._revoked.set()
            finally:
                self._send_lock.release()

    def _settled(self, outcome: str, check: str, step: str, info: dict | None = None, *,
                 latch: bool = True) -> dict:
        info = info or {}
        if outcome == "landed":
            self.last_outcome = "sent"
            result = dict(VERIFIED)
        elif outcome == "not_sent":
            self.last_outcome = "not_sent"
            result = dict(NOT_SENT)
        else:
            # Held: latch before releasing the serialization lock, so no queued send slips through.
            outcome = "held"
            self.last_outcome = "held"
            if latch:
                self.revoke()
            result = dict(UNKNOWN)
        _log_reconciled(outcome, check, step, info)
        callback = self.on_settled
        if callable(callback):
            try:
                callback(outcome, check, step, info)
            except Exception as exc:
                # The audit row is diagnostics only; the send's outcome stands.
                logger.warning("wechat_send_audit_failed error_type=%s", type(exc).__name__,
                               extra={"error_type": type(exc).__name__})
        return result


class StepClock:
    """K30: reports each step as it starts; ``overdue()`` names a step past its own limit."""

    def __init__(self, emit=None, limits=None):
        self._emit = emit or (lambda _item: None)
        self._limits = STEP_LIMITS if limits is None else limits
        self._lock = threading.Lock()
        self.step: str | None = None
        self._started = 0.0

    def enter(self, step: str) -> None:
        with self._lock:
            self.step, self._started = step, time.monotonic()
        self._emit({"progress": step})

    def overdue(self) -> str | None:
        with self._lock:
            if self.step and time.monotonic() - self._started > self._limits.get(self.step, float("inf")):
                return self.step
        return None


def _title_matches(read_title, label: str) -> bool:
    """K30: one odd read of the window title is not enough to give up (3 reads, 0.5 s apart)."""
    reads, gap = TITLE_READS, TITLE_READ_GAP_SECONDS
    for attempt in range(reads):
        if read_title() == label:
            return True
        if attempt + 1 < reads:
            time.sleep(gap)
    return False


def _send_with_uia(gui, *, target: str, label: str, text: str, check_identity, clock: StepClock | None = None,
                   ratio: float = PASTE_RATIO) -> dict:
    """Use an exact UIA target and one submit, with no OCR retry or implicit DB.

    This narrows private hooks of this worker's own GUI objects at runtime; the
    vendored source stays byte-identical to its manifest (N8 §3.1 patches only
    cover source changes). ``RUNTIME_HOOKS`` in ``tests/test_wechat_sender.py``
    fails the gate if a bridge update renames any hook replaced here.
    """
    clock = clock or StepClock()
    gui._verify_usernames = lambda _who: [target]
    check_identity()
    mark = gui._send_watermark(target)
    if mark is None:
        return _unknown("watermark_missing")
    clock.enter("activate")
    engine = gui._get_uia()
    if engine is None:
        return _unknown("uia_unavailable")
    # The vendor's default keyword expansion opens an unscoped WeChatDB().
    engine._resolve_search_keyword = lambda keyword: [label] if keyword == label else []
    current_chat = engine.current_chat
    engine.current_chat = lambda: label if current_chat() == label else None
    if engine.current_chat() != label:
        clock.enter("search")
        if not engine.open_chat(label):
            return _unknown("open_chat_failed")
    clock.enter("open_chat")
    if not _title_matches(current_chat, label):
        return _unknown("chat_mismatch")
    paste: dict = {}

    def checked_landed(control, value):
        # K30: our own normalised comparison instead of the bridge's, then the title.
        got = engine._read_edit_value(control)
        check_identity()
        if got is None:
            paste["detail"] = "readback_unavailable"  # the bridge sends anyway; so do we
            score = 1.0
        else:
            paste.pop("detail", None)
            score = similarity(value, got)
            if score < ratio:
                paste.update(detail="content_mismatch", similarity=round(score, 2))
                return False, got, score
        if not _title_matches(current_chat, label):
            paste["detail"] = "chat_title_mismatch"
            return False, got or "", score
        paste["checked"] = True
        return True, got or "", score
    engine._paste_landed = checked_landed
    check_identity()
    clock.enter("paste")
    if not engine.send_text(text):
        if getattr(engine, "_send_outcome_unknown", False):
            detail = "enter_unknown"
        elif "checked" in paste or "detail" not in paste:
            # The input box was never read (no window or no input box).
            detail = "readback_unavailable"
        else:
            detail = paste["detail"]
        extra = {"detail": detail}
        if detail == "content_mismatch":
            extra["similarity"] = paste.get("similarity", 0.0)
        return _unknown("paste_failed", **extra)
    clock.enter("readback")
    verified = gui._wait_landed(text, target, mark)
    check_identity()
    return {"status": "success", "verified": True} if verified else _unknown("not_landed")


def _send_media_with_uia(gui, *, kind: str, target: str, label: str, path: str | None, check_identity,
                         clock: StepClock | None = None) -> dict:
    """K46b: open the chat by UIA, paste one file into the located input box, read back one row.

    Steps before the paste report ``not started`` codes, so nothing is reconciled for them.
    The bridge's ``send_image`` / ``send_sticker`` are not called: they open the chat by
    OCR, fall back to a guessed input box, and clear the input box with Ctrl+A first.
    """
    from app.wechat_input_box import install_input_box_locator, uia_input_box

    clock = clock or StepClock()
    if path is None:
        return _unknown("media_invalid")
    if kind == "sticker" and gui._animated_sticker_frames(path) < 2:
        return _unknown("media_invalid")
    gui._verify_usernames = lambda _who: [target]
    check_identity()
    mark = gui._send_watermark(target)
    if mark is None:
        return _unknown("watermark_missing")
    clock.enter("activate")
    engine = gui._get_uia()
    if engine is None:
        return _unknown("uia_unavailable")
    engine._resolve_search_keyword = lambda keyword: [label] if keyword == label else []
    current_chat = engine.current_chat
    if current_chat() != label:
        clock.enter("search")
        if not engine.open_chat(label):
            return _unknown("open_chat_failed")
    clock.enter("open_chat")
    if not _title_matches(current_chat, label):
        return _unknown("chat_mismatch")
    # The paste checks the input box by pixels: the window must be in front.
    gui.ensure_visible(keep_topmost=False)
    try:
        install_input_box_locator(gui)
        source = "uia" if uia_input_box(gui) is not None else "pixel"
        box = gui.get_input_box()
        if box is None:
            return _unknown("input_box_missing")
        control = engine._chat_input()
        value = engine._read_edit_value(control) if control is not None else None
        if value is None or normalize_for_compare(value):
            # Unreadable, or someone's text / draft: the paste would clear it first. Never touched.
            return _unknown("input_busy", box=source)
        check_identity()
        if not _title_matches(current_chat, label):
            return _unknown("chat_mismatch")
        clock.enter("paste")
        if not gui._paste_attachment_and_send(path, box):
            return _unknown("paste_failed", detail="media_not_submitted", box=source)
        clock.enter("readback")
        if kind == "sticker":
            verified = gui._verify_sticker_sent(target, mark)
        else:
            verified = gui._verify_attachment_sent(path, target, mark)
        check_identity()
        return dict(VERIFIED) if verified else _unknown("not_landed", box=source)
    finally:
        try:
            gui.release_foreground()
        except Exception:
            pass  # cosmetic (z-order and minimised windows); the send's outcome stands


def _media_landed(database, target: str, kind: str | None, since: float) -> bool:
    """K46b: a row of this media kind from this account, written at or after ``since``."""
    wanted = MEDIA_KINDS.get(kind or "")
    if not wanted:
        return False
    self_wxid = str((database.get_self_info() or {}).get("username") or "").strip()
    for row in database.get_messages(target, limit=50) or ():
        try:
            created = int(row.get("create_time") or 0)
        except (TypeError, ValueError):
            continue
        if created < since - SINCE_SLACK_SECONDS:
            continue
        if row.get("type") == wanted and _from_self(database, row, self_wxid):
            return True
    return False


def _wait_media(database, target: str, kind: str, since: float, seconds: float) -> bool:
    until = time.monotonic() + max(0.0, seconds)
    while True:
        if _media_landed(database, target, kind, since):
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(1.0)


def _check_media_input(gui, database, *, target: str, label: str, kind: str, since: float, check_identity,
                       grace: float = READBACK_GRACE_SECONDS, foreign_wait: float = FOREIGN_WAIT_SECONDS) -> dict:
    """K46b: like ``_check_input`` but never presses Enter.

    An empty input box after the readback grace means nothing left; anything still in it (our
    draft or the user's text) keeps the breaker: a media draft cannot be told apart reliably.
    """
    engine = gui._get_uia()
    if engine is None:
        return _reconciled("held", "uia_unavailable")
    engine._resolve_search_keyword = lambda keyword: [label] if keyword == label else []
    check_identity()
    if engine.current_chat() != label and not engine.open_chat(label):
        return _reconciled("held", "chat_unavailable")
    if not _title_matches(engine.current_chat, label):
        return _reconciled("held", "chat_unavailable")
    box = engine._chat_input()
    value = engine._read_edit_value(box) if box is not None else None
    if value is None:
        return _reconciled("held", "input_unreadable")
    if not normalize_for_compare(value):
        if _wait_media(database, target, kind, since, grace):
            return _reconciled("landed", "readback")
        return _reconciled("not_sent", "input_empty")
    if _wait_media(database, target, kind, since, foreign_wait):
        return _reconciled("landed", "readback")
    return _reconciled("held", "input_not_empty")


def _landed(database, target: str, text: str, since: float) -> bool:
    """A message from this account with exactly this text, written at or after ``since``."""
    self_wxid = str((database.get_self_info() or {}).get("username") or "").strip()
    for row in database.get_messages(target, limit=50) or ():
        try:
            created = int(row.get("create_time") or 0)
        except (TypeError, ValueError):
            continue
        if created < since - SINCE_SLACK_SECONDS:
            continue
        if (row.get("content") or "") == text and _from_self(database, row, self_wxid):
            return True
    return False


def _from_self(database, row: dict, self_wxid: str) -> bool:
    """Same rule as the bridge's ``WeChatGUI._message_is_self``, without importing the GUI."""
    sender = str(row.get("sender_username") or "").strip()
    if not sender:
        try:
            sender = str(database.sender_username(row.get("shard") or "", row.get("sender_id")) or "").strip()
        except Exception:
            sender = ""
    return bool(self_wxid and sender and sender.casefold() == self_wxid.casefold())


def _reconciled(outcome: str, check: str) -> dict:
    return {"status": "reconciled", "outcome": outcome, "check": check}


def _wait_db(database, target: str, text: str, since: float, seconds: float) -> bool:
    until = time.monotonic() + max(0.0, seconds)
    while True:
        if _landed(database, target, text, since):
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(1.0)


def _check_input(gui, database, *, target: str, label: str, text: str, since: float, check_identity,
                 grace: float = READBACK_GRACE_SECONDS, foreign_wait: float = FOREIGN_WAIT_SECONDS,
                 enter_wait: float = ENTER_READBACK_SECONDS) -> dict:
    """K30 (replaces K29's 「先清空」): what the chat's input box holds decides.

    - empty: the text left or never arrived; wait for a slow readback, else not sent;
    - our own pending text (similarity ≥ 0.9): press Enter, then read back;
    - anything else may be the user typing: never touched; look again after a wait,
      and keep the breaker if it is still there.
    """
    engine = gui._get_uia()
    if engine is None:
        return _reconciled("held", "uia_unavailable")
    engine._resolve_search_keyword = lambda keyword: [label] if keyword == label else []
    check_identity()
    if engine.current_chat() != label and not engine.open_chat(label):
        return _reconciled("held", "chat_unavailable")
    if not _title_matches(engine.current_chat, label):
        return _reconciled("held", "chat_unavailable")
    box = engine._chat_input()
    for look in (1, 2):
        value = engine._read_edit_value(box) if box is not None else None
        if value is None:
            return _reconciled("held", "input_unreadable")
        if not normalize_for_compare(value):
            if _wait_db(database, target, text, since, grace):
                return _reconciled("landed", "readback")
            return _reconciled("not_sent", "input_empty")
        if similarity(text, value) >= PENDING_MATCH_RATIO:
            check_identity()
            if not _title_matches(engine.current_chat, label):
                return _reconciled("held", "chat_unavailable")
            engine._click_ctrl(box)
            box.SendKeys("{Enter}", waitTime=0.05)
            if _wait_db(database, target, text, since, enter_wait + grace):
                return _reconciled("landed", "sent_from_input")
            return _reconciled("held", "enter_unconfirmed")
        if look == 1:
            # Someone else's text. Ours may still land while we wait; theirs is left alone.
            if _wait_db(database, target, text, since, foreign_wait):
                return _reconciled("landed", "readback")
            check_identity()
            if not _title_matches(engine.current_chat, label):
                return _reconciled("held", "chat_unavailable")
    return _reconciled("held", "foreign_input")


def _prepare(request: dict):
    """Shared checks of both worker modes: (database, workdir, state, label) or a step code."""
    account, target = request["account"], request["target"]
    sessions = request["sessions"]
    if not account or target not in sessions or len(set(sessions)) != len(sessions):
        return "target_invalid"
    state = Path(request["state_dir"]).resolve()
    workdir = Path(request["workdir"]).resolve()
    if not workdir.is_relative_to(state) or not _payload_ok(request):
        return "target_invalid"
    return state, workdir


def _payload_ok(request: dict) -> bool:
    """Text needs text; a media send its kind and checked file; a media reconcile its kind."""
    kind = request.get("kind")
    if kind is None:
        return bool(str(request.get("text") or "").strip())
    if kind not in MEDIA_KINDS:
        return False
    if request.get("mode") == "reconcile":
        return True
    return media_path(request.get("path"), kind) is not None


def _reconcile_verified(request: dict) -> dict:
    prepared = _prepare(request)
    if isinstance(prepared, str):
        return _reconciled("held", "reconcile_failed")
    state, workdir = prepared
    account, target = request["account"], request["target"]
    text, kind = str(request.get("text") or ""), request.get("kind")
    since = float(request.get("since") or 0)
    os.environ["WECHATAUTO_STATE_DIR"] = str(state)
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "wechatauto"))
    from wechatauto.param import WxParam
    WxParam.ENABLE_FILE_LOGGER = False
    from wechatauto.db import WeChatDB
    from wechatauto.guia import WeChatGUI
    from wechatauto.utils.lock import LockManager
    database = WeChatDB(account=account, workdir=str(workdir), keys_file=str(workdir / "keys.json"))
    try:
        validate_database(database, account, workdir)
        identity = str((database.get_self_info() or {}).get("username") or "")
        if not identity or identity != request["account_wxid"]:
            return _reconciled("held", "identity_mismatch")
        # Step 1: already in the database (the readback was just slow).
        if (_media_landed(database, target, kind, since) if kind else _landed(database, target, text, since)):
            return _reconciled("landed", "readback")
        label = database.group_id_to_name(target) if target.endswith("@chatroom") else database.get_nickname(target)
        if not label:
            return _reconciled("held", "chat_unavailable")
        def check_identity():
            validate_database(database, account, workdir)
        with LockManager.acquire_send():
            gui = WeChatGUI()
            gui._cached_db = database
            if kind:
                return _check_media_input(gui, database, target=target, label=label, kind=kind, since=since,
                                          check_identity=check_identity)
            return _check_input(gui, database, target=target, label=label, text=text, since=since,
                                check_identity=check_identity)
    finally:
        close = getattr(database, "close", None)
        if callable(close):
            close()
        purge_workdir(workdir)
        remove_ocr_capture(state)


def _send_verified(request: dict, clock: StepClock | None = None) -> dict:
    clock = clock or StepClock()
    clock.enter("prepare")
    account, target = request["account"], request["target"]
    sessions = request["sessions"]
    if not account or target not in sessions or len(set(sessions)) != len(sessions):
        return _unknown("target_invalid")
    state = Path(request["state_dir"]).resolve()
    workdir = Path(request["workdir"]).resolve()
    if not workdir.is_relative_to(state) or not _payload_ok(request):
        return _unknown("media_invalid" if request.get("kind") else "target_invalid")
    os.environ["WECHATAUTO_STATE_DIR"] = str(state)
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "wechatauto"))
    from wechatauto.param import WxParam
    WxParam.ENABLE_FILE_LOGGER = False
    from wechatauto.db import WeChatDB
    from wechatauto.guia import WeChatGUI
    from wechatauto.utils.lock import LockManager
    database = WeChatDB(account=account, workdir=str(workdir), keys_file=str(workdir / "keys.json"))
    try:
        validate_database(database, account, workdir)
        identity = str((database.get_self_info() or {}).get("username") or "")
        validate_database(database, account, workdir)
        if not identity or identity != request["account_wxid"]:
            return _unknown("identity_mismatch")
        label = database.group_id_to_name(target) if target.endswith("@chatroom") else database.get_nickname(target)
        if not label:
            return _unknown("label_missing")
        contacts = database.search_contact(label)
        known_sessions = database.get_sessions(limit=10000)
        if len(contacts) >= 50 or len(known_sessions) >= 10000:
            return _unknown("contact_ambiguous")
        matches = {str(row.get("username") or "") for row in contacts
                   if label in {row.get("nick_name"), row.get("remark"), row.get("username")}}
        # A group may exist only in session.db. Include every exact group-name
        # match so duplicate groups and a same-named contact are rejected.
        matches.update(str(row["username"]) for row in known_sessions
                       if str(row.get("username") or "").endswith("@chatroom")
                       and database.group_id_to_name(str(row["username"])) == label)
        if matches != {target}:
            return _unknown("contact_ambiguous")
        def check_identity():
            validate_database(database, account, workdir)
        with LockManager.acquire_send():
            gui = WeChatGUI()
            gui._cached_db = database
            if request.get("kind"):
                return _send_media_with_uia(gui, kind=request["kind"], target=target, label=label,
                                            path=media_path(request["path"], request["kind"]),
                                            check_identity=check_identity, clock=clock)
            return _send_with_uia(gui, target=target, label=label, text=request["text"],
                                  check_identity=check_identity, clock=clock,
                                  ratio=float(getattr(WxParam, "SEND_CONTENT_RATIO", PASTE_RATIO) or PASTE_RATIO))
    finally:
        close = getattr(database, "close", None)
        if callable(close):
            close()
        purge_workdir(workdir)
        remove_ocr_capture(state)


def worker_main() -> int:
    # Reserve protocol output before silencing Python and native vendor diagnostics.
    output = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    with open(os.devnull, "wb") as null:
        os.dup2(null.fileno(), 1)
        os.dup2(null.fileno(), 2)
    if os.name == "nt":
        import ctypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetStdHandle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
        kernel.SetStdHandle(-11 & 0xffffffff, msvcrt.get_osfhandle(1))
        kernel.SetStdHandle(-12 & 0xffffffff, msvcrt.get_osfhandle(2))
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)
    logging.lastResort = logging.NullHandler()
    result = dict(UNKNOWN)
    lock = threading.Lock()
    finished = threading.Event()

    def write(item: dict, *, final: bool = False) -> None:
        with lock:
            if finished.is_set():
                return
            output.write(json.dumps(item).encode("ascii") + b"\n")
            if final:
                finished.set()

    clock = StepClock(write)

    def watchdog():
        # K30: a step past its own limit ends the worker and says which step it was.
        while not finished.wait(0.2):
            step = clock.overdue()
            if step is not None:
                write(_unknown("timeout", last_step=step), final=True)
                os._exit(1)
    threading.Thread(target=watchdog, name="stella-sender-watchdog", daemon=True).start()
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) <= MAX_REQUEST_BYTES:
            request = json.loads(raw)
            if request.get("mode") == "reconcile":
                result = _reconciled("held", "reconcile_failed")  # if the check itself fails
                clock = StepClock(write, limits={})  # its own waits are bounded by the parent
                result = _reconcile_verified(request)
            else:
                if request.get("kind") in MEDIA_KINDS:
                    clock._limits = MEDIA_STEP_LIMITS
                result = _send_verified(request, clock)
    except BaseException:
        result = result if result.get("status") == "reconciled" else dict(UNKNOWN)
    write(result, final=True)
    output.close()
    return 0 if result.get("verified") is True or result.get("status") == "reconciled" else 1


if __name__ == "__main__":
    raise SystemExit(worker_main() if sys.argv[1:] == [WORKER_ARGUMENT] else 2)
