"""K58 (D28 §7): ffmpeg.exe for the installer comes only out of the locked wheel, checked twice.
A small fake wheel stands in for the 39 MB one; no network, no real wheelhouse needed."""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging"))
import ffmpeg_bin  # noqa: E402

EXE = b"MZ fake ffmpeg for the packaging test"


def _wheelhouse(tmp_path: Path, monkeypatch, *, exe: bytes = EXE, member: str = ffmpeg_bin.MEMBER) -> Path:
    house = tmp_path / "wheelhouse"
    house.mkdir()
    wheel = house / ffmpeg_bin.WHEEL
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(member, exe)
    monkeypatch.setattr(ffmpeg_bin, "WHEEL_SHA256", hashlib.sha256(wheel.read_bytes()).hexdigest())
    monkeypatch.setattr(ffmpeg_bin, "EXE_SHA256", hashlib.sha256(EXE).hexdigest())
    monkeypatch.setattr(ffmpeg_bin, "EXE_BYTES", len(EXE))
    return house


def test_the_exe_and_its_notices_are_written_beside_the_sidecar(tmp_path, monkeypatch):
    out = tmp_path / "dist"
    written = ffmpeg_bin.extract(_wheelhouse(tmp_path, monkeypatch), out)
    assert (out / "ffmpeg-x86_64-pc-windows-msvc.exe").read_bytes() == EXE
    assert set(written["notices"]) == {"ffmpeg-COPYING.GPLv3.txt", "ffmpeg-SOURCE.txt"}
    assert (out / "ffmpeg-COPYING.GPLv3.txt").read_text(encoding="utf-8").lstrip().startswith(
        "GNU GENERAL PUBLIC LICENSE")
    assert "https://www.gyan.dev/ffmpeg/builds/" in (out / "ffmpeg-SOURCE.txt").read_text(encoding="utf-8")


def test_a_missing_wheel_fails(tmp_path):
    with pytest.raises(ffmpeg_bin.FfmpegBuildError, match="FFMPEG_WHEEL_MISSING"):
        ffmpeg_bin.extract(tmp_path, tmp_path / "dist")


def test_a_wheel_with_another_hash_fails(tmp_path, monkeypatch):
    house = _wheelhouse(tmp_path, monkeypatch)
    monkeypatch.setattr(ffmpeg_bin, "WHEEL_SHA256", "0" * 64)
    with pytest.raises(ffmpeg_bin.FfmpegBuildError, match="FFMPEG_WHEEL_HASH_MISMATCH"):
        ffmpeg_bin.extract(house, tmp_path / "dist")


def test_an_exe_with_another_hash_fails_and_leaves_nothing(tmp_path, monkeypatch):
    house = _wheelhouse(tmp_path, monkeypatch, exe=EXE.replace(b"fake", b"evil"))
    with pytest.raises(ffmpeg_bin.FfmpegBuildError, match="FFMPEG_HASH_MISMATCH"):
        ffmpeg_bin.extract(house, tmp_path / "dist")
    assert not list((tmp_path / "dist").glob("ffmpeg-*"))


def test_the_lock_file_matches_the_tracked_notices_and_the_runtime_hash():
    root = Path(__file__).resolve().parents[2]
    lock = json.loads((root / "frontend" / "src-tauri" / "sidecar.json").read_text(encoding="utf-8"))["ffmpeg"]
    assert lock["binary"] == ffmpeg_bin.BINARY and lock["wheel"] == ffmpeg_bin.WHEEL
    assert lock["wheel_sha256"] == ffmpeg_bin.WHEEL_SHA256 and lock["sha256"] == ffmpeg_bin.EXE_SHA256
    for name, source in ffmpeg_bin.NOTICES.items():
        assert lock["notices"][name] == hashlib.sha256(source.read_bytes()).hexdigest()
    from app import bilibili_video
    assert bilibili_video.FFMPEG_SHA256 == ffmpeg_bin.EXE_SHA256 and bilibili_video.FFMPEG_SIZE == ffmpeg_bin.EXE_BYTES
    tauri = json.loads((root / "frontend" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
    assert "binaries/ffmpeg" in tauri["bundle"]["externalBin"]
    assert set(tauri["bundle"]["resources"].values()) == set(lock["notices"])
