"""N12 §2 生图供应商：OpenAI 兼容 images/generations 与 images/edits 的有界调用。

和 K6 对话兼容层同一套规矩：上游错误映射到 ``UPSTREAM_*`` 并带 ``details.reason``，
日志只记响应形状（b64 还是 url、有没有降级重试），不记提示词、参考图、生成的图和 key。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import HTTPException

logger = logging.getLogger("stella_desktop_api.provider.image")

# A b64 PNG of the 10 MB download cap is ~13.4 MB; leave room for the JSON wrapper.
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
MAX_ERROR_BYTES = 65_536
MAX_DECODE_PIXELS = 50_000_000
MAX_REDIRECTS = 3
DRAW_SIZE = "1024x1024"
TEST_SIZE = "256x256"
# §2 实现要点：上游不认识这些参数返回 400 时去掉它们再试一次（只这一次），图回来以后本地去底。
OPTIONAL_PARAMS = ("background", "output_format")
_REJECT_MARKERS = ("moderation", "safety", "content_policy")

TEST_PROMPT = "连接测试：画一个简单的黄色圆形笑脸贴纸，只有一个笑脸，透明背景，无边框，无水印，不要出现任何文字。"
TEST_EDIT_PROMPT = "连接测试：以参考图为准，画同一个笑脸贴纸，改成眨眼的表情，透明背景，无边框，无水印，不要出现任何文字。"


@dataclass(frozen=True)
class ImageSnapshot:
    provider_id: str
    model: str
    endpoint: str
    key: str = field(repr=False)


@dataclass
class ImageShape:
    """What the upstream reply looked like, never what it contained."""
    payload: str = ""            # "b64" | "url"
    retried_without_optional: bool = False
    upstream_status: int | None = None


def api_base(endpoint: str) -> str:
    """Same normalization as the chat provider's models URL, without the final segment."""
    from app.api.v1.routes.settings import models_url
    models = urlsplit(models_url(endpoint))
    return urlunsplit((models.scheme, models.netloc, models.path.removesuffix("/models"), "", ""))


def images_url(endpoint: str, operation: str) -> str:
    if operation not in {"generations", "edits"}:
        raise ValueError("operation must be generations or edits")
    return api_base(endpoint) + "/images/" + operation


def _timeout_reason(error: Exception) -> str:
    for kind, reason in ((httpx.ConnectTimeout, "connect_timeout"), (httpx.ReadTimeout, "read_timeout"),
                         (httpx.WriteTimeout, "write_timeout"), (httpx.PoolTimeout, "pool_timeout")):
        if isinstance(error, kind):
            return reason
    return "transport_timeout"


def _transport_reason(error: Exception) -> str:
    """Which connection failure it was (never the message, which may carry the URL)."""
    for kind, reason in ((httpx.RemoteProtocolError, "remote_protocol"), (httpx.ConnectError, "connect_error"),
                         (httpx.ReadError, "read_error"), (httpx.WriteError, "write_error"),
                         (httpx.ProxyError, "proxy_error")):
        if isinstance(error, kind):
            return reason
    return "transport_error"


def _error(status: int, code: str, **details) -> HTTPException:
    return HTTPException(status, detail={"code": code, **details})


def _invalid(reason: str, **details) -> HTTPException:
    return _error(502, "UPSTREAM_INVALID_RESPONSE", reason=reason, **details)


def _status_error(status: int) -> HTTPException:
    from app.api.v1.routes.settings import upstream_error_code
    if status in {408, 504, 524}:
        # The upstream (or a relay in front of it) gave up waiting: not a broken connection.
        return _error(504, "UPSTREAM_TIMEOUT", upstream_status=status, reason="upstream_timeout")
    code = upstream_error_code(status)
    details = {"upstream_status": status}
    if code == "UPSTREAM_INVALID_RESPONSE":
        details["reason"] = "http_status"
    return _error(502, code, **details)


def _rejected_by_moderation(raw: bytes) -> bool:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return False
    error = value.get("error") if isinstance(value, dict) else None
    if not isinstance(error, dict):
        return False
    for name in ("code", "type"):
        marker = error.get(name)
        if isinstance(marker, str) and any(item in marker.casefold() for item in _REJECT_MARKERS):
            return True
    return False


class _Retry(Exception):
    """A 400 that is not a moderation refusal: maybe an optional parameter it does not know."""

    def __init__(self, failure: HTTPException):
        self.failure = failure


async def _read_capped(response: httpx.Response, limit: int, deadline: float) -> bytes:
    raw = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65_536):
        if time.monotonic() > deadline:
            raise TimeoutError()
        raw.extend(chunk)
        if len(raw) > limit:
            raise _invalid("too_large", upstream_status=response.status_code)
    return bytes(raw)


def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _post(client, snapshot: ImageSnapshot, operation: str, prompt: str, params: dict,
                references: list[bytes], deadline: float, shape: ImageShape) -> dict:
    url = images_url(snapshot.endpoint, operation)
    if operation == "edits":
        # The OpenAI SDK sends ``image`` for one file and ``image[]`` for several.
        name = "image" if len(references) == 1 else "image[]"
        files = [(name, (f"ref-{index}.png", data, "image/png")) for index, data in enumerate(references, 1)]
        form = {"model": snapshot.model, "prompt": prompt, "n": "1", **params}
        request = client.build_request("POST", url, headers=_headers(snapshot.key), data=form, files=files)
    else:
        body = {"model": snapshot.model, "prompt": prompt, "n": 1, **params}
        request = client.build_request("POST", url, headers=_headers(snapshot.key), json=body)
    response = await client.send(request, stream=True)
    try:
        shape.upstream_status = response.status_code
        if not 200 <= response.status_code < 300:
            raw = await _read_capped(response, MAX_ERROR_BYTES, deadline) if response.status_code == 400 else b""
            if response.status_code == 400 and _rejected_by_moderation(raw):
                raise _error(502, "IMAGE_GENERATION_REJECTED", upstream_status=400)
            failure = _status_error(response.status_code)
            if response.status_code == 400:
                raise _Retry(failure)
            raise failure
        raw = await _read_capped(response, MAX_RESPONSE_BYTES, deadline)
    finally:
        await response.aclose()
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise _invalid("not_json", upstream_status=shape.upstream_status) from None
    if not isinstance(value, dict):
        raise _invalid("not_json", upstream_status=shape.upstream_status)
    return value


def _same_origin(left: str, right: str) -> bool:
    a, b = urlsplit(left), urlsplit(right)
    return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


async def _download(client, url: str, deadline: float) -> bytes:
    """§2: https only, no key, same-origin redirects only, at most 10 MB."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        try:
            parsed = urlsplit(current)
            valid = parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username and not parsed.password
        except ValueError:
            valid = False
        if not valid:
            raise _invalid("image_url")
        response = await client.send(client.build_request("GET", current), stream=True)
        try:
            if response.is_redirect:
                target = urljoin(current, response.headers.get("location", ""))
                if not _same_origin(current, target):
                    raise _invalid("image_redirect")
                current = target
                continue
            if not 200 <= response.status_code < 300:
                raise _invalid("image_download", upstream_status=response.status_code)
            if int(response.headers.get("content-length") or 0) > MAX_DOWNLOAD_BYTES:
                raise _invalid("too_large")
            return await _read_capped(response, MAX_DOWNLOAD_BYTES, deadline)
        finally:
            await response.aclose()
    raise _invalid("image_redirect")


def image_format(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def check_image(data: bytes) -> bytes:
    """A decodable PNG / JPEG / WebP still within the pixel budget."""
    if not data or image_format(data) is None:
        raise _invalid("image_decode")
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width * height > MAX_DECODE_PIXELS:
                raise _invalid("image_decode")
            image.load()
    except HTTPException:
        raise
    except Exception:
        raise _invalid("image_decode") from None
    return data


def has_transparency(data: bytes) -> bool:
    """§2 第 3 步：有透明通道，并且真的有透明像素（不是全不透明的 RGBA）。"""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            if "A" not in image.getbands() and "transparency" not in image.info:
                return False
            alpha = image.convert("RGBA").getchannel("A")
            low, _high = alpha.getextrema()
            return low < 250
    except Exception:
        return False


async def _image_from(client, value: dict, deadline: float, shape: ImageShape) -> bytes:
    if isinstance(value.get("error"), dict):
        raise _invalid("upstream_error", upstream_status=shape.upstream_status)
    data = value.get("data")
    first = data[0] if isinstance(data, list) and data else None
    if not isinstance(first, dict):
        raise _invalid("no_image", upstream_status=shape.upstream_status)
    encoded = first.get("b64_json")
    if isinstance(encoded, str) and encoded:
        shape.payload = "b64"
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise _invalid("image_decode", upstream_status=shape.upstream_status) from None
        if len(raw) > MAX_DOWNLOAD_BYTES:
            raise _invalid("too_large", upstream_status=shape.upstream_status)
        return check_image(raw)
    url = first.get("url")
    if isinstance(url, str) and url:
        shape.payload = "url"
        return check_image(await _download(client, url, deadline))
    raise _invalid("no_image", upstream_status=shape.upstream_status)


async def generate_image(snapshot: ImageSnapshot, prompt: str, *, transport, deadline: float,
                         size: str = DRAW_SIZE, references: list[bytes] | None = None,
                         retry_drops: tuple[str, ...] = OPTIONAL_PARAMS,
                         shape: ImageShape | None = None) -> bytes:
    """One image. ``references`` switches to images/edits; ``deadline`` is time.monotonic() based.

    A 400 that is not a moderation refusal is retried once without ``retry_drops``."""
    shape = shape if shape is not None else ImageShape()
    operation = "edits" if references else "generations"
    params = {"size": size, "background": "transparent", "output_format": "png"}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _error(504, "UPSTREAM_TIMEOUT")
    try:
        async with asyncio.timeout(remaining):
            # The transport may wait a little longer than our deadline so that, when the
            # deadline is what ends the call, it is reported as ours ("deadline").
            async with httpx.AsyncClient(timeout=httpx.Timeout(remaining + 5.0), follow_redirects=False,
                                         trust_env=False, transport=transport) as client:
                for attempt in (0, 1):
                    try:
                        value = await _post(client, snapshot, operation, prompt, params, references or [],
                                            deadline, shape)
                        break
                    except _Retry as retry:
                        dropped = {name: params.pop(name) for name in retry_drops if name in params}
                        if attempt or not dropped:
                            raise retry.failure from None
                        shape.retried_without_optional = True
                return await _image_from(client, value, deadline, shape)
    except httpx.TimeoutException as error:
        raise _error(504, "UPSTREAM_TIMEOUT", reason=_timeout_reason(error)) from None
    except TimeoutError:
        # Our own total deadline ran out (K25: told apart from the upstream's timeouts).
        raise _error(504, "UPSTREAM_TIMEOUT", reason="deadline") from None
    except httpx.HTTPError as error:
        raise _error(502, "UPSTREAM_UNREACHABLE", reason=_transport_reason(error)) from None


async def probe_image_provider(snapshot: ImageSnapshot, transport, timeout: float) -> dict:
    """N12 §2 测试生成一张：generations → edits（带第 1 步的图）→ 检查透明。

    generations 失败时抛出它的错误；edits 失败只记 ``edits_ok: false`` 和错误码。"""
    started = time.monotonic()
    deadline = started + timeout
    first_shape, second_shape = ImageShape(), ImageShape()
    # The test asks for 256×256; models that only draw larger sizes get one retry without it.
    first = await generate_image(snapshot, TEST_PROMPT, transport=transport, deadline=deadline, size=TEST_SIZE,
                                 retry_drops=(*OPTIONAL_PARAMS, "size"), shape=first_shape)
    result = {"generations_ok": True, "edits_ok": False, "transparent": False,
              "retried_without_optional": first_shape.retried_without_optional, "payload": first_shape.payload}
    final = first
    try:
        # The edits step mirrors real drawing (1024×1024): one relay dropped the connection
        # on a 256×256 edits request although it draws 1024×1024 edits fine (K19a field test).
        final = await generate_image(snapshot, TEST_EDIT_PROMPT, transport=transport, deadline=deadline,
                                     size=DRAW_SIZE, references=[first],
                                     retry_drops=(*OPTIONAL_PARAMS, "size"), shape=second_shape)
        result["edits_ok"] = True
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        result["edits_error"] = {name: detail[name] for name in ("code", "reason", "upstream_status")
                                 if name in detail}
    result["transparent"] = has_transparency(final)
    result["latency_ms"] = max(0, int((time.monotonic() - started) * 1000))
    return result
