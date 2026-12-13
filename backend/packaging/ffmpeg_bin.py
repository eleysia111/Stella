"""D28 §7 (K58): take ffmpeg.exe out of the locked imageio-ffmpeg wheel for the installer.

ffmpeg is NOT inside the one-file sidecar (it would be unpacked to %TEMP% on every start:
+1.7 s and 100 MB written, measured 2026-12-12). It ships as a Tauri ``externalBin`` next to
``stella-backend.exe``; its GPLv3 text and source notice ship beside it as resources.

The only source is the wheel in the wheelhouse, checked by SHA-256; the exe inside is checked
again. Nothing is downloaded.

    python backend/packaging/ffmpeg_bin.py --wheelhouse D:/stella-build/wheelhouse-wechatauto-eb502a43
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
WHEEL = "imageio_ffmpeg-0.8.2-py3-none-win_amd64.whl"
WHEEL_SHA256 = "c5d528e1daa9c17c71d7a600c31e1a0983ca739a20dd014159b2b7431b0b1ea7"
MEMBER = "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v9.0.2.exe"
EXE_SHA256 = "3256173f3f8bffd7df12227c68adf68025edb1832273a9530688a7bb1ed8edec"
EXE_BYTES = 105_423_872
TARGET_TRIPLE = "x86_64-pc-windows-msvc"
BINARY = f"ffmpeg-{TARGET_TRIPLE}.exe"          # Tauri externalBin name; installed as ffmpeg.exe
NOTICES = {"ffmpeg-COPYING.GPLv3.txt": BACKEND / "packaging" / "ffmpeg" / "COPYING.GPLv3.txt",
           "ffmpeg-SOURCE.txt": BACKEND / "packaging" / "ffmpeg" / "SOURCE.txt"}


class FfmpegBuildError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def extract(wheelhouse: Path, output: Path) -> dict:
    """Write ``BINARY`` and the two notices into ``output``; return what was written."""
    wheel = Path(wheelhouse) / WHEEL
    if not wheel.is_file():
        raise FfmpegBuildError("FFMPEG_WHEEL_MISSING")
    if _sha256_file(wheel) != WHEEL_SHA256:
        raise FfmpegBuildError("FFMPEG_WHEEL_HASH_MISMATCH")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    target = output / BINARY
    temporary = target.with_name(target.name + ".tmp")
    with zipfile.ZipFile(wheel) as archive:
        try:
            info = archive.getinfo(MEMBER)
        except KeyError:
            raise FfmpegBuildError("FFMPEG_MEMBER_MISSING") from None
        if info.file_size != EXE_BYTES:
            raise FfmpegBuildError("FFMPEG_HASH_MISMATCH")
        with archive.open(info) as source, temporary.open("wb") as destination:
            shutil.copyfileobj(source, destination, 1024 * 1024)
    if _sha256_file(temporary) != EXE_SHA256:
        temporary.unlink(missing_ok=True)
        raise FfmpegBuildError("FFMPEG_HASH_MISMATCH")
    temporary.replace(target)
    notices = {}
    for name, source in NOTICES.items():
        shutil.copyfile(source, output / name)
        notices[name] = _sha256_file(output / name)
    return {"binary": BINARY, "sha256": EXE_SHA256, "bytes": EXE_BYTES, "wheel": WHEEL,
            "wheel_sha256": WHEEL_SHA256, "notices": notices}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheelhouse", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=BACKEND / "dist" / "sidecar")
    args = parser.parse_args()
    try:
        print(json.dumps({"status": "extracted", **extract(args.wheelhouse, args.output_dir)}))
        return 0
    except (FfmpegBuildError, OSError, zipfile.BadZipFile) as exc:
        code = str(exc) if isinstance(exc, FfmpegBuildError) else type(exc).__name__
        print(json.dumps({"status": "error", "code": code}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
