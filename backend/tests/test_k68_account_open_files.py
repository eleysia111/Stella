"""K68: which WeChat account is logged in, read from the files the WeChat processes hold open.

WeChat 4.2.1.53 moved the cfg object so the K42 pointer chain no longer reaches the wxId.
Fake psutil, a fake bridge and a temporary data root only; no real WeChat process is read."""
from __future__ import annotations

import logging
import os
import sys
from types import ModuleType, SimpleNamespace

import pytest

from app import wechat_identity
from app.wechat_identity import LoggedInAccounts, login_check

TEST = "wxid_test0account01_8a1f"      # account directories: <wxid>_<suffix>
MINE = "wxid_mine0account02_33c0"
CUSTOM = "sonata_custom_id_7d2e"       # a custom WeChat ID, not starting with wxid_


@pytest.fixture(autouse=True)
def restore_modules():
    saved = {name: sys.modules.get(name) for name in ("psutil", "wechatauto", "wechatauto.db")}
    yield
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


@pytest.fixture
def data_root(tmp_path):
    root = tmp_path / "xwechat_files"
    for name in (TEST, MINE, CUSTOM):
        (root / name / "db_storage").mkdir(parents=True)
    (root / "all_users" / "config").mkdir(parents=True)  # not an account: no db_storage
    return root


def install(monkeypatch, root, open_files, *, denied=(), memory_wxid=None):
    """``open_files``: pid -> list of paths. ``denied``: pids whose files cannot be listed.
    ``memory_wxid``: what the K42 memory chain would read (None: it fails at pointer_invalid)."""
    psutil = ModuleType("psutil")
    pids = sorted(set(open_files) | set(denied))
    psutil.process_iter = lambda attrs: [SimpleNamespace(pid=pid, info={"name": "Weixin.exe", "create_time": 1.0})
                                         for pid in pids]

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def open_files(self):
            if self.pid in denied:
                raise PermissionError("AccessDenied")
            return [SimpleNamespace(path=path) for path in open_files.get(self.pid, [])]
    psutil.Process = Process
    sys.modules["psutil"] = psutil
    db = ModuleType("wechatauto.db")
    db.auto_detect_db_dir = lambda: str(root) if root else None
    db._find_account_dirs = lambda base: sorted(os.path.join(base, n) for n in os.listdir(base)
                                                if os.path.isdir(os.path.join(base, n, "db_storage")))
    package = ModuleType("wechatauto")
    package.db = db
    sys.modules["wechatauto"], sys.modules["wechatauto.db"] = package, db
    calls = []

    def memory(self, _db, key):
        calls.append(key[0])
        if memory_wxid:
            return memory_wxid
        raise wechat_identity._Failed("pointer_invalid")
    monkeypatch.setattr(LoggedInAccounts, "_read_process", memory)
    return calls


def files_of(root, account, *names):
    return [str(root / account / "db_storage" / name) for name in (names or ("message_0.db", "contact.db"))]


def test_the_account_with_open_files_is_the_logged_in_one_and_memory_is_not_read(monkeypatch, data_root):
    calls = install(monkeypatch, data_root, {11: [], 12: files_of(data_root, TEST) + [r"C:\Windows\Fonts\msyh.ttc"]})
    reader = LoggedInAccounts()
    assert reader.read() == frozenset({TEST})
    assert reader.last_step is None and calls == []
    assert login_check({"account": TEST, "wxid": TEST.rpartition("_")[0]}, reader.read()) is None
    assert login_check({"account": MINE, "wxid": MINE.rpartition("_")[0]}, reader.read()) == "WECHAT_ACCOUNT_MISMATCH"


def test_a_custom_wechat_id_directory_works_too(monkeypatch, data_root):
    install(monkeypatch, data_root, {12: files_of(data_root, CUSTOM)})
    logged_in = LoggedInAccounts().read()
    assert logged_in == frozenset({CUSTOM})
    assert login_check({"account": CUSTOM, "wxid": "sonata_custom_id"}, logged_in) is None


def test_two_accounts_open_at_once_is_a_mismatch(monkeypatch, data_root):
    install(monkeypatch, data_root, {12: files_of(data_root, TEST), 14: files_of(data_root, MINE)})
    logged_in = LoggedInAccounts().read()
    assert logged_in == frozenset({TEST, MINE})
    assert login_check({"account": TEST}, logged_in) == "WECHAT_ACCOUNT_MISMATCH"


def test_extended_length_paths_and_case_are_normalised(monkeypatch, data_root):
    path = wechat_identity._LONG_PATH_PREFIX + str(data_root / TEST / "db_storage" / "Message_0.db").upper()
    install(monkeypatch, data_root, {12: [path]})
    assert LoggedInAccounts().read() == frozenset({TEST})  # the directory's own spelling


def test_files_outside_an_account_directory_do_not_count(monkeypatch, data_root):
    install(monkeypatch, data_root, {12: [str(data_root / "all_users" / "config" / "global.ini"),
                                         str(data_root / "loose.log"), str(data_root.parent / "elsewhere.db")]})
    reader = LoggedInAccounts()
    assert reader.read() is None
    assert reader.last_step == "no_account_open"


def test_login_screen_reports_no_account_open_instead_of_a_pointer_step(monkeypatch, data_root, caplog):
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    calls = install(monkeypatch, data_root, {11: [], 12: [r"C:\Windows\Fonts\msyh.ttc"]})
    reader = LoggedInAccounts()
    assert reader.read() is None
    assert reader.last_step == "no_account_open"
    assert calls  # the memory chain was still tried for older clients
    text = caplog.text
    assert "no_account_open" in text and TEST not in text and str(data_root) not in text


def test_older_clients_still_use_the_memory_chain(monkeypatch, data_root):
    """Files cannot be listed (or no data root): K42 decides, and its wxId is accepted."""
    install(monkeypatch, data_root, {}, denied=(12,), memory_wxid="wxid_test0account01")
    reader = LoggedInAccounts()
    assert reader.read() == frozenset({"wxid_test0account01"})
    install(monkeypatch, None, {12: files_of(data_root, TEST)}, memory_wxid=None)
    reader = LoggedInAccounts()
    assert reader.read() is None and reader.last_step == "pointer_invalid"


def test_the_data_root_is_looked_up_once(monkeypatch, data_root):
    install(monkeypatch, data_root, {12: files_of(data_root, TEST)})
    lookups = []
    db = sys.modules["wechatauto.db"]
    original = db.auto_detect_db_dir
    db.auto_detect_db_dir = lambda: lookups.append(1) or original()
    reader = LoggedInAccounts()
    for _ in range(3):
        assert reader.read() == frozenset({TEST})
    assert lookups == [1]
