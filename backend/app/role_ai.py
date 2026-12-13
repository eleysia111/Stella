"""Bounded, cancellable candidate generation using one active-provider snapshot."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field
import json
import logging
import math
import os
import re
import time
from types import SimpleNamespace

import anyio
import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.desktop import desktop_for, envelope
from app.errors import error_response
from app.role_registry import role_error
from app.role_studio import _validate_document
from app.schemas import RoleAIComplete, validate_endpoint


MAX_RESPONSE_BYTES = 1_048_576
MAX_EVENT_BYTES = 65_536
MAX_EVENTS = 10_000
MAX_CANDIDATE_CHARS = 100_000


def configured_timeout() -> float:
    try:
        value = float(os.environ.get("STELLA_ROLE_AI_TIMEOUT_SECONDS", "90"))
    except ValueError:
        raise ValueError("STELLA_ROLE_AI_TIMEOUT_SECONDS must be between 60 and 600") from None
    if not math.isfinite(value) or not 60 <= value <= 600:
        raise ValueError("STELLA_ROLE_AI_TIMEOUT_SECONDS must be between 60 and 600")
    return value


@dataclass(frozen=True)
class ProviderSnapshot:
    provider_id: str
    model: str
    url: str
    key: str = field(repr=False)


def _provider_snapshot(desktop) -> ProviderSnapshot:
    from app.api.v1.routes.settings import completions_url
    # This single transaction supplies ID, endpoint, model and encrypted credential together.
    settings = desktop.settings()
    active = settings.get("active_provider_id")
    provider = next((item for item in settings.get("providers", []) if item.get("id") == active), None)
    if (not active or provider is None or provider.get("enabled") is False
            or not isinstance(provider.get("selected_model"), str) or not provider["selected_model"].strip()):
        raise role_error(503, "NO_ACTIVE_PROVIDER")
    try:
        endpoint = validate_endpoint(provider["endpoint"])
        key = desktop.cipher.decrypt(provider["apiKey"]) if provider.get("apiKey") else ""
        # Bearer credentials must be printable ASCII without whitespace. Validate before
        # constructing the streaming response so unusable secrets produce safe JSON.
        if not isinstance(key, str) or any(not 0x21 <= ord(char) <= 0x7E for char in key):
            raise ValueError
    except (KeyError, ValueError, TypeError, HTTPException):
        raise role_error(503, "NO_ACTIVE_PROVIDER") from None
    return ProviderSnapshot(active, provider["selected_model"], completions_url(endpoint), key)


def _messages(payload: RoleAIComplete) -> list[dict]:
    if hasattr(payload, "server_messages"):
        return payload.server_messages
    guidance = {
        "persona": "Return a plain-text persona with a stable voice and boundaries.",
        "description": "Return a short plain-text role description.",
        "speaking_style": "Return YAML with exactly one key: rules. Its value must be a non-empty string; use a block scalar for multiple lines.",
        "schedule": (
            "Return YAML: timezone_name: Asia/Shanghai; day_boundary_minute: integer 0..1439; "
            "slot_definition: a list of mappings with unique string id, quoted HH:MM start/end covering a day; "
            "school: {}. Example: timezone_name: Asia/Shanghai\n"
            "day_boundary_minute: 0\nslot_definition:\n  - id: all_day\n    start: '00:00'\n    end: '00:00'\nschool: {}"
        ),
    }[payload.target_field]
    context = {"role_name": payload.role_name, "brief_description": payload.brief_description}
    for key in ("existing_text", "instruction", "role_id"):
        if getattr(payload, key) is not None:
            context[key] = getattr(payload, key)
    return [
        {"role": "system", "content": "Generate one editable candidate for a fictional role. Return only the candidate, without markdown fences or a preamble. Do not claim it was saved. " + guidance},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]


response_logger = logging.getLogger("stella_desktop_api.provider.response")
generation_logger = logging.getLogger("stella_desktop_api.generation")
# Codes that mean "the model answered, but the candidate was not acceptable".
CANDIDATE_REJECT_CODES = frozenset({"GENERATION_CANDIDATE_INVALID", "GENERATION_PERSON_INVENTED",
                                    "ACTIVITY_TEXT_SLOT_MISMATCH", "AI_OUTPUT_INVALID"})


def log_ai_failure(event: str, exc: BaseException, *, step: str, attempt: int | None = None,
                   provider_id: str | None = None) -> None:
    """D13: step, error code, field, reason, attempt and provider only — never the
    candidate, the prompt or anything the user wrote."""
    detail = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {}
    fields: dict = {"step": step}
    if isinstance(exc, HTTPException):
        fields["error_code"] = detail.get("code") if isinstance(detail.get("code"), str) else "HTTP_ERROR"
    else:
        fields["error_type"] = type(exc).__name__
    if isinstance(detail.get("reason"), str):
        fields["reason"] = detail["reason"]
    field = detail.get("field")
    issues = detail.get("issues")
    if not isinstance(field, str) and isinstance(issues, list) and issues and isinstance(issues[0], dict):
        field = issues[0].get("field")
    if isinstance(field, str):
        fields["field"] = field
    if attempt is not None:
        fields["attempt"] = attempt
    if provider_id:
        fields["provider_id"] = provider_id
    generation_logger.warning(event, extra=fields)


def active_provider_id(app) -> str | None:
    """Best effort, worker thread: which provider a failed AI call would have used."""
    desktop = getattr(app.state, "desktop", None)
    try:
        value = desktop.settings().get("active_provider_id") if desktop is not None else None
    except Exception as exc:  # diagnostics must never mask the real failure
        generation_logger.debug("generation_provider_lookup_failed", extra={"error_type": type(exc).__name__})
        return None
    return value if isinstance(value, str) else None

# K6 upstream compatibility layer (D8). Every UPSTREAM_INVALID_RESPONSE carries one of
# these in details.reason; AI_OUTPUT_INVALID from structured output adds "json_parse".
INVALID_REASONS = frozenset({
    "not_json", "no_choices", "no_message", "empty_content", "content_type", "finish_reason",
    "content_filter", "malformed_frame", "stream_interrupted", "upstream_error", "http_status",
    "too_large", "encoding", "protocol", "credential_echo", "model_list",
})
# Providers spell "the answer ended normally" differently (OpenAI, Anthropic relays,
# Gemini through one-api/new-api, local servers); comparison is case-insensitive.
_NORMAL_FINISH = frozenset({"stop", "end_turn", "eos", "eos_token", "stop_sequence",
                            "complete", "completed", "finished", "end"})
_TRUNCATED_FINISH = frozenset({"length", "max_tokens", "max_output_tokens", "max_length",
                               "model_length", "token_limit"})
_FILTER_FINISH = frozenset({"content_filter", "safety", "recitation", "blocklist",
                            "prohibited_content", "spii", "sensitive"})
_REASONING_FIELDS = ("reasoning_content", "reasoning", "thinking", "reasoning_details")
_SAFE_FINISH = re.compile(r"[A-Za-z0-9_.:-]{1,32}")
# Gemini-style status names inside a 200 error object.
_STATUS_NAMES = {"UNAUTHENTICATED": 401, "PERMISSION_DENIED": 403, "NOT_FOUND": 404,
                 "RESOURCE_EXHAUSTED": 429, "INTERNAL": 500, "UNAVAILABLE": 503,
                 "DEADLINE_EXCEEDED": 504}
JSON_RETRY_HINT = "上次输出不是合法 JSON。只返回 JSON 对象，不要代码块，不要说明。"
PROBE_MESSAGES = [
    {"role": "system", "content": "这是连接测试。只返回 JSON 对象 {\"ok\":true}，不要代码块，不要说明。"},
    {"role": "user", "content": "测试"},
]


@dataclass
class ResponseShape:
    """What a reply looked like, never what it said (K6 diagnostics)."""
    streamed: bool = False
    content_type: str = ""
    frames: int = 0
    finish_reason: str | None = None
    done_received: bool = False
    content_kind: str = "missing"
    has_reasoning: bool = False
    finished: bool = False
    emitted: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    def log_fields(self) -> dict:
        fields = {"streamed": self.streamed, "frames": self.frames, "done_received": self.done_received,
                  "content_kind": self.content_kind, "has_reasoning": self.has_reasoning}
        if self.content_type:
            fields["content_type"] = self.content_type
        if self.finish_reason:
            fields["finish_reason"] = self.finish_reason
        return fields


def safe_finish_reason(value) -> str | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and _SAFE_FINISH.fullmatch(value) else "unrecognized"


def _invalid(reason: str, **details) -> HTTPException:
    return role_error(502, "UPSTREAM_INVALID_RESPONSE", reason=reason, **details)


def _truncated(raw) -> HTTPException:
    return role_error(502, "UPSTREAM_OUTPUT_TRUNCATED", finish_reason=safe_finish_reason(raw) or "length")


def _status_of(value) -> int | None:
    if isinstance(value, str):
        value = _STATUS_NAMES.get(value.strip().upper(), value.strip())
        value = int(value) if isinstance(value, str) and value.isdigit() and len(value) == 3 else value
    return value if type(value) is int and 100 <= value <= 599 else None


def _embedded_error(value: dict) -> HTTPException | None:
    """HTTP 200 carrying an error object: map its status onto the existing upstream codes."""
    error = value.get("error")
    if error in (None, False, "", {}, []):
        return None
    from app.api.v1.routes.settings import upstream_error_code
    status = None
    if isinstance(error, dict):
        for key in ("status", "code", "status_code", "http_status", "statusCode"):
            if (status := _status_of(error.get(key))) is not None:
                break
    if status is None:
        for key in ("status", "code", "status_code"):
            if (status := _status_of(value.get(key))) is not None:
                break
    if status is None or 200 <= status < 300:
        return _invalid("upstream_error")
    code = upstream_error_code(status)
    if code == "UPSTREAM_INVALID_RESPONSE":
        return _invalid("upstream_error", upstream_status=status)
    return role_error(502, code, upstream_status=status)


def _text_of(content, shape: ResponseShape) -> str:
    """content may be a string or a list of text blocks; reasoning blocks are not the answer."""
    if isinstance(content, str):
        shape.content_kind = "string"
        return content
    if content is None:
        if shape.content_kind == "missing":
            shape.content_kind = "null"
        return ""
    if isinstance(content, list):
        shape.content_kind = "array"
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            if not isinstance(part, dict):
                raise _invalid("content_type")
            kind = part.get("type")
            if kind in ("reasoning", "thinking", "redacted_thinking") or part.get("thought") is True:
                shape.has_reasoning = True
                continue
            if kind in (None, "text", "output_text") and isinstance(part.get("text"), str):
                parts.append(part["text"])
            # Images, tool calls and other non-text blocks carry no answer text.
        return "".join(parts)
    shape.content_kind = "other"
    raise _invalid("content_type")


def _note_reasoning(message: dict, shape: ResponseShape) -> None:
    if any(message.get(key) for key in _REASONING_FIELDS):
        shape.has_reasoning = True


def _note_usage(value: dict, shape: ResponseShape) -> None:
    usage = value.get("usage")
    if isinstance(usage, dict):
        for name in ("prompt_tokens", "completion_tokens"):
            count = usage.get(name)
            if type(count) is int and 0 <= count <= 1_000_000_000:
                setattr(shape, name, count)


def _finish(raw, shape: ResponseShape) -> None:
    """Classify one finish_reason; length-like values are D8 truncation."""
    if raw is None or raw == "":
        return
    shape.finish_reason = safe_finish_reason(raw)
    kind = raw.strip().lower() if isinstance(raw, str) else ""
    if kind in _NORMAL_FINISH:
        shape.finished = True
    elif kind in _TRUNCATED_FINISH:
        raise _truncated(raw)
    elif kind in _FILTER_FINISH:
        raise _invalid("content_filter")
    else:
        raise _invalid("finish_reason")


def _first_choice(value: dict, *, reason: str) -> dict | None:
    choices = value.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    if not isinstance(choices[0], dict):
        raise _invalid(reason)
    return choices[0]


def _choice_text(choice: dict, shape: ResponseShape, *, reason: str) -> str:
    message = choice.get("delta")
    if message is None:
        message = choice.get("message")
    if isinstance(message, dict):
        _note_reasoning(message, shape)
        return _text_of(message.get("content"), shape)
    if isinstance(choice.get("text"), str):
        return _text_of(choice["text"], shape)
    if message is None and reason == "malformed_frame":
        return ""
    raise _invalid(reason)


def _parse_body(raw: bytes, shape: ResponseShape) -> str:
    """One non-streaming chat completion -> answer text."""
    try:
        value = json.loads(bytes(raw))
    except (ValueError, RecursionError):
        raise _invalid("not_json") from None
    if not isinstance(value, dict):
        raise _invalid("not_json")
    if (failure := _embedded_error(value)) is not None:
        raise failure
    _note_usage(value, shape)
    choice = _first_choice(value, reason="no_choices")
    if choice is None:
        raise _invalid("no_choices")
    text = _choice_text(choice, shape, reason="no_message")
    # Truncation outranks emptiness: a thinking model can spend the budget on reasoning.
    _finish(choice.get("finish_reason"), shape)
    if not text.strip():
        raise _invalid("empty_content")
    return text


class _BufferedBody:
    """Lets the SSE reader consume a body that was already buffered."""
    def __init__(self, raw: bytes):
        self._raw = bytes(raw)

    async def aiter_bytes(self):
        yield self._raw


async def _sse_data(response):
    """Parse SSE incrementally with limits even for unbroken lines and comment floods."""
    buffer = bytearray()
    data = []
    event_name = ""
    total = event_bytes = events = 0
    first_line = True
    chunks = response.aiter_bytes()
    while True:
        try:
            chunk = await anext(chunks)
            eof = False
        except StopAsyncIteration:
            chunk, eof = b"", True
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise _invalid("too_large")
        buffer.extend(chunk)
        if eof and buffer and not buffer.endswith((b"\n", b"\r")):
            # The peer closed after a final line without its terminator; keep that line.
            buffer.extend(b"\n")
        while True:
            # Both LF and CRLF are accepted. Bare CR is a legal SSE line ending too.
            indices = [position for token in (b"\n", b"\r") if (position := buffer.find(token)) >= 0]
            if not indices:
                break
            position = min(indices)
            if buffer[position] == 13 and position == len(buffer) - 1 and not eof:
                break
            ending = 2 if buffer[position:position + 2] == b"\r\n" else 1
            raw = bytes(buffer[:position])
            del buffer[:position + ending]
            event_bytes += len(raw) + ending
            if event_bytes > MAX_EVENT_BYTES:
                raise _invalid("too_large")
            try:
                line = raw.decode("utf-8-sig" if first_line else "utf-8")
            except UnicodeError:
                raise _invalid("encoding") from None
            first_line = False
            if not line:
                events += 1
                if events > MAX_EVENTS:
                    raise _invalid("too_large")
                if data:
                    yield event_name, "\n".join(data)
                data = []
                event_name = ""
                event_bytes = 0
            elif line.startswith(":"):
                continue
            else:
                name, separator, value = line.partition(":")
                value = value[1:] if separator and value.startswith(" ") else value
                if name == "event":
                    event_name = value.strip()
                elif name == "data":
                    data.append(value)
        if len(buffer) + event_bytes > MAX_EVENT_BYTES:
            raise _invalid("too_large")
        if eof:
            break
    if data:
        # No blank line after the last event: the closed connection still delimits it.
        yield event_name, "\n".join(data)


async def _consume_sse(response, shape: ResponseShape, emit, check_deadline) -> None:
    """Streaming chat completion. A normal finish_reason or [DONE] completes it."""
    try:
        async for event, data in _sse_data(response):
            check_deadline()
            if event == "error":
                try:
                    value = json.loads(data)
                except (ValueError, RecursionError):
                    value = None
                raise (_embedded_error(value) if isinstance(value, dict) else None) or _invalid("upstream_error")
            if data.strip() == "[DONE]":
                shape.done_received = True
                return
            try:
                value = json.loads(data)
            except (ValueError, RecursionError):
                if shape.finished:
                    continue
                raise _invalid("malformed_frame") from None
            if not isinstance(value, dict):
                raise _invalid("malformed_frame")
            if (failure := _embedded_error(value)) is not None:
                raise failure
            shape.frames += 1
            _note_usage(value, shape)
            choice = _first_choice(value, reason="malformed_frame")
            if choice is None:
                continue  # usage-only and other bookkeeping frames
            text = _choice_text(choice, shape, reason="malformed_frame")
            if text:
                _validate_content(text)
                shape.emitted += len(text)
                await emit(text)
            _finish(choice.get("finish_reason"), shape)
    except httpx.RemoteProtocolError:
        # Some relays drop the connection right after the final frame.
        if not (shape.finished or shape.done_received):
            raise _invalid("stream_interrupted") from None
        return
    if not shape.finished:
        raise _invalid("stream_interrupted")


def _validate_content(content):
    try:
        content.encode("utf-8")
    except UnicodeError:
        raise _invalid("encoding") from None


def _media_type(response) -> str:
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()[:64]


def log_response_failure(snapshot, shape: ResponseShape, detail: dict) -> None:
    """Record the reply's shape for 诊断与日志; content and credentials never enter it."""
    fields = shape.log_fields()
    if isinstance(detail.get("code"), str):
        fields["error_code"] = detail["code"]
    if isinstance(detail.get("reason"), str):
        fields["reason"] = detail["reason"]
    if type(detail.get("upstream_status")) is int:
        fields["upstream_status"] = detail["upstream_status"]
    key = getattr(snapshot, "key", "")
    if snapshot.provider_id and (not key or key not in snapshot.provider_id):
        fields["provider_id"] = snapshot.provider_id
        if not key or key not in snapshot.model:
            fields["model"] = snapshot.model
    response_logger.warning("provider_response_failed", extra=fields)


async def _read_upstream(snapshot, payload, transport, timeout, emit, shape: ResponseShape | None = None):
    from app.api.v1.routes.settings import upstream_error_code, _probe_http_logging
    shape = shape if shape is not None else ResponseShape()
    shape.streamed = bool(payload.stream)
    log_token = _probe_http_logging.set(True)
    client = httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False,
                               trust_env=False, transport=transport)
    response = None
    started = time.monotonic()

    def check_deadline():
        if time.monotonic() - started >= timeout:
            raise TimeoutError

    try:
        try:
            async with asyncio.timeout(timeout):
                request = client.build_request("POST", snapshot.url,
                    headers={"Authorization": f"Bearer {snapshot.key}"} if snapshot.key else {},
                    json={key: value for key, value in {
                        "model": snapshot.model, "messages": _messages(payload), "temperature": 0.4,
                        # None omits the field: the provider applies its own model
                        # ceiling instead of rejecting an over-limit request with 400.
                        "max_tokens": getattr(payload, "max_output_tokens", 4096), "stream": payload.stream,
                    }.items() if value is not None})
                response = await client.send(request, stream=True)
                shape.content_type = _media_type(response)
                if not 200 <= response.status_code < 300:
                    code = upstream_error_code(response.status_code)
                    if code == "UPSTREAM_INVALID_RESPONSE":
                        raise _invalid("http_status", upstream_status=response.status_code)
                    raise role_error(502, code, upstream_status=response.status_code)
                media = shape.content_type
                if payload.stream and not (media == "application/json" or media.endswith("+json")):
                    await _consume_sse(response, shape, emit, check_deadline)
                else:
                    # Requested streaming but got JSON (or the reverse): read what was sent.
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        check_deadline()
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            raise _invalid("too_large")
                    if bytes(raw).lstrip(b"\xef\xbb\xbf \t\r\n").startswith((b"data:", b"event:", b":")):
                        await _consume_sse(_BufferedBody(raw), shape, emit, check_deadline)
                    else:
                        text = _parse_body(raw, shape)
                        _validate_content(text)
                        shape.emitted += len(text)
                        await emit(text)
                if not shape.emitted:
                    raise _invalid("empty_content")
        except (httpx.TimeoutException, TimeoutError):
            raise role_error(504, "UPSTREAM_TIMEOUT") from None
        except (httpx.RemoteProtocolError, httpx.DecodingError):
            raise _invalid("protocol") from None
        except httpx.HTTPError:
            raise role_error(502, "UPSTREAM_UNREACHABLE") from None
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if (response is not None and "upstream_status" not in detail
                and detail.get("code") in {"UPSTREAM_INVALID_RESPONSE", "UPSTREAM_OUTPUT_TRUNCATED"}):
            detail["upstream_status"] = response.status_code
        log_response_failure(snapshot, shape, detail)
        raise
    finally:
        # Disconnect cancellation must not interrupt the upstream connection cleanup.
        with anyio.CancelScope(shield=True):
            with anyio.move_on_after(2):
                if response is not None:
                    await response.aclose()
                await client.aclose()
        _probe_http_logging.reset(log_token)


_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"```[ \t]*(?:json5?|JSON)?[ \t]*\r?\n?(.*?)```", re.S)


def parse_json_reply(raw: str):
    """Structured reply -> JSON value, tolerating fences and text around one object."""
    text = _THINK_BLOCK.sub("", raw).strip()
    candidates = [text]
    fenced = _FENCE.search(text)
    if fenced:
        candidates.append(fenced.group(1).strip())
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except (ValueError, RecursionError):
            continue
    raise ValueError("reply is not JSON")


async def structured_reply(snapshot, messages, transport, timeout, *, max_response_bytes=None,
                           shape: ResponseShape | None = None, max_output_tokens=None):
    """Streaming structured request through the compat layer, with one JSON repair retry."""
    shape = shape if shape is not None else ResponseShape()
    for attempt in range(2):
        attempt_shape = shape if attempt == 0 else ResponseShape()
        request_messages = messages if attempt == 0 else [*messages, {"role": "user", "content": JSON_RETRY_HINT}]
        chunks = []
        size = 0

        async def collect(chunk):
            nonlocal size
            chunks.append(chunk)
            size += len(chunk.encode()) if max_response_bytes else len(chunk)
            if size > (max_response_bytes or MAX_CANDIDATE_CHARS):
                raise role_error(502, "AI_OUTPUT_INVALID", reason="too_large")

        payload = SimpleNamespace(stream=True, server_messages=request_messages,
                                  max_output_tokens=max_output_tokens)
        await _read_upstream(snapshot, payload, transport, timeout, collect, attempt_shape)
        raw = "".join(chunks)
        if snapshot.key and snapshot.key in raw:
            raise role_error(502, "AI_OUTPUT_INVALID", reason="credential_echo")
        try:
            return parse_json_reply(raw)
        except ValueError:
            if attempt:
                log_response_failure(snapshot, attempt_shape, {"code": "AI_OUTPUT_INVALID", "reason": "json_parse"})
    raise role_error(502, "AI_OUTPUT_INVALID", reason="json_parse")


async def probe_generation(snapshot, transport, timeout, shape: ResponseShape) -> None:
    """测试生成 uses the same request shape and parser as real generation (K6)."""
    value = await structured_reply(snapshot, PROBE_MESSAGES, transport, timeout, shape=shape)
    if not isinstance(value, dict):
        raise role_error(502, "AI_OUTPUT_INVALID", reason="json_parse")


async def _upstream_fragments(snapshot, payload, transport, timeout):
    # The producer owns the deadline: it may cancel upstream reads or a full queue,
    # but never the downstream ASGI send while this generator is suspended at yield.
    queue = asyncio.Queue(maxsize=1)
    producer = asyncio.create_task(_read_upstream(snapshot, payload, transport, timeout, queue.put))
    try:
        while True:
            if producer.done():
                await producer
                if queue.empty():
                    return
            if not queue.empty():
                yield queue.get_nowait()
                continue
            next_chunk = asyncio.create_task(queue.get())
            try:
                await asyncio.wait({producer, next_chunk}, return_when=asyncio.FIRST_COMPLETED)
                if next_chunk.done():
                    chunk = next_chunk.result()
                else:
                    await producer
                    continue
            finally:
                next_chunk.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(next_chunk, return_exceptions=True)
            yield chunk
    finally:
        producer.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(producer, return_exceptions=True)


def _candidate(payload, chunks, snapshot):
    text = "".join(chunks)
    if snapshot.key and snapshot.key in text:
        raise _invalid("credential_echo")
    if not text.strip():
        raise _invalid("empty_content")
    if payload.target_field.startswith("notebook."):
        from app.notebook_ai import candidate
        return candidate(payload, text, snapshot)
    if payload.target_field in {"persona", "speaking_style"}:
        validation = _validate_document("speaking-style" if payload.target_field == "speaking_style" else "persona", text)
    elif payload.target_field == "schedule":
        from app.api.v1.routes.roles import _world_validation
        validation = _world_validation(text, "schedule", payload.role_id or "candidate")
    else:
        validation = {"valid": len(text) <= 10000, "errors": [{
            "file": "manifest.json", "line": None, "column": None, "severity": "error",
            "code": "DESCRIPTION_TOO_LONG", "message": "简介不能超过 10000 个字符",
        }]}
    if not validation["valid"]:
        raise role_error(422, "AI_OUTPUT_INVALID", issues=validation["errors"])
    return {"candidate_text": text, "target_field": payload.target_field,
            "source": "llm", "saved": False, "provider_id": snapshot.provider_id, "model": snapshot.model}


def _event(name, data):
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _generate(request, payload, snapshot):
    chunks = []
    size = 0
    withheld = ""
    upstream = _upstream_fragments(snapshot, payload, getattr(request.app.state, "role_ai_transport", None),
                                   getattr(request.app.state, "role_ai_timeout_seconds", 90.0))
    try:
        async for chunk in upstream:
            size += len(chunk)
            if size > MAX_CANDIDATE_CHARS:
                raise _invalid("too_large")
            chunks.append(chunk)
            preview = withheld + chunk
            withheld = ""
            if snapshot.key:
                if snapshot.key in preview:
                    raise _invalid("credential_echo")
                # Hold only a suffix that could become a credential on the next
                # chunk, so no split secret can ever cross the SSE boundary.
                for count in range(min(len(snapshot.key)-1, len(preview)), 0, -1):
                    if preview.endswith(snapshot.key[:count]):
                        preview, withheld = preview[:-count], preview[-count:]
                        break
            if preview:
                yield "delta", {"text": preview}
        candidate = await run_in_threadpool(_candidate, payload, chunks, snapshot)
        if withheld:
            yield "delta", {"text": withheld}
        yield "done", candidate
    except Exception as exc:
        # D13: notebook chapter candidates (笔记本 AI) leave a shape-only trace.
        if str(getattr(payload, "target_field", "")).startswith("notebook."):
            log_ai_failure("notebook_ai_failed", exc, step=payload.target_field.split(".", 1)[1],
                           provider_id=snapshot.provider_id)
        raise
    finally:
        await upstream.aclose()


async def _stream(request, payload, snapshot):
    try:
        async with aclosing(_generate(request, payload, snapshot)) as generation:
            async for name, value in generation:
                yield _event(name, value)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        response = error_response(request, exc.status_code, code=detail.get("code"),
                                  details={key: value for key, value in detail.items() if key != "code"})
        yield _event("error", json.loads(response.body))


class CandidateStreamResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A disconnect can cancel downstream send while the iterator is suspended at yield.
            # Explicit close also covers that window, instead of relying on generator GC.
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()


async def complete_role_field(request: Request, payload: RoleAIComplete):
    if payload.target_field.startswith("notebook."):
        from app.notebook_ai import prepare
        payload = await run_in_threadpool(prepare, request, payload)
    if payload.role_id is not None:
        from app.api.v1.routes.roles import registry_for, runtime_for
        # registry_for 会跑迁移（取锁 + SQL），不能在事件循环上调用（F13 B1）
        registry = await run_in_threadpool(registry_for, runtime_for(request))
        record = await run_in_threadpool(registry.require_role, payload.role_id)
        if record["status"] == "retained":
            raise role_error(404, "ROLE_NOT_FOUND")
    snapshot = await run_in_threadpool(_provider_snapshot, desktop_for(request))
    if payload.stream:
        return CandidateStreamResponse(_stream(request, payload, snapshot), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    # Non-streaming responses must also stop generation when the client goes away.
    async def collect():
        async with aclosing(_generate(request, payload, snapshot)) as results:
            async for name, value in results:
                if name == "done":
                    return value

    async def disconnected():
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                return

    generation = asyncio.create_task(collect())
    disconnect = asyncio.create_task(disconnected())
    try:
        done, _pending = await asyncio.wait({generation, disconnect}, return_when=asyncio.FIRST_COMPLETED)
        if generation in done:
            return envelope(request, await generation)
        # Finish the ASGI response lifecycle after cancellation, even though the peer is gone.
        return error_response(request, 503, code="SERVICE_UNAVAILABLE")
    finally:
        generation.cancel()
        disconnect.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(generation, disconnect, return_exceptions=True)
