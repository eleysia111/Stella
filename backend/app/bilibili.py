"""D27 §6 (K50): the Bilibili source — one read-only client for the whole machine.

Everything that reaches Bilibili goes through ``BilibiliService._get``:

- only ``GET``, only the allowlisted hosts and paths (every redirect hop is checked again);
- one request budget for the machine: at most ``HOUR_LIMIT`` requests per clock hour and
  ``GAP_SECONDS`` between any two — inside one D28 viewing session ``WATCH_GAP_SECONDS`` after
  its first request; video CDN requests count in the hour but take no gap; a QR login reserves
  ``LOGIN_REQUESTS`` of them;
- video CDN and preview-sprite addresses are accepted only when ``playurl`` / ``videoshot`` just
  returned them (D28 §2), and never carry a cookie;
- risk control, signing failures and three failures in a row pause the source for 24 hours.

The login cookies live in ``<data_dir>/surfing/bilibili.cred``, encrypted the same way as the
channel settings' real IDs (DPAPI for the current user; Fernet when the host supplies a key).
They are never logged, returned, exported or written to SQLite, and logging out deletes the file.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

logger = logging.getLogger("stella_desktop_api")  # the runtime log listens here

HOUR_LIMIT = 60               # D28 §0, user-accepted 2026-12-12 (was 30 in D27 §6.1)
GAP_SECONDS = 10.0
MEDIA_TTL_SECONDS = 7200      # R3 §1: lifetime of a playurl media address
WATCH_GAP_SECONDS = 1.5       # D28 §0: between API requests inside one viewing session
LOGIN_REQUESTS = 19          # 1 qr_generate + 18 qr_poll (D27 §6.3)
QR_POLLS = 18
QR_TTL_SECONDS = 180
PAUSE_SECONDS = 24 * 3600
KEY_TTL_SECONDS = 12 * 3600
FAILURES_TO_PAUSE = 3
TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 3
MAX_BODY_BYTES = 2 * 1024 * 1024
EXCERPT_MAX_CHARS = 600
SUBTITLE_MAX_CHARS = 2000
SEEN_KEEP = 200
DEFAULT_DAILY_READ_LIMIT = 5

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
REFERER = "https://www.bilibili.com/"

API, PASSPORT = "api.bilibili.com", "passport.bilibili.com"
ENDPOINTS: dict[str, tuple[str, str]] = {
    "buvid": (API, "/x/frontend/finger/spi"),
    "nav": (API, "/x/web-interface/nav"),
    "popular": (API, "/x/web-interface/popular"),
    "ranking": (API, "/x/web-interface/ranking/v2"),
    "up_uploads": (API, "/x/space/wbi/arc/search"),
    "view": (API, "/x/web-interface/view"),
    "hot_replies": (API, "/x/v2/reply/main"),
    "player": (API, "/x/player/wbi/v2"),
    "recommend": (API, "/x/web-interface/wbi/index/top/feed/rcmd"),
    "playurl": (API, "/x/player/wbi/playurl"),          # D28 §0
    "dm_list": (API, "/x/v1/dm/list.so"),
    "videoshot": (API, "/x/player/videoshot"),
    "qr_generate": (PASSPORT, "/x/passport-login/web/qrcode/generate"),
    "qr_poll": (PASSPORT, "/x/passport-login/web/qrcode/poll"),
}
SIGNED = frozenset({"up_uploads", "player", "recommend", "playurl"})
SUBTITLE_HOSTS = frozenset({"aisubtitle.hdslb.com", "i0.hdslb.com"})
# K53: Bilibili's short-link hosts; only a one-segment code path, only GET, never followed.
SHORT_HOSTS = frozenset({"b23.tv", "bili2233.cn"})
_SHORT_PATH = re.compile(r"^/[A-Za-z0-9]{1,16}/?$")
_ALLOWED = frozenset(ENDPOINTS.values())
LOGIN_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")
_BV = re.compile(r"^/video/(BV[0-9A-Za-z]{10})/?$")
_SKIPPED = frozenset({-404, 62002, 62004})
# The WBI key mixing order (R2 §4). Kept only here; a fixed input/output test guards it.
_MIXIN = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28,
          14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21,
          56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52)


class ReadOnlyViolation(RuntimeError):
    """A request that is not a GET to the allowlist. Raised before anything is sent."""


class Unavailable(Exception):
    """No request was sent: paused, out of budget, or a login holds the queue."""

    def __init__(self, reason_code: str, retry_at: str | None = None) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.retry_at = retry_at


class FetchFailed(Exception):
    def __init__(self, status: str, code: int | None = None) -> None:
        super().__init__(status)
        self.status = status
        self.code = code


class Skipped(Exception):
    """The video is gone, hidden or under review: skip it, not a failure (§6.5)."""


class LoginInProgress(Exception):
    pass


class LoginNotFound(Exception):
    pass


def check_request(method: str, url: str, media: Callable[[str], bool] | None = None) -> tuple[str, str]:
    """D27 §6.4: GET only, allowlisted host + path only. Returns ``(host, path)``. ``media`` says
    whether a video CDN / preview-sprite address was just handed out by ``playurl`` / ``videoshot``
    (D28 §0, §2); without it such addresses are refused."""
    if str(method).upper() != "GET":
        raise ReadOnlyViolation("method")
    parts = urlsplit(url)
    host = (parts.hostname or "").casefold()
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.username or parts.password:
        raise ReadOnlyViolation("target")
    if (host, parts.path) in _ALLOWED:
        return host, parts.path
    if host in SUBTITLE_HOSTS and parts.path.endswith(".json"):
        return host, parts.path
    if host in SHORT_HOSTS and _SHORT_PATH.match(parts.path):
        return host, parts.path
    if media is not None and media(url):
        from app.bilibili_video import is_cdn_host
        if is_cdn_host(host) or (host == "i0.hdslb.com" and parts.path.endswith((".jpg", ".webp"))):
            return host, parts.path
    raise ReadOnlyViolation("target")


def mixin_key(img_key: str, sub_key: str) -> str:
    raw = img_key + sub_key
    return "".join(raw[index] for index in _MIXIN if index < len(raw))[:32]


def sign(params: dict[str, Any], img_key: str, sub_key: str, *, wts: int) -> dict[str, str]:
    """R2 §4: add ``wts`` and ``w_rid``."""
    signed = {key: "".join(ch for ch in str(value) if ch not in "!'()*")
              for key, value in sorted({**params, "wts": wts}.items())}
    signed["w_rid"] = hashlib.md5((urlencode(signed) + mixin_key(img_key, sub_key)).encode()).hexdigest()
    return signed


def video_id(url: str) -> str | None:
    """The BV number of a ``www.bilibili.com/video/BV…`` page, else ``None``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.hostname or "").casefold() not in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
        return None
    match = _BV.match(parts.path)
    return match.group(1) if match else None


def qr_png(text: str) -> str:
    """D27 §6.3 Q27 = A: a PNG data URL (``qrcode`` + Pillow)."""
    import qrcode
    image = qrcode.make(text, border=2, box_size=8)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


_SHANGHAI = timezone(timedelta(hours=8))  # Asia/Shanghai has no DST; no tzdata needed


def _today(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, _SHANGHAI).date().isoformat()


class CredentialStore:
    """``<data_dir>/surfing/bilibili.cred``: the encrypted login cookies, nothing else."""

    def __init__(self, path: Path, encrypt: Callable[[str], str], decrypt: Callable[[str], str]) -> None:
        self.path = path
        self._encrypt, self._decrypt = encrypt, decrypt

    def save(self, cookies: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(self._encrypt(json.dumps(cookies)), encoding="ascii")
        os.replace(temporary, self.path)

    def load(self) -> dict[str, str] | None:
        """The cookies, or ``None``. A file that does not decrypt is deleted (§6.4)."""
        if not self.path.is_file():
            return None
        try:
            value = json.loads(self._decrypt(self.path.read_text(encoding="ascii")))
            if not isinstance(value, dict) or not value.get("SESSDATA"):
                raise ValueError("credential_shape")
            return {str(key): str(item) for key, item in value.items()}
        except Exception:
            self.delete()
            raise ValueError("credential_unreadable") from None

    def delete(self) -> None:
        for path in (self.path, self.path.with_name(self.path.name + ".tmp")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass


class BilibiliService:
    """The machine-wide Bilibili client, budget, pause state and QR login. Thread-safe."""

    def __init__(self, data_dir: Path | str, *, encrypt: Callable[[str], str], decrypt: Callable[[str], str],
                 settings: Callable[[str], dict[str, Any]] | None = None,
                 transport: httpx.BaseTransport | None = None, wall_clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        root = Path(data_dir) / "surfing"
        self.state_path = root / "bilibili-state.json"
        self.credentials = CredentialStore(root / "bilibili.cred", encrypt, decrypt)
        self._settings = settings or (lambda role_id: {})
        self._transport = transport
        self._clock, self._sleep = wall_clock, sleep
        self._lock = threading.RLock()
        self._state = self._read_state()
        self._keys: tuple[str, str, float] | None = None
        self._buvid: dict[str, str] | None = None
        self._login: dict[str, Any] | None = None
        self._login_reserved = 0
        self._wechat_watches = 0
        # D28 K59: what the host knows. ``vision()``: the active provider takes images
        # (supported / unsupported / unknown); ``native_ready()``: the video input test passed for
        # it; ``model_rejected()``: native mode was refused (two a day void the test).
        self.hooks: dict[str, Callable[..., Any]] = {"vision": lambda: "unknown", "native_ready": lambda: False,
                                                     "model_rejected": lambda: None}

    # ---- machine state (not secret: no cookie, no QR content) -----------------------------
    def _read_state(self) -> dict[str, Any]:
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_name(self.state_path.name + ".tmp")
            temporary.write_text(json.dumps(self._state, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self.state_path)
        except OSError as exc:
            logger.warning("bilibili_state_save_failed error_type=%s", type(exc).__name__,
                           extra={"error_type": type(exc).__name__})

    def _paused_until(self) -> float | None:
        until = self._state.get("paused_until")
        if isinstance(until, (int, float)) and until > self._clock():
            return float(until)
        if until is not None:
            self._state.update(paused_until=None, pause_reason=None, failures=0)
            self._save_state()
        return None

    def public_state(self) -> dict[str, Any]:
        """§6.2 read-only fields, the same for every role."""
        with self._lock:
            paused = self._paused_until()
            state = self._state.get("login_state")
            if state == "logged_in" and not self.credentials.path.is_file():
                state = "expired"
            return {"login_state": state if state in {"logged_in", "expired"} else "anonymous",
                    "logged_in_at": self._state.get("logged_in_at") if state == "logged_in" else None,
                    "paused_until": _iso(paused), "pause_reason": self._state.get("pause_reason") if paused else None}

    def _pause(self, reason: str) -> None:
        until = self._clock() + PAUSE_SECONDS
        self._state.update(paused_until=until, pause_reason=reason, failures=0)
        self._save_state()
        logger.warning("bilibili_paused reason=%s", reason, extra={"reason": reason, "paused_until": _iso(until)})

    def _failed(self) -> None:
        self._state["failures"] = int(self._state.get("failures") or 0) + 1
        if self._state["failures"] >= FAILURES_TO_PAUSE:
            self._pause("consecutive_failures")
        else:
            self._save_state()

    def _expire_login(self) -> None:
        self.credentials.delete()
        self._state.update(login_state="expired", logged_in_at=None)
        self._save_state()
        logger.info("bilibili_login state=expired", extra={"state": "expired"})

    # ---- the budget -----------------------------------------------------------------------
    def _hour(self) -> dict[str, Any]:
        key = int(self._clock() // 3600)
        hour = self._state.get("hour")
        if not isinstance(hour, dict) or hour.get("key") != key:
            hour = {"key": key, "used": 0}
            self._state["hour"] = hour
        return hour

    def remaining(self) -> int:
        with self._lock:
            return HOUR_LIMIT - int(self._hour()["used"])

    def _take(self, kind: str, deadline: float | None, *, spaced: bool = True, gap: float = GAP_SECONDS) -> None:
        """Reserve one request slot and wait for it; raise ``Unavailable`` instead of waiting long.
        ``spaced=False`` (K53 short link, video CDN): counts in the hour, outside the gap.
        ``gap`` is ``WATCH_GAP_SECONDS`` after the first request of a viewing session (D28 §0)."""
        with self._lock:
            paused = self._paused_until()
            if paused is not None:
                raise Unavailable("PAUSED", _iso(paused))
            if kind == "browse" and self._login is not None:
                raise Unavailable("LOGIN_IN_PROGRESS")
            if kind == "wechat_watch" and self._login is not None:
                raise Unavailable("LOGIN_IN_PROGRESS")
            if kind == "browse" and self._wechat_watches:
                raise Unavailable("BUSY")
            hour = self._hour()
            reserved = 0 if kind == "login" else self._login_reserved
            if int(hour["used"]) + 1 > HOUR_LIMIT - reserved:
                raise Unavailable("BUDGET_EXHAUSTED", _iso((hour["key"] + 1) * 3600))
            now = self._clock()
            at = max(now, float(self._state.get("last_at") or 0) + gap) if spaced else now
            if deadline is not None and at > deadline:
                raise Unavailable("BUSY")
            hour["used"] = int(hour["used"]) + 1
            if spaced:
                self._state["last_at"] = at
            if kind == "login" and self._login_reserved > 0:
                self._login_reserved -= 1
            self._save_state()
        if at > now:
            self._sleep(at - now)
            # Another in-flight request may have hit risk control while this slot waited.
            with self._lock:
                paused = self._paused_until()
                if paused is not None:
                    raise Unavailable("PAUSED", _iso(paused))

    # ---- the one request entry --------------------------------------------------------------
    def _cookies(self, endpoint: str) -> dict[str, str]:
        if endpoint in {"qr_generate", "qr_poll"}:
            return {}
        if self._state.get("login_state") == "logged_in":
            try:
                saved = self.credentials.load()
            except ValueError:
                saved = None
                self._expire_login()
            if saved:
                return saved
        return dict(self._buvid or {})

    def _get(self, endpoint: str, params: dict[str, Any] | None = None, *, kind: str,
             deadline: float | None = None, url: str | None = None, counts: bool = True,
             want_cookies: bool = False, gap: float = GAP_SECONDS) -> Any:
        """GET one allowlisted endpoint. Returns ``data`` (and the response cookies when asked)."""
        target = url or "https://{}{}".format(*ENDPOINTS[endpoint])
        check_request("GET", target)
        self._take(kind, deadline, gap=gap)
        # The subtitle file sits on a CDN host: like a browser, no bilibili.com cookie goes there.
        cookies = {} if url is not None or endpoint in {"playurl", "videoshot"} else self._cookies(endpoint)
        started = time.monotonic()
        status, code = "ok", None
        try:
            payload, received = self._send(target, params, cookies, deadline if kind in {"browse", "wechat_watch"} else None)
            code = payload.get("code") if isinstance(payload, dict) else None
            if url is not None:  # a subtitle file is plain JSON, not an envelope
                return payload
            if not isinstance(code, int):
                raise FetchFailed("invalid_response")
            if code == -412 or (code == -352 and (kind == "wechat_watch" or endpoint not in SIGNED or endpoint == "playurl")):
                raise FetchFailed("risk_control", code)
            if code in (-403, -352) and endpoint in SIGNED:
                raise FetchFailed("sign_failed", code)
            if code == -101 and endpoint != "nav":
                raise FetchFailed("not_logged_in", code)
            if code in _SKIPPED:
                raise Skipped()
            if code != 0 and not (endpoint == "nav" and code == -101):
                raise FetchFailed("http_error", code)
            data = payload.get("data")
            with self._lock:
                if self._state.get("failures"):
                    self._state["failures"] = 0
                    self._save_state()
            return (data, received) if want_cookies else data
        except FetchFailed as failure:
            status, code = failure.status, failure.code if failure.code is not None else code
            with self._lock:
                if status == "risk_control":
                    self._pause("risk_control")
                elif status == "not_logged_in":
                    if self._state.get("login_state") == "logged_in":
                        self._expire_login()
                elif status != "sign_failed" and counts:
                    self._failed()
            raise
        finally:
            extra: dict[str, Any] = {"endpoint": "subtitle" if url is not None else endpoint, "status": status,
                                     "elapsed_ms": int((time.monotonic() - started) * 1000)}
            if isinstance(code, int):
                extra["code"] = code
            logger.info("bilibili_fetch endpoint=%s status=%s", extra["endpoint"], status, extra=extra)

    def _send(self, target: str, params: dict[str, Any] | None, cookies: dict[str, str],
              deadline: float | None = None) -> tuple[Any, dict]:
        try:
            with httpx.Client(transport=self._transport, follow_redirects=False, trust_env=False,
                              timeout=TIMEOUT_SECONDS, cookies=cookies) as client:
                for _hop in range(MAX_REDIRECTS + 1):
                    remaining = TIMEOUT_SECONDS if deadline is None else min(TIMEOUT_SECONDS, deadline - self._clock())
                    if remaining <= 0:
                        raise FetchFailed("timeout")
                    response = client.get(target, params=params, timeout=remaining,
                                          headers={"User-Agent": USER_AGENT, "Referer": REFERER})
                    if response.status_code in {301, 302, 303, 307, 308}:
                        target = urljoin(target, response.headers.get("location", ""))
                        check_request("GET", target)
                        params = None
                        continue
                    break
                else:
                    raise FetchFailed("http_error")
                if response.status_code == 412:
                    raise FetchFailed("risk_control")
                if response.status_code != 200:
                    raise FetchFailed("http_error")
                if len(response.content) > MAX_BODY_BYTES:
                    raise FetchFailed("invalid_response")
                try:
                    payload = response.json()
                except ValueError:
                    raise FetchFailed("invalid_response") from None
                return payload, {key: value for key, value in response.cookies.items()}
        except httpx.TimeoutException:
            raise FetchFailed("timeout") from None
        except httpx.HTTPError:
            raise FetchFailed("http_error") from None

    # ---- helpers on top of _get ----------------------------------------------------------
    def _ensure_buvid(self, kind: str, deadline: float | None) -> None:
        if self._buvid is not None or self._state.get("login_state") == "logged_in":
            return
        if deadline is not None:
            return  # a reply is waiting: one more request plus its gap does not fit; go without
        data = self._get("buvid", kind=kind, deadline=deadline)
        if not isinstance(data, dict) or not data.get("b_3"):
            raise FetchFailed("invalid_response")
        self._buvid = {"buvid3": str(data["b_3"]), "buvid4": str(data.get("b_4") or "")}

    def _wbi_keys(self, kind: str, deadline: float | None, gap: float = GAP_SECONDS) -> tuple[str, str]:
        if self._keys is not None and self._clock() - self._keys[2] < KEY_TTL_SECONDS:
            return self._keys[0], self._keys[1]
        data = self._get("nav", kind=kind, deadline=deadline, gap=gap)
        image = data.get("wbi_img") if isinstance(data, dict) else None
        names = [Path(urlsplit(str((image or {}).get(name) or "")).path).stem for name in ("img_url", "sub_url")]
        if len(names[0]) != 32 or len(names[1]) != 32:
            raise FetchFailed("sign_failed")
        self._keys = (names[0], names[1], self._clock())
        return names[0], names[1]

    def _signed(self, endpoint: str, params: dict[str, Any], *, kind: str, deadline: float | None = None,
                counts: bool = True, gap: float = GAP_SECONDS) -> Any:
        """§6.5: a signing failure gets fresh keys and one more try, then a 24-hour pause."""
        for attempt in range(2):
            try:
                img, sub = self._wbi_keys(kind, deadline, gap)
                return self._get(endpoint, sign(params, img, sub, wts=int(self._clock())), kind=kind,
                                 deadline=deadline, counts=counts, gap=gap)
            except FetchFailed as failure:
                if failure.status != "sign_failed":
                    raise
                self._keys = None
                if attempt:
                    with self._lock:
                        self._pause("sign_failed")
                    raise
        raise FetchFailed("sign_failed")  # pragma: no cover

    def _logged_in(self) -> bool:
        return self._state.get("login_state") == "logged_in" and self.credentials.path.is_file()

    def _video(self, bvid: str, *, kind: str, deadline: float | None) -> tuple[str, str] | None:
        """``view`` + hot replies (+ subtitle when logged in): ``(title, text)``; ``None`` to skip.
        With a ``deadline`` (K48: a reply is waiting) only ``view`` is required; the rest is added
        when the 10-second gap still fits before it."""
        self._ensure_buvid(kind, deadline)
        try:
            view = self._get("view", {"bvid": bvid}, kind=kind, deadline=deadline)
        except Skipped:
            return None
        if not isinstance(view, dict) or not view.get("title"):
            raise FetchFailed("invalid_response")
        title = str(view["title"])[:200]
        parts = [str(view.get("desc") or "").strip()]
        try:
            replies = self._get("hot_replies", {"type": 1, "oid": view.get("aid"), "mode": 3, "ps": 5},
                                kind=kind, deadline=deadline)
            for row in ((replies or {}).get("replies") or [])[:5]:
                message = str(((row or {}).get("content") or {}).get("message") or "").strip()
                if message:
                    parts.append(message)
        except (Skipped, FetchFailed, Unavailable):
            pass
        if self._logged_in() and view.get("cid"):
            parts.append(self._subtitle(bvid, view["cid"], kind=kind, deadline=deadline))
        return title, "\n".join(part for part in parts if part)

    def _subtitle(self, bvid: str, cid: Any, *, kind: str, deadline: float | None) -> str:
        """§6.5: no subtitle, or one that does not load, is not a failure."""
        try:
            player = self._signed("player", {"bvid": bvid, "cid": cid}, kind=kind, deadline=deadline, counts=False)
            rows = ((player or {}).get("subtitle") or {}).get("subtitles") or []
            address = str((rows[0] if rows else {}).get("subtitle_url") or "")
            if not address:
                return ""
            if address.startswith("//"):
                address = "https:" + address
            body = self._get("subtitle", kind=kind, deadline=deadline, url=address, counts=False)
            lines = [str((row or {}).get("content") or "") for row in (body or {}).get("body") or []]
            return "".join(lines)[:SUBTITLE_MAX_CHARS]
        except (Skipped, FetchFailed, ReadOnlyViolation, Unavailable):
            return ""

    # ---- D28 (K58): a viewing session ------------------------------------------------------
    def session(self, kind: str, deadline: float | None = None) -> "WatchSession":
        """One viewing (D28 §0): its first API request keeps the 10 s gap, the rest 1.5 s."""
        return WatchSession(self, kind, deadline)

    def _fetch_bytes(self, label: str, url: str, *, kind: str, deadline: float | None, max_bytes: int,
                     byte_range: tuple[int, int] | None = None, params: dict[str, Any] | None = None,
                     gap: float = GAP_SECONDS, cdn: bool = False,
                     media_urls: frozenset[str] = frozenset()) -> tuple[bytes, int | None]:
        """GET raw bytes (danmaku XML, a video range, a preview sprite). CDN requests count in the
        hour, take no gap, carry no cookie; ``max_bytes`` is enforced while reading (decoded)."""
        if cdn:
            from app.bilibili_video import is_cdn_host
            host, path = check_request("GET", url, media_urls.__contains__)
            allowed_host = is_cdn_host(host)
            if label == "videoshot_image":
                allowed_host = host == "i0.hdslb.com" and path.endswith((".jpg", ".webp"))
            if url not in media_urls or not allowed_host:
                raise ReadOnlyViolation("target")
        else:
            check_request("GET", url)
        self._take(kind, deadline, spaced=not cdn, gap=gap)
        headers = {"User-Agent": USER_AGENT, "Referer": REFERER}
        if byte_range is not None:
            headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
        cookies = {} if cdn or label == "dm_list" else self._cookies(label)
        started = time.monotonic()
        status, size = "ok", 0
        try:
            try:
                with httpx.Client(transport=self._transport, follow_redirects=False, trust_env=False,
                                  timeout=min(TIMEOUT_SECONDS, max(0.001, deadline - self._clock()))
                                  if deadline is not None else TIMEOUT_SECONDS, cookies=cookies) as client:
                    with client.stream("GET", url, params=params, headers=headers) as response:
                        if response.status_code == 412:
                            raise FetchFailed("risk_control")
                        if response.status_code not in ((200, 206) if byte_range else (200,)):
                            raise FetchFailed("http_error")
                        total = expected_size = None
                        if byte_range:
                            content_range = response.headers.get("content-range", "")
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                            if match:
                                first, last, total = map(int, match.groups())
                                if last < first or first != byte_range[0] or last > byte_range[1] or last >= total:
                                    raise FetchFailed("invalid_response")
                                expected_size = last - first + 1
                            elif content_range or (response.status_code == 200 and byte_range[0] != 0):
                                raise FetchFailed("invalid_response")
                        chunks = []
                        for chunk in response.iter_bytes():
                            if deadline is not None and self._clock() >= deadline:
                                raise FetchFailed("timeout")
                            size += len(chunk)
                            if size > max_bytes:
                                raise FetchFailed("too_large")
                            chunks.append(chunk)
                        if expected_size is not None and size != expected_size:
                            raise FetchFailed("invalid_response")
                        return b"".join(chunks), total
            except httpx.TimeoutException:
                raise FetchFailed("timeout") from None
            except httpx.HTTPError:
                raise FetchFailed("http_error") from None
        except FetchFailed as failure:
            status = failure.status
            with self._lock:
                if status == "risk_control":
                    self._pause("risk_control")
                elif not cdn and status in {"timeout", "http_error"}:
                    self._failed()
            raise
        finally:
            band = "under_1mb" if size < 1024 * 1024 else "1_to_5mb" if size < 5 * 1024 * 1024 else "over_5mb"
            extra = {"endpoint": label, "status": status, "elapsed_ms": int((time.monotonic() - started) * 1000),
                     "bytes_band": band}
            logger.info("bilibili_fetch endpoint=%s status=%s", label, status, extra=extra)

    def wechat_watch_guard(self, role_id: str) -> str | None:
        source = ((self._settings(role_id) or {}).get("sources") or {}).get("bilibili") or {}
        if not source.get("watch_frames", True):
            return "disabled"
        with self._lock:
            if self._paused_until() is not None:
                return "paused"
            # D28 §0: allow for the upper estimate of one storyboard, after QR reservations.
            if self.remaining() - self._login_reserved < 10:
                return "budget"
        # The videoshot fallback uses Pillow, independent of the ffmpeg executable.
        from importlib.util import find_spec
        if find_spec("PIL") is None:
            return "decoder_missing"
        return None

    def wechat_preview(self, url: str, role_id: str, group: bool, deadline: float):
        """Return None for ordinary K48 links. A watch ticket stays in memory until delivery."""
        try:
            short = urlsplit(url).hostname in SHORT_HOSTS
        except ValueError:
            return None
        bvid = video_id(url)
        if not short and not bvid:
            return None
        reason = self.wechat_watch_guard(role_id)
        if reason in {"paused", "budget"}:
            # Never let the generic page reader bypass a pause or an exhausted budget.
            return {"status": "not_read", "skip": "group_chat" if group else reason}
        if group or reason:
            return {"legacy": True, "skip": "group_chat" if group else reason}
        left = deadline - time.monotonic()
        if left <= 0:
            return {"status": "timeout"}
        if short:
            status, landed = self.expand_short(url, seconds=left)
            if status != "ok":
                reason = self.wechat_watch_guard(role_id)
                if reason in {"paused", "budget"}:
                    return {"status": "not_read", "skip": reason}
                return {"legacy": True, "skip": reason or "short_link"}
            url, bvid = landed, video_id(landed)
        preview = {"status": "not_read", "bvid": bvid, "final_url": url}
        try:
            session = self.session("wechat_watch", self._clock() + max(0, deadline - time.monotonic()))
            view = session.view(bvid)
        except Skipped:
            return {"status": "not_read"}
        except (FetchFailed, Unavailable):
            pass  # The card still supplies the first reply; check for risk control below.
        else:
            preview.update(status="ok", title=str(view.get("title") or ""),
                           text=str(view.get("desc") or view.get("title") or ""), view=view)
        preview["skip"] = self.wechat_watch_guard(role_id)
        return preview

    def watch_wechat(self, ticket: dict, role_id: str, cancelled):
        """D28 §11 (K69): no cutoff from receipt; ``watch`` times its own fetch window and the
        storyboard, with the role's §11.7 settings. Core times the model call."""
        from app.bilibili_watch import watch

        reason = self.wechat_watch_guard(role_id)
        if reason:
            logger.warning("video_watch_failed", extra={"trigger": "wechat_link", "reason": reason, "phase": "fetch",
                                                        "elapsed_ms": 0})
            return None
        source = ((self._settings(role_id) or {}).get("sources") or {}).get("bilibili") or {}
        with self._lock:
            self._wechat_watches += 1
        try:
            return watch(self, ticket["bvid"], role_id=role_id, settings={"watch": source.get("watch")}, wechat=True,
                         preview=ticket.get("view"), cancelled=cancelled)
        except (Unavailable, FetchFailed, Skipped):
            return None  # watch recorded the classified failure; Core still has the card.
        finally:
            with self._lock:
                self._wechat_watches -= 1

    # ---- K48: a Bilibili video link someone sent ----------------------------------------
    def read_link(self, url: str, *, seconds: float) -> dict[str, str] | None:
        """D27 §6.1: ``{"title", "text"}`` from the API, or ``None`` to fall back to the web page
        (paused, budget used up, a login waiting, or no time left). Never raises."""
        bvid = video_id(url)
        if bvid is None:
            return None
        try:
            found = self._video(bvid, kind="link", deadline=self._clock() + max(0.0, seconds))
        except (Unavailable, FetchFailed, Skipped, ReadOnlyViolation):
            return None
        if found is None:
            return None
        return {"title": found[0], "text": found[1][:3000]}

    # ---- K53: a b23.tv / bili2233.cn short link ------------------------------------------
    def expand_short(self, url: str, *, seconds: float) -> tuple[str, str | None]:
        """One GET, no redirect followed, ``Location`` read. Returns ``("ok", video page)``,
        ``("short_link", None)`` when it does not land on a video page or Bilibili did not
        answer, or ``("unavailable", None)`` when the client cannot send now (paused, budget,
        no time left) — the caller then reads it as before. Never raises."""
        try:
            parts = urlsplit(url)
        except ValueError:
            return "short_link", None
        if (parts.hostname or "").casefold() not in SHORT_HOSTS:
            return "unavailable", None
        target = urlunsplit(("https", (parts.hostname or "").casefold(), parts.path, "", ""))
        try:
            check_request("GET", target)
            # b23.tv is not the API host: it counts in the hour (D27 §6.1) but does not push the
            # 10 s gap, so the view request after it still fits in K48's 10 seconds.
            self._take("link", self._clock() + max(0.0, seconds), spaced=False)
        except ReadOnlyViolation:
            return "short_link", None
        except Unavailable:
            return "unavailable", None
        started = time.monotonic()
        status, landed = "ok", None
        try:
            with httpx.Client(transport=self._transport, follow_redirects=False, trust_env=False,
                              timeout=TIMEOUT_SECONDS) as client:
                response = client.get(target, headers={"User-Agent": USER_AGENT, "Referer": REFERER})
            if response.status_code == 412:
                with self._lock:
                    self._pause("risk_control")
                return "short_link", None
            location = urljoin(target, response.headers.get("location", "")) \
                if response.status_code in {301, 302, 303, 307, 308} else ""
            bvid = video_id(location) if location else None
            if bvid is None:
                status = "invalid_response"
            else:
                landed = f"https://www.bilibili.com/video/{bvid}/"
        except httpx.TimeoutException:
            status = "timeout"
        except httpx.HTTPError:
            status = "http_error"
        with self._lock:
            if status in {"timeout", "http_error"}:
                self._failed()
            elif self._state.get("failures"):
                self._state["failures"] = 0
                self._save_state()
        logger.info("bilibili_fetch endpoint=short_link status=%s", status,
                    extra={"endpoint": "short_link", "status": status,
                           "elapsed_ms": int((time.monotonic() - started) * 1000)})
        return ("ok", landed) if landed else ("short_link", None)

    # ---- §6.1: she browses ---------------------------------------------------------------
    def _settings_for(self, role_id: str) -> dict[str, Any]:
        value = self._settings(role_id)
        if not isinstance(value, dict) or value.get("enabled") is not True:
            return {}
        source = (value.get("sources") or {}).get("bilibili") or {}
        return source if source.get("enabled") is True else {}

    def _candidates(self, source: tuple[str, str], kind: str) -> list[dict[str, Any]]:
        name, value = source
        if name == "recommend":
            data = self._signed("recommend", {"ps": 12, "fresh_type": 3}, kind=kind)
            rows = (data or {}).get("item") or []
        elif name == "up":
            data = self._signed("up_uploads", {"mid": value, "ps": 10, "pn": 1}, kind=kind)
            rows = (((data or {}).get("list") or {}).get("vlist")) or []
        elif name == "zone":
            data = self._get("ranking", {"rid": value, "type": "all"}, kind=kind)
            rows = (data or {}).get("list") or []
        else:
            data = self._get("popular", {"ps": 20, "pn": 1}, kind=kind)
            rows = (data or {}).get("list") or []
        found = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("bvid"), str):
                continue
            found.append({"bvid": row["bvid"], "text": " ".join(str(row.get(key) or "") for key in (
                "title", "desc", "description", "tname", "pid_name_v2"))})
        return found

    def browse(self, role_id: str, interests: list[str]) -> dict[str, Any] | None:
        """One video for this role, or ``None``. Blocking; the Core loop calls it off the event loop."""
        settings = self._settings_for(role_id)
        if not settings:
            return None
        limit = settings.get("daily_read_limit", DEFAULT_DAILY_READ_LIMIT)
        with self._lock:
            reads = self._state.setdefault("reads", {})
            mine = reads.get(role_id) if isinstance(reads.get(role_id), dict) else {}
            today = _today(self._clock())
            count = int(mine.get("count") or 0) if mine.get("day") == today else 0
            seen = [str(item) for item in mine.get("seen") or []]
            if count >= int(limit):
                return None
        sources: list[tuple[str, str]] = [("recommend", "")] if self._logged_in() else []
        sources += [("up", str(uid)) for uid in settings.get("up_uids") or []]
        sources += [("zone", str(zone)) for zone in settings.get("zones") or []]
        if not sources:
            sources = [("popular", "")]
        source = sources[count % len(sources)]
        try:
            self._ensure_buvid("browse", None)
            rows = [row for row in self._candidates(source, "browse") if row["bvid"] not in seen]
            if not rows:
                return None
            tags = [tag.casefold() for tag in interests if tag]
            best = max(rows, key=lambda row: sum(tag in row["text"].casefold() for tag in tags))
            if settings.get("watch_frames", True) is not False:
                # D28 §1.2 (K59): watch it (storyboard, or the whole video in native mode).
                from app.bilibili_watch import watch
                found = watch(self, best["bvid"], role_id=role_id, settings=settings)
            else:
                logger.warning("video_watch_failed", extra={"trigger": "surfing", "reason": "disabled"})
                pair = self._video(best["bvid"], kind="browse", deadline=None)
                found = None if pair is None else {"title": pair[0], "excerpt": pair[1][:EXCERPT_MAX_CHARS]}
        except (Unavailable, FetchFailed, Skipped, ReadOnlyViolation):
            return None
        with self._lock:
            reads = self._state.setdefault("reads", {})
            current = reads.get(role_id) if isinstance(reads.get(role_id), dict) else {}
            same_day = current.get("day") == today
            reads[role_id] = {"day": today, "count": (int(current.get("count") or 0) if same_day else 0)
                              + (1 if found else 0),
                              "seen": ([*(current.get("seen") or []), best["bvid"]])[-SEEN_KEEP:]}
            self._save_state()
        if found is None:
            return None
        return {**found, "url": f"https://www.bilibili.com/video/{best['bvid']}/"}

    def take_native(self, role_id: str, limit: int) -> bool:
        """D28 §4.2 step 6: one native viewing from today's ``native_video_daily_limit``. A
        viewing that then falls back to the storyboard still used it up."""
        with self._lock:
            today = _today(self._clock())
            native = self._state.setdefault("native", {})
            mine = native.get(role_id) if isinstance(native.get(role_id), dict) else {}
            count = int(mine.get("count") or 0) if mine.get("day") == today else 0
            if count >= int(limit):
                return False
            native[role_id] = {"day": today, "count": count + 1}
            self._save_state()
            return True

    # ---- §6.3: QR login ------------------------------------------------------------------
    def start_login(self) -> dict[str, Any]:
        with self._lock:
            if self._login is not None and self._login["expires_at"] > self._clock():
                raise LoginInProgress()
            self._end_login()
            paused = self._paused_until()
            if paused is not None:
                raise Unavailable("PAUSED", _iso(paused))
            hour = self._hour()
            if HOUR_LIMIT - int(hour["used"]) < LOGIN_REQUESTS:
                raise Unavailable("BUDGET_EXHAUSTED", _iso((hour["key"] + 1) * 3600))
            self._login_reserved = LOGIN_REQUESTS
            self._login = {"id": secrets.token_urlsafe(12), "key": None, "state": "waiting", "polls": 0,
                           "last_poll": self._clock(), "expires_at": self._clock() + QR_TTL_SECONDS}
        try:
            data = self._get("qr_generate", kind="login")
            address, key = str((data or {}).get("url") or ""), str((data or {}).get("qrcode_key") or "")
            if not address or not key:
                raise FetchFailed("invalid_response")
            image = qr_png(address)
        except (FetchFailed, Skipped, ReadOnlyViolation):
            with self._lock:
                self._end_login()
            raise Unavailable("UPSTREAM_ERROR") from None
        except Unavailable:
            with self._lock:
                self._end_login()
            raise
        with self._lock:
            self._login.update(key=key, expires_at=self._clock() + QR_TTL_SECONDS, last_poll=self._clock())
            return {"login_id": self._login["id"], "qr_image": image, "expires_at": _iso(self._login["expires_at"])}

    def _end_login(self) -> None:
        self._login = None
        self._login_reserved = 0

    def poll_login(self, login_id: str) -> dict[str, str]:
        with self._lock:
            login = self._login
            if login is None or not secrets.compare_digest(str(login_id), login["id"]):
                raise LoginNotFound()
            now = self._clock()
            if now >= login["expires_at"] or login["polls"] >= QR_POLLS:
                self._end_login()
                return {"state": "expired"}
            if now - login["last_poll"] < GAP_SECONDS:
                return {"state": login["state"]}
            login["polls"] += 1
            login["last_poll"] = now
            key = login["key"]
        try:
            data, cookies = self._get("qr_poll", {"qrcode_key": key}, kind="login", want_cookies=True)
        except (FetchFailed, Skipped, Unavailable, ReadOnlyViolation):
            with self._lock:
                return {"state": login["state"]}
        code = (data or {}).get("code")
        with self._lock:
            if self._login is not login:
                raise LoginNotFound()
            if code == 0:
                saved = {name: cookies[name] for name in LOGIN_COOKIES if cookies.get(name)}
                if not saved.get("SESSDATA"):
                    return {"state": login["state"]}
                saved.update(self._buvid or {})
                self.credentials.save(saved)
                self._state.update(login_state="logged_in", logged_in_at=_iso(self._clock()))
                self._save_state()
                self._end_login()
                logger.info("bilibili_login state=logged_in", extra={"state": "logged_in"})
                return {"state": "logged_in"}
            if code == 86038:
                self._end_login()
                return {"state": "expired"}
            login["state"] = "scanned" if code == 86090 else "waiting"
            return {"state": login["state"]}

    def logout(self) -> None:
        with self._lock:
            self._end_login()
            self.credentials.delete()
            self._state.update(login_state="anonymous", logged_in_at=None)
            self._save_state()
        logger.info("bilibili_login state=logged_out", extra={"state": "logged_out"})


class WatchSession:
    """D28 §3 / §4.2: the requests of one viewing. Raises ``Unavailable`` / ``FetchFailed`` /
    ``Skipped`` like the client; the caller decides what a failure means for her."""

    def __init__(self, service: BilibiliService, kind: str, deadline: float | None) -> None:
        self.service, self.kind, self.deadline = service, kind, deadline
        self.cancelled = None
        self.requests = 0
        self.bytes = 0
        self.stream_urls = frozenset()
        self.sprite_urls = frozenset()
        self.expires_at = self.service._clock() + MEDIA_TTL_SECONDS
        self.media_total: int | None = None

    def _check_cancelled(self):
        if self.cancelled and self.cancelled.is_set():
            raise Unavailable("BUSY")

    def _gap(self) -> float:
        self._check_cancelled()
        self.requests += 1
        return GAP_SECONDS if self.requests == 1 else WATCH_GAP_SECONDS

    def view(self, bvid: str) -> dict[str, Any]:
        self.service._ensure_buvid(self.kind, self.deadline)
        data = self.service._get("view", {"bvid": bvid}, kind=self.kind, deadline=self.deadline, gap=self._gap())
        if not isinstance(data, dict) or not data.get("cid"):
            raise FetchFailed("invalid_response")
        return data

    def playurl(self, bvid: str, cid: Any, max_height: int = 360) -> dict[str, Any]:
        from app.bilibili_video import pick_streams, quality_id
        self.max_height = max_height
        qn = max(32, quality_id(max_height))
        data = self.service._signed("playurl", {"bvid": bvid, "cid": cid, "qn": qn, "fnval": 16, "fourk": 0},
                                    kind=self.kind, deadline=self.deadline, gap=self._gap())
        if not isinstance(data, dict):
            raise FetchFailed("invalid_response")
        video, audio = pick_streams(data, max_height)
        self.stream_urls = frozenset(url for stream in (video, audio) if stream for url in stream.urls)
        return data

    def hot_replies(self, aid: Any) -> list[str]:
        """Up to 5 hot comments; none, or a failure, is not a failure of the viewing."""
        try:
            data = self.service._get("hot_replies", {"type": 1, "oid": aid, "mode": 3, "ps": 5}, kind=self.kind,
                                     deadline=self.deadline, gap=self._gap())
        except (Skipped, FetchFailed):
            return []
        rows = ((data or {}).get("replies") or [])[:5]
        found = [str(((row or {}).get("content") or {}).get("message") or "").strip() for row in rows]
        return [text for text in found if text]

    def subtitle(self, bvid: str, cid: Any) -> str:
        """Logged in only (D27 §6.5); ``player`` keeps the viewing's 1.5 s gap."""
        if not self.service._logged_in():
            return ""
        try:
            player = self.service._signed("player", {"bvid": bvid, "cid": cid}, kind=self.kind,
                                          deadline=self.deadline, counts=False, gap=self._gap())
            rows = ((player or {}).get("subtitle") or {}).get("subtitles") or []
            address = str((rows[0] if rows else {}).get("subtitle_url") or "")
            if not address:
                return ""
            if address.startswith("//"):
                address = "https:" + address
            body = self.service._get("subtitle", kind=self.kind, deadline=self.deadline, url=address, counts=False,
                                     gap=self._gap())
            lines = [str((row or {}).get("content") or "") for row in (body or {}).get("body") or []]
            return "".join(lines)[:SUBTITLE_MAX_CHARS]
        except (Skipped, FetchFailed, ReadOnlyViolation):
            return ""

    def danmaku(self, cid: Any) -> bytes:
        from app.bilibili_video import DANMAKU_MAX_BYTES
        target = "https://{}{}".format(*ENDPOINTS["dm_list"])
        body, _ = self.service._fetch_bytes("dm_list", target, kind=self.kind, deadline=self.deadline,
                                         max_bytes=DANMAKU_MAX_BYTES, params={"oid": cid}, gap=self._gap())
        return body

    def videoshot(self, bvid: str) -> dict[str, Any]:
        data = self.service._get("videoshot", {"bvid": bvid, "index": 1}, kind=self.kind, deadline=self.deadline,
                                 gap=self._gap())
        if not isinstance(data, dict):
            raise FetchFailed("invalid_response")
        images = ["https:" + url if isinstance(url, str) and url.startswith("//") else url
                  for url in data.get("image") or []]
        images = [url for url in images if isinstance(url, str) and url.startswith("https://")]
        self.sprite_urls = frozenset(images)
        return {**data, "image": images}

    def media(self, label: str, url: str, byte_range: tuple[int, int] | None, max_bytes: int) -> bytes:
        self._check_cancelled()
        if self.service._clock() >= self.expires_at:
            raise ReadOnlyViolation("expired")
        body, self.media_total = self.service._fetch_bytes(label, url, kind=self.kind, deadline=self.deadline, max_bytes=max_bytes,
                                         byte_range=byte_range, cdn=True,
                                         media_urls=self.sprite_urls if label == "videoshot_image" else self.stream_urls)
        self.bytes += len(body)
        return body


def make_service(app) -> BilibiliService:
    """The one client of this process (D27 §6.1), created on first use."""
    service = getattr(app.state, "bilibili", None)
    if service is None:
        from app.surfing import load
        desktop = app.state.desktop

        def settings(role_id: str) -> dict[str, Any]:
            try:
                return load(desktop, role_id)
            except Exception:
                return {}
        data_dir = Path(app.state.stella_runtime.data_dir)
        service = BilibiliService(data_dir, encrypt=desktop.cipher.encrypt, decrypt=desktop.cipher.decrypt,
                                   settings=settings)
        from app import video_input_test

        def vision() -> str:
            try:
                from app.stickers import tagging_capability
                return str(tagging_capability(app).get("image_input") or "unknown")
            except Exception:
                return "unknown"

        def native_ready() -> bool:
            try:
                return video_input_test.ready(desktop, data_dir)
            except Exception:
                return False
        service.hooks.update(vision=vision, native_ready=native_ready,
                             model_rejected=lambda: video_input_test.note_model_rejected(data_dir),
                             native_reset=lambda: video_input_test.reset_rejections(data_dir))
        app.state.bilibili = service
    return service


__all__ = ["BilibiliService", "CredentialStore", "WATCH_GAP_SECONDS", "WatchSession", "ENDPOINTS", "FetchFailed", "HOUR_LIMIT", "LOGIN_REQUESTS",
           "LoginInProgress", "LoginNotFound", "ReadOnlyViolation", "Unavailable", "check_request", "make_service",
           "mixin_key", "qr_png", "sign", "video_id"]
