"""K22 step 3, plan A (user decision 2026-11-29): decode received WeChat photos locally.

The image key is derived only from ``cfgDword``, which the bridge already read from the
WeChat process while opening the message database:

    AES-128 key = MD5(str(cfgDword) + wxid)[:16]      XOR key = cfgDword & 0xFF

and is checked against a real ciphertext block before use. This module never calls the
bridge's process-memory scan (``_scan_aes_key``) and never writes ``image_keys.json``.
Photos are read from the local attachment cache only: ``_h.dat`` > ``.dat`` > the
``_t.dat`` thumbnail. ``wxgf`` (HEVC) photos are not decoded (no ffmpeg).

Failures are remembered per (conversation, local id) as ``key_missing`` / ``cache_miss``
/ ``decode_failed`` so Core can mark the attachment (D17). Logs carry reason, size tier,
byte count and timing only: never the key, a path or picture bytes.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict

logger = logging.getLogger("stella.channel.wechat_photo")
MAX_BYTES = 10 * 1024 * 1024
_REMEMBERED = 512


class _Unavailable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _picture_kind(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class PhotoResolver:
    """``media_resolver(row)`` for the wechatauto adapter: photos only, plan A keys only."""

    def __init__(self, db, *, downloader_factory=None) -> None:
        self.db = db
        self._factory = downloader_factory
        self._lock = threading.Lock()
        self._keys: tuple[str, int] | None = None
        self._keys_checked = False
        self._key_problem = ""
        self._reasons: OrderedDict[tuple[str, str], str] = OrderedDict()

    def _downloader(self):
        if self._factory is not None:
            return self._factory(self.db)
        from wechatauto.media import MediaDownloader
        return MediaDownloader(self.db)

    def _image_keys(self, downloader) -> tuple[str, int]:
        """cfgDword derivation only, checked against several local photos (K27, 2026-11-30).

        The bridge's own check reads one ``.dat``; when that one is a ``wxgf`` (HEVC) photo
        or a v1 file, a correct key is rejected. Here any of up to 12 v2 samples whose
        first AES block decrypts to an image (JPEG / PNG / GIF / WebP / wxgf) confirms it.
        Deliberately not detect_image_key / _resolve_aes_key: both fall back to scanning
        the WeChat process memory and persisting the key (plan A forbids both)."""
        with self._lock:
            if not self._keys_checked:
                self._keys_checked = True
                self._keys, self._key_problem = self._derive_and_check(downloader)
                if self._keys is None:
                    logger.warning("wechat_photo_key_unavailable reason=%s", self._key_problem,
                                   extra={"reason": self._key_problem})
            if not self._keys:
                raise _Unavailable("key_missing")
            return self._keys

    def _derive_and_check(self, downloader) -> tuple[tuple[str, int] | None, str]:
        cfg_dword = getattr(self.db, "cfg_dword", None)
        wxid = str(getattr(self.db, "wxid", "") or "")
        if not cfg_dword or not wxid:
            return None, "cfg_dword_missing"
        try:
            aes_key, xor_key = downloader.derive_image_keys(int(cfg_dword), wxid)
        except Exception:
            return None, "cfg_dword_missing"
        samples = self._samples()
        if not samples:
            return None, "no_sample"
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        for block in samples:
            decryptor = Cipher(algorithms.AES(aes_key.encode()), modes.ECB()).decryptor()
            plain = decryptor.update(block) + decryptor.finalize()
            if _picture_kind(plain) or plain.startswith(b"wxgf"):
                return (aes_key, xor_key), ""
        return None, "key_mismatch"

    def _samples(self, limit: int = 12) -> list[bytes]:
        """First AES blocks of up to ``limit`` v2 ``.dat`` files, thumbnails first."""
        import glob
        import os
        base = os.path.join(str(getattr(self.db, "account_dir", "") or ""), "msg", "attach")
        if not base or not os.path.isdir(base):
            return []
        paths = glob.glob(os.path.join(base, "*", "*", "Img", "*_t.dat")) + \
            glob.glob(os.path.join(base, "*", "*", "Img", "*.dat"))
        blocks = []
        for path in dict.fromkeys(paths):
            try:
                with open(path, "rb") as stream:
                    head = stream.read(32)
            except OSError:
                continue
            if head[:6] == b"\x07\x08\x56\x32\x08\x07" and len(head) >= 31:
                blocks.append(head[15:31])
            if len(blocks) >= limit:
                break
        return blocks

    def failure_reason(self, conversation_id: str, local_id) -> str | None:
        with self._lock:
            return self._reasons.get((str(conversation_id), str(local_id)))

    def _remember(self, conversation_id: str, local_id, reason: str) -> None:
        with self._lock:
            self._reasons[(str(conversation_id), str(local_id))] = reason
            while len(self._reasons) > _REMEMBERED:
                self._reasons.popitem(last=False)

    def __call__(self, row):
        if row.get("kind") != "image":
            return None  # stickers come from their CDN reference (K22a); files are not photos
        from wechatauto.stella_bridge import BridgeMediaPayload
        conversation = str(row.get("username") or "")
        local_id = row.get("local_id")
        started = time.monotonic()
        try:
            data, tier = self._read(conversation, row)
        except _Unavailable as unavailable:
            self._remember(conversation, local_id, unavailable.reason)
            logger.warning("wechat_photo_decode_failed reason=%s elapsed_ms=%d", unavailable.reason,
                           int((time.monotonic() - started) * 1000),
                           extra={"reason": unavailable.reason, "elapsed_ms": int((time.monotonic() - started) * 1000)})
            return None
        logger.info("wechat_photo_decode_succeeded source=%s bytes=%d elapsed_ms=%d", tier, len(data),
                    int((time.monotonic() - started) * 1000),
                    extra={"source": tier, "bytes": len(data), "elapsed_ms": int((time.monotonic() - started) * 1000)})
        return BridgeMediaPayload(kind="image", mime=_picture_kind(data) or "image/jpeg", data=data,
                                  provider="wechatauto.image")

    def _read(self, conversation: str, row) -> tuple[bytes, str]:
        downloader = self._downloader()
        md5 = downloader._img_md5(dict(row))
        if not md5 or not conversation:
            raise _Unavailable("cache_miss")
        try:
            files = downloader._image_files(conversation, md5)
        except OSError:
            files = {}
        picked = downloader._pick_full(files, (files.get("mid") or (0, 0))[1]) if files else None
        if picked is not None:
            (path, size), suffix = picked
            tier = "original" if suffix == "_h" else "mid"
        elif "thumb" in files:
            # The user decided a thumbnail is better than nothing for the model.
            (path, size), tier = files["thumb"], "thumb"
        else:
            raise _Unavailable("cache_miss")
        if size > MAX_BYTES:
            raise _Unavailable("decode_failed")
        aes_key, xor_key = self._image_keys(downloader)
        try:
            data = downloader.decrypt_image(path, aes_key, xor_key)
        except Exception:
            raise _Unavailable("decode_failed") from None
        if data.startswith(b"wxgf") or _picture_kind(data) is None:
            raise _Unavailable("decode_failed")  # HEVC needs ffmpeg, which the sidecar does not ship
        if len(data) > MAX_BYTES or not downloader._image_complete(data):
            raise _Unavailable("decode_failed")
        return data, tier


__all__ = ["MAX_BYTES", "PhotoResolver"]
