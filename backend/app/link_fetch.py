"""Desktop K48 (Q23): read the web page behind a link someone sent her in WeChat.

Core marks the link and decides whether it is read (only messages she will answer); this
module is the reader it calls (``StellaService.set_link_reader``). It returns
``{"status": "ok", "title", "text"}`` or ``{"status": <code>}`` and never raises.

Guards (V1.2 §K48 item 2):

* only ``http`` / ``https``, no user:password in the address;
* the host is resolved before every connection and **every** address it resolves to must be
  public: loopback, private, link-local, multicast, reserved, unspecified, shared (CGNAT) and
  IPv4 addresses hidden in IPv6 (mapped, 6to4, Teredo) are refused; the connection then goes
  to the checked address (Host header + TLS SNI keep the name), so DNS cannot be swapped
  between the check and the connection;
* redirects are followed by hand, at most 3, and each hop is checked again;
* 10 seconds in all, at most 2 MB of body, only ``text/html`` / ``text/plain``; no script runs;
* the title and up to 3000 characters of text are extracted with ``html.parser``;
* a result is cached under ``media_cache/links/`` by a hash of the address (only the extracted
  text, never the address or the raw page): ``ok`` for 24 hours, any failure for at most 10
  minutes (K56: a failure may be gone on the next try); timeouts are not cached. Failure entries
  left from before K56 are removed at startup (:func:`purge_failed_cache`).

The diagnostic ``link_fetch`` carries ``host``, ``status``, ``http_status``, ``elapsed_ms`` and
``chars`` only: never the full address (it may carry a token) and never the text.
"""
from __future__ import annotations

import codecs
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

logger = logging.getLogger("stella.desktop.link_fetch")

LINK_FETCH_TIMEOUT_SECONDS = 10.0
LINK_MAX_BODY_BYTES = 2 * 1024 * 1024
LINK_MAX_REDIRECTS = 3
LINK_TEXT_MAX_CHARS = 3000
LINK_TITLE_MAX_CHARS = 120
LINK_CACHE_SECONDS = 24 * 3600
# K56: a failure is kept only long enough not to fetch the same link twice for one message.
LINK_FAILURE_CACHE_SECONDS = 10 * 60
ACCEPTED_CONTENT_TYPES = frozenset({"text/html", "text/plain"})
# What ``read_link`` may answer; Core keeps the same codes (stella.media.links).
LINK_FETCH_STATUSES = ("ok", "timeout", "blocked_address", "too_large", "not_html", "http_error", "invalid_url",
                       "needs_login", "short_link")
# K53: a short link that did not land on a video may work later (budget, network); not cached.
_NOT_CACHED = frozenset({"timeout", "short_link"})
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) StellaDesktop/1.2 (+link preview)"
_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_.:-]{1,40})""", re.IGNORECASE)
_SPACES = re.compile(r"[ \t\r\f\v 　]+")
_BLANK_LINES = re.compile(r"\n\s*\n+")

Resolver = Callable[..., list]


class _Refused(Exception):
    def __init__(self, status: str, http_status: int | None = None) -> None:
        super().__init__(status)
        self.status = status
        self.http_status = http_status


# K53 (Q28): a TUN client in fake-ip mode answers every name with an address from this
# benchmarking block; the TUN then carries the connection out. It is not a LAN, so it is
# allowed — for a resolved name and for the same address written literally (one rule).
FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
# K53: names that only mean something on this machine or this network; refused before DNS.
_LOCAL_NAMES = frozenset({"localhost"})
_LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".intranet", ".corp", ".home", ".home.arpa", ".localhost")


def host_blocked(host: str) -> bool:
    """True for a local-only host name: ``localhost``, a single label, or a local suffix."""
    name = host.rstrip(".").casefold()
    return (not name or name in _LOCAL_NAMES or "." not in name
            or any(name.endswith(suffix) for suffix in _LOCAL_SUFFIXES))


def address_allowed(value: str) -> bool:
    """True only for a public unicast address (IPv4 inside IPv6 is unwrapped and checked too),
    or a TUN fake-ip address (K53)."""
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    candidates = [address]
    if isinstance(address, ipaddress.IPv6Address):
        for embedded in (address.ipv4_mapped, address.sixtofour, (address.teredo or (None, None))[1]):
            if embedded is not None:
                candidates.append(embedded)
        if address in ipaddress.ip_network("64:ff9b::/96"):  # NAT64 well-known prefix
            candidates.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    for item in candidates:
        if isinstance(item, ipaddress.IPv4Address) and item in FAKE_IP_NETWORK:
            continue
        if (not item.is_global or item.is_multicast or item.is_loopback or item.is_link_local
                or item.is_private or item.is_reserved or item.is_unspecified):
            return False
    return True


def _resolve(host: str, port: int, resolver: Resolver) -> str:
    """The address to connect to; refuses when any address of the name is not public."""
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        literal = True
    except ValueError:
        literal = False
    if literal:
        if not address_allowed(host):
            raise _Refused("blocked_address")
        return host
    if host_blocked(host):
        raise _Refused("blocked_address")
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise _Refused("http_error") from None
    addresses = [str(info[4][0]) for info in infos if info and len(info) > 4 and info[4]]
    if not addresses:
        raise _Refused("http_error")
    if not all(address_allowed(item) for item in addresses):
        raise _Refused("blocked_address")
    return addresses[0]


def _target(url: str) -> tuple[str, str, int, str]:
    """(host, Host header, port, address-less url) of an http(s) address, or refused."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise _Refused("invalid_url") from None
    scheme = parts.scheme.casefold()
    host = (parts.hostname or "").rstrip(".")
    if scheme not in {"http", "https"} or not host or parts.username is not None or parts.password is not None:
        raise _Refused("invalid_url")
    default = 443 if scheme == "https" else 80
    port = port or default
    header = host if port == default else f"{host}:{port}"
    if ":" in host and not header.startswith("["):
        header = f"[{host}]" if port == default else f"[{host}]:{port}"
    return host, header, port, urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))


def _pinned(url: str, address: str, port: int) -> str:
    parts = urlsplit(url)
    netloc = f"[{address}]" if ":" in address else address
    return urlunsplit((parts.scheme, f"{netloc}:{port}", parts.path or "/", parts.query, ""))


class _PageText(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "object", "canvas", "head"})
    _BLOCK = frozenset({"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section",
                        "article", "header", "footer", "blockquote", "pre", "table", "main", "aside", "nav"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.description = ""
        self._parts: list[str] = []
        self._skip = 0
        self._in_title = False
        self._size = 0

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            values = {key.casefold(): value or "" for key, value in attrs}
            name = (values.get("name") or values.get("property") or "").casefold()
            if name in {"description", "og:description"} and not self.description:
                self.description = values.get("content", "")
            elif name == "og:title" and not self.title:
                self.title = values.get("content", "")
        if tag in self._SKIP and tag != "head":
            self._skip += 1
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self._SKIP and tag != "head" and self._skip:
            self._skip -= 1
        if tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            if not self.title:
                self.title = data
            return
        if self._skip or self._size > LINK_TEXT_MAX_CHARS * 4:
            return
        self._parts.append(data)
        self._size += len(data)

    def text(self) -> str:
        return "".join(self._parts)


def _tidy(text: str, limit: int) -> str:
    lines = [_SPACES.sub(" ", line).strip() for line in text.replace("\r\n", "\n").split("\n")]
    return _BLANK_LINES.sub("\n", "\n".join(line for line in lines if line)).strip()[:limit]


def _decode(body: bytes, content_type: str) -> str:
    charset = ""
    for piece in content_type.split(";")[1:]:
        key, _, value = piece.partition("=")
        if key.strip().casefold() == "charset":
            charset = value.strip().strip("\"'")
    if not charset:
        found = _CHARSET.search(body[:4096])
        charset = found.group(1).decode("ascii", "ignore") if found else ""
    candidates = [charset] if charset else []
    candidates += ["utf-8", "gb18030"]
    for name in candidates:
        try:
            codecs.lookup(name)
            return body.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


def extract(body: bytes, content_type: str) -> tuple[str, str]:
    """(title, text) of a page: html.parser for HTML, the text itself for text/plain."""
    decoded = _decode(body, content_type)
    if content_type.split(";", 1)[0].strip().casefold() == "text/plain":
        return "", _tidy(decoded, LINK_TEXT_MAX_CHARS)
    parser = _PageText()
    try:
        parser.feed(decoded)
        parser.close()
    except Exception:  # html.parser is lenient; a broken page still gives what was read
        pass
    title = _tidy(parser.title, LINK_TITLE_MAX_CHARS)
    body_text = parser.text()
    description = _tidy(parser.description, 400)
    if description and description not in body_text:
        body_text = f"{description}\n{body_text}"
    return title, _tidy(body_text, LINK_TEXT_MAX_CHARS)


class LinkReader:
    """Callable reader handed to Core. Thread-safe: each call has its own client."""

    def __init__(self, cache_dir: Path | None, *, resolver: Resolver = socket.getaddrinfo,
                 transport: httpx.BaseTransport | None = None, clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time,
                 timeout_seconds: float = LINK_FETCH_TIMEOUT_SECONDS,
                 bilibili: Callable[..., dict[str, str] | None] | None = None,
                 bilibili_short: Callable[..., tuple[str, str | None]] | None = None) -> None:
        self._bilibili = bilibili
        self._bilibili_short = bilibili_short
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._resolver = resolver
        self._transport = transport
        self._clock = clock
        self._wall_clock = wall_clock
        self._timeout = timeout_seconds

    # -- cache ---------------------------------------------------------------------------
    def _cache_path(self, url: str) -> Path | None:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{hashlib.sha256(url.strip().encode('utf-8')).hexdigest()}.json"

    def _cached(self, url: str) -> dict[str, Any] | None:
        path = self._cache_path(url)
        if path is None or not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        keep = LINK_CACHE_SECONDS if value.get("status") == "ok" else LINK_FAILURE_CACHE_SECONDS
        try:
            age = self._wall_clock() - float(value.get("fetched_at", 0))
        except (TypeError, ValueError):
            return None
        if age > keep:
            return None
        result = {key: value[key] for key in ("status", "title", "text") if isinstance(value.get(key), str)}
        return result if result.get("status") in LINK_FETCH_STATUSES else None

    def _store(self, url: str, result: dict[str, Any]) -> None:
        path = self._cache_path(url)
        if path is None or result.get("status") in _NOT_CACHED:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps({**result, "fetched_at": self._wall_clock()}, ensure_ascii=False),
                                 encoding="utf-8")
            os.replace(temporary, path)
        except OSError as exc:
            logger.warning("link_fetch_cache_failed error_type=%s", type(exc).__name__,
                           extra={"error_type": type(exc).__name__})

    # -- fetch ---------------------------------------------------------------------------
    def __call__(self, url: str) -> dict[str, Any]:
        cached = self._cached(url)
        if cached is not None:
            return cached
        started = self._clock()
        host = ""
        http_status: int | None = None
        try:
            host = (urlsplit(str(url)).hostname or "").rstrip(".")
        except ValueError:
            pass
        try:
            result = self._fetch(str(url), started)
        except _Refused as refused:
            result = {"status": refused.status}
            http_status = refused.http_status
        except httpx.TimeoutException:
            result = {"status": "timeout"}
        except (httpx.HTTPError, OSError, ValueError):
            result = {"status": "http_error"}
        else:
            http_status = result.pop("_http_status", None)
        # K49: final_url goes to Core only; the cache never holds an address (K48).
        self._store(url, {key: value for key, value in result.items() if key != "final_url"})
        extra: dict[str, Any] = {"host": host.casefold()[:128], "status": result["status"],
                                 "elapsed_ms": int(max(0.0, self._clock() - started) * 1000),
                                 "chars": len(result.get("text", ""))}
        if http_status is not None:
            extra["http_status"] = http_status
        logger.info("link_fetch status=%s", result["status"], extra=extra)
        return result

    def _remaining(self, started: float) -> float:
        left = self._timeout - (self._clock() - started)
        if left <= 0:
            raise httpx.ReadTimeout("link fetch deadline")
        return left

    def _fetch(self, url: str, started: float) -> dict[str, Any]:
        with httpx.Client(transport=self._transport, follow_redirects=False, trust_env=False) as client:
            for _hop in range(LINK_MAX_REDIRECTS + 1):
                host, header, port, clean = _target(url)
                if self._bilibili_short is not None:
                    # K53: b23.tv / bili2233.cn are expanded by the Bilibili client (one GET, no
                    # redirect followed, in its budget). Client unavailable → read it as before.
                    outcome, landed = self._bilibili_short(clean, seconds=self._remaining(started))
                    if outcome == "ok" and landed:
                        url = landed
                        continue
                    if outcome == "short_link":
                        raise _Refused("short_link")
                if self._bilibili is not None:
                    # D27 §6.1 (K50): a Bilibili video is read through its API, not its page;
                    # paused, out of budget or out of time → the page as before.
                    read = self._bilibili(clean, seconds=self._remaining(started))
                    if read:
                        return {"status": "ok", "title": _tidy(read.get("title", ""), LINK_TITLE_MAX_CHARS),
                                "text": _tidy(read.get("text", ""), LINK_TEXT_MAX_CHARS), "final_url": clean}
                address = _resolve(host, port, self._resolver)
                left = self._remaining(started)
                request = client.build_request(
                    "GET", _pinned(clean, address, port),
                    headers={"Host": header, "User-Agent": _USER_AGENT,
                             "Accept": "text/html,text/plain;q=0.9", "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": host,
                                "timeout": {"connect": left, "read": left, "write": left, "pool": left}})
                response = client.send(request, stream=True)
                try:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location", "").strip()
                        if not location:
                            raise _Refused("http_error", response.status_code)
                        url = urljoin(clean, location)
                        continue
                    # K49: where the link really landed (a b23.tv short link → the video page).
                    return {**self._read(response, started), "final_url": clean}
                finally:
                    response.close()
        raise _Refused("http_error")  # more than LINK_MAX_REDIRECTS redirects

    def _read(self, response: httpx.Response, started: float) -> dict[str, Any]:
        status = response.status_code
        if status in {401, 403, 407}:
            raise _Refused("needs_login", status)
        if status >= 400 or status < 200:
            raise _Refused("http_error", status)
        content_type = response.headers.get("content-type", "")
        if content_type.split(";", 1)[0].strip().casefold() not in ACCEPTED_CONTENT_TYPES:
            raise _Refused("not_html", status)
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > LINK_MAX_BODY_BYTES:
            raise _Refused("too_large", status)
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > LINK_MAX_BODY_BYTES:
                raise _Refused("too_large", status)
            self._remaining(started)
        title, text = extract(bytes(body), content_type)
        # An empty text (a page drawn by script) is still "ok": Core then says she could not read it.
        return {"status": "ok", "title": title, "text": text, "_http_status": status}


def make_link_reader(data_dir: Path | str | None, *, bilibili=None, bilibili_short=None) -> LinkReader:
    cache = Path(data_dir) / "media_cache" / "links" if data_dir else None
    return LinkReader(cache, bilibili=bilibili, bilibili_short=bilibili_short)


def purge_failed_cache(data_dir) -> int:
    """K56, at startup: remove cached link results that are not ``ok`` (written before K56 kept
    failures for 24 hours). Only ``media_cache/links/*.json``; unreadable files are left alone.
    Returns how many were removed. Never raises."""
    directory = Path(data_dir) / "media_cache" / "links"
    removed = 0
    try:
        paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
    except OSError:
        return 0
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("status") != "ok":
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("link_cache_purge_failed error_type=%s", type(exc).__name__,
                               extra={"error_type": type(exc).__name__})
    if removed:
        logger.info("link_cache_purged count=%s", removed, extra={"count": removed})
    return removed


__all__ = ["FAKE_IP_NETWORK", "LINK_FAILURE_CACHE_SECONDS", "LINK_FETCH_STATUSES", "LinkReader",
           "address_allowed", "extract", "host_blocked", "make_link_reader", "purge_failed_cache"]
