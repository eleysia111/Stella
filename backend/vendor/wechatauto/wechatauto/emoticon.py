# -*- coding: utf-8 -*-
"""微信本地自定义表情缓存的隔离只读解码器。

微信 4.x 的 ``Emoticon`` 缓存与普通图片 ``.dat`` 使用不同的加密路径。
本模块只处理调用方已经定位好的单个缓存文件：seed 和 wxid 必须显式传入，
不扫描进程内存、不读取配置、不保存 seed，也不把解码结果写到磁盘。缓存文件名
只作为 ``resource_id`` 元数据保留，不假设它等于解密后字节的 MD5。

社区实现记录的本地缓存格式为：

``MD5(seed + wxid + "EMOTICON")`` 作为 AES-128-CBC 的 key 和 IV，PKCS#7
填充。静态表情解密后是图片字节；``wxgf`` 是带 HEVC 裸流的动画容器，默认
只转码并返回首帧 PNG。完整动画导出不属于这个窄 API 的职责。
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Tuple

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


_SEED_RE = re.compile(r"^[0-9]{5,20}$")
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_GIF = (b"GIF87a", b"GIF89a")
_WEBP = b"RIFF"
_WXGF = b"wxgf"
_START_CODES = (b"\x00\x00\x00\x01", b"\x00\x00\x01")
_HEX32_RE = re.compile(rb"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])")
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_MAX_MESSAGE_FIELD_BYTES = 1024 * 1024
_MAX_MESSAGE_EXPANSION_BYTES = 256 * 1024


class EmoticonDecodeError(ValueError):
    """缓存不是可验证的本地表情资源，或资源超过安全边界。"""


@dataclass(frozen=True)
class EmoticonDecodeResult:
    """内存中的解码结果。

    ``resource_id`` 是调用方提供的缓存名/消息指纹，保留它但不把它当作
    明文字节 MD5。``data`` 对静态表情是原图，对 ``wxgf`` 是经过完整性校验的
    首帧 PNG；``animated`` 表示源容器是动画资源。
    """

    data: bytes
    mime: str
    kind: str
    resource_id: Optional[str]
    plaintext_md5: str
    frame_count: int
    animated: bool

    @property
    def size(self) -> int:
        """返回结果字节数。"""
        return len(self.data)


@dataclass(frozen=True)
class EmoticonResource:
    """调用方明确关联到的缓存文件，不包含解码内容。"""

    path: Path
    resource_id: str
    variant: str


_RESOURCE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def locate_emoticon_resource(
        roots: Iterable[os.PathLike[str] | str], resource_id: str,
        variant: str = "any") -> Optional[EmoticonResource]:
    """在调用方提供的缓存根目录下定位一个精确表情资源。

    ``roots`` 必须是已知的 ``Emoticon`` 或 ``business/emoticon`` 子目录；函数
    只检查有限的官方布局（``<id[:2]>/<id>``、``<id>`` 和 ``<id>.thumb``），
    不递归搜索、不从消息正文推导 ID，也不把普通图片目录当作候选。
    ``variant`` 可为 ``full``、``thumb`` 或 ``any``。
    """
    if not isinstance(resource_id, str):
        return None
    resource_id = resource_id.strip().casefold()
    if not _RESOURCE_ID_RE.fullmatch(resource_id):
        return None
    if variant not in ("full", "thumb", "any"):
        raise ValueError("variant must be full, thumb, or any")
    names = []
    if variant in ("full", "any"):
        names.append((resource_id, "full"))
    if variant in ("thumb", "any"):
        names.append((resource_id + ".thumb", "thumb"))
    for root_value in roots:
        try:
            root = Path(root_value)
            root_resolved = root.resolve()
        except TypeError:
            continue
        for name, resolved_variant in names:
            for candidate in (root / resource_id[:2] / name, root / name):
                try:
                    resolved = candidate.resolve()
                    if not candidate.is_file():
                        continue
                    try:
                        root_text = os.path.normcase(str(root_resolved))
                        resolved_text = os.path.normcase(str(resolved))
                        inside = os.path.commonpath((root_text, resolved_text)) == root_text
                    except ValueError:
                        inside = False
                    if inside:
                        return EmoticonResource(candidate, resource_id, resolved_variant)
                except (OSError, RuntimeError):
                    continue
    return None


def _message_field_variants(value) -> Iterable[bytes]:
    if isinstance(value, str):
        value = value.encode("utf-8", "ignore")
    if not isinstance(value, bytes) or not value or len(value) > _MAX_MESSAGE_FIELD_BYTES:
        return
    yield value
    try:
        import zstandard
    except ImportError:
        return
    start = 0
    for _ in range(4):
        offset = value.find(_ZSTD_MAGIC, start)
        if offset < 0:
            break
        start = offset + len(_ZSTD_MAGIC)
        try:
            expanded = zstandard.ZstdDecompressor().decompress(
                value[offset:], max_output_size=_MAX_MESSAGE_EXPANSION_BYTES)
        except zstandard.ZstdError:
            continue
        if expanded:
            yield expanded


def resolve_emoticon_message(
        row, roots: Iterable[os.PathLike[str] | str],
        variant: str = "any") -> Optional[EmoticonResource]:
    """从原始表情消息行中唯一关联一个本地缓存资源。

    仅接受 ``local_type`` 基础码 47/11000。候选 ID 从 content/source/
    packed_info/compress_content 的原始或有界 Zstandard 内容提取；只有恰好一个
    不同 ID 在调用方提供的表情缓存根中命中时才返回，多个命中会失败关闭。
    """
    if not isinstance(row, dict) and not hasattr(row, "get"):
        return None
    try:
        code = int(row.get("local_type") or 0)
    except (TypeError, ValueError):
        return None
    if code > 0xFFFF:
        low = code & 0xFFFFFFFF
        code = low if low in (47, 11000) else low & 0xFF
    if code not in (47, 11000):
        return None

    ids = set()
    for field in ("content", "source", "packed_info", "compress_content"):
        for blob in _message_field_variants(row.get(field)):
            ids.update(match.group(1).decode("ascii").lower()
                       for match in _HEX32_RE.finditer(blob))
    if not ids:
        return None
    roots = tuple(roots)
    matches = []
    for resource_id in sorted(ids):
        resource = locate_emoticon_resource(roots, resource_id, variant)
        if resource is not None:
            matches.append(resource)
    unique = {(item.resource_id, item.variant) for item in matches}
    return matches[0] if len(unique) == 1 else None


# 允许注入一个测试用的 HEVC 转码器，生产路径传入 None 时使用 ffmpeg。
FrameRunner = Callable[[bytes], Tuple[bytes, int]]


def derive_emoticon_key(seed: str, wxid: str) -> bytes:
    """按已验证的本地缓存规则派生 16 字节 key/IV。"""
    if not isinstance(seed, str) or not _SEED_RE.fullmatch(seed.strip()):
        raise ValueError("seed must be a 5-20 digit string")
    if not isinstance(wxid, str) or not wxid.strip() or any(
            ord(ch) < 32 for ch in wxid):
        raise ValueError("wxid must be a non-empty text identifier")
    return hashlib.md5(
        (seed.strip() + wxid + "EMOTICON").encode("utf-8")).digest()


def _mime_and_kind(data: bytes) -> Tuple[Optional[str], Optional[str]]:
    if data.startswith(_PNG):
        return "image/png", "png"
    if data.startswith(_JPEG):
        return "image/jpeg", "jpeg"
    if data.startswith(_GIF):
        return "image/gif", "gif"
    if data.startswith(_WEBP) and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None, None


def _validate_image(data: bytes) -> Tuple[str, str, int]:
    mime, kind = _mime_and_kind(data)
    if mime is None:
        raise EmoticonDecodeError("decoded resource has no supported image signature")
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            frames = int(getattr(image, "n_frames", 1))
            image.verify()
    except Exception as exc:
        raise EmoticonDecodeError("decoded image failed integrity validation") from exc
    return mime, kind, max(1, frames)


def decrypt_emoticon_resource(data: bytes, key: bytes,
                              max_bytes: int = 25 * 1024 * 1024) -> bytes:
    """用 key=IV 的 AES-CBC 解密一个本地缓存资源。"""
    if not isinstance(data, bytes) or len(data) < 32:
        raise EmoticonDecodeError("resource is too small")
    if len(data) > max_bytes:
        raise EmoticonDecodeError("resource exceeds size limit")
    if not isinstance(key, bytes) or len(key) != 16:
        raise ValueError("emoticon key must be 16 bytes")
    if len(data) % 16:
        raise EmoticonDecodeError("encrypted resource is not AES block aligned")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
    try:
        return unpadder.update(plain) + unpadder.finalize()
    except ValueError as exc:
        raise EmoticonDecodeError("resource padding is invalid") from exc


class EmoticonDecoder:
    """按显式账号身份解码单个本地表情资源。

    ``frame_runner`` 仅用于离线测试或调用方提供的受控转码器；默认实现调用
    已安装的 ffmpeg，并把 HEVC 输入/PNG 输出保留在进程内存中。
    """

    def __init__(self, wxid: str, seed: str,
                 max_resource_bytes: int = 25 * 1024 * 1024,
                 max_output_bytes: int = 25 * 1024 * 1024,
                 ffmpeg_exe: Optional[str] = None,
                 frame_runner: Optional[FrameRunner] = None):
        self.wxid = wxid
        self.seed = seed.strip() if isinstance(seed, str) else seed
        self.key = derive_emoticon_key(self.seed, wxid)
        if not (1 <= int(max_resource_bytes) <= 100 * 1024 * 1024):
            raise ValueError("max_resource_bytes is outside the safe range")
        if not (1 <= int(max_output_bytes) <= 100 * 1024 * 1024):
            raise ValueError("max_output_bytes is outside the safe range")
        self.max_resource_bytes = int(max_resource_bytes)
        self.max_output_bytes = int(max_output_bytes)
        self.ffmpeg_exe = ffmpeg_exe
        self._frame_runner = frame_runner

    def _run_ffmpeg(self, stream: bytes) -> Tuple[bytes, int]:
        exe = self.ffmpeg_exe or shutil.which("ffmpeg")
        if not exe:
            try:
                import imageio_ffmpeg
                exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception as exc:
                raise EmoticonDecodeError("ffmpeg is unavailable for wxgf") from exc
        if len(stream) > self.max_resource_bytes:
            raise EmoticonDecodeError("wxgf HEVC stream exceeds size limit")
        try:
            result = subprocess.run(
                [exe, "-nostdin", "-v", "error", "-f", "hevc", "-i", "pipe:0",
                 "-frames:v", "1", "-fs", str(self.max_output_bytes),
                 "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                input=stream, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise EmoticonDecodeError("wxgf frame extraction failed") from exc
        if result.returncode != 0 or not result.stdout:
            raise EmoticonDecodeError("wxgf did not produce a frame")
        if len(result.stdout) > self.max_output_bytes:
            raise EmoticonDecodeError("decoded frame exceeds size limit")
        _validate_image(result.stdout)
        return result.stdout, 1

    def _decode_wxgf(self, plain: bytes) -> Tuple[bytes, int]:
        stream = plain[4:]
        start = min((pos for pos in (stream.find(code) for code in _START_CODES)
                     if pos >= 0), default=-1)
        if start < 0:
            raise EmoticonDecodeError("wxgf has no HEVC Annex-B stream")
        stream = stream[start:]
        runner = self._frame_runner or self._run_ffmpeg
        frame, frames = runner(stream)
        if not isinstance(frame, bytes) or len(frame) > self.max_output_bytes:
            raise EmoticonDecodeError("frame runner returned invalid output")
        _validate_image(frame)
        return frame, max(1, int(frames))

    def decode_bytes(self, data: bytes, resource_id: Optional[str] = None,
                     allow_plaintext: bool = False) -> EmoticonDecodeResult:
        """解码单个资源，结果只在内存中返回。"""
        if not isinstance(data, bytes) or len(data) > self.max_resource_bytes:
            raise EmoticonDecodeError("resource exceeds size limit")
        plain = data
        mime, kind = _mime_and_kind(plain)
        if plain.startswith(_WXGF) and allow_plaintext:
            kind = "wxgf"
            mime = "application/x-wechat-wxgf"
        elif mime is None or not allow_plaintext:
            plain = decrypt_emoticon_resource(data, self.key, self.max_resource_bytes)
            mime, kind = _mime_and_kind(plain)
            if plain.startswith(_WXGF):
                kind = "wxgf"
                mime = "application/x-wechat-wxgf"
        if kind == "wxgf":
            frame, frames = self._decode_wxgf(plain)
            return EmoticonDecodeResult(
                data=frame, mime="image/png", kind=kind,
                resource_id=resource_id, plaintext_md5=hashlib.md5(plain).hexdigest(),
                frame_count=frames, animated=True)
        if mime is None or kind is None:
            raise EmoticonDecodeError("resource is not a supported image or wxgf")
        mime, kind, frames = _validate_image(plain)
        return EmoticonDecodeResult(
            data=plain, mime=mime, kind=kind, resource_id=resource_id,
            plaintext_md5=hashlib.md5(plain).hexdigest(), frame_count=frames,
            animated=frames > 1)

    def decode_file(self, path: os.PathLike[str] | str,
                    resource_id: Optional[str] = None,
                    allow_plaintext: bool = False) -> EmoticonDecodeResult:
        """读取并解码已定位的缓存文件，不创建输出文件。"""
        source = Path(path)
        try:
            if source.stat().st_size > self.max_resource_bytes:
                raise EmoticonDecodeError("resource exceeds size limit")
            data = source.read_bytes()
        except OSError as exc:
            raise EmoticonDecodeError("cannot read resource") from exc
        return self.decode_bytes(
            data, resource_id=resource_id or source.name,
            allow_plaintext=allow_plaintext)

    def decode_resource(self, roots: Iterable[os.PathLike[str] | str],
                        resource_id: str, variant: str = "any") -> Optional[EmoticonDecodeResult]:
        """按明确缓存布局定位并解码资源；未命中时返回 ``None``。"""
        resource = locate_emoticon_resource(roots, resource_id, variant)
        if resource is None:
            return None
        return self.decode_file(resource.path, resource_id=resource.resource_id)

    def decode_message(self, row, roots: Iterable[os.PathLike[str] | str],
                       variant: str = "any") -> Optional[EmoticonDecodeResult]:
        """关联并解码一条原始 type-47/type-11000 消息，歧义时返回 ``None``。"""
        resource = resolve_emoticon_message(row, roots, variant)
        if resource is None:
            return None
        return self.decode_file(resource.path, resource_id=resource.resource_id)


__all__ = [
    "EmoticonDecodeError",
    "EmoticonDecodeResult",
    "EmoticonDecoder",
    "EmoticonResource",
    "EmoticonResource",
    "decrypt_emoticon_resource",
    "derive_emoticon_key",
    "locate_emoticon_resource",
    "resolve_emoticon_message",
]
