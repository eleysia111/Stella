"""K22 step 3, plan A: received photos decoded with the cfgDword-derived key only.

Synthetic v2 .dat files (the layout documented in the vendored ``wechatauto/media.py``),
the real vendored ``MediaDownloader``, no real account data, no process memory.
The bridge is imported in a subprocess because importing it sets its state directory.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
VENDOR = BACKEND / "vendor" / "wechatauto"

SCRIPT = r'''
import hashlib, io, json, os, struct, sys
from types import SimpleNamespace
from pathlib import Path
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

import wechatauto.media as media
calls = []
media.MediaDownloader._scan_aes_key = lambda self, *a, **k: calls.append("scan") or (_ for _ in ()).throw(AssertionError("memory scan"))
media.MediaDownloader._persist_key = lambda self, *a, **k: calls.append("persist")
from app.wechat_photo import PhotoResolver

root = Path(sys.argv[1])
CFG, WXID, CONV = 0x5A17C3E9, "wxid_self0001", "wxid_friend0002"
AES = hashlib.md5(("%d" % CFG + WXID).encode()).hexdigest()[:16]
XOR = CFG & 0xFF

def png(color):
    out = io.BytesIO(); Image.new("RGB", (40, 30), color).save(out, format="PNG"); return out.getvalue()

def v2(plain, key=AES):
    padder = padding.PKCS7(128).padder(); head = padder.update(plain[:32]) + padder.finalize()
    enc = Cipher(algorithms.AES(key.encode()), modes.ECB()).encryptor()
    return media.V2_MAGIC + struct.pack("<LL", 32, 16) + b"\0" + enc.update(head) + enc.finalize() \
        + plain[32:-16] + bytes(b ^ XOR for b in plain[-16:])

def place(conversation, md5, suffix, data):
    folder = root / "msg" / "attach" / hashlib.md5(conversation.encode()).hexdigest() / "2026-11" / "Img"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (md5 + suffix)).write_bytes(data)

def row(md5, local_id, kind="image", conversation=CONV):
    return {"kind": kind, "username": conversation, "local_id": local_id,
            "packed_info": b"\x0a\x20" + md5.encode() + b"\x12"}

db = SimpleNamespace(account_dir=str(root), wxid=WXID, cfg_dword=CFG, workdir=str(root / "work"))
mid, thumb_only, missing, hevc = "a" * 32, "b" * 32, "c" * 32, "d" * 32
red, blue = png((200, 10, 10)), png((10, 10, 200))
place(CONV, mid, ".dat", v2(red)); place(CONV, mid, "_t.dat", v2(png((1, 1, 1))))
place(CONV, thumb_only, "_t.dat", v2(blue))
result = {}
resolver = PhotoResolver(db)
first = resolver(row(mid, 1)); result["mid"] = [first.mime, first.data == red, first.provider]
second = resolver(row(thumb_only, 2)); result["thumb"] = second.data == blue
result["missing"] = [resolver(row(missing, 3)), resolver.failure_reason(CONV, 3)]
place(CONV, hevc, ".dat", v2(b"wxgf" + b"\0" * 60))
result["hevc"] = [resolver(row(hevc, 4)), resolver.failure_reason(CONV, 4)]
result["sticker"] = [resolver(row(mid, 5, kind="sticker")), resolver.failure_reason(CONV, 5)]
wrong = PhotoResolver(SimpleNamespace(account_dir=str(root), wxid=WXID, cfg_dword=CFG + 1, workdir=str(root / "work")))
result["wrong_key"] = [wrong(row(mid, 6)), wrong.failure_reason(CONV, 6)]
result["calls"] = calls
result["key_file"] = (root / "work" / "image_keys.json").exists()
print(json.dumps(result))
'''


def test_photos_decode_with_the_derived_key_only(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("STELLA_", "WECHATAUTO_"))}
    env["WECHATAUTO_STATE_DIR"] = str(tmp_path / "state")
    env["PYTHONPATH"] = os.pathsep.join([str(VENDOR), str(BACKEND), *[item for item in sys.path if item]])
    completed = subprocess.run([sys.executable, "-c", SCRIPT, str(tmp_path / "account")], capture_output=True,
                               text=True, env=env, timeout=120, cwd=str(tmp_path))
    assert completed.returncode == 0, completed.stderr[-2000:]
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    assert result["mid"] == ["image/png", True, "wechatauto.image"]
    assert result["thumb"] is True  # thumbnail fallback
    assert result["missing"] == [None, "cache_miss"]
    assert result["hevc"] == [None, "decode_failed"]  # wxgf needs ffmpeg, which is not shipped
    assert result["sticker"] == [None, None]  # stickers are K22a's
    assert result["wrong_key"] == [None, "key_missing"]
    assert result["calls"] == []  # never a memory scan, never a persisted key
    assert result["key_file"] is False


def test_risk_text_mentions_the_database_key_and_is_a_new_version():
    from app.wechat_channel import RISK_TEXT, RISK_TEXT_VERSION
    assert RISK_TEXT_VERSION == "n8-2026-11-29"
    assert "为读取聊天记录，Stella 会读取本机微信进程中的数据库密钥。" in RISK_TEXT
