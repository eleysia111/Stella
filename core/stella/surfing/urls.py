"""Desktop K49 (D27 §4.3): clean a link before it goes into the thought pool or out to anyone.

Short links (``b23.tv`` …) encode who shared them, so they must already be expanded by the
host's reader (K48 follows redirects under its SSRF rules); a short link that is still short
here is refused. Then:

- **known sites, allowlist**: a Bilibili video page keeps only ``p`` and ``t`` and becomes
  ``https://www.bilibili.com/video/<BV>/``; other Bilibili pages keep no parameters; a WeChat
  article (``mp.weixin.qq.com/s``) keeps only ``__biz``, ``mid``, ``idx``, ``sn`` (there ``mid``
  is the article number, not a user);
- **other sites, denylist**: known tracking parameters are removed, the rest is kept (an
  allowlist would break pages we do not know).

The fragment is always dropped, the host lower-cased, and only http / https accepted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SHORT_LINK_HOSTS = frozenset({"b23.tv", "bili2233.cn", "bili22.cn", "bili33.cn", "bili23.cn"})
BILIBILI_HOSTS = frozenset({"bilibili.com", "www.bilibili.com", "m.bilibili.com"})
WECHAT_ARTICLE_HOST = "mp.weixin.qq.com"
BILIBILI_VIDEO_KEEP = ("p", "t")
WECHAT_ARTICLE_KEEP = ("__biz", "mid", "idx", "sn")
# Removed on every other site; names compared lower-case. Only ever grows.
DENYLIST_EXACT = frozenset({"vd_source", "from", "from_source", "fbclid", "gclid", "igshid", "si", "is_from",
                            "timestamp", "unique_k", "ref", "ref_src"})
DENYLIST_PREFIXES = ("utm_", "spm", "share_")
_BV = re.compile(r"^/video/(BV[0-9A-Za-z]{10})/?$")
_AV = re.compile(r"^/video/(av\d+)/?$", re.IGNORECASE)
URL_PATTERN = re.compile(r"https?://[^\s<>\"'，。！？、；）】》]+", re.IGNORECASE)


@dataclass(frozen=True)
class CleanedUrl:
    url: str
    host: str
    rule: str            # "allowlist" | "denylist"
    removed_params: int
    kept_params: int


def _denied(name: str) -> bool:
    lowered = name.casefold()
    return lowered in DENYLIST_EXACT or lowered.startswith(DENYLIST_PREFIXES)


def clean_url(url: str) -> CleanedUrl | None:
    """The cleaned form of ``url``, or None (not http(s), no host, an unexpanded short link)."""
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").rstrip(".").casefold()
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.casefold()
    if scheme not in {"http", "https"} or not host or parts.username or parts.password:
        return None
    if host in SHORT_LINK_HOSTS:
        return None
    netloc = host if port is None else f"{host}:{port}"
    params = parse_qsl(parts.query, keep_blank_values=True)
    if host in BILIBILI_HOSTS:
        video = _BV.match(parts.path) or _AV.match(parts.path)
        if video:
            kept = [(k, v) for k, v in params if k in BILIBILI_VIDEO_KEEP]
            cleaned = urlunsplit(("https", "www.bilibili.com", f"/video/{video.group(1)}/", urlencode(kept), ""))
        else:
            kept = []
            cleaned = urlunsplit(("https", "www.bilibili.com", parts.path or "/", "", ""))
        return CleanedUrl(cleaned, "www.bilibili.com", "allowlist", len(params) - len(kept), len(kept))
    if host == WECHAT_ARTICLE_HOST and (parts.path == "/s" or parts.path.startswith("/s/")):
        kept = [(k, v) for k, v in params if k in WECHAT_ARTICLE_KEEP] if parts.path == "/s" else []
        cleaned = urlunsplit(("https", host, parts.path, urlencode(kept), ""))
        return CleanedUrl(cleaned, host, "allowlist", len(params) - len(kept), len(kept))
    kept = [(k, v) for k, v in params if not _denied(k)]
    cleaned = urlunsplit((scheme, netloc, parts.path or "/", urlencode(kept), ""))
    return CleanedUrl(cleaned, host, "denylist", len(params) - len(kept), len(kept))


def strip_urls(text: str) -> str:
    """Remove every http(s) address the model wrote; collapse what is left."""
    stripped = URL_PATTERN.sub("", str(text or ""))
    return "\n".join(line.rstrip() for line in stripped.splitlines()).strip()


def keep_allowed_urls(text: str, allowed) -> str:
    """Keep only addresses that are exactly one of ``allowed``; every other one is removed."""
    allowed = set(allowed or ())
    stripped = URL_PATTERN.sub(lambda match: match.group(0) if match.group(0) in allowed else "", str(text or ""))
    return "\n".join(line.rstrip() for line in stripped.splitlines()).strip()


def with_link(text: str, url: str) -> str:
    """Her words first, then the (cleaned) link on its own line; at most one link per message."""
    words = strip_urls(text)
    return f"{words}\n{url}" if words else url


__all__ = ["CleanedUrl", "SHORT_LINK_HOSTS", "URL_PATTERN", "clean_url", "keep_allowed_urls", "strip_urls",
           "with_link"]
