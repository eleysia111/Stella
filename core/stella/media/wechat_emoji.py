"""Desktop K22a: fetch a received WeChat sticker from the CDN reference in its own message.

A WeChat custom sticker message carries everything needed to fetch the picture:
``cdnurl`` (plain), ``encrypturl`` + ``aeskey`` (encrypted copy), ``md5``, ``len``,
``width`` and ``height``. Nothing here reads WeChat's process memory or the account's
image key.

Order: local cache by ``md5`` → ``cdnurl`` → ``encrypturl`` decrypted with ``aeskey``.
Every download is a credential-free GET to an allow-listed WeChat sticker host, follows
no redirect to another origin, is capped at 20 MB (K57) and verified against ``md5``. The
whole fetch shares one 10 second budget.

Decryption follows the bridge's ``emoticon.decrypt_emoticon_resource`` shape: AES-128
with the key also used as IV (CBC), PKCS#7. ``aeskey`` is the 32-hex-digit key. An ECB
reading is tried only when CBC does not produce a picture whose md5 matches; which of
the two WeChat uses for CDN copies is confirmed by the user's real-device acceptance
(docs/spec/wechat-emoji-fetch.md).

Logs carry an 8-hex md5 prefix, byte count, timing and result only: never a URL, the
aeskey or picture bytes.

K40: every miss is logged with one fixed reason (``REASONS``), and an animated sticker
reaches the model as ONE grid of 2–4 evenly spaced frames (fully transparent frames
skipped) instead of its first frame only.

K57: WeChat sends animated stickers well over 5 MB; the limit is 20 MB, and a sticker over it
is ``too_large`` (no longer mixed into ``http_error``), with a rough size band in the diagnostic.
"""
from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request

from stella.net import build_opener
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

logger = logging.getLogger("stella.media.wechat_emoji")

# Exact host names (no suffix matching) of WeChat's sticker CDNs.
ALLOWED_HOSTS = frozenset({"vweixinf.tc.qq.com", "wxapp.tc.qq.com", "emoji.qpic.cn"})
MAX_BYTES = 20 * 1024 * 1024  # K57: was 5 MB; WeChat allows bigger animated stickers
FETCH_TIMEOUT_SECONDS = 10.0
CACHE_LIMIT_BYTES = 200 * 1024 * 1024
FRAME_EDGE = 512
GRID_CELL = 256
MAX_GRID_FRAMES = 4
MAX_REDIRECTS = 3
# K40: why a received sticker could not be read (one fixed code per miss).
REASONS = ("cdn_missing", "cdn_expired", "http_error", "aes_decrypt_failed", "wxgf_unsupported",
           "decode_failed", "timeout", "too_large")
# K57: the rough size a sticker message declared, never the exact number.
SIZE_BANDS = ("under_5mb", "5_to_20mb", "over_20mb")
_EXPIRED_STATUS = frozenset({403, 404, 410})
# When both CDN links fail, report the most telling reason, not merely the last one tried.
_REASON_RANK = {"too_large": 7, "wxgf_unsupported": 6, "aes_decrypt_failed": 5, "decode_failed": 4, "cdn_expired": 3,
                "timeout": 2, "http_error": 1, "cdn_missing": 0}
_MD5 = re.compile(r"^[0-9a-f]{32}$")
_HEX_KEY = re.compile(r"^[0-9a-fA-F]{32}$")
_PREFIX = re.compile(r"^\s*(?:[\w.@-]+:\s*\n)?")


class EmojiFetchError(Exception):
    """``reason`` is one of ``REASONS`` (K40)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class EmojiRef:
    md5: str
    cdnurl: str = ""
    encrypturl: str = ""
    aeskey: str = field(default="", repr=False)
    length: int = 0
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class EmojiPicture:
    """What the model sees: one PNG (the still sticker, or for an animated one a grid of its frames)."""
    md5: str
    mime_type: str
    animated: bool
    frames: tuple[bytes, ...] = field(repr=False)
    source: str = ""
    frame_count: int = 1  # K40: how many frames the grid shows

    def data_urls(self) -> tuple[str, ...]:
        return tuple("data:image/png;base64," + base64.b64encode(frame).decode("ascii") for frame in self.frames)


def parse_emoji_xml(text: str) -> EmojiRef | None:
    """The sticker reference in a raw ``<msg><emoji …/></msg>`` body, or None."""
    if not text:
        return None
    body = _PREFIX.sub("", text, count=1).strip()
    if body.startswith("<?xml"):
        body = body.split("?>", 1)[-1].strip()
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    node = root if root.tag == "emoji" else root.find("emoji")
    if node is None:
        return None
    md5 = str(node.get("md5") or "").strip().lower()
    if not _MD5.fullmatch(md5):
        return None

    def number(name):
        try:
            return max(0, int(node.get(name) or 0))
        except ValueError:
            return 0

    return EmojiRef(md5=md5, cdnurl=str(node.get("cdnurl") or "").strip(),
                    encrypturl=str(node.get("encrypturl") or "").strip(),
                    aeskey=str(node.get("aeskey") or "").strip(),
                    length=number("len"), width=number("width"), height=number("height"))


def allowed_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return (parts.scheme in {"http", "https"} and host in ALLOWED_HOSTS
            and not parts.username and not parts.password)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # redirects are followed by hand below
        return None


def default_http_get(url: str, *, timeout: float, max_bytes: int) -> bytes:
    """GET with no credentials; same-origin, allow-listed redirects only; capped body."""
    opener = build_opener(_NoRedirect)  # K52: no proxy; redirects by hand below
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not allowed_url(current):
            raise EmojiFetchError("http_error")
        request = urllib.request.Request(current, method="GET", headers={"User-Agent": "Stella/1.0"})
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code in {301, 302, 303, 307, 308}:
                target = urljoin(current, error.headers.get("Location", ""))
                if urlsplit(target)[:2] != urlsplit(current)[:2]:
                    raise EmojiFetchError("http_error") from None
                current = target
                continue
            # K40: the CDN no longer serves this sticker (link expired) vs any other HTTP error.
            raise EmojiFetchError("cdn_expired" if error.code in _EXPIRED_STATUS else "http_error") from None
        except urllib.error.URLError as error:
            timed_out = isinstance(error.reason, (socket.timeout, TimeoutError))
            raise EmojiFetchError("timeout" if timed_out else "http_error") from None
        except (socket.timeout, TimeoutError):
            raise EmojiFetchError("timeout") from None
        except OSError:
            raise EmojiFetchError("http_error") from None
        try:
            with response:
                declared = int(response.headers.get("Content-Length") or 0)
                if declared > max_bytes:
                    raise EmojiFetchError("too_large")
                data = response.read(max_bytes + 1)
        except (socket.timeout, TimeoutError):
            raise EmojiFetchError("timeout") from None
        except (OSError, ValueError):
            raise EmojiFetchError("http_error") from None
        if len(data) > max_bytes:
            raise EmojiFetchError("too_large")
        return data
    raise EmojiFetchError("http_error")


def _decrypt(data: bytes, aeskey: str, md5: str) -> bytes:
    if not _HEX_KEY.fullmatch(aeskey) or not data or len(data) % 16:
        raise EmojiFetchError("aes_decrypt_failed")
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        raise EmojiFetchError("aes_decrypt_failed") from None
    key = bytes.fromhex(aeskey)
    unpadded = False
    for mode in (modes.CBC(key), modes.ECB()):
        try:
            decryptor = Cipher(algorithms.AES(key), mode).decryptor()
            padded = decryptor.update(data) + decryptor.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            plain = unpadder.update(padded) + unpadder.finalize()
        except ValueError:
            continue
        unpadded = True
        if hashlib.md5(plain).hexdigest() == md5 or plain[:4] == WXGF_MAGIC:
            return plain
    # Decrypted cleanly but it is not this sticker → content problem; no clean decryption → key/mode problem.
    raise EmojiFetchError("decode_failed" if unpadded else "aes_decrypt_failed")


WXGF_MAGIC = b"wxgf"  # WeChat's own (HEVC-based) animation container; Pillow cannot read it


def _frame_indices(count: int) -> list[int]:
    """2–4 evenly spaced frame indices of an animation with ``count`` frames."""
    wanted = min(MAX_GRID_FRAMES, count)
    return sorted({round(i * (count - 1) / (wanted - 1)) for i in range(wanted)}) if wanted > 1 else [0]


def _grid(frames: list) -> bytes:
    """Frames side by side: 2 → 1×2, 3–4 → 2×2; each cell ≤ 256 px, so the grid ≤ 512 px."""
    from PIL import Image
    cells = []
    for frame in frames:
        cell = frame.copy()
        cell.thumbnail((GRID_CELL, GRID_CELL))
        cells.append(cell)
    columns = 2
    rows = 1 if len(cells) <= 2 else 2
    width = max(cell.size[0] for cell in cells)
    height = max(cell.size[1] for cell in cells)
    sheet = Image.new("RGBA", (columns * width, rows * height), (255, 255, 255, 255))
    for position, cell in enumerate(cells):
        x, y = (position % columns) * width, (position // columns) * height
        sheet.paste(cell, (x + (width - cell.size[0]) // 2, y + (height - cell.size[1]) // 2), cell)
    output = io.BytesIO()
    sheet.save(output, format="PNG")
    return output.getvalue()


def picture_from(data: bytes, md5: str, *, source: str = "") -> EmojiPicture:
    """Validate with Pillow and reduce to one PNG: the still picture (long edge ≤ 512), or for an
    animation a grid of 2–4 evenly spaced frames, fully transparent frames skipped (K40)."""
    if data[:4] == WXGF_MAGIC:
        raise EmojiFetchError("wxgf_unsupported")
    try:
        from PIL import Image
    except ImportError:
        raise EmojiFetchError("decode_failed") from None
    try:
        with Image.open(io.BytesIO(data)) as image:
            mime = Image.MIME.get(image.format or "", "")
            if mime not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
                raise EmojiFetchError("decode_failed")
            if image.size[0] * image.size[1] > 50_000_000:
                raise EmojiFetchError("decode_failed")
            count = int(getattr(image, "n_frames", 1) or 1)
            frames = []
            for index in _frame_indices(count):
                image.seek(index)
                frame = image.convert("RGBA")
                if count > 1 and frame.getchannel("A").getextrema()[1] == 0:
                    continue  # nothing visible in this frame
                frames.append(frame)
            if not frames:
                image.seek(0)
                frames = [image.convert("RGBA")]
            if len(frames) >= 2:
                encoded = _grid(frames)
            else:
                still = frames[0]
                still.thumbnail((FRAME_EDGE, FRAME_EDGE))
                output = io.BytesIO()
                still.save(output, format="PNG")
                encoded = output.getvalue()
    except EmojiFetchError:
        raise
    except Exception:
        raise EmojiFetchError("decode_failed") from None
    return EmojiPicture(md5=md5, mime_type=mime, animated=count >= 2, frames=(encoded,), source=source,
                        frame_count=len(frames))


def _worse(current: str, new: str) -> str:
    return new if _REASON_RANK.get(new, 1) >= _REASON_RANK.get(current, 1) else current


def size_band(length: int) -> str | None:
    """K57: ``under_5mb`` / ``5_to_20mb`` / ``over_20mb`` for a declared size; None when unknown."""
    if not isinstance(length, int) or length <= 0:
        return None
    if length < 5 * 1024 * 1024:
        return "under_5mb"
    return "5_to_20mb" if length <= MAX_BYTES else "over_20mb"


def log_emoji_miss(md5_prefix: str, reason: str, elapsed_ms: int = 0, *, declared_bytes: int = 0) -> None:
    """K40: the one diagnostic line for every sticker that could not be read.
    K57: ``declared_bytes`` is reported as a size band only."""
    prefix = md5_prefix if re.fullmatch(r"[0-9a-f]{0,8}", md5_prefix or "") else ""
    band = size_band(declared_bytes)
    extra = {"md5_prefix": prefix, "reason": reason, "elapsed_ms": elapsed_ms}
    if band is None:
        logger.warning("stella_emoji_fetch_failed md5_prefix=%s reason=%s elapsed_ms=%d", prefix, reason,
                       elapsed_ms, extra=extra)
        return
    logger.warning("stella_emoji_fetch_failed md5_prefix=%s reason=%s elapsed_ms=%d declared_bytes=%s", prefix,
                   reason, elapsed_ms, band, extra={**extra, "declared_bytes": band})


class EmojiFetcher:
    """Cache-first fetch of one received sticker. Thread-safe; blocking (run it in a worker)."""

    def __init__(self, cache_dir: Path | str, *, http_get: Callable[..., bytes] | None = None,
                 timeout: float = FETCH_TIMEOUT_SECONDS, cache_limit: int = CACHE_LIMIT_BYTES,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.cache_dir = Path(cache_dir)
        self.http_get = http_get or default_http_get
        self.timeout = timeout
        self.cache_limit = cache_limit
        self.clock = clock
        self._lock = threading.Lock()

    def _cached(self, md5: str) -> bytes | None:
        for path in self.cache_dir.glob(md5 + ".*"):
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if hashlib.md5(data).hexdigest() == md5:
                try:
                    os.utime(path)  # most recently used
                except OSError:
                    pass
                return data
        return None

    def _store(self, md5: str, data: bytes, mime: str) -> None:
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}.get(mime, "bin")
        with self._lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            target = self.cache_dir / f"{md5}.{ext}"
            temporary = target.with_suffix(target.suffix + ".part")
            temporary.write_bytes(data)
            os.replace(temporary, target)
            entries = sorted((path for path in self.cache_dir.iterdir() if path.is_file() and not path.name.endswith(".part")),
                             key=lambda path: path.stat().st_mtime)
            total = sum(path.stat().st_size for path in entries)
            for path in entries:
                if total <= self.cache_limit:
                    break
                if path == target:
                    continue
                total -= path.stat().st_size
                path.unlink(missing_ok=True)

    def fetch(self, ref: EmojiRef) -> EmojiPicture:
        started = self.clock()
        deadline = started + self.timeout
        prefix = ref.md5[:8]
        try:
            picture = self._fetch(ref, deadline)
        except EmojiFetchError as error:
            log_emoji_miss(prefix, error.reason, int((self.clock() - started) * 1000), declared_bytes=ref.length)
            raise
        logger.info("stella_emoji_fetch_succeeded md5_prefix=%s source=%s bytes=%d elapsed_ms=%d", prefix, picture.source,
                    sum(len(frame) for frame in picture.frames), int((self.clock() - started) * 1000),
                    extra={"md5_prefix": prefix, "source": picture.source,
                           "bytes": sum(len(frame) for frame in picture.frames),
                           "elapsed_ms": int((self.clock() - started) * 1000)})
        return picture

    def _fetch(self, ref: EmojiRef, deadline: float) -> EmojiPicture:
        if not _MD5.fullmatch(ref.md5):
            raise EmojiFetchError("cdn_missing")
        cached = self._cached(ref.md5)
        if cached is not None:
            return picture_from(cached, ref.md5, source="cache")
        if ref.length > MAX_BYTES:
            raise EmojiFetchError("too_large")  # K57: declared over the limit; nothing is requested
        candidates = [(url, encrypted) for url, encrypted in ((ref.cdnurl, False), (ref.encrypturl, True))
                      if url and (not encrypted or ref.aeskey) and allowed_url(url)]
        if not candidates:
            raise EmojiFetchError("cdn_missing")  # no usable CDN reference in the message
        reason = "cdn_missing"
        for url, encrypted in candidates:
            remaining = deadline - self.clock()
            if remaining <= 0:
                reason = _worse(reason, "timeout")
                break
            try:
                data = self.http_get(url, timeout=remaining, max_bytes=MAX_BYTES)
                if len(data) > MAX_BYTES:
                    raise EmojiFetchError("too_large")
                if encrypted:
                    data = _decrypt(data, ref.aeskey, ref.md5)
                elif data[:4] != WXGF_MAGIC and hashlib.md5(data).hexdigest() != ref.md5:
                    raise EmojiFetchError("decode_failed")
                picture = picture_from(data, ref.md5, source="encrypted" if encrypted else "cdn")
            except EmojiFetchError as error:
                reason = _worse(reason, error.reason)
                continue
            except (socket.timeout, TimeoutError):
                reason = _worse(reason, "timeout")
                continue
            except Exception:
                reason = _worse(reason, "http_error")
                continue
            self._store(ref.md5, data, picture.mime_type)
            return picture
        raise EmojiFetchError(reason)


__all__ = ["ALLOWED_HOSTS", "REASONS", "SIZE_BANDS", "size_band", "EmojiFetchError", "log_emoji_miss", "EmojiFetcher", "EmojiPicture", "EmojiRef", "allowed_url",
           "default_http_get", "parse_emoji_xml", "picture_from"]
