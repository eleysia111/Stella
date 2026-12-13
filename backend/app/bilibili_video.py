"""D28 (K58): the pieces under "she watches a video" that are not the Bilibili client itself.

- ``parse_sidx`` / ``segments_for``: read a DASH stream's ``sidx`` box with ``struct`` (no new
  dependency, §3.4) and map the wanted moments to byte ranges;
- ``pick_streams``: the lowest video tier (AVC first) and the lowest audio tier from ``playurl``;
- ``parse_danmaku``: the danmaku XML is outside input — no DOCTYPE / ENTITY, at most 2 MB (§3.6);
- ``VideoTemp``: the only place a downloaded byte is written, ``%TEMP%\\stella-video-*``, deleted
  when done; ``cleanup_stale`` removes what a crash left behind, and nothing else (§3.9);
- ``Ffmpeg``: the bundled ffmpeg, found at a fixed place and checked by SHA256 (§7); every input
  is ``-protocol_whitelist file -f mp4 -i <our own file>`` (§10.1); no console window, and the
  whole process tree dies on timeout or when the sidecar exits.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger("stella_desktop_api")

TEMP_PREFIX = "stella-video-"
DANMAKU_MAX_BYTES = 2 * 1024 * 1024
STORYBOARD_MAX_BYTES = 12 * 1024 * 1024
CHUNK_BYTES = 2 * 1024 * 1024
CDN_SUFFIXES = (".bilivideo.com", ".bilivideo.cn")
# imageio-ffmpeg 0.8.2 ships ffmpeg 9.0.2 (gyan.dev essentials build, GPLv3; D28 §7, user-accepted).
FFMPEG_NAME = "ffmpeg.exe"
FFMPEG_SHA256 = "3256173f3f8bffd7df12227c68adf68025edb1832273a9530688a7bb1ed8edec"
FFMPEG_SIZE = 105_423_872
_DANGEROUS_XML = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


# ---- sidx ---------------------------------------------------------------------------------
class IndexError_(ValueError):
    """The stream's index cannot be read; the caller downloads from the start instead (§3.4)."""


@dataclass(frozen=True)
class Segment:
    start: float      # seconds
    duration: float   # seconds
    first: int        # byte offset in the stream file
    last: int         # inclusive


def parse_sidx(data: bytes, index_start: int) -> list[Segment]:
    """``data`` holds the stream file from byte 0 at least to the end of the ``sidx`` box, which
    starts at ``index_start``. ISO/IEC 14496-12 §8.16.3; version 0 and 1."""
    try:
        size, kind = struct.unpack_from(">I4s", data, index_start)
        if kind != b"sidx" or size < 32 or index_start + size > len(data):
            raise IndexError_("not_sidx")
        version = data[index_start + 8]
        offset = index_start + 12 + 4            # header, version+flags, reference_ID
        (timescale,) = struct.unpack_from(">I", data, offset)
        offset += 4
        if version == 0:
            earliest, first_offset = struct.unpack_from(">II", data, offset)
            offset += 8
        elif version == 1:
            earliest, first_offset = struct.unpack_from(">QQ", data, offset)
            offset += 16
        else:
            raise IndexError_("bad_version")
        offset += 2                               # reserved
        (count,) = struct.unpack_from(">H", data, offset)
        offset += 2
        if timescale == 0 or count == 0 or offset + 12 * count > index_start + size:
            raise IndexError_("bad_fields")
        segments: list[Segment] = []
        position = index_start + size + first_offset
        clock = earliest
        for _ in range(count):
            word, duration, _sap = struct.unpack_from(">III", data, offset)
            offset += 12
            if word >> 31:                        # a reference to another sidx: not a media segment
                raise IndexError_("bad_reference")
            length = word & 0x7FFFFFFF
            if length == 0:
                raise IndexError_("bad_fields")
            segments.append(Segment(clock / timescale, duration / timescale, position, position + length - 1))
            position += length
            clock += duration
        return segments
    except struct.error:
        raise IndexError_("bad_fields") from None


def wanted_moments(duration: float, count: int) -> list[float]:
    """Evenly spread, the middle of each slice (§3.3)."""
    if duration <= 0 or count <= 0:
        return []
    return [duration * (index + 0.5) / count for index in range(count)]


def segments_for(segments: list[Segment], moments: Iterable[float]) -> list[Segment]:
    """The distinct segments that hold the moments, in order (a moment before the first segment
    starts belongs to the first, one after the last to the last)."""
    chosen: list[Segment] = []
    for moment in moments:
        hit = next((segment for segment in segments if segment.start <= moment < segment.start + segment.duration),
                   segments[0] if segments and moment < segments[0].start else segments[-1] if segments else None)
        if hit is not None and hit not in chosen:
            chosen.append(hit)
    return chosen


@dataclass(frozen=True)
class Downloaded:
    files: list[tuple[float, Path]]   # (seconds where the file starts, our file: init + media)
    contiguous: bool                  # True: the index fallback, one file from the start
    covered: float                    # seconds covered (contiguous) or the stream length (indexed)
    bytes: int


def _window_ended(session: Any, exc: Exception) -> bool:
    """A request timed out, or the session's deadline passed (``BUSY``), and nobody cancelled."""
    cancelled = getattr(session, "cancelled", None)
    if cancelled is not None and cancelled.is_set():
        return False
    return getattr(exc, "status", None) == "timeout" or getattr(exc, "reason_code", None) == "BUSY"


def download_for_moments(session: Any, stream: Stream, moments: list[float], folder: Path,
                         max_bytes: int | None = None) -> Downloaded:
    """§3.4: only the segments holding the moments, each request at most 2 MB, at most
    ``max_bytes`` in all (§11.7 ``max_download_mb``; 12 MB when not given). The index cannot be
    read → from the start, up to ``max_bytes``, and ``video_index_fallback``."""
    limit = STORYBOARD_MAX_BYTES if max_bytes is None else max_bytes
    from app.bilibili import FetchFailed, Unavailable
    url = stream.urls[0]
    try:
        if stream.init is None or stream.index is None or stream.index[0] != stream.init[1] + 1                 or stream.index[1] >= CHUNK_BYTES:
            raise IndexError_("no_index")
        head = session.media("video_index", url, (0, stream.index[1]), CHUNK_BYTES)
        segments = parse_sidx(head, stream.index[0])
    except IndexError_ as reason:
        kind = "no_index" if str(reason) == "no_index" else "bad_index"
        logger.info("video_index_fallback reason=%s", kind, extra={"reason": kind})
        return _download_from_start(session, url, folder, limit, stream.bandwidth)
    init = head[:stream.init[1] + 1]
    files, total = [], len(head)
    for number, segment in enumerate(segments_for(segments, moments)):
        last = min(segment.last, segment.first + CHUNK_BYTES - 1)   # the first frame is near the start
        if total + (last - segment.first + 1) > limit:
            break
        try:
            body = session.media("video_segment", url, (segment.first, last), CHUNK_BYTES)
        except (FetchFailed, Unavailable) as exc:
            if files and _window_ended(session, exc):
                break                                  # §11.1: the fetch window ended; use what we have
            raise
        total += len(body)
        path = folder / f"segment-{number:02d}.mp4"
        path.write_bytes(init + body)
        files.append((segment.start, path))
    if not files:
        raise FetchFailed("too_large")
    length = segments[-1].start + segments[-1].duration
    return Downloaded(files, False, length, total)


def _download_from_start(session: Any, url: str, folder: Path, limit: int = STORYBOARD_MAX_BYTES,
                         bandwidth: int = 0) -> Downloaded:
    """``covered`` is 0 (all of it) when the stream ended inside the limit; cut off at the limit,
    it is estimated from the stream's bandwidth so frames past it are not tried (§11.4)."""
    from app.bilibili import FetchFailed, Unavailable
    path = folder / "stream.mp4"
    total, ended = 0, False
    with path.open("wb") as handle:
        while total < limit:
            last = min(total + CHUNK_BYTES, limit) - 1
            try:
                body = session.media("video_segment", url, (total, last), CHUNK_BYTES)
            except (FetchFailed, Unavailable) as exc:
                if total and _window_ended(session, exc):
                    break                              # §11.1: the fetch window ended; use what we have
                raise
            handle.write(body)
            total += len(body)
            if len(body) < last - (total - len(body)) + 1:
                ended = True                           # the end of the stream
                break
    covered = 0.0 if ended or bandwidth <= 0 else total * 8 / bandwidth
    return Downloaded([(0.0, path)], True, covered, total)


# ---- playurl --------------------------------------------------------------------------------
def _first(row: dict, *names: str) -> Any:
    for name in names:
        if name in row:
            return row[name]
    return None


def _range(text: Any) -> tuple[int, int] | None:
    match = re.fullmatch(r"(\d+)-(\d+)", str(text or ""))
    if not match:
        return None
    first, last = int(match.group(1)), int(match.group(2))
    return (first, last) if first <= last else None


@dataclass(frozen=True)
class Stream:
    urls: tuple[str, ...]
    codecid: int
    bandwidth: int            # bits per second
    init: tuple[int, int] | None
    index: tuple[int, int] | None
    quality: int = 0          # Bilibili's quality id (16 = 360p, 32 = 480p, 64 = 720p)


def _stream(row: dict) -> Stream | None:
    urls = [_first(row, "baseUrl", "base_url")]
    urls += list(_first(row, "backupUrl", "backup_url") or [])
    urls = tuple(str(url) for url in urls if isinstance(url, str) and url.startswith("https://"))
    if not urls:
        return None
    base = _first(row, "SegmentBase", "segment_base") or {}
    return Stream(urls, int(row.get("codecid") or 0), int(row.get("bandwidth") or 0),
                  _range(_first(base, "Initialization", "initialization")),
                  _range(_first(base, "indexRange", "index_range")), int(row.get("id") or 0))


QUALITY_IDS = {360: 16, 480: 32, 720: 64}
QUALITY_HEIGHTS = {quality: height for height, quality in QUALITY_IDS.items()}


def quality_id(max_height: int) -> int:
    return QUALITY_IDS.get(max_height, 16)


def pick_streams(data: Any, max_height: int = 360) -> tuple[Stream | None, Stream | None]:
    """§3.2 / §4.2 / §11.7: video at the highest tier not above ``max_height`` (the lowest tier
    when none is), AVC (7) before HEVC (12); audio at the lowest tier."""
    dash = (data or {}).get("dash") if isinstance(data, dict) else None
    if not isinstance(dash, dict):
        return None, None
    videos = [row for row in dash.get("video") or [] if isinstance(row, dict)]
    videos = [row for row in videos if row.get("codecid") in (7, 12)]
    video = None
    if videos:
        tiers = {int(row.get("id") or 0) for row in videos}
        allowed = [tier for tier in tiers if tier <= quality_id(max_height)]
        chosen = max(allowed) if allowed else min(tiers)
        tier = [row for row in videos if int(row.get("id") or 0) == chosen]
        tier.sort(key=lambda row: (row.get("codecid") != 7, int(row.get("bandwidth") or 0)))
        video = next((found for found in map(_stream, tier) if found), None)
    audios = [row for row in dash.get("audio") or [] if isinstance(row, dict)]
    audios.sort(key=lambda row: int(row.get("bandwidth") or 0) or int(row.get("id") or 0))
    audio = next((found for found in map(_stream, audios) if found), None)
    return video, audio


def is_cdn_host(host: str) -> bool:
    host = host.casefold()
    return any(host.endswith(suffix) and len(host) > len(suffix) for suffix in CDN_SUFFIXES)


# ---- danmaku --------------------------------------------------------------------------------
def parse_danmaku(body: bytes) -> list[tuple[float, str]]:
    """§3.6: ``[(seconds, text)]``; anything unsafe or broken is "no danmaku" (``[]``)."""
    if not body or len(body) > DANMAKU_MAX_BYTES or _DANGEROUS_XML.search(body):
        return []
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return []
    found = []
    for item in root.iter("d"):
        try:
            seconds = float(str(item.get("p") or "").split(",", 1)[0])
        except ValueError:
            continue
        text = (item.text or "").strip()
        if text and math.isfinite(seconds) and seconds >= 0:
            found.append((seconds, text[:100]))
    return found


# ---- temporary files ---------------------------------------------------------------------
def _temp_root() -> Path:
    return Path(tempfile.gettempdir())


class VideoTemp:
    """``with VideoTemp() as folder:`` — a fresh ``stella-video-<random>`` folder, removed on exit."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or _temp_root()
        self.path: Path | None = None

    def __enter__(self) -> Path:
        # The owner's process id is in the name, so the startup cleanup never takes a folder that
        # a running process is still using.
        self.path = self.root / f"{TEMP_PREFIX}{os.getpid()}-{secrets.token_hex(8)}"
        self.path.mkdir(mode=0o700)
        return self.path

    def __exit__(self, *_exc) -> None:
        if self.path is not None:
            shutil.rmtree(self.path, ignore_errors=True)

    def owns(self, path: Path) -> bool:
        return self.path is not None and path.parent == self.path


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    except OSError:
        return True


def _alive(pid: int) -> bool:
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5                # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _owner(name: str) -> int | None:
    match = re.fullmatch(re.escape(TEMP_PREFIX) + r"(\d{1,10})-[0-9a-f]{16}", name)
    return int(match.group(1)) if match else None


def cleanup_stale(root: Path | None = None) -> int:
    """§3.9: at startup, remove ``stella-video-*`` folders left by a crash. Only that prefix, only
    real folders (a link or junction is skipped, never followed), never one whose owning process
    is still running. Returns how many could not be removed."""
    root = root or _temp_root()
    failed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(TEMP_PREFIX) or _is_link(entry):
            continue
        owner = _owner(entry.name)
        if owner is not None and _alive(owner):
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if entry.exists():
            failed += 1
    if failed:
        logger.warning("video_temp_cleanup_failed count=%s", failed, extra={"count": failed})
    return failed


# ---- ffmpeg ---------------------------------------------------------------------------------
class FfmpegMissing(RuntimeError):
    """No ffmpeg we trust (missing, or the SHA256 does not match): the caller takes route C."""


class FfmpegFailed(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason        # "exit" | "timeout"


_verified: dict[tuple[str, int, int], bool] = {}
_verify_lock = threading.Lock()


def _trusted(path: Path) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size != FFMPEG_SIZE:
        return False
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    with _verify_lock:
        if key not in _verified:
            digest = hashlib.sha256()
            try:
                with path.open("rb") as handle:
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(block)
            except OSError:
                return False
            _verified[key] = digest.hexdigest() == FFMPEG_SHA256
        return _verified[key]


def candidates() -> list[Path]:
    """Fixed places only — never ``PATH``, never ``IMAGEIO_FFMPEG_EXE``. The packaged sidecar looks
    only beside itself (Tauri installs the ``externalBin`` there as ``ffmpeg.exe``, §7); only a
    development run (not frozen) uses the pinned imageio-ffmpeg wheel in the venv."""
    if getattr(sys, "frozen", False):
        return [Path(sys.executable).resolve().parent / FFMPEG_NAME]
    try:
        import imageio_ffmpeg
    except ImportError:
        return []
    return [Path(imageio_ffmpeg.__file__).resolve().parent / "binaries" / "ffmpeg-win-x86_64-v9.0.2.exe"]


def locate() -> Path | None:
    return next((path for path in candidates() if _trusted(path)), None)


def input_args(path: Path, folder: Path) -> list[str]:
    """§10.1: one input, read as MP4 from our own file only."""
    path = Path(path)
    if not path.is_absolute() or path.parent != folder or not folder.name.startswith(TEMP_PREFIX):
        raise ValueError("ffmpeg input outside the video folder")
    text = str(path)
    if text.startswith("-"):
        raise ValueError("ffmpeg input looks like an option")
    return ["-protocol_whitelist", "file", "-f", "mp4", "-i", text]


INPUT_FORMATS = ("mp4", "lavfi")


def check_command(arguments: list[str]) -> None:
    """Every ``-i`` must come right after ``-protocol_whitelist file -f mp4`` (§10.1); the video
    input test's fixed colour filters use ``lavfi`` (no external input)."""
    for index, value in enumerate(arguments):
        if value == "-i":
            if index < 4 or arguments[index - 4:index - 2] != ["-protocol_whitelist", "file"] \
                    or arguments[index - 2] != "-f" or arguments[index - 1] not in INPUT_FORMATS:
                raise ValueError("ffmpeg input without protocol whitelist and format")
            if arguments[index - 1] == "lavfi" and (index + 1 >= len(arguments) or not re.fullmatch(
                    r"color=c=0x[0-9a-f]{6}:s=320x240:r=10:d=1", arguments[index + 1])):
                raise ValueError("invalid colour source")


CREATE_NO_WINDOW = 0x08000000


class _Job:
    """A Windows job object with KILL_ON_JOB_CLOSE: when the sidecar dies, so does every ffmpeg."""

    def __init__(self) -> None:
        self.handle = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)

            class Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class Counters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint64) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class Extended(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", Counters),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            handle = kernel.CreateJobObjectW(None, None)
            info = Extended()
            info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if handle and kernel.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                self.handle, self._kernel = handle, kernel
        except (OSError, AttributeError):
            self.handle = None

    def assign(self, process: subprocess.Popen) -> None:
        if self.handle is not None:
            self._kernel.AssignProcessToJobObject(self.handle, int(process._handle))  # noqa: SLF001


_job: _Job | None = None
_job_lock = threading.Lock()


def _the_job() -> _Job:
    global _job
    with _job_lock:
        if _job is None:
            _job = _Job()
        return _job


def kill_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True,
                       creationflags=CREATE_NO_WINDOW, check=False)
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


class Ffmpeg:
    def __init__(self, executable: Path | None = None) -> None:
        found = executable or locate()
        if found is None:
            raise FfmpegMissing("decoder_missing")
        self.executable = Path(found)

    def run(self, arguments: list[str], *, timeout: float) -> bytes:
        """Run once; stdout back. ``FfmpegFailed("timeout"|"exit")`` otherwise."""
        check_command(arguments)
        command = [str(self.executable), "-hide_banner", "-nostdin", "-loglevel", "error", *arguments]
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE,
                                   creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        _the_job().assign(process)
        try:
            output, _errors = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(process)
            raise FfmpegFailed("timeout") from None
        if process.returncode != 0:
            raise FfmpegFailed("exit")
        return output


__all__ = ["CHUNK_BYTES", "DANMAKU_MAX_BYTES", "Downloaded", "download_for_moments", "Ffmpeg", "FfmpegFailed", "FfmpegMissing", "IndexError_",
           "STORYBOARD_MAX_BYTES", "Segment", "Stream", "TEMP_PREFIX", "VideoTemp", "check_command",
           "cleanup_stale", "input_args", "is_cdn_host", "kill_tree", "locate", "parse_danmaku", "parse_sidx",
           "pick_streams", "segments_for", "wanted_moments"]


# ---- K59: frames, storyboard, videoshot fallback, danmaku summary ---------------------------
FRAME_WIDTH = 256
STORYBOARD_COLUMNS = 4
FRAME_SECONDS = 15.0          # one frame may take this long to decode
NATIVE_MAX_BYTES = 20 * 1024 * 1024
NATIVE_MAX_SECONDS = 300
REENCODE_SECONDS = 60.0
DANMAKU_SUMMARY_CHARS = 400


def frame_plan(duration: float, max_minutes: int = 10, frame_count: int = 0) -> tuple[list[float], bool]:
    """§3.3 / §11.7: only the first ``max_minutes`` (``True``: she only saw the beginning);
    ``frame_count`` 0 → 8 frames for ≤ 5 minutes watched, else 12."""
    window = min(duration, max_minutes * 60.0)
    count = frame_count or (8 if window <= 300 else 12)
    return wanted_moments(window, count), duration > window


def duration_band(duration: float) -> str:
    return "under_5min" if duration <= 300 else "5_to_30min" if duration <= 1800 else "over_30min"


def _clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}" if whole >= 3600 else f"{whole // 60:02d}:{whole % 60:02d}"


def extract_frames(ffmpeg: "Ffmpeg", downloaded: Downloaded, moments: list[float], folder: Path,
                   *, deadline: float) -> list[tuple[float, bytes]]:
    """One PNG (256 px wide) per moment that a downloaded file covers; a moment that does not
    decode is skipped. ``deadline`` is a ``time.monotonic()`` value."""
    import time
    frames: list[tuple[float, bytes]] = []
    for moment in moments:
        if downloaded.contiguous:
            if downloaded.covered and moment > downloaded.covered:
                continue
            start, path = downloaded.files[0]
        else:
            starts = [item for item in downloaded.files if item[0] <= moment] or downloaded.files[:1]
            start, path = starts[-1]
        left = deadline - time.monotonic()
        if left <= 1:
            break
        offset = max(0.0, moment - start)
        try:
            png = ffmpeg.run(["-ss", f"{offset:.3f}", *input_args(path, folder), "-frames:v", "1",
                              "-vf", f"scale={FRAME_WIDTH}:-2", "-f", "image2pipe", "-c:v", "png", "-"],
                             timeout=min(FRAME_SECONDS, left))
        except FfmpegFailed:
            continue
        if png.startswith(b"\x89PNG"):
            frames.append((moment, png))
    return frames


def _label(image, text: str):
    from PIL import ImageDraw
    draw = ImageDraw.Draw(image)
    box = draw.textbbox((0, 0), text)
    draw.rectangle((0, 0, box[2] + 6, box[3] + 4), fill=(0, 0, 0))
    draw.text((3, 1), text, fill=(255, 255, 255))
    return image


def storyboard(frames: list[tuple[float, Any]]) -> bytes:
    """§3.5: one JPEG grid, 4 columns, 256 px cells, ``mm:ss`` in the top-left corner of each.
    ``frames`` are ``(seconds, PNG bytes or a PIL image)``."""
    import io
    from PIL import Image
    images = []
    for seconds, frame in frames:
        image = Image.open(io.BytesIO(frame)) if isinstance(frame, (bytes, bytearray)) else frame
        image = image.convert("RGB")
        if image.width != FRAME_WIDTH:
            image = image.resize((FRAME_WIDTH, max(1, round(image.height * FRAME_WIDTH / image.width))))
        images.append(_label(image, _clock(seconds)))
    if not images:
        raise ValueError("no frames")
    height = max(image.height for image in images)
    rows = -(-len(images) // STORYBOARD_COLUMNS)
    columns = min(STORYBOARD_COLUMNS, len(images))
    sheet = Image.new("RGB", (columns * FRAME_WIDTH, rows * height), (0, 0, 0))
    for number, image in enumerate(images):
        sheet.paste(image, (number % STORYBOARD_COLUMNS * FRAME_WIDTH, number // STORYBOARD_COLUMNS * height))
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=80)
    return out.getvalue()


def videoshot_tiles(shot: dict, moments: list[float]) -> list[tuple[float, int, tuple[int, int, int, int]]]:
    """C fallback (§7): for each moment the nearest preview tile: ``(seconds, sheet number, box)``."""
    try:
        index = [float(value) for value in shot.get("index") or []]
        across, down = int(shot["img_x_len"]), int(shot["img_y_len"])
        width, height = int(shot["img_x_size"]), int(shot["img_y_size"])
    except (KeyError, TypeError, ValueError):
        return []
    sheets = len(shot.get("image") or [])
    per_sheet = across * down
    if not index or not sheets or per_sheet <= 0 or width <= 0 or height <= 0:
        return []
    tiles, used = [], set()
    for moment in moments:
        number = min(range(len(index)), key=lambda item: abs(index[item] - moment))
        if number in used or number // per_sheet >= sheets:
            continue
        used.add(number)
        place = number % per_sheet
        left, top = place % across * width, place // across * height
        tiles.append((index[number], number // per_sheet, (left, top, left + width, top + height)))
    return tiles


def crop_tiles(sheets: dict[int, bytes], tiles) -> list[tuple[float, Any]]:
    import io
    from PIL import Image
    opened, frames = {}, []
    for seconds, sheet, box in tiles:
        if sheet not in sheets:
            continue
        try:
            image = opened.get(sheet) or Image.open(io.BytesIO(sheets[sheet]))
            image.load()
        except Exception:
            continue
        opened[sheet] = image
        if box[2] <= image.width and box[3] <= image.height:
            frames.append((seconds, image.crop(box)))
    return frames


def danmaku_summary(items: list[tuple[float, str]], limit: int = DANMAKU_SUMMARY_CHARS) -> str:
    """§3.6: the 3 busiest 15-second stretches (3 samples each) and the 8 most repeated phrases."""
    if not items:
        return ""
    buckets: dict[int, list[str]] = {}
    for seconds, text in items:
        buckets.setdefault(int(seconds // 15), []).append(" ".join(text.split()))
    busiest = sorted(buckets, key=lambda key: (-len(buckets[key]), key))[:3]
    counts: dict[str, int] = {}
    for _seconds, text in items:
        phrase = " ".join(text.split())[:20]
        if phrase:
            counts[phrase] = counts.get(phrase, 0) + 1
    lines = []
    for key in sorted(busiest):
        samples = [sample[:18] for sample in dict.fromkeys(buckets[key])][:3]
        lines.append(f"{_clock(key * 15)} 附近弹幕最多：" + " / ".join(samples))
    common = [phrase for phrase, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])) if count > 1][:8]
    if common:
        lines.append("刷得最多：" + "、".join(phrase[:15] for phrase in common))
    return "\n".join(lines)[:limit]


# ---- K59: native video (§4.2) ----------------------------------------------------------------
class TooLarge(Exception):
    pass


def estimated_bytes(video: Stream | None, audio: Stream | None, duration: float) -> int:
    rate = (video.bandwidth if video else 0) + (audio.bandwidth if audio else 0)
    return int(rate * max(0.0, duration) / 8)


def download_whole(session: Any, stream: Stream, path: Path, *, label: str, budget: list[int]) -> int:
    """The whole stream in ≤ 2 MB ranges; ``budget[0]`` is what is left of the 20 MB (shared by
    video and audio). Over it → ``TooLarge``."""
    url, total = stream.urls[0], 0
    with path.open("wb") as handle:
        while True:
            if budget[0] <= 0:
                raise TooLarge()
            size = min(CHUNK_BYTES, budget[0])
            body = session.media(label, url, (total, total + size - 1), size)
            if len(body) > budget[0]:
                raise TooLarge()
            handle.write(body)
            total += len(body)
            budget[0] -= len(body)
            length = getattr(session, "media_total", None)
            if length == total or (length is None and len(body) < size):
                return total
            if not body:
                from app.bilibili import FetchFailed
                raise FetchFailed("invalid_response")


def mux(ffmpeg: "Ffmpeg", video: Path, audio: Path | None, folder: Path, *, copy: bool, timeout: float) -> Path:
    """§4.2 step 3: one MP4, ``-c copy`` first; ``copy=False`` re-encodes (x264 crf 30, ≤ 360p, AAC 64k)."""
    out = folder / ("native.mp4" if copy else "native-reencoded.mp4")
    arguments = [*input_args(video, folder)]
    if audio is not None:
        arguments += input_args(audio, folder)
    arguments += ["-map", "0:v:0"] + (["-map", "1:a:0"] if audio is not None else [])
    if copy:
        arguments += ["-c", "copy"]
    else:
        arguments += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-vf", "scale=-2:'min(360,ih)'",
                      "-c:a", "aac", "-b:a", "64k"]
    arguments += ["-movflags", "+faststart", "-f", "mp4", "-y", str(out)]
    ffmpeg.run(arguments, timeout=timeout)
    if not out.is_file() or out.stat().st_size == 0:
        raise FfmpegFailed("exit")
    return out


# ---- K59: the video input test's clip (§4.2 step 1) -----------------------------------------
TEST_COLORS = {"红": (220, 30, 30), "绿": (30, 170, 60), "蓝": (30, 60, 220), "黄": (240, 210, 30)}


def color_clip(ffmpeg: "Ffmpeg", colors: list[str], folder: Path, *, timeout: float = 30.0) -> Path:
    """3 s, 320 × 240, 10 fps, H.264, no audio; one second per colour. Three fixed local lavfi
    colour sources are concatenated (§10.1)."""
    out = folder / "colors.mp4"
    if not folder.is_absolute() or not folder.name.startswith(TEMP_PREFIX):
        raise ValueError("ffmpeg input outside the video folder")
    arguments = []
    for name in colors:
        red, green, blue = TEST_COLORS[name]
        arguments += ["-protocol_whitelist", "file", "-f", "lavfi", "-i",
                      f"color=c=0x{red:02x}{green:02x}{blue:02x}:s=320x240:r=10:d=1"]
    ffmpeg.run([*arguments, "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[out]", "-map", "[out]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-an",
                "-f", "mp4", "-y", str(out)], timeout=timeout)
    return out


__all__ += ["NATIVE_MAX_BYTES", "NATIVE_MAX_SECONDS", "TEST_COLORS", "TooLarge", "color_clip", "crop_tiles",
            "danmaku_summary", "download_whole", "duration_band", "estimated_bytes", "extract_frames",
            "frame_plan", "mux", "storyboard", "videoshot_tiles"]
