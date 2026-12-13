"""K42: reading the logged-in WeChat account. Fake process memory and fake bridge only.

No real WeChat process is read here."""
from __future__ import annotations

import logging
import re
import struct
import sys
from types import ModuleType, SimpleNamespace

import pytest

from app import wechat_identity
from app.wechat_channel import RISK_TEXT_VERSION, ChannelManager
from app.wechat_identity import LoggedInAccounts
from test_wechat_channel import env  # noqa: F401 (fixture)

SELF = "wxid_self_account"
OTHER = "wxid_user_personal"
BASE = 0x7FF600000000
SIZE = 0x2000
HIT = 0x1000          # landmark length field offset inside the image
V18 = 0x20000000
CFG = 0x30000000
BAD_V18 = 0x21000000
BAD_CFG = 0x31000000
PATH = r"C:\Program Files\Tencent\Weixin\4.2.0.53\weixin.dll"


class FakeMemory:
    """A weixin.dll image with the global_config landmark plus a few heap objects."""

    def __init__(self, *, back=0x130, wxid=SELF, landmark=True, slot_value=V18, cfg_value=CFG) -> None:
        image = bytearray(SIZE)
        if landmark:
            image[HIT - 16:HIT - 16 + 13] = b"global_config"
            struct.pack_into("<I", image, HIT, 13)
            struct.pack_into("<I", image, HIT + 8, 15)
        struct.pack_into("<Q", image, HIT - back, slot_value)
        # The bridge's default distance (0x138) on 4.2.0.53 lands on a different, valid-looking pointer.
        if back != 0x138:
            struct.pack_into("<Q", image, HIT - 0x138, BAD_V18)
        self.image = bytes(image)
        self.heap = {V18 + 0x68: struct.pack("<Q", cfg_value), BAD_V18 + 0x68: struct.pack("<Q", BAD_CFG)}
        self.strings = {CFG + 0x48: wxid, BAD_CFG + 0x48: "\x00\x01garbage"}
        self.image_readable = True

    def read(self, addr, n):
        if BASE <= addr < BASE + SIZE:
            if not self.image_readable:
                return None
            return self.image[addr - BASE: addr - BASE + n]
        data = self.heap.get(addr)
        return data[:n] if data else None


@pytest.fixture(autouse=True)
def restore_modules():
    """Fake psutil / wechatauto live only inside one test (before conftest checks the real bridge)."""
    saved = {name: sys.modules.get(name) for name in ("psutil", "wechatauto", "wechatauto.db")}
    yield
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


def fake_modules(monkeypatch, processes, memories, *, open_ok=True, helpers=()):
    """``processes``: pids; ``memories``: pid -> FakeMemory (missing: helper without weixin.dll)."""
    psutil = ModuleType("psutil")
    psutil.process_iter = lambda attrs: [SimpleNamespace(pid=pid, info={"name": "Weixin.exe", "create_time": 1.0})
                                         for pid in processes]
    sys.modules["psutil"] = psutil
    db = ModuleType("wechatauto.db")
    db.CFG_LANDMARK, db.CFG_PTR_BACK, db.CFG_OFFSET, db.CFG_WXID_OFF = b"global_config", 0x138, 0x68, 0x48
    opened = {}

    def open_process(_access, _inherit, pid):
        if not open_ok:
            return 0
        opened[pid + 1000] = pid
        return pid + 1000
    db._k32 = SimpleNamespace(OpenProcess=open_process, CloseHandle=lambda handle: None)
    db._find_weixin_module = lambda pid: (BASE, SIZE, PATH) if pid in memories else None

    def read_string(handle, read, addr):
        return memories[opened[handle]].strings.get(addr, "")
    db._read_remote_string = read_string
    package = ModuleType("wechatauto")
    package.db = db
    sys.modules["wechatauto"], sys.modules["wechatauto.db"] = package, db
    monkeypatch.setattr(wechat_identity, "_reader",
                        lambda _db, handle: lambda addr, n: memories[opened[handle]].read(addr, n))
    return db


def test_reads_the_account_on_4_2_0_53_where_the_pointer_is_0x130_back(monkeypatch):
    fake_modules(monkeypatch, [11, 12, 13], {13: FakeMemory(back=0x130)})
    reader = LoggedInAccounts()
    assert reader.read() == frozenset({SELF})
    assert reader.last_step is None
    assert reader.read() == frozenset({SELF})  # cached slot; helpers are not scanned again


def test_the_bridge_default_distance_still_works(monkeypatch):
    fake_modules(monkeypatch, [13], {13: FakeMemory(back=0x138)})
    assert LoggedInAccounts().read() == frozenset({SELF})


@pytest.mark.parametrize("case, step", [
    ("no_process", "process_list"),
    ("helpers_only", "module_not_found"),
    ("open_denied", "open_process"),
    ("image_unreadable", "image_read"),
    ("no_landmark", "landmark_not_found"),
    ("bad_pointer", "pointer_invalid"),
    ("bad_wxid", "wxid_invalid"),
])
def test_each_failure_records_its_step(monkeypatch, case, step):
    memory = {
        "no_landmark": FakeMemory(landmark=False),
        "bad_pointer": FakeMemory(slot_value=0, cfg_value=0),
        "bad_wxid": FakeMemory(wxid="bad id\n"),
    }.get(case, FakeMemory())
    if case == "image_unreadable":
        memory.image_readable = False
    if case == "bad_pointer":
        memory.heap.clear()
    processes = [] if case == "no_process" else [11, 13]
    memories = {} if case == "helpers_only" else {13: memory}
    fake_modules(monkeypatch, processes, memories, open_ok=case != "open_denied")
    reader = LoggedInAccounts()
    assert reader.read() is None
    assert reader.last_step == step


def test_bridge_not_importable_is_its_own_step(monkeypatch):
    psutil = ModuleType("psutil")
    psutil.process_iter = lambda attrs: [SimpleNamespace(pid=1, info={"name": "Weixin.exe", "create_time": 1.0})]
    sys.modules["psutil"] = psutil
    sys.modules["wechatauto"] = None
    reader = LoggedInAccounts()
    assert reader.read() is None and reader.last_step == "import_bridge"


def test_probe_log_has_the_step_only_and_is_throttled(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="stella.channel.wechatauto")
    fake_modules(monkeypatch, [13], {13: FakeMemory(wxid="bad id\n")})
    now = [1000.0]
    reader = LoggedInAccounts(clock=lambda: now[0])
    for _ in range(3):
        reader.read()
    probes = [record for record in caplog.records if record.getMessage().startswith("wechat_account_identity_probe")]
    assert len(probes) == 1
    assert probes[0].step == "wxid_invalid" and probes[0].process_count == 1
    now[0] += wechat_identity.PROBE_LOG_SECONDS
    reader.read()
    probes = [record for record in caplog.records if record.getMessage().startswith("wechat_account_identity_probe")]
    assert len(probes) == 2
    # A successful read in between never logs the account.
    fake_modules(monkeypatch, [13], {13: FakeMemory()})
    assert reader.read() == frozenset({SELF})
    text = caplog.text
    assert SELF not in text and "global_config" not in text and "Weixin\\4.2" not in text and "weixin.dll" not in text
    assert not re.search(r"0x[0-9a-fA-F]{6,}", text)
    assert not re.search(r"\b\d{9,}\b", text)  # no raw addresses either


# ---- the channel: wait for a readable account, then continue -------------------------

def _status(env):
    return env.get("/channels/wechatauto/status").json()["data"]


def _activate(env):
    wid = env.post("/channels/wechatauto/wizard").json()["data"]["wizard_id"]
    env.configure(wizard=wid)
    acked = env.post(f"/channels/wechatauto/wizard/{wid}/risk-ack", json={"text_version": RISK_TEXT_VERSION})
    assert acked.status_code == 200, acked.text
    job = env.post(f"/channels/wechatauto/wizard/{wid}/activate").json()["data"]
    return env.wait_job(job["job_id"])


@pytest.fixture
def waiting(env, monkeypatch):
    monkeypatch.setattr(ChannelManager, "ACCOUNT_WAIT_SECONDS", 0.05)
    env.bridge.logged_in = None
    env.bridge.identity_step = lambda: "pointer_invalid"
    job = _activate(env)
    assert job["status"] == "failed" and job["error"]["code"] == "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
    return env


def test_unreadable_login_waits_without_sending_and_reports_the_step(waiting):
    env = waiting
    status = _status(env)
    assert (status["status"], status["reason_code"]) == ("awaiting_account", "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE")
    assert status["identity_step"] == "pointer_invalid"
    assert env.get("/channels/wechatauto/settings").json()["data"]["identity_step"] == "pointer_invalid"
    reads = env.bridge.login_reads
    env.wait(lambda: env.bridge.login_reads >= reads + 2)  # it keeps re-reading
    assert env.bridge.created == []  # no listener, no sender: nothing can be typed
    assert env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"] is not None


def test_once_the_right_account_is_readable_it_starts_by_itself(waiting):
    env = waiting
    env.bridge.logged_in = frozenset({SELF})  # WeChat closed and opened again, now readable
    env.wait(lambda: _status(env)["status"] == "connected")
    status = _status(env)
    assert status["reason_code"] is None and status["identity_step"] is None
    assert len(env.bridge.created) == 1


def test_another_account_after_waiting_is_a_k36_mismatch(waiting):
    env = waiting
    env.bridge.logged_in = frozenset({OTHER})
    env.wait(lambda: _status(env)["reason_code"] == "WECHAT_ACCOUNT_MISMATCH")
    assert _status(env)["status"] == "awaiting_account" and _status(env)["identity_step"] is None
    assert env.bridge.created == []
    assert env.get("/channels/wechatauto/settings").json()["data"]["risk_ack"] is not None  # K54


def test_stopping_the_channel_ends_the_wait(waiting):
    env = waiting
    assert env.patch("/channels/wechatauto/settings", json={"enabled": False}).status_code == 200
    env.wait(lambda: _status(env)["status"] == "disconnected")
    env.bridge.logged_in = frozenset({SELF})
    reads = env.bridge.login_reads
    import time
    time.sleep(0.3)
    assert _status(env)["status"] == "disconnected" and env.bridge.created == []
    assert env.bridge.login_reads == reads
