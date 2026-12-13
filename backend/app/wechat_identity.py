"""K36: which WeChat account is logged in to the running Weixin.exe right now.

The channel reads the saved account's database with cached keys, but every GUI send
goes to whatever account the WeChat window is logged in to. This module reads the
wxId from the live process configuration object (the same ``global_config`` cfg the
vendored bridge derives the master key from), so the channel can refuse to start or
send when that is not the account the user selected.

Locating the cfg object scans the ``weixin.dll`` image once per process; afterwards
each check only follows the cached pointer chain (three small reads), so it is cheap
enough to run before every send and still notices an account switched inside the
same process. Only the wxId is read; no key material, no paths are kept or logged.

K42: every failed read remembers the step it stopped at (``last_step``) and logs
``wechat_account_identity_probe`` with that step only.

K68 (WeChat 4.2.1.53, 2026-12-12): that client moved the cfg object so far that no
pointer chain near the landmark leads to the wxId any more, and both accounts that had
logged in on the machine still sit in memory. The first source is now the files the
WeChat processes hold open: every account keeps its databases and caches open inside its
own ``<data root>/<account directory>`` while it is logged in, and nothing once it logs
out. This reads no WeChat memory at all and does not depend on the client version; the
memory chain stays as the fallback for older clients. The result is then the account
*directory* names, which ``login_check`` already accepts.
"""
from __future__ import annotations

import ctypes
import logging
import os
import struct
import threading
import time

logger = logging.getLogger("stella.channel.wechatauto")

_PROCESS_NAME = "weixin.exe"
_MAX_WXID = 64
# K42: the pointer slot sits CFG_PTR_BACK before the landmark, and that distance moves
# between client versions (4.1.10.31 and 4.2.0.53: 0x130; the bridge's default 0x138).
# Each candidate is only accepted when the chain ends in a well-formed wxid.
_KNOWN_PTR_BACKS = (0x130, 0x138)
# K42: the failure steps, from the earliest to the furthest; a read reports the furthest
# step any WeChat process reached, so helper processes never hide the main one.
STEPS = ("process_list", "import_bridge", "module_not_found", "open_process", "image_read",
         "landmark_not_found", "pointer_invalid", "wxid_invalid", "no_account_open")
PROBE_LOG_SECONDS = 600.0
# K68: Windows may report open files with the extended-length prefix.
_LONG_PATH_PREFIX = "\\\\?\\"


class _Failed(Exception):
    def __init__(self, step: str, error_type: str | None = None) -> None:
        super().__init__(step)
        self.step, self.error_type = step, error_type


class LoggedInAccounts:
    """Reads the wxIds logged in to the running WeChat processes (Windows only)."""

    def __init__(self, *, clock=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        # (pid, create_time) -> address of the pointer slot before the cfg landmark, or 0
        # for a Weixin.exe process without the main module (helper processes).
        self._slots: dict[tuple[int, float], int] = {}
        self._logged: dict[str, float] = {}
        #: K42: the step of the last failed read (None after a successful one).
        self.last_step: str | None = None
        #: K68: WeChat data root (the directory holding the account directories), found once.
        self._data_root: str | None = None

    def read(self) -> frozenset[str] | None:
        """The logged-in wxIds, or None when no account can be read (fail closed)."""
        try:
            import psutil  # noqa: PLC0415
            processes = [(proc.pid, float(proc.info.get("create_time") or 0.0))
                         for proc in psutil.process_iter(["name", "create_time"])
                         if str(proc.info.get("name") or "").casefold() == _PROCESS_NAME]
        except Exception as exc:
            return self._failed("process_list", 0, type(exc).__name__)
        if not processes:
            return self._failed("process_list", 0, None)
        try:
            from wechatauto import db  # noqa: PLC0415  (vendored; on sys.path after the bridge prepared it)
        except Exception as exc:
            return self._failed("import_bridge", len(processes), type(exc).__name__)
        opened = self._open_accounts(psutil, db, [pid for pid, _created in processes])
        if opened:
            self.last_step = None
            return frozenset(opened)
        found: set[str] = set()
        worst: _Failed | None = None
        with self._lock:
            live = set(processes)
            self._slots = {key: slot for key, slot in self._slots.items() if key in live}
            for key in processes:
                try:
                    found.add(self._read_process(db, key))
                except _Failed as failure:
                    if worst is None or STEPS.index(failure.step) > STEPS.index(worst.step):
                        worst = failure
                except Exception as exc:  # an unexpected error is a failed pointer read
                    failure = _Failed("pointer_invalid", type(exc).__name__)
                    if worst is None or STEPS.index(failure.step) > STEPS.index(worst.step):
                        worst = failure
        if found:
            self.last_step = None
            return frozenset(found)
        if opened is not None:
            # The files were readable and no account had any open: WeChat is at the login
            # screen (or not fully started). Newer clients would otherwise always report a
            # misleading pointer step here.
            return self._failed("no_account_open", len(processes), None)
        worst = worst or _Failed("module_not_found")
        return self._failed(worst.step, len(processes), worst.error_type)

    def _open_accounts(self, psutil, db, pids: list[int]) -> set[str] | None:
        """K68: account directory names with files open in a WeChat process.

        ``None`` when this source cannot answer (no data root, or no process's files could
        be listed), so the memory chain is tried; an empty set when the files were listed
        and none belongs to an account."""
        root = self._account_root(db)
        if not root:
            return None
        prefix = os.path.join(os.path.normcase(os.path.abspath(root)), "")
        accounts: set[str] = set()
        listed = False
        for pid in pids:
            try:
                files = psutil.Process(pid).open_files()
            except Exception:
                continue  # exited, or a process this user may not inspect
            listed = True
            for item in files:
                raw = str(getattr(item, "path", "") or "")
                if raw.startswith(_LONG_PATH_PREFIX):
                    raw = raw[len(_LONG_PATH_PREFIX):]
                path = os.path.normcase(raw)
                if not path.startswith(prefix):
                    continue
                # Only files *inside* an account directory count, not the directory itself.
                name, sep, _rest = path[len(prefix):].partition(os.sep)
                if name and sep:
                    accounts.add(name)
        if not listed:
            return None
        # Keep the directory's own spelling (normcase lowered it) and only real accounts.
        known = {os.path.normcase(name): name for name in _account_names(db, root)}
        return {known[name] for name in accounts if name in known}

    def _account_root(self, db) -> str | None:
        if self._data_root is None:
            try:
                self._data_root = db.auto_detect_db_dir() or ""
            except Exception:
                self._data_root = ""
        return self._data_root or None

    def _failed(self, step: str, process_count: int, error_type: str | None) -> None:
        """Remember and log (at most once per step every 10 minutes) why no account was read.

        Only the step, the process count and an exception class name: never a wxid, an
        address, a path or anything read from memory."""
        self.last_step = step
        now = self._clock()
        last = self._logged.get(step)
        if last is None or now - last >= PROBE_LOG_SECONDS:
            self._logged[step] = now
            extra = {"step": step, "process_count": process_count}
            if error_type:
                extra["error_type"] = error_type
            logger.warning("wechat_account_identity_probe step=%s process_count=%s error_type=%s",
                           step, process_count, error_type or "-", extra=extra)
        return None

    def _read_process(self, db, key: tuple[int, float]) -> str:
        pid = key[0]
        if self._slots.get(key) == 0:
            raise _Failed("module_not_found")  # a helper process without weixin.dll
        handle = db._k32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not handle:
            raise _Failed("open_process")
        try:
            read = _reader(db, handle)
            slot = self._slots.get(key)
            if slot is not None:
                wxid, _step = _follow(db, handle, read, slot)
                if wxid:
                    return wxid
                # The object moved (logout, relogin): locate it again.
                self._slots.pop(key, None)
            try:
                slot, wxid = _locate(db, handle, read, pid)
            except _Failed as failure:
                if failure.step == "module_not_found":
                    self._slots[key] = 0
                raise
            self._slots[key] = slot
            return wxid
        finally:
            db._k32.CloseHandle(handle)


def _account_names(db, root: str) -> list[str]:
    """Account directories under the data root (the bridge's rule: they hold ``db_storage``)."""
    try:
        return [os.path.basename(path) for path in db._find_account_dirs(root)]
    except Exception:
        return []


def _reader(db, handle):
    def read(addr: int, n: int):
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_size_t(0)
        if db._k32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)) and got.value:
            return buf.raw[: got.value]
        return None
    return read


def _pointer(read, addr: int) -> int:
    data = read(addr, 8)
    return struct.unpack_from("<Q", data)[0] if data and len(data) == 8 else 0


def _valid_address(value: int) -> bool:
    return 0x10000 <= value < 0x800000000000


def _valid_wxid(value: str) -> bool:
    return bool(value) and len(value) <= _MAX_WXID and value.isprintable() and " " not in value


def _follow(db, handle, read, slot: int) -> tuple[str, str]:
    """``(wxid, "")`` from a pointer slot, or ``("", failure step)``."""
    v18 = _pointer(read, slot)
    cfg = _pointer(read, v18 + db.CFG_OFFSET) if _valid_address(v18) else 0
    if not _valid_address(cfg):
        return "", "pointer_invalid"
    wxid = db._read_remote_string(handle, read, cfg + db.CFG_WXID_OFF)
    wxid = wxid.strip() if isinstance(wxid, str) else ""
    return (wxid, "") if _valid_wxid(wxid) else ("", "wxid_invalid")


def _locate(db, handle, read, pid: int) -> tuple[int, str]:
    """Same landmark scan as ``wechatauto.db.extract_master_key_from_cfg``; returns (slot, wxid)."""
    module = db._find_weixin_module(pid)
    base, size = (module[0], module[1]) if module else (0, 0)
    if not base or size <= 0 or size >= 0x40000000:
        raise _Failed("module_not_found")
    image = read(base, size)
    if not image or len(image) != size:
        raise _Failed("image_read")
    landmark = db.CFG_LANDMARK
    backs = tuple(dict.fromkeys((db.CFG_PTR_BACK, *_KNOWN_PTR_BACKS)))
    step = "landmark_not_found"
    for i in range(len(image) - 8, 0, -8):
        if struct.unpack_from("<I", image, i)[0] != len(landmark):
            continue
        cap = struct.unpack_from("<I", image, i + 8)[0]
        if not (cap and (cap | 0xF) == 0xF and i - 16 >= 0 and image[i - 16:i - 16 + len(landmark)] == landmark):
            continue
        for back in backs:
            slot = base + i - back
            wxid, failure = _follow(db, handle, read, slot)
            if wxid:
                return slot, wxid
            if STEPS.index(failure) > STEPS.index(step):
                step = failure
    raise _Failed(step)


def login_check(account: dict, logged_in: frozenset[str] | None) -> str | None:
    """None when exactly the selected account is logged in, else the N8 blocking code.

    ``account`` is the saved selection (``account`` directory name and ``wxid``). An
    unreadable login is ``WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE``; another account, or
    more than one account logged in at once (the GUI send could land in either), is
    ``WECHAT_ACCOUNT_MISMATCH``.
    """
    if not logged_in:
        return "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
    if len(logged_in) != 1:
        return "WECHAT_ACCOUNT_MISMATCH"
    wxid = next(iter(logged_in))
    saved_wxid = str(account.get("wxid") or "")
    directory = str(account.get("account") or "")
    # The account directory is ``<wxid>_<short suffix>``; older selections may lack ``wxid``.
    if wxid in {saved_wxid, directory} - {""}:
        return None
    head, _sep, tail = directory.rpartition("_")
    if not saved_wxid and head == wxid and 0 < len(tail) <= 8:
        return None
    return "WECHAT_ACCOUNT_MISMATCH"
