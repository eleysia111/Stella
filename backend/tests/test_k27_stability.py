"""K27 (v1.1.6): unconfirmed sends name their step, photo keys are checked on several
samples, runtime warnings reach the disk without opening the diagnostics page."""
from __future__ import annotations

import hashlib
import io
import logging
import struct
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.wechat_photo import PhotoResolver
from app.wechat_sender import UNKNOWN
from test_desktop_api import KEY, baseline_runtime_database, make_app, runtime  # noqa: F401 (fixtures)
from test_wechat_sender import FakeProcess, sender


@pytest.mark.parametrize("response,step", [
    # Steps before the input box are "not sent" since K29 (tests/test_k29_send_circuit.py).
    ({**UNKNOWN, "step": "paste_failed"}, "paste_failed"),
    ({**UNKNOWN, "step": "not_landed"}, "not_landed"),
    ({**UNKNOWN, "step": "made-up text"}, "worker_failed"),
])
def test_unconfirmed_send_logs_the_step_and_the_breaker_stays(tmp_path, caplog, response, step):
    caplog.set_level("WARNING", logger="stella.channel.wechat_sender")
    instance, calls = sender(tmp_path, FakeProcess(response=response))
    assert instance.send_msg("私密正文", who="private-target", verify=True) == UNKNOWN
    assert instance.send_msg("second", who="private-target", verify=True) == UNKNOWN
    reasons = [record.reason for record in caplog.records if record.msg.startswith("wechat_send_unconfirmed")]
    assert reasons == [step, "circuit_open"]  # N8: still latched after an unconfirmed send
    assert len(calls) == 1 and "私密正文" not in caplog.text


def test_a_timed_out_send_says_timeout(tmp_path, caplog):
    caplog.set_level("WARNING", logger="stella.channel.wechat_sender")
    instance, _calls = sender(tmp_path, FakeProcess(hang=True), timeout=0.05)
    assert instance.send_msg("text", who="private-target", verify=True) == UNKNOWN
    assert [record.reason for record in caplog.records if record.msg.startswith("wechat_send_unconfirmed")] == ["timeout"]


# ---- photo key -------------------------------------------------------------------------------

CFG, WXID = 0x5A17C3E9, "wxid_self0001"


class Downloader:
    @staticmethod
    def derive_image_keys(cfg_dword, wxid):
        return hashlib.md5(("%d" % cfg_dword + wxid).encode()).hexdigest()[:16], cfg_dword & 0xFF


def v2_head(plain: bytes, key: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    block = Cipher(algorithms.AES(key.encode()), modes.ECB()).encryptor()
    return b"\x07\x08\x56\x32\x08\x07" + struct.pack("<LL", 16, 0) + b"\0" + block.update(plain[:16]) + block.finalize()


def place(root, name, data):
    folder = root / "msg" / "attach" / "conv" / "2026-11" / "Img"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)


def resolver(root, cfg=CFG):
    return PhotoResolver(SimpleNamespace(account_dir=str(root), wxid=WXID, cfg_dword=cfg))


def test_a_wxgf_sample_confirms_the_key_and_failures_say_why(tmp_path, caplog):
    caplog.set_level("WARNING", logger="stella.channel.wechat_photo")
    key = Downloader.derive_image_keys(CFG, WXID)[0]
    # The only local photo is an HEVC (wxgf) one: the bridge's single-sample check would fail.
    place(tmp_path, "a" * 32 + ".dat", v2_head(b"wxgf" + b"\0" * 12, key))
    assert resolver(tmp_path)._derive_and_check(Downloader())[1] == ""
    assert resolver(tmp_path, CFG + 1)._derive_and_check(Downloader())[1] == "key_mismatch"
    assert resolver(tmp_path, None)._derive_and_check(Downloader())[1] == "cfg_dword_missing"
    assert resolver(tmp_path / "empty")._derive_and_check(Downloader())[1] == "no_sample"
    missing = resolver(tmp_path, None)
    with pytest.raises(Exception):
        missing._image_keys(Downloader())
    assert "wechat_photo_key_unavailable reason=cfg_dword_missing" in caplog.text


# ---- diagnostic index --------------------------------------------------------------------------

def test_warnings_reach_the_disk_at_shutdown_without_opening_diagnostics(runtime):
    from app.api.v1.routes.diagnostics import diagnostic_logs
    from app.runtime_logs import RuntimeLogBuffer
    app = make_app(runtime)
    assert app.state.diagnostic_sync_seconds == 30.0
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}):
        logging.getLogger("stella_desktop_api.test.k27").warning(
            "relationship_min_tier_sync_failed", extra={"error_type": "K27Marker"})
    # A new process (new ring buffer) still sees the warning: it was synced at shutdown.
    after = diagnostic_logs(runtime, RuntimeLogBuffer(), 200, 0, source="runtime")
    assert any(item["detail"].get("error_type") == "K27Marker" for item in after["items"])


def test_sync_is_skipped_during_database_maintenance(runtime):
    import asyncio
    from app import diagnostic_sync
    app = make_app(runtime)
    app.state.database_maintenance_active = lambda: True
    assert asyncio.run(diagnostic_sync.sync_once(app)) is False
    app.state.database_maintenance_active = lambda: False
    assert asyncio.run(diagnostic_sync.sync_once(app)) is True
    assert io is not None
