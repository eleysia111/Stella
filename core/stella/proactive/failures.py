from __future__ import annotations

import re
import errno
import socket
import ssl
from urllib.error import HTTPError, URLError


_TRANSIENT_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}
_TRANSIENT_ERROR_CODES = {
    "llm_network_error",
    "llm_tls_or_timeout",
    "provider_request_failed",
}
_NETWORK_ERRNOS = {
    errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET,
    errno.ENETDOWN, errno.ENETRESET, errno.ENETUNREACH,
    errno.EHOSTUNREACH, errno.ETIMEDOUT, errno.EPIPE,
}
_SAFE_ERROR_CODE = re.compile(r"(?:llm|provider|proactive|outbound|snapshot)_[a-z0-9_]{1,88}\Z")


def is_transient_infrastructure_failure(error: BaseException) -> bool:
    """Classify only provider/channel availability failures for the global circuit."""
    causes = getattr(error, "failure_causes", None)
    if causes is not None:
        return bool(causes) and all(is_transient_infrastructure_failure(item) for item in causes)

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, HTTPError):
            return current.code in _TRANSIENT_HTTP_STATUSES
        message = str(current).strip().casefold()
        match = re.fullmatch(r"(?:llm|provider)_http_(\d{3})", message)
        if match:
            return int(match.group(1)) in _TRANSIENT_HTTP_STATUSES
        if isinstance(current, (TimeoutError, ConnectionError, ssl.SSLError, socket.gaierror, socket.herror, URLError)):
            return True
        if isinstance(current, OSError) and current.errno in _NETWORK_ERRNOS:
            return True
        if getattr(current, "retryable", False) is True:
            return True

        if message in _TRANSIENT_ERROR_CODES:
            return True
        current = current.__cause__ or current.__context__
    return False


def safe_error_code(error: BaseException) -> str:
    """Return a stable machine code without copying arbitrary exception text to logs."""
    causes = getattr(error, "failure_causes", None)
    if causes:
        codes = tuple(safe_error_code(item) for item in causes)
        if len(set(codes)) == 1:
            return codes[0]
        return "multiple_outbound_failures"
    message = str(error).strip().casefold()
    if _SAFE_ERROR_CODE.fullmatch(message):
        return message
    return type(error).__name__


def error_site(error: BaseException) -> str:
    """Where it failed: ``module.function`` of the innermost Stella frame. Code only, never data."""
    site = ""
    trace = error.__traceback__
    while trace is not None:
        module = str(trace.tb_frame.f_globals.get("__name__") or "")
        if module == "stella" or module.startswith("stella."):
            site = f"{module.removeprefix('stella.')}.{trace.tb_frame.f_code.co_name}"
        trace = trace.tb_next
    return site[:96] or "external"


__all__ = ["error_site", "is_transient_infrastructure_failure", "safe_error_code"]
