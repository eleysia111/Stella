from __future__ import annotations

from dataclasses import dataclass
import logging
import re
import math
import json
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request

from .net import urlopen  # K52: never through a port proxy
from typing import Any, Mapping, Protocol, Sequence

from .capabilities import CapabilityStatus
from .rate_limit import SHARED_COOLDOWN, ModelCooldown, retry_after_seconds


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class TextGenerationRequest:
    # Values intentionally allow structured content blocks.  Text-only
    # providers can continue to read ``content`` as a string.
    messages: tuple[Mapping[str, Any], ...]
    model: str
    temperature: float = 0.7
    # Reasoning models may charge hidden thought tokens against this budget.
    max_tokens: int = 4096
    # Optional per-request transport boundary. Providers that support it should
    # prefer this over their broader client default.
    timeout_seconds: float | None = None
    # Desktop v1.1.6 K27: which call chain asked (reply, proactive, mood_expression, …).
    # Logged with every retry/failure so a timeout names its caller; never content.
    purpose: str = ""

    def __post_init__(self) -> None:
        if self.purpose and not _PURPOSE.fullmatch(self.purpose):
            raise ValueError("purpose must be a short lower-case code")
        if self.timeout_seconds is not None and (
            not math.isfinite(float(self.timeout_seconds)) or not 0.1 <= float(self.timeout_seconds) <= 600
        ):
            raise ValueError("timeout_seconds out of range")


# A background request with a deadline this short is not retried after a timeout or a
# network error: it would only repeat the same short wait (desktop v1.1.6 K27).
SHORT_DEADLINE_SECONDS = 15.0
# Desktop D28 (K59): a storyboard or a whole video (up to ~27 MB) is sent once; the caller falls
# back to the next way of watching instead of the provider resending it.
NO_RETRY_PURPOSES = frozenset({"surfing_video", "wechat_video_followup"})
_PURPOSE = re.compile(r"[a-z][a-z0-9_]{0,47}")


def _short_deadline(request) -> bool:
    return request.timeout_seconds is not None and float(request.timeout_seconds) <= SHORT_DEADLINE_SECONDS


class _IncompleteCompletion(RuntimeError):
    pass


class TextProvider(Protocol):
    """Optional model boundary. The core does not instantiate a provider."""

    def complete(self, request: TextGenerationRequest) -> str: ...

    def capability_status(self) -> Mapping[str, CapabilityStatus]: ...


class OpenAICompatibleProvider:
    """Small dependency-free HTTP provider for Stella's service entrypoint."""

    # Desktop K41: every provider instance shares one 429 cooldown and start stagger.
    cooldown: ModelCooldown = SHARED_COOLDOWN

    def __init__(
        self,
        api_url: str,
        api_key: str = "",
        *,
        timeout_seconds: float = 90.0,
        retry_attempts: int = 2,
        retry_backoff_seconds: float = 1.0,
    ) -> None:
        parsed = urlparse(api_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("api_url must be an absolute http(s) URL")
        path = parsed.path.rstrip("/")
        if not path:
            api_url = api_url.rstrip("/") + "/v1/chat/completions"
        elif path == "/v1":
            api_url = api_url.rstrip("/") + "/chat/completions"
        elif not path.endswith("/chat/completions"):
            api_url = api_url.rstrip("/") + "/chat/completions"
        if not 1 <= float(timeout_seconds) <= 600:
            raise ValueError("timeout_seconds out of range")
        if type(retry_attempts) is not int or not 0 <= retry_attempts <= 5:
            raise ValueError("retry_attempts out of range")
        if not 0 <= float(retry_backoff_seconds) <= 30:
            raise ValueError("retry_backoff_seconds out of range")
        self.api_url = api_url
        self.api_key = api_key.strip()
        self.timeout_seconds = float(timeout_seconds)
        self.retry_attempts = retry_attempts
        self.retry_backoff_seconds = float(retry_backoff_seconds)

    def capability_status(self) -> Mapping[str, CapabilityStatus]:
        return {
            "text_generation": CapabilityStatus(
                "text_generation", "ready", details={"endpoint_host": urlparse(self.api_url).hostname or "", "authentication_configured": bool(self.api_key)}
            )
        }

    def complete(self, request: TextGenerationRequest) -> str:
        payload = {
            "model": request.model,
            "messages": [dict(message) for message in request.messages],
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        total_attempts = self.retry_attempts + 1
        endpoint_host = urlparse(self.api_url).hostname or "unknown"
        for attempt in range(1, total_attempts + 1):
            # Desktop K41: background work waits its start slot and any shared 429 cooldown.
            self.cooldown.before_request(request.purpose)
            started = time.monotonic()
            metadata: dict[str, Any] = {}
            try:
                raw, status = self._request(body, request.model, timeout_seconds=request.timeout_seconds)
                result = self._decode_completion(raw, metadata=metadata)
            except _IncompleteCompletion as exc:
                LOGGER.warning(
                    "stella_llm_response_truncated endpoint_host=%s model=%s attempt=%d/%d max_tokens=%d finish_reason=%s completion_tokens=%s reasoning_tokens=%s",
                    endpoint_host, request.model, attempt, total_attempts, request.max_tokens,
                    metadata.get("finish_reason"), metadata.get("completion_tokens"), metadata.get("reasoning_tokens"),
                    extra={**metadata, "endpoint_host": endpoint_host, "model": request.model,
                           "attempt": attempt, "max_tokens": request.max_tokens},
                )
                # Regenerate the whole unsent turn. Never continue a partial
                # answer or let it reach the dispatcher/history/extractors.
                if self._retry_or_raise("llm_response_truncated", request.model, endpoint_host, attempt, total_attempts, True, started, exc, purpose=request.purpose):
                    continue
                raise AssertionError("unreachable")
            except HTTPError as exc:
                error_code = f"llm_http_{exc.code}"
                if request.purpose in NO_RETRY_PURPOSES and 400 <= exc.code < 500 and exc.code != 429:
                    # Classify in memory; never propagate or log the provider's raw error body.
                    try:
                        message = exc.read(65536).decode("utf-8", errors="replace").casefold()
                    except (OSError, ValueError):
                        message = ""
                    finally:
                        exc.close()
                    if exc.code == 413 or any(token in message for token in (
                            "too large", "too_large", "exceeds the limit", "size limit exceeded",
                            "请求体过大", "内容过大", "请求体太大")):
                        error_code = "llm_http_413"
                retryable = exc.code in {408, 425, 429, 500, 502, 503, 504}
                if exc.code == 429:
                    headers = getattr(exc, "headers", None)
                    self.cooldown.note_rate_limited(
                        retry_after_seconds(headers.get("Retry-After") if headers is not None else None))
                if self._retry_or_raise(error_code, request.model, endpoint_host, attempt, total_attempts, retryable, started, exc, purpose=request.purpose):
                    continue
                raise AssertionError("unreachable")
            except (ssl.SSLError, socket.timeout, TimeoutError) as exc:
                if self._retry_or_raise("llm_tls_or_timeout", request.model, endpoint_host, attempt, total_attempts, not _short_deadline(request), started, exc, purpose=request.purpose):
                    continue
                raise AssertionError("unreachable")
            except (URLError, ConnectionError, OSError) as exc:
                if self._retry_or_raise("llm_network_error", request.model, endpoint_host, attempt, total_attempts, not _short_deadline(request), started, exc, purpose=request.purpose):
                    continue
                raise AssertionError("unreachable")
            except RuntimeError as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                LOGGER.error(
                    "stella_llm_response_failed endpoint_host=%s model=%s attempt=%d/%d elapsed_ms=%d error=%s",
                    endpoint_host,
                    request.model,
                    attempt,
                    total_attempts,
                    elapsed_ms,
                    str(exc),
                    extra={
                        "endpoint_host": endpoint_host,
                        "model": request.model,
                        "attempt": attempt,
                        "attempts": total_attempts,
                        "elapsed_ms": elapsed_ms,
                        "error": str(exc),
                    },
                )
                raise
            self.cooldown.note_success()
            LOGGER.info(
                "stella_llm_request_succeeded endpoint_host=%s model=%s attempt=%d/%d http_status=%d elapsed_ms=%d max_tokens=%d finish_reason=%s prompt_tokens=%s completion_tokens=%s reasoning_tokens=%s",
                endpoint_host,
                request.model,
                attempt,
                total_attempts,
                status,
                int((time.monotonic() - started) * 1000),
                request.max_tokens,
                metadata.get("finish_reason"),
                metadata.get("prompt_tokens"),
                metadata.get("completion_tokens"),
                metadata.get("reasoning_tokens"),
                extra={
                    **metadata,
                    "endpoint_host": endpoint_host,
                    "model": request.model,
                    "attempt": attempt,
                    "attempts": total_attempts,
                    "http_status": status,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "max_tokens": request.max_tokens,
                },
            )
            return result
        raise AssertionError("unreachable")

    def _request(self, body: bytes, model: str, *, timeout_seconds: float | None = None) -> tuple[bytes, int]:
        headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "Stella/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        http_request = Request(self.api_url, data=body, headers=headers, method="POST")
        effective_timeout = self.timeout_seconds if timeout_seconds is None else min(
            self.timeout_seconds,
            float(timeout_seconds),
        )
        with urlopen(http_request, timeout=effective_timeout) as response:
            return response.read(8 * 1024 * 1024), int(getattr(response, "status", 200))

    @staticmethod
    def _decode_completion(raw: bytes, *, metadata: dict[str, Any] | None = None) -> str:
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("llm_response_invalid_json") from exc
        choices = decoded.get("choices") if isinstance(decoded, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise RuntimeError("llm_response_missing_choices")
        reason = choices[0].get("finish_reason")
        reason = reason.casefold() if isinstance(reason, str) else "missing"
        safe_reason = reason if reason in {"stop", "length", "max_tokens", "content_filter", "tool_calls", "function_call", "missing"} else "unknown"
        usage = decoded.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        details = usage.get("completion_tokens_details")
        details = details if isinstance(details, dict) else {}
        counts = {"prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                  "reasoning_tokens": details.get("reasoning_tokens")}
        if metadata is not None:
            metadata.update(finish_reason=safe_reason, **{key: value if type(value) is int and value >= 0 else None for key, value in counts.items()})
        if reason in {"length", "max_tokens"}:
            raise _IncompleteCompletion("llm_response_truncated")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else choices[0].get("text")
        if isinstance(content, list):
            content = "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("llm_response_empty")
        return content.strip()

    def _retry_or_raise(self, error_code: str, model: str, endpoint_host: str, attempt: int, total_attempts: int, retryable: bool, started: float, cause: BaseException, *, purpose: str = "") -> bool:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if purpose in NO_RETRY_PURPOSES:
            retryable = False
        if retryable and attempt < total_attempts:
            delay = self.retry_backoff_seconds * (2 ** (attempt - 1))
            LOGGER.warning(
                "stella_llm_request_retry endpoint_host=%s model=%s step=%s attempt=%d/%d elapsed_ms=%d error=%s retry_in_seconds=%s",
                endpoint_host,
                model, purpose or "unknown",
                attempt,
                total_attempts,
                elapsed_ms,
                error_code,
                delay,
                extra={
                    "endpoint_host": endpoint_host,
                    "model": model,
                    "attempt": attempt,
                    "attempts": total_attempts,
                    "elapsed_ms": elapsed_ms,
                    "error": error_code,
                    "retry_in_seconds": delay,
                    "step": purpose or "unknown",
                },
            )
            if delay:
                time.sleep(delay)
            return True
        LOGGER.error(
            "stella_llm_request_failed endpoint_host=%s model=%s step=%s attempt=%d/%d elapsed_ms=%d error=%s",
            endpoint_host,
            model, purpose or "unknown",
            attempt,
            total_attempts,
            elapsed_ms,
            error_code,
            extra={
                "endpoint_host": endpoint_host,
                "model": model,
                "attempt": attempt,
                "attempts": total_attempts,
                "elapsed_ms": elapsed_ms,
                "error": error_code,
                "step": purpose or "unknown",
            },
        )
        raise RuntimeError(error_code) from cause


class EmbeddingProvider(Protocol):
    model: str
    version: str

    def embed(self, text: str) -> Sequence[float]: ...

    def capability_status(self) -> Mapping[str, CapabilityStatus]: ...


class OpenAICompatibleEmbeddingProvider:
    """Dependency-free provider for OpenAI-compatible embedding endpoints."""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        *,
        model: str,
        version: str = "1",
        timeout_seconds: float = 60.0,
        retry_attempts: int = 3,
        retry_backoff_seconds: float = 1.0,
    ) -> None:
        parsed = urlparse(api_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("api_url must be an absolute http(s) URL")
        path = parsed.path.rstrip("/")
        if not path:
            api_url = api_url.rstrip("/") + "/v1/embeddings"
        elif path == "/v1":
            api_url = api_url.rstrip("/") + "/embeddings"
        elif not path.endswith("/embeddings"):
            api_url = api_url.rstrip("/") + "/embeddings"
        if not isinstance(model, str) or not model.strip():
            raise ValueError("embedding model must be non-empty")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("embedding version must be non-empty")
        if not 1 <= float(timeout_seconds) <= 600:
            raise ValueError("timeout_seconds out of range")
        if type(retry_attempts) is not int or not 0 <= retry_attempts <= 5:
            raise ValueError("retry_attempts out of range")
        if not 0 <= float(retry_backoff_seconds) <= 30:
            raise ValueError("retry_backoff_seconds out of range")
        self.api_url = api_url
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.version = version.strip()
        self.timeout_seconds = float(timeout_seconds)
        self.retry_attempts = retry_attempts
        self.retry_backoff_seconds = float(retry_backoff_seconds)

    def capability_status(self) -> Mapping[str, CapabilityStatus]:
        return {
            "embedding": CapabilityStatus(
                "embedding", "ready", details={"provider": "openai_compatible", "model": self.model, "version": self.version, "endpoint_host": urlparse(self.api_url).hostname or ""}
            )
        }

    def embed(self, text: str) -> Sequence[float]:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("embedding text must be non-empty")
        payload = {"model": self.model, "input": text}
        headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "Stella/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        total_attempts = self.retry_attempts + 1
        endpoint_host = urlparse(self.api_url).hostname or "unknown"
        for attempt in range(1, total_attempts + 1):
            started = time.monotonic()
            request = Request(self.api_url, data=body, headers=headers, method="POST")
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    raw = response.read(16 * 1024 * 1024)
                decoded = json.loads(raw.decode("utf-8"))
                vector = _extract_embedding_vector(decoded)
                if len(vector) < 2 or any(not math.isfinite(value) for value in vector):
                    raise RuntimeError("embedding_vector_invalid")
            except HTTPError as exc:
                error_code = f"embedding_http_{exc.code}"
                retryable = exc.code in {408, 425, 429, 500, 502, 503, 504}
                if self._retry_or_raise(error_code, endpoint_host, attempt, total_attempts, retryable, started, exc):
                    continue
                raise AssertionError("unreachable")
            except (ssl.SSLError, socket.timeout, TimeoutError) as exc:
                if self._retry_or_raise("embedding_tls_or_timeout", endpoint_host, attempt, total_attempts, True, started, exc):
                    continue
                raise AssertionError("unreachable")
            except (URLError, ConnectionError, OSError) as exc:
                if self._retry_or_raise("embedding_network_error", endpoint_host, attempt, total_attempts, True, started, exc):
                    continue
                raise AssertionError("unreachable")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("embedding_response_invalid_json") from exc
            except RuntimeError:
                raise
            LOGGER.info(
                "stella_embedding_request_succeeded endpoint_host=%s model=%s version=%s attempt=%d/%d dimensions=%d elapsed_ms=%d",
                endpoint_host,
                self.model,
                self.version,
                attempt,
                total_attempts,
                len(vector),
                int((time.monotonic() - started) * 1000),
                extra={"endpoint_host": endpoint_host, "model": self.model, "version": self.version, "attempt": attempt, "attempts": total_attempts, "dimensions": len(vector)},
            )
            return vector
        raise AssertionError("unreachable")

    def _retry_or_raise(self, error_code: str, endpoint_host: str, attempt: int, total_attempts: int, retryable: bool, started: float, cause: BaseException) -> bool:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if retryable and attempt < total_attempts:
            delay = self.retry_backoff_seconds * (2 ** (attempt - 1))
            LOGGER.warning(
                "stella_embedding_request_retry endpoint_host=%s model=%s version=%s attempt=%d/%d elapsed_ms=%d error=%s retry_in_seconds=%s",
                endpoint_host,
                self.model,
                self.version,
                attempt,
                total_attempts,
                elapsed_ms,
                error_code,
                delay,
                extra={"endpoint_host": endpoint_host, "model": self.model, "version": self.version, "attempt": attempt, "attempts": total_attempts, "elapsed_ms": elapsed_ms, "error": error_code, "retry_in_seconds": delay},
            )
            if delay:
                time.sleep(delay)
            return True
        LOGGER.error(
            "stella_embedding_request_failed endpoint_host=%s model=%s version=%s attempt=%d/%d elapsed_ms=%d error=%s",
            endpoint_host,
            self.model,
            self.version,
            attempt,
            total_attempts,
            elapsed_ms,
            error_code,
            extra={"endpoint_host": endpoint_host, "model": self.model, "version": self.version, "attempt": attempt, "attempts": total_attempts, "elapsed_ms": elapsed_ms, "error": error_code},
        )
        raise RuntimeError(error_code) from cause


def _extract_embedding_vector(payload: Any) -> tuple[float, ...]:
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if isinstance(data, list) and data and isinstance(data[0], Mapping):
        raw = data[0].get("embedding")
    elif isinstance(data, Mapping):
        raw = data.get("embedding")
    elif isinstance(payload, Mapping):
        raw = payload.get("embedding")
    else:
        raw = None
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("embedding_response_missing_vector")
    try:
        return tuple(float(value) for value in raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("embedding_vector_invalid") from exc

