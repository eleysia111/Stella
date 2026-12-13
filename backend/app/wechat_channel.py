"""wechatauto channel: settings, discovery, guided setup and the desktop-full switch (N8 §2, §4, §5).

Threading rules (conftest guard): everything that touches ``store.transaction()``
runs in the threadpool; the event loop only awaits. Real WeChat IDs never leave
this module: responses, events and logs carry HMAC refs, labels and last-4 only.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import sys
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.channel_host import (
    PERSON_SCOPE, SCOPE_GROUP, SCOPE_PRIVATE, ChannelPlan, DesktopFullService, adopt, build_full_service,
)
from app.channel_identity import BATCH_SIZE, IdentityCache, is_group
from app.event_feed import INBOUND_TEXT_LIMIT, REPLY_PREVIEW_LIMIT, truncate
from app.wechat_identity import login_check
from app.wechat_sender import ProcessWeChatSender, validate_database

PROJECT_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
CHANNEL_KIND = "wechatauto"
BRIDGE_REVISION = "eb502a43d9b2362d30434220b188274619ce7880"
BRIDGE_VERSION = "1.2.7.0"
MIN_CLIENT_VERSION = (4, 1, 12)
FIRST_MESSAGE_WINDOW = timedelta(minutes=10)
# N8 third draft D3: 「重试这条回复」. Only failures the bridge raised before anything reached
# WeChat are retryable; every other send error may have been delivered (outcome unknown).
REPLY_RETRY_LIMIT = 3
REPLY_FAILURE_CAPACITY = 50
RETRYABLE_SEND_ERRORS = frozenset({"UnsupportedCapabilityError", "BridgeError"})
LISTENER_START_SECONDS = 30.0
STOP_BUDGET_SECONDS = 8.0
# Sidecar start (N7: ready within 60 s of init) leaves room for runtime and HTTP.
STARTUP_CHANNEL_SECONDS = 40.0
EVENT_PAGE = 200
# 2026-11-29 (user decision, K22 step 2): one sentence added about reading the database key.
RISK_TEXT_VERSION = "n8-2026-11-29"
# N8 §8, shown verbatim before enabling; the acknowledgement records this version and the
# account it was given for (third draft D4: a new account or a newer text needs a new one).
RISK_TEXT = (
    "这是对本机 Windows 微信客户端的自动化，不是微信官方接口。账号可能被限制登录、强制下线、限制功能或封禁；"
    "Stella 不保证账号安全，也不承诺绕过检测。",
    "为读取聊天记录，Stella 会读取本机微信进程中的数据库密钥。",
    "WeChat 4.x 更新、登录状态、锁屏、UAC、DPI、前台窗口和 UIA/OCR 变化都可能导致读取或发送失败。"
    "发送是 GUI 操作，可能抢占窗口焦点；用户应使用测试账号并避免在自动化期间操作敏感窗口。",
    "消息和本地数据库只应在用户机器上处理；若用户启用了上游模型，发送给模型的内容遵守供应商配置和隐私提示。"
    "日志、SSE、错误响应不得包含密钥、数据库解密 key、完整本地路径或未经授权 scope 的消息。",
    "只监听和回复白名单会话；空白名单、账号不明确、读回未确认时，系统必须停在阻塞状态。"
    "禁止广播、群发、自动加好友和默认回复所有会话。",
    "关闭渠道是可逆的停止操作；不会删除历史数据。发生异常时提供“立即停止监听/发送”按钮，停止后不再重试发送。",
)
STATUSES = ("disconnected", "checking", "awaiting_login", "awaiting_account", "awaiting_allowlist",
            "awaiting_primary_user", "starting", "connected", "degraded", "stopping", "failed")
WIZARD_STEPS = ("prepare", "discover", "account", "allowlist", "primary_user", "risk_ack", "activate",
                "first_message")
ADVANCED_DEFAULTS = {
    "interval_seconds": 1.0,
    "turn_quiet_seconds": 2.0, "turn_active_seconds": 5.0, "turn_continuation_seconds": 2.0,
    "turn_max_seconds": 8.0, "memory_extraction_enabled": True,
    "proactive_interval_seconds": 30, "proactive_cooldown_seconds": 900,
    "proactive_silence_seconds": 3600, "proactive_role_daily_hard_cap": 6,
    "quiet_start_minute": 23 * 60, "quiet_end_minute": 7 * 60,
    # D26 §7.
    "natural_end_enabled": True, "natural_end_gap_hours": 6, "natural_end_busy_cooldown_hours": 3,
}
_STATUS_CODES = {  # HTTP status for each channel error code (N8 §9)
    "CHANNEL_BRIDGE_UNAVAILABLE": 503, "WECHAT_NOT_RUNNING": 409, "WECHAT_NOT_LOGGED_IN": 409,
    "WECHAT_VERSION_UNSUPPORTED": 422, "WECHAT_ACCOUNT_SELECTION_REQUIRED": 422,
    "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE": 422, "WECHAT_ACCOUNT_MISMATCH": 409, "WECHAT_SESSION_NOT_RESOLVED": 422,
    "ALLOWLIST_REQUIRED": 422, "PRIMARY_USER_REQUIRED": 422, "PRIMARY_USER_SCOPE_INVALID": 422,
    "RISK_ACK_REQUIRED": 422, "WECHAT_PROBE_TIMEOUT": 504, "WECHAT_SEND_UNCONFIRMED": 502,
    "CHANNEL_START_FAILED": 500, "CHANNEL_CAPABILITY_DEGRADED": 503,
    "WECHAT_SEND_FAILED": 502, "REPLY_RETRY_NOT_FOUND": 404, "REPLY_RETRY_LIMIT_REACHED": 409,
}


def risk_ack_valid(settings: dict) -> bool:
    """N8 §5 D4: the acknowledgement covers this text version and the account selected now."""
    ack = settings.get("risk_ack") or {}
    account_ref = (settings.get("account") or {}).get("ref")
    return ack.get("version") == RISK_TEXT_VERSION and bool(account_ref) and ack.get("account_ref") == account_ref


# D16: the five Core relationship tiers, lowest first; 「这就是我」 defaults to close.
RELATIONSHIP_TIERS = ("stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance")
DEFAULT_PRIMARY_USER_MIN_TIER = "close"


def primary_user_min_tier(settings: dict) -> str:
    """Saved settings without the field (before v1.1.5) mean ``close``."""
    value = settings.get("primary_user_min_tier")
    return value if value in RELATIONSHIP_TIERS else DEFAULT_PRIMARY_USER_MIN_TIER


def relationship_tier_policies() -> dict:
    """Per-tier proactive policy from Core, so the client never hard-codes the numbers."""
    try:
        from stella.proactive.tiers import RelationshipTier, tier_policy
    except Exception:  # an older Core without the module: the client shows tier names only
        return {}
    result = {}
    for tier in RELATIONSHIP_TIERS:
        policy = tier_policy(RelationshipTier(tier))
        result[tier] = {"nominal_quota": policy.nominal_quota, "hard_cap": policy.hard_cap,
                        "min_silence_seconds": policy.min_silence_seconds}
    return result


def primary_user_decided(settings: dict) -> bool:
    """N8 §4.1 D1: 「这就是我」 is either chosen or explicitly skipped."""
    return bool(settings.get("primary_users")) or bool(settings.get("primary_user_skipped"))


_CORE_ERRORS = {
    "wechat_account_selection_required": "WECHAT_ACCOUNT_SELECTION_REQUIRED",
    "wechat_account_identity_unavailable": "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE",
    "wechat_session_not_resolved": "WECHAT_SESSION_NOT_RESOLVED",
    "duplicate_wechat_session": "WECHAT_SESSION_NOT_RESOLVED",
    "wechatauto_dependencies_unavailable": "CHANNEL_BRIDGE_UNAVAILABLE",
}
LOCAL_CAPABILITIES = {"mode": "desktop-local", "scope_id": "desktop", "management": True,
                      "channels": False, "background_model_tasks": False}
logger = logging.getLogger("stella.channel.wechatauto")


class ChannelError(Exception):
    """A fixed N8 code plus only safe detail fields."""

    def __init__(self, code: str, *, step: str | None = None, retryable: bool = False,
                 client_version: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.step = step
        self.retryable = retryable
        self.client_version = client_version

    def http(self) -> HTTPException:
        detail: dict[str, Any] = {"code": self.code, "reason_code": self.code, "retryable": self.retryable,
                                  "bridge_revision": BRIDGE_REVISION}
        if self.step:
            detail["step"] = self.step
        if self.client_version:
            detail["client_version"] = self.client_version
        return HTTPException(_STATUS_CODES.get(self.code, 422), detail=detail)


def _now(app) -> datetime:
    clock = getattr(app.state, "channel_clock", None)
    value = clock() if callable(clock) else datetime.now(timezone.utc)
    return value.astimezone(PROJECT_TZ)


def _iso(value: datetime) -> str:
    return value.astimezone(PROJECT_TZ).isoformat(timespec="seconds")


def _last4(value: str) -> str:
    return value[-4:] if len(value) >= 4 else value


def _version_tuple(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(value).split(".") if part != "")
    except ValueError:
        return ()


# --------------------------------------------------------------------------------------
# The real bridge. Tests replace it through ``app.state.wechat_bridge`` (like
# ``role_ai_transport``); nothing below runs without a user-started WeChat.
# --------------------------------------------------------------------------------------
class RealWeChatBridge:
    revision = BRIDGE_REVISION

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.state_dir = self.data_dir / "wechatauto"
        self._logins = None

    def _check_state_dir(self) -> None:
        """Bridge state (decrypted databases, keys) only below the data dir, never via links."""
        data = self.data_dir
        chain = [self.state_dir, *[p for p in self.state_dir.parents if p == data or data in p.parents]]
        for path in chain:
            if path.exists() and (path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())):
                raise ChannelError("CHANNEL_BRIDGE_UNAVAILABLE", step="prepare")
        if self.state_dir.exists() and not self.state_dir.resolve().is_relative_to(data.resolve()):
            raise ChannelError("CHANNEL_BRIDGE_UNAVAILABLE", step="prepare")

    def account_dir(self, account: str) -> Path:
        from stella.adapters.wechatauto_runtime import account_workdir  # noqa: PLC0415
        return account_workdir(self.state_dir, account)

    def remove_account_state(self, account: str) -> None:
        """Delete one account's decrypted databases and keys (channel disabled or account changed)."""
        self._check_state_dir()
        target = self.account_dir(account)
        if target.exists() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)

    def _prepare_import(self) -> None:
        self._check_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        # The vendored source writes all of its state below this directory.
        os.environ["WECHATAUTO_STATE_DIR"] = str(self.state_dir)
        if not getattr(sys, "frozen", False):
            vendor = Path(__file__).resolve().parents[1] / "vendor" / "wechatauto"
            if str(vendor) not in sys.path:
                sys.path.insert(0, str(vendor))

    def _modules(self):
        self._prepare_import()
        try:
            import wechatauto.db as db_module  # noqa: PLC0415
            from wechatauto.param import WxParam  # noqa: PLC0415
        except Exception:
            raise ChannelError("CHANNEL_BRIDGE_UNAVAILABLE", step="prepare") from None
        WxParam.ENABLE_FILE_LOGGER = False
        return db_module

    def available(self) -> bool:
        try:
            self._modules()
            return True
        except ChannelError:
            return False

    @staticmethod
    def _file_version(path: str) -> str:
        try:
            import win32api  # noqa: PLC0415
            info = win32api.GetFileVersionInfo(path, "\\")
            ms, ls = info["FileVersionMS"], info["FileVersionLS"]
            return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
        except Exception:
            return ""

    def _open(self, db_module, account: str):
        # The same per-account workdir the running channel uses: one decrypted copy only.
        workdir = self.account_dir(account)
        database = db_module.WeChatDB(workdir=str(workdir), keys_file=str(workdir / "keys.json"), account=account)
        try:
            validate_database(database, account, workdir)
        except Exception:
            close = getattr(database, "close", None)
            if callable(close):
                close()
            raise ChannelError("WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE", step="account") from None
        return database

    def discover(self) -> dict:
        db_module = self._modules()
        try:
            import psutil  # noqa: PLC0415
            processes = [proc for proc in psutil.process_iter(["name", "exe"])
                         if str(proc.info.get("name") or "").casefold() == "weixin.exe"]
        except Exception:
            raise ChannelError("CHANNEL_BRIDGE_UNAVAILABLE", step="discover") from None
        if not processes:
            raise ChannelError("WECHAT_NOT_RUNNING", step="discover", retryable=True)
        versions = [version for version in (self._file_version(str(proc.info.get("exe") or "")) for proc in processes)
                    if _version_tuple(version)]
        if not versions:
            # An unreadable executable is not evidence of an unsupported version.
            raise ChannelError("CHANNEL_BRIDGE_UNAVAILABLE", step="discover", retryable=True)
        version = min(versions, key=_version_tuple)
        if _version_tuple(version) < MIN_CLIENT_VERSION:
            raise ChannelError("WECHAT_VERSION_UNSUPPORTED", step="discover", client_version=version or None)
        try:
            accounts = db_module.list_accounts()
        except Exception:
            accounts = []
        candidates = []
        for row in accounts:
            account = str(row.get("account") or "").strip()
            if not account:
                continue
            try:
                database = self._open(db_module, account)
                info = database.get_self_info() or {}
                validate_database(database, account, self.account_dir(account))
                candidates.append({"account": account, "wxid": str(info.get("username") or row.get("wxid") or ""),
                                   "nickname": str(info.get("nick_name") or "")})
            except Exception:
                continue
        try:
            import uiautomation  # noqa: F401, PLC0415
            uia = True
        except Exception:
            uia = False
        return {"client_version": version, "logged_in": bool(candidates), "accounts": candidates,
                "uia_available": uia, "database_key_available": bool(candidates)}

    def logged_in_wxids(self) -> frozenset[str] | None:
        """K36: the wxIds logged in to the running WeChat right now; None when unreadable."""
        if self._logins is None:
            from app.wechat_identity import LoggedInAccounts  # noqa: PLC0415
            self._logins = LoggedInAccounts()
        try:
            self._modules()
        except ChannelError:
            # K42: the bridge itself is not importable yet.
            return self._logins._failed("import_bridge", 0, None)
        return self._logins.read()

    def identity_step(self) -> str | None:
        """K42: where the last failed read stopped (``wechat_identity.STEPS``), else None."""
        return self._logins.last_step if self._logins is not None else None

    def list_conversations(self, account: str) -> list[dict]:
        db_module = self._modules()
        try:
            database = self._open(db_module, account)
            rows = database.get_sessions(limit=200)
            validate_database(database, account, self.account_dir(account))
        except ChannelError:
            raise
        except Exception:
            raise ChannelError("WECHAT_NOT_LOGGED_IN", step="allowlist", retryable=True) from None
        result = []
        for row in rows:
            username = str(row.get("username") or "")
            if not username or username.startswith("gh_") or username in {"filehelper", "weixin", "fmessage"}:
                continue
            kind = "group" if username.casefold().endswith("@chatroom") else "private"
            if kind == "private" and "@" in username:
                continue
            try:
                name = (database.group_id_to_name(username) if kind == "group" else database.get_nickname(username))
            except Exception:
                name = ""
            last = row.get("last_time")
            try:
                last_active = (_iso(datetime.fromtimestamp(int(last), tz=timezone.utc))
                               if isinstance(last, (int, float)) and last > 0 else None)
            except (ValueError, OverflowError, OSError):
                last_active = None
            result.append({"id": username, "kind": kind, "name": str(name or ""), "last_active_at": last_active})
        return result

    def read_identities(self, account: str, entity_ids: list[str], *, database=None) -> dict[str, dict]:
        """D25 (K38): remark, nickname and local avatar of these IDs, read-only.

        ``contact.db`` → ``contact(username, remark, nick_name)`` (a group's name is its
        nick_name); ``head_image/head_image.db`` → ``head_image(username, image_buffer,
        update_time)``. The CDN URL columns are never read. Uses the running channel's
        database when given, otherwise opens this account's (allowlist step)."""
        own = database is None
        if own:
            database = self._open(self._modules(), account)
        try:
            files = {os.path.basename(rel): rel for rel, _path, _size in getattr(database, "_db_files", ())}
            marks = ",".join("?" * len(entity_ids))
            found: dict[str, dict] = {}
            if "contact.db" in files and entity_ids:
                conn = database._open(files["contact.db"])
                try:
                    for row in conn.execute(f"SELECT username, nick_name, remark FROM contact WHERE username IN ({marks})",
                                            tuple(entity_ids)):
                        found[str(row[0])] = {"nickname": row[1], "remark": row[2]}
                finally:
                    conn.close()
            if "head_image.db" in files and entity_ids:
                conn = database._open(files["head_image.db"])
                try:
                    for row in conn.execute(
                            f"SELECT username, image_buffer, update_time FROM head_image WHERE username IN ({marks})",
                            tuple(entity_ids)):
                        entry = found.setdefault(str(row[0]), {})
                        entry["avatar"] = bytes(row[1]) if row[1] is not None else None
                        try:
                            entry["avatar_updated_at"] = _iso(datetime.fromtimestamp(int(row[2]), tz=timezone.utc))
                        except (TypeError, ValueError, OverflowError, OSError):
                            entry["avatar_updated_at"] = None
                finally:
                    conn.close()
            return found
        finally:
            close = getattr(database, "close", None) if own else None
            if callable(close):
                close()

    def create_components(self, *, account: str, sessions: tuple[str, ...], interval_seconds: float,
                          client_version: str):
        self._modules()
        from stella.adapters.wechatauto_runtime import (  # noqa: PLC0415
            WeChatAutoSettings, create_wechat_auto_components, _load_dependencies,
        )
        settings = WeChatAutoSettings(sessions=sessions, account=account, state_dir=self.state_dir,
                                      client_version=client_version, interval_seconds=interval_seconds,
                                      scope_prefix="wechatauto", sessions_are_ids=True)
        dependencies = list(_load_dependencies(None))
        database_factory = dependencies[0]
        def checked_database(**kwargs):
            database = database_factory(**kwargs)
            try:
                validate_database(database, account, self.account_dir(account))
            except Exception:
                close = getattr(database, "close", None)
                if callable(close):
                    close()
                raise ChannelError("WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE", step="account") from None
            return database
        dependencies[0] = checked_database
        from app.wechat_photo import PhotoResolver
        # K22 step 3, plan A: received photos decoded with the cfgDword-derived key only.
        components = create_wechat_auto_components(settings, data_dir=self.data_dir, dependencies=tuple(dependencies),
                                                   media_resolver_factory=PhotoResolver)
        try:
            validate_database(components.database, account, self.account_dir(account))
            components.sender = ProcessWeChatSender(
                account=account, workdir=self.account_dir(account) / "sender", state_dir=self.state_dir,
                sessions=sessions, account_wxid=components.account_wxid)
            components.adapter._sender = components.sender
            components.adapter._sender_factory = lambda: components.sender
            # K29: a send the sender proved undelivered reopens the bridge's breaker.
            components.adapter.send_text = guard_undelivered(components.adapter, components.sender)
            # K46b: images and stickers now go through the same sender (no automatic resend).
            for name in ("send_image", "send_sticker"):
                setattr(components.adapter, name, guard_media_undelivered(components.adapter, components.sender, name))
            return components
        except Exception:
            components.close()
            raise ChannelError("WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE", step="account") from None


# --------------------------------------------------------------------------------------
# Persisted settings (one global document; real IDs DPAPI-encrypted).
# --------------------------------------------------------------------------------------
def _empty_settings() -> dict:
    return {"enabled": False, "account": None, "allowlist": [], "primary_users": [],
            "proactive_enabled": False, "proactive_targets": [], "advanced": {},
            "risk_ack": None, "secret": None, "revision": 0}


class _DefiniteSendFailure(Exception):
    """The bridge refused the send before touching WeChat; nothing was delivered."""


NOT_DELIVERED = "send_not_delivered"
# K36: a send refused because the WeChat window is not (verifiably) the selected account.
ACCOUNT_NOT_VERIFIED = "send_account_not_verified"
ACCOUNT_MISMATCH = "WECHAT_ACCOUNT_MISMATCH"
IDENTITY_UNAVAILABLE = "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE"
# Every bridge method that types into the WeChat window.
GUI_SEND_METHODS = ("send_text", "send_sticker", "send_image", "send_file")
# K30: a part proved undelivered is sent once more after this pause, before any later part.
AUTO_RESEND_DELAY_SECONDS = 3.0


def resend_key(entity_id: str, text: str) -> str:
    return hashlib.sha256(f"{entity_id}\0{text}".encode("utf-8")).hexdigest()


def guard_undelivered(adapter, sender):
    """Wrap the bridge's ``send_text`` for K29 (Q15 = B) and K30.

    The vendored bridge latches its breaker on any send that is not confirmed. When the
    sender's reconciliation proved the text never left (``last_outcome == "not_sent"``),
    the breaker is cleared under the bridge's own send lock and the same part is sent
    once more after a short pause (K30), still under the lock, so the parts of one reply
    keep their order. Only if that fails too does the caller get a definite
    ``BridgeError``: Core then reports a retryable failure (「需要处理的回复」), marked
    as already resent once. Every other outcome passes through.
    """
    original = adapter.send_text
    bridge = sys.modules.get(type(adapter).__module__)
    definite = getattr(bridge, "BridgeError", None) or _BridgeErrorFallback
    lock = getattr(adapter, "_send_lock", None) or threading.RLock()
    if not isinstance(getattr(sender, "auto_resent", None), deque):
        sender.auto_resent = deque(maxlen=64)

    def undelivered(exc) -> bool:
        return type(exc).__name__ == "SendOutcomeUnknownError" and getattr(sender, "last_outcome", "") == "not_sent"

    def send_text(scope_id, entity_id, text):
        with lock:
            try:
                return original(scope_id, entity_id, text)
            except Exception as exc:
                if not undelivered(exc):
                    raise
                adapter.clear_unknown_send()
            time.sleep(AUTO_RESEND_DELAY_SECONDS)
            try:
                receipt = original(scope_id, entity_id, text)
            except Exception as exc:
                if not undelivered(exc):
                    logger.warning("wechat_send_auto_resent outcome=unconfirmed", extra={"outcome": "unconfirmed"})
                    raise
                adapter.clear_unknown_send()
                sender.auto_resent.append(resend_key(entity_id, text))
                logger.warning("wechat_send_auto_resent outcome=not_sent", extra={"outcome": "not_sent"})
                raise definite(NOT_DELIVERED) from None
            logger.info("wechat_send_auto_resent outcome=sent", extra={"outcome": "sent"})
            return receipt
    return send_text


def guard_media_undelivered(adapter, sender, name: str):
    """K46b: an image / sticker the sender proved undelivered reopens the bridge's breaker.

    Unlike text (K30) nothing is sent again: Core gets a definite ``BridgeError`` and the
    sticker part simply fails (the reply's text still stands). An unknown outcome keeps the
    breaker, so K29's 「我已核对，继续发送」 still applies.
    """
    original = getattr(adapter, name)
    bridge = sys.modules.get(type(adapter).__module__)
    definite = getattr(bridge, "BridgeError", None) or _BridgeErrorFallback
    lock = getattr(adapter, "_send_lock", None) or threading.RLock()
    media = "sticker" if name == "send_sticker" else "image"

    def send(*args, **kwargs):
        with lock:
            try:
                return original(*args, **kwargs)
            except Exception as exc:
                if type(exc).__name__ != "SendOutcomeUnknownError" or getattr(sender, "last_outcome", "") != "not_sent":
                    raise
                adapter.clear_unknown_send()
            logger.warning("wechat_send_media_not_delivered media=%s", media, extra={"media": media})
            raise definite(NOT_DELIVERED) from None
    return send


class _BridgeErrorFallback(RuntimeError):
    """Only when the bridge module exposes no ``BridgeError`` (test doubles)."""


_BridgeErrorFallback.__name__ = "BridgeError"


class ChannelSettingsStore:
    KIND, ID = "channel_settings", CHANNEL_KIND

    def __init__(self, desktop) -> None:
        self.desktop = desktop

    def load(self) -> tuple[dict, dict]:
        """(public document, decrypted secrets) — worker thread only."""
        with self.desktop.lock, self.desktop.runtime.store.transaction() as tx:
            self.desktop._schema(tx)
            value = self.desktop._load(tx, "settings_channel", "desktop", self.ID) or _empty_settings()
        secrets_value = {}
        if value.get("secret"):
            secrets_value = json.loads(self.desktop.cipher.decrypt(value["secret"]))
        return value, secrets_value

    def load_public(self) -> dict:
        """The public document only (no decryption) — worker thread only."""
        with self.desktop.lock, self.desktop.runtime.store.transaction() as tx:
            self.desktop._schema(tx)
            return self.desktop._load(tx, "settings_channel", "desktop", self.ID) or _empty_settings()

    def save(self, value: dict, secret_values: dict, *, mark_pending: bool) -> dict:
        value = copy.deepcopy(value)
        value["secret"] = self.desktop.cipher.encrypt(json.dumps(secret_values, ensure_ascii=False))
        value["revision"] = int(value.get("revision") or 0) + 1
        with self.desktop.lock, self.desktop.runtime.store.transaction() as tx:
            self.desktop._schema(tx)
            self.desktop._save(tx, "settings_channel", "desktop", self.ID, value)
            if mark_pending:
                self.desktop.mark_pending_restart("channel_settings", None, "微信渠道设置待重启生效", tx=tx)
        return value

    def ref_key(self) -> bytes:
        with self.desktop.lock, self.desktop.runtime.store.transaction() as tx:
            self.desktop._schema(tx)
            value = self.desktop._load(tx, "settings_channel", "desktop", self.ID) or _empty_settings()
            secret_values = json.loads(self.desktop.cipher.decrypt(value["secret"])) if value.get("secret") else {}
            if not secret_values.get("ref_key"):
                secret_values["ref_key"] = secrets.token_hex(32)
                value["secret"] = self.desktop.cipher.encrypt(json.dumps(secret_values, ensure_ascii=False))
                value["revision"] = int(value.get("revision") or 0) + 1
                self.desktop._save(tx, "settings_channel", "desktop", self.ID, value)
            return bytes.fromhex(secret_values["ref_key"])

    def wizard(self, wizard_id: str) -> dict | None:
        with self.desktop.lock, self.desktop.runtime.store.transaction() as tx:
            self.desktop._schema(tx)
            return self.desktop._load(tx, "channel_wizard", "desktop", wizard_id)

    def save_wizard(self, value: dict) -> dict:
        with self.desktop.lock, self.desktop.runtime.store.transaction() as tx:
            self.desktop._schema(tx)
            self.desktop._save(tx, "channel_wizard", "desktop", value["wizard_id"], value)
        return value


def make_ref(key: bytes, kind: str, value: str) -> str:
    digest = hmac.new(key, f"{kind}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return ("acct_" if kind == "account" else "conv_") + digest


# --------------------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------------------
class ChannelManager:
    def __init__(self, app) -> None:
        self.app = app
        self.status = "disconnected"
        self.reason_code: str | None = None
        self._apply_lock = asyncio.Lock()
        self._components = None
        self._ref_key: bytes | None = None
        self._accounts: dict[str, dict] = {}          # account_ref -> {account, wxid, nickname}
        self._discovered_version = ""
        self._conversations: dict[str, dict] = {}     # conversation_ref -> {id, kind, name, account_ref}
        self._labels: dict[str, str] = {}             # real id -> label (for events)
        self._proactive = False
        self._restart_tasks: dict[str, asyncio.Task] = {}
        self._running_ids: dict[str, dict] = {}       # conversation_ref -> {id, kind} of the running plan
        self._sends_blocked = False
        self._account_in_use: str | None = None
        self._component_close_task: asyncio.Task | None = None
        self._probe_tasks: set[asyncio.Task] = set()
        self._stop_generation = 0
        # failure_id -> unsent reply part of this process (D3); filled from Core's event thread.
        self._failed_replies: OrderedDict[str, dict] = OrderedDict()
        self._failures_lock = threading.Lock()
        self._retry_lock = asyncio.Lock()
        self._account_watch: asyncio.Task | None = None
        self._account_tasks: set[asyncio.Task] = set()
        # K42: waiting for a readable login after a start found none.
        self._account_wait: asyncio.Task | None = None
        self._identity_step: str | None = None
        self._account_checking = False  # K54: a login re-read is running
        self._last_auto_recheck: str | None = None
        # D25 (K38): names and avatars are read on one background thread, never on the reply path.
        self._identity_executor: ThreadPoolExecutor | None = None
        self._identity_pending: set[str] = set()
        self._identity_lock = threading.Lock()

    # ---- plumbing ------------------------------------------------------------------
    @property
    def store(self) -> ChannelSettingsStore:
        return ChannelSettingsStore(self.app.state.desktop)

    def bridge(self):
        bridge = getattr(self.app.state, "wechat_bridge", None)
        if bridge is None:
            runtime = self.app.state.stella_runtime
            bridge = RealWeChatBridge(Path(runtime.data_dir))
            self.app.state.wechat_bridge = bridge
        return bridge

    def host(self):
        return getattr(self.app.state, "stella_service", None)

    def is_full(self) -> bool:
        return isinstance(self.host(), DesktopFullService)

    def _key(self) -> bytes:
        if self._ref_key is None:
            self._ref_key = self.store.ref_key()
        return self._ref_key

    def ref(self, kind: str, value: str) -> str:
        return make_ref(self._key(), kind, value)

    def capabilities(self) -> dict:
        if self.is_full() and self.status in {"connected", "degraded"}:
            return {"mode": "desktop-full", "scope_id": "desktop", "management": True, "channels": True,
                    "background_model_tasks": True, "proactive": self._proactive,
                    "channel_kinds": [CHANNEL_KIND], "channel_status": self.status}
        return dict(LOCAL_CAPABILITIES)

    def saved_primary_user_ids(self) -> tuple[str, ...]:
        """D6: private primaries in the saved settings, independent of the channel running. Worker thread."""
        settings, secret_values = self.store.load()
        return self._primary_ids(settings, secret_values)

    @staticmethod
    def _primary_ids(settings: dict, secret_values: dict) -> tuple[str, ...]:
        ids = secret_values.get("ids") or {}
        return tuple(dict.fromkeys(ids[ref]["id"] for ref in settings.get("primary_users") or []
                                   if ref in ids and ids[ref].get("kind") == "private"))

    def saved_proactive_target_ids(self) -> tuple[str, ...]:
        """Saved proactive targets, else saved 「这就是我」 (same rule as the channel plan). Worker thread."""
        settings, secret_values = self.store.load()
        ids = secret_values.get("ids") or {}
        targets = [ids[ref]["id"] for ref in settings.get("proactive_targets") or []
                   if ref in ids and ids[ref].get("kind") == "private"]
        return tuple(dict.fromkeys(targets)) or self._primary_ids(settings, secret_values)

    def relationship_min_tier_entries(self) -> tuple[tuple[str, str, str], ...]:
        """D16: saved 「这就是我」 × saved minimum tier, as Core's (scope, entity, tier) table.

        Same rule as D6 (K8): the saved settings decide, whether or not the channel runs,
        so desktop-local and desktop-full share one table. Worker thread."""
        settings, secret_values = self.store.load()
        tier = primary_user_min_tier(settings)
        return tuple((PERSON_SCOPE, entity, tier) for entity in self._primary_ids(settings, secret_values))

    def saved_conversation_labels(self) -> tuple[dict[str, str], dict[str, str]]:
        """D24: (conversation ID → label, private label → wxid) from the saved allowlist. Worker thread."""
        settings, secret_values = self.store.load()
        ids = dict(secret_values.get("ids") or {})
        labels, people = {}, {}
        for item in settings.get("allowlist") or []:
            entry = ids.get(item.get("conversation_ref"))
            if not entry or not item.get("label"):
                continue
            labels[entry["id"]] = item["label"]
            if entry.get("kind") == "private":
                people[item["label"]] = entry["id"]
        return labels, people

    # ---- D25 (K38): contact names and avatars ---------------------------------------
    def identity_cache(self) -> IdentityCache | None:
        cache = getattr(self.app.state, "channel_identity_cache", None)
        if cache is None:
            runtime = getattr(self.app.state, "stella_runtime", None)
            if runtime is None or getattr(runtime, "data_dir", None) is None:
                return None
            cache = IdentityCache(Path(runtime.data_dir))
            self.app.state.channel_identity_cache = cache
        return cache

    def current_account_ref(self) -> str | None:
        """The saved account's ref; names are only resolved from its rows (D25 §2.3). Worker thread."""
        try:
            account = self.store.load_public().get("account") or {}
        except Exception:
            return None
        return account.get("ref") if isinstance(account, dict) else None

    def schedule_identity_refresh(self, entity_ids, step: str, *, force: bool = False) -> None:
        """Read names and avatars of ``entity_ids`` in the background (any thread; never blocks)."""
        reader = getattr(self.bridge(), "read_identities", None)
        if not callable(reader):
            return
        ids = [str(item) for item in dict.fromkeys(entity_ids) if item]
        with self._identity_lock:
            # Inbound refreshes of an ID already queued wait for that one (D25 §2.2 item 3).
            if not force:
                ids = [item for item in ids if item not in self._identity_pending]
            if not ids:
                return
            self._identity_pending.update(ids)
            if self._identity_executor is None:
                self._identity_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="channel-identity")
            executor = self._identity_executor
        executor.submit(self._refresh_identities, ids, step, force)

    def _refresh_identities(self, ids: list[str], step: str, force: bool) -> None:
        count = 0
        try:
            cache = self.identity_cache()
            if cache is None:
                return
            # K36: only for the selected account, and (outside the allowlist step) only while
            # the channel runs, i.e. after the account check passed.
            if step != "allowlist" and self.status not in {"connected", "degraded"}:
                return
            settings, secret_values = self.store.load()
            account = secret_values.get("account") or {}
            account_ref = (settings.get("account") or {}).get("ref")
            if not account.get("account") or not account_ref:
                return
            now = datetime.now(timezone.utc)
            due = ids if force else cache.due(account_ref, ids, now)
            avatars = 0
            database = getattr(self._components, "database", None) if step != "allowlist" else None
            for start in range(0, len(due), BATCH_SIZE):
                batch = due[start:start + BATCH_SIZE]
                records = self.bridge().read_identities(account["account"], batch, database=database)
                avatars += cache.store(account_ref, batch, records, now)
                count += len(batch)
            self._publish_group_names(cache, account_ref)
            if count:
                logger.info("channel_identity_refreshed step=%s count=%d avatars=%d", step, count, avatars,
                            extra={"step": step, "count": count, "avatars": avatars})
        except Exception as exc:
            code = exc.code if isinstance(exc, ChannelError) else "IDENTITY_READ_FAILED"
            logger.warning("channel_identity_refresh_failed reason_code=%s step=%s count=%d", code, step, len(ids),
                           extra={"reason_code": code, "step": step, "count": len(ids)})
        finally:
            with self._identity_lock:
                self._identity_pending.difference_update(ids)

    @staticmethod
    def _publish_group_names(cache: IdentityCache, account_ref: str | None) -> None:
        from app import person_scope  # noqa: PLC0415
        names = cache.group_names(account_ref)
        person_scope.GROUP_NAMES.clear()
        person_scope.GROUP_NAMES.update(names)

    def _role_entity_ids(self, role_id: str) -> list[str]:
        """Everyone this role has a relationship, memory or conversation with (start refresh)."""
        runtime = getattr(self.app.state, "stella_runtime", None)
        store = getattr(runtime, "store", None)
        if store is None or not role_id:
            return []
        found: dict[str, None] = {}
        with store.transaction() as tx:
            tables = {row[0] for row in tx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            queries = []
            if "relationships" in tables:
                queries.append("SELECT DISTINCT subject_entity_id FROM relationships WHERE observer_role_id=?")
            if {"memories", "memory_entities"} <= tables:
                queries.append("SELECT DISTINCT e.entity_id FROM memory_entities e JOIN memories m "
                               "ON m.memory_id=e.memory_id WHERE m.role_id=?")
            if "conversation_messages" in tables:
                queries += [f"SELECT DISTINCT {column} FROM conversation_messages WHERE role_id=?"
                            for column in ("entity_id", "sender_id")]
            for sql in queries:
                for row in tx.execute(sql, (role_id,)):
                    value = str(row[0] or "")
                    if value and (is_group(value) or value.startswith("wxid_") or "@" not in value):
                        found.setdefault(value, None)
        return list(found)

    def _purge_identities(self, account: str | None) -> None:
        """N10 Q4: the channel was turned off or switched to another account. Worker thread."""
        cache = self.identity_cache()
        if not account or cache is None:
            return
        try:
            cache.purge(make_ref(self._key(), "account", account))
            self._publish_group_names(cache, self.current_account_ref())
        except Exception as exc:
            logger.warning("channel_identity_refresh_failed reason_code=%s step=%s count=%d",
                           "IDENTITY_PURGE_FAILED", "purge", 0,
                           extra={"reason_code": "IDENTITY_PURGE_FAILED", "step": "purge", "count": 0})

    def refresh_origin_labels(self) -> None:
        """Group names for memory origins (D24 §7.4) and @-name resolution in Core. Never raises."""
        try:
            from app import person_scope
            labels, people = self.saved_conversation_labels()
            person_scope.ORIGIN_LABELS.clear()
            person_scope.ORIGIN_LABELS.update(labels)
            service = self.host() if callable(getattr(self, "host", None)) else None
            setter = getattr(service, "set_person_names", None)
            if callable(setter):
                setter(people, labels)
        except Exception as exc:
            logger.warning("channel_labels_refresh_failed error_type=%s", type(exc).__name__)

    def sync_relationship_min_tiers(self) -> bool:
        """Push the saved table into the running Core runtime. Worker thread; never raises."""
        runtime = getattr(self.app.state, "stella_runtime", None)
        setter = getattr(runtime, "set_relationship_min_tiers", None)
        if not callable(setter):
            return False
        try:
            setter(self.relationship_min_tier_entries())
        except Exception as exc:
            logger.warning("relationship_min_tier_sync_failed", extra={"error_type": type(exc).__name__})
            return False
        return True

    def running(self) -> bool:
        """D6 ``channel_running``: the desktop-full channel is up (connected or degraded)."""
        return self.is_full() and self.status in {"connected", "degraded"}

    def _active_role(self) -> str:
        host = self.host()
        return str(getattr(getattr(getattr(host, "runtime", None), "config", None), "role_id", "") or "")

    def _set_status(self, status: str, reason_code: str | None = None) -> None:
        changed = (status, reason_code) != (self.status, self.reason_code)
        self.status, self.reason_code = status, reason_code
        feed = getattr(self.app.state, "event_feed", None)
        if changed and feed is not None and self._active_role():
            feed.submit("channel.status_changed", role_id=self._active_role(), scope_id=None,
                        data={"status": status, "reason_code": reason_code, "capabilities": self.capabilities(),
                              "send_hold_reason": self._hold_reason(), "identity_step": self._identity_step_view()})

    def _run_log(self, level: str, code: str, message: str, *, job_id: str | None = None) -> None:
        feed = getattr(self.app.state, "event_feed", None)
        if feed is not None and self._active_role():
            feed.submit("run.log", role_id=self._active_role(), scope_id=None,
                        data={"level": level, "code": code, "message": message, "job_id": job_id})
        log = logger.warning if level in {"warning", "error"} else logger.info
        log("channel_wechatauto_event reason_code=%s", code)

    # ---- Core event sink (any thread) ---------------------------------------------
    def core_event(self, name: str, data: dict) -> None:
        feed = getattr(self.app.state, "event_feed", None)
        if feed is None or self._ref_key is None:
            return
        role_id = str(data.get("role_id") or "")
        scope_id = data.get("scope_id")
        entity = str(data.get("entity_id") or "")
        entity_ref = make_ref(self._ref_key, "conversation", entity) if entity else None
        # D24 §7.7: frames keep naming the kind of conversation; person-level events carry none.
        kind_of = data.get("conversation_kind")
        frame_scope = SCOPE_GROUP if kind_of == "group" else SCOPE_PRIVATE if kind_of == "private" else None
        if name == "inbound_message":
            text, cut = truncate(data.get("text", ""), INBOUND_TEXT_LIMIT)
            kind = data.get("conversation_kind")
            sender = str(data.get("sender_id") or "")
            # D25 §2.2 item 3: speaker (and group) names, in the background, at most once a day.
            self.schedule_identity_refresh([sender, entity], "inbound")
            label = self._labels.get(entity, "") if kind == "private" else f"群成员 ··{_last4(sender)}"
            feed.submit("wechat.inbound_message", role_id=role_id, scope_id=frame_scope, data={
                "message_id": data.get("message_id"), "entity_id": entity_ref, "conversation_kind": kind,
                "sender_label": label, "text": text, "truncated": cut,
                "received_at": _localize(data.get("received_at"))})
        elif name == "reply_sent":
            self._supersede_failures(role_id, scope_id, entity, str(data.get("message_id") or ""))
            text, cut = truncate(data.get("text", ""), REPLY_PREVIEW_LIMIT)
            sources = [str(item) for item in data.get("source_message_ids") or [data.get("message_id")]]
            feed.submit("wechat.reply_sent", role_id=role_id, scope_id=frame_scope, data={
                "message_id": sources[-1], "source_message_ids": sources, "turn_id": data.get("message_id"),
                "reply_id": data.get("reply_id"), "entity_id": entity_ref,
                "text_preview": text, "truncated": cut, "sent_at": _localize(data.get("sent_at")),
                "verified": data.get("verified") is True})
        elif name == "reply_failed":
            unconfirmed = data.get("error_type") == "SendOutcomeUnknownError"
            code = "WECHAT_SEND_UNCONFIRMED" if unconfirmed else "WECHAT_SEND_FAILED"
            sources = [str(item) for item in data.get("source_message_ids") or [data.get("message_id")]]
            extra = {}
            if not unconfirmed:
                failure_id = self._remember_failure(role_id, scope_id, entity, sources, data)
                extra = {"failure_id": failure_id, "retryable": failure_id is not None}
                resent = getattr(getattr(self._components, "sender", None), "auto_resent", None) or ()
                if failure_id is not None and resend_key(entity, str(data.get("text") or "")) in resent:
                    extra["auto_resent"] = True  # K30: already sent once more automatically
            feed.submit("run.log", role_id=role_id, scope_id=frame_scope, data={
                "level": "error", "code": code, "message_id": sources[-1],
                "message": "发送后本地数据库未确认，已停止后续发送" if unconfirmed else "回复发送失败", "job_id": None,
                **extra})
            if unconfirmed:
                loop = getattr(feed, "_loop", None)
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(self._set_status, "degraded", "WECHAT_SEND_UNCONFIRMED")
        elif name == "memory_written":
            feed.submit("memory.written", role_id=role_id, scope_id=None, data={
                "memory_id": data.get("memory_id"), "kind": data.get("kind"), "entity_id": entity_ref,
                "source_event_id": data.get("source_event_id")})
        elif name == "mood_changed":
            feed.submit("mood.changed", role_id=role_id, scope_id=None, data={
                "entity_id": entity_ref, "day_key": data.get("day_key"), "label": data.get("label"),
                "delta": data.get("delta")})

    # ---- 「重试这条回复」 (N8 third draft D3) -------------------------------------------
    def _remember_failure(self, role_id: str, scope_id, entity: str, sources: list, data: dict) -> str | None:
        """Keep an unsent text part for retry; None when it may have been delivered or has no text."""
        text = str(data.get("text") or "")
        if (str(data.get("error_type") or "") not in RETRYABLE_SEND_ERRORS or data.get("content_kind") != "text"
                or not text or not entity or scope_id not in {PERSON_SCOPE, SCOPE_PRIVATE, SCOPE_GROUP}
                or data.get("conversation_kind") not in {"private", "group"}):
            return None
        failure_id = "rfail_" + secrets.token_hex(12)
        with self._failures_lock:
            self._failed_replies[failure_id] = {
                "role_id": role_id, "scope_id": scope_id, "entity_id": entity, "text": text,
                "conversation_id": str(data.get("conversation_id") or entity),
                "conversation_kind": data.get("conversation_kind"), "source_message_ids": sources,
                "turn_id": str(data.get("message_id") or ""), "part_index": int(data.get("part_index") or 0),
                "account": self._account_in_use, "attempts": 0}
            while len(self._failed_replies) > REPLY_FAILURE_CAPACITY:
                self._failed_replies.popitem(last=False)
        return failure_id

    def _supersede_failures(self, role_id: str, scope_id, entity: str, turn_id: str) -> None:
        """A later turn was delivered in the same conversation: older unsent parts would arrive out of order."""
        with self._failures_lock:
            for key in [key for key, item in self._failed_replies.items()
                        if (item["role_id"], item["scope_id"], item["entity_id"]) == (role_id, scope_id, entity)
                        and item["turn_id"] != turn_id]:
                self._failed_replies.pop(key, None)

    def _forget_failures(self) -> None:
        with self._failures_lock:
            self._failed_replies.clear()

    async def retry_reply(self, failure_id: str) -> dict:
        """Send the failed part again, unchanged, to the running allowlist; success only after readback."""
        async with self._retry_lock:  # one retry at a time; a second request sees the first one's result
            with self._failures_lock:
                record = self._failed_replies.get(failure_id)
            if record is None:
                raise ChannelError("REPLY_RETRY_NOT_FOUND")
            if record["attempts"] >= REPLY_RETRY_LIMIT:
                raise ChannelError("REPLY_RETRY_LIMIT_REACHED")
            host = self.host()
            if not isinstance(host, DesktopFullService) or self.status != "connected" or self._sends_blocked:
                raise ChannelError("CHANNEL_CAPABILITY_DEGRADED", retryable=True)
            if record["account"] != self._account_in_use or record["role_id"] != self._active_role():
                raise ChannelError("REPLY_RETRY_NOT_FOUND")
            kind = "group" if record.get("conversation_kind") == "group" else "private"
            if not any(item["id"] == record["entity_id"] and item["kind"] == kind
                       for item in self._running_ids.values()):
                raise ChannelError("WECHAT_SESSION_NOT_RESOLVED", step="allowlist")
            record["attempts"] += 1  # counted before sending: an interrupted attempt still used one
            try:
                receipt = await self._send_bounded(host, record["scope_id"], record["entity_id"], record["text"])
            except _DefiniteSendFailure:
                self._run_log("warning", "WECHAT_SEND_FAILED", "重试回复没有发出，可以再试")
                raise ChannelError("WECHAT_SEND_FAILED",
                                   retryable=record["attempts"] < REPLY_RETRY_LIMIT) from None
            except ChannelError:
                with self._failures_lock:  # may have been delivered: never offered again
                    self._failed_replies.pop(failure_id, None)
                raise
            with self._failures_lock:
                self._failed_replies.pop(failure_id, None)
            sent_at = _iso(_now(self.app))
            await run_in_threadpool(self._record_retried_part, host, record, str(receipt), sent_at)
            feed = getattr(self.app.state, "event_feed", None)
            if feed is not None:
                text, cut = truncate(record["text"], REPLY_PREVIEW_LIMIT)
                entity_ref = make_ref(self._ref_key, "conversation", record["entity_id"]) if self._ref_key else None
                feed.submit("wechat.reply_sent", role_id=record["role_id"],
                            scope_id=SCOPE_GROUP if record.get("conversation_kind") == "group" else SCOPE_PRIVATE, data={
                    "message_id": record["source_message_ids"][-1],
                    "source_message_ids": record["source_message_ids"], "turn_id": record["turn_id"],
                    "reply_id": str(receipt), "entity_id": entity_ref, "text_preview": text, "truncated": cut,
                    "sent_at": sent_at, "verified": True, "retried": True})
            return {"verified": True, "reply_id": str(receipt), "failure_id": failure_id,
                    "attempts": record["attempts"]}

    @staticmethod
    def _record_retried_part(host, record: dict, receipt: str, sent_at: str) -> None:
        """The delivered retry joins the conversation history like the original reply would have."""
        from stella.outbound import OutboundPart
        from stella.proactive.models import ProactiveTarget
        try:
            host.runtime.record_outbound_part(
                OutboundPart(record["part_index"], "text", record["text"], receipt, "", "", sent_at),
                target=ProactiveTarget(record["scope_id"], record["entity_id"], record["conversation_id"],
                                       record["conversation_kind"]),
                turn_id=record["turn_id"], source="reply_retry")
        except Exception as exc:  # already delivered; the history row is best effort, but logged
            logger.warning("channel_reply_retry_history_failed error_type=%s", type(exc).__name__)

    # ---- discovery ------------------------------------------------------------------
    async def discover(self) -> dict:
        self._set_status("checking")
        try:
            try:
                result = await run_in_threadpool(self.bridge().discover)
            except ChannelError:
                raise
            except Exception as exc:
                logger.warning("channel_start_failed error_type=%s", type(exc).__name__)
                raise ChannelError("CHANNEL_BRIDGE_UNAVAILABLE", step="discover", retryable=True) from None
        except ChannelError as error:
            self._set_status("awaiting_login" if error.code in {"WECHAT_NOT_RUNNING", "WECHAT_NOT_LOGGED_IN"}
                             else "failed", error.code)
            raise
        finally:
            if self.status == "checking":
                self._set_status("disconnected")
        if not result.get("accounts"):
            self._set_status("awaiting_login", "WECHAT_NOT_LOGGED_IN")
            raise ChannelError("WECHAT_NOT_LOGGED_IN", step="discover", retryable=True,
                               client_version=result.get("client_version") or None)
        key = await run_in_threadpool(self._key)
        self._discovered_version = str(result.get("client_version") or "")
        self._accounts = {}
        for row in result["accounts"]:
            self._accounts[make_ref(key, "account", row["account"])] = dict(row)
        candidates = [{"account_ref": ref, "label": row.get("nickname") or "微信账号",
                       "last4": _last4(row.get("wxid") or row["account"])} for ref, row in self._accounts.items()]
        self._set_status("awaiting_account" if len(candidates) != 1 else self.status)
        return {"client_version": self._discovered_version, "logged_in": True, "account_candidates": candidates,
                "selection_required": len(candidates) != 1, "uia_available": bool(result.get("uia_available")),
                "database_key_available": bool(result.get("database_key_available")),
                "bridge_revision": BRIDGE_REVISION}

    async def conversations(self, account_ref: str) -> dict:
        settings, secret_values = await run_in_threadpool(self.store.load)
        account = self._accounts.get(account_ref)
        if account is None and settings.get("account") and settings["account"].get("ref") == account_ref:
            account = secret_values.get("account")
        if account is None:
            raise ChannelError("WECHAT_ACCOUNT_SELECTION_REQUIRED", step="account")
        rows = await run_in_threadpool(self.bridge().list_conversations, account["account"])
        key = await run_in_threadpool(self._key)
        items = []
        for row in rows:
            ref = make_ref(key, "conversation", row["id"])
            self._conversations[ref] = {**row, "account_ref": account_ref}
            items.append({"conversation_ref": ref, "label": row.get("name") or f"会话 ··{_last4(row['id'])}",
                          "kind": row["kind"], "last_active_at": row.get("last_active_at")})
        if (settings.get("account") or {}).get("ref") == account_ref:
            # D25 §2.2 item 1: remark / nickname / avatar of what the user is choosing from.
            self.schedule_identity_refresh([row["id"] for row in rows], "allowlist")
        return {"items": items}

    # ---- settings ---------------------------------------------------------------------
    def public_settings(self, settings: dict, pending: list[dict]) -> dict:
        account = settings.get("account")
        primary_refs = list(settings.get("primary_users") or [])
        labels = {item["conversation_ref"]: item["label"] for item in settings.get("allowlist") or []}
        last_error = ({"code": self.reason_code} if self.status in {"failed", "degraded"} and self.reason_code
                      else None)
        return {
            "enabled": bool(settings.get("enabled")),
            "mode": "desktop-full" if self.is_full() else "desktop-local",
            "account": {"configured": bool(account), "label": account.get("label") if account else None,
                        "last4": account.get("last4") if account else None, "account_ref": account.get("ref") if account else None},
            "allowlist": [{"conversation_ref": item["conversation_ref"], "kind": item["kind"], "label": item["label"]}
                          for item in settings.get("allowlist") or []],
            "primary_user": ({"conversation_ref": primary_refs[0], "label": labels.get(primary_refs[0])}
                             if primary_refs else None),
            "primary_users": primary_refs,
            "primary_user_skipped": bool(settings.get("primary_user_skipped")) and not primary_refs,
            "primary_user_min_tier": primary_user_min_tier(settings),
            "relationship_tier_policies": relationship_tier_policies(),
            "proactive_enabled": bool(settings.get("proactive_enabled")),
            "proactive_targets": list(settings.get("proactive_targets") or []),
            "advanced": {**ADVANCED_DEFAULTS, **(settings.get("advanced") or {})},
            "risk_ack": settings.get("risk_ack"),
            "pending_restart": any(item.get("kind") == "channel_settings" for item in pending),
            "status": self.status,
            "reason_code": self.reason_code,
            # K30: the channel page opens on settings, so it must see why sending is held.
            "send_hold_reason": self._hold_reason(),
            # K42: the failed step of reading the logged-in account (G34 shows it).
            "identity_step": self._identity_step_view(),
            "last_error": last_error,
            "bridge_revision": BRIDGE_REVISION,
        }

    def read_settings(self) -> dict:
        settings, _ = self.store.load()
        return self.public_settings(settings, self.app.state.desktop.pending_restarts())

    def _resolve_patch(self, patch: dict) -> tuple[dict, dict, bool]:
        """Validate and merge a PATCH; returns (document, secrets, config_changed). Worker thread."""
        settings, secret_values = self.store.load()
        value = copy.deepcopy(settings)
        secret_values = dict(secret_values)
        ids = dict(secret_values.get("ids") or {})
        changed = False
        if "account_ref" in patch:
            ref = patch["account_ref"]
            current = (settings.get("account") or {}).get("ref")
            if ref != current:
                account = self._accounts.get(ref)
                if account is None or len(self._accounts) < 1:
                    raise ChannelError("WECHAT_ACCOUNT_SELECTION_REQUIRED", step="account")
                value["account"] = {"ref": ref, "label": account.get("nickname") or "微信账号",
                                    "last4": _last4(account.get("wxid") or account["account"])}
                secret_values["account"] = dict(account)
                secret_values["client_version"] = self._discovered_version
                # Another account's conversations no longer apply, and its risk
                # acknowledgement does not carry over (D4), even when switching back.
                value["allowlist"], value["primary_users"], value["proactive_targets"] = [], [], []
                value["primary_user_skipped"] = False
                value["risk_ack"] = None
                ids = {}
                changed = True
        account_ref = (value.get("account") or {}).get("ref")
        if "allowlist" in patch:
            entries = patch["allowlist"]
            if not entries:
                raise ChannelError("ALLOWLIST_REQUIRED", step="allowlist")
            if not account_ref:
                raise ChannelError("WECHAT_ACCOUNT_SELECTION_REQUIRED", step="account")
            new_list, new_ids, seen = [], {}, set()
            for entry in entries:
                ref = entry["conversation_ref"]
                if ref in seen:
                    raise ChannelError("WECHAT_SESSION_NOT_RESOLVED", step="allowlist")
                seen.add(ref)
                found = self._conversations.get(ref)
                if found is not None and found.get("account_ref") == account_ref:
                    real, kind = found["id"], found["kind"]
                elif ref in ids:
                    real, kind = ids[ref]["id"], ids[ref]["kind"]
                else:
                    raise ChannelError("WECHAT_SESSION_NOT_RESOLVED", step="allowlist")
                if entry["kind"] != kind:
                    raise ChannelError("WECHAT_SESSION_NOT_RESOLVED", step="allowlist")
                label = str(entry.get("label") or "").strip() or (found or {}).get("name") or f"会话 ··{_last4(real)}"
                new_list.append({"conversation_ref": ref, "kind": kind, "label": label[:64]})
                new_ids[ref] = {"id": real, "kind": kind}
            value["allowlist"], ids = new_list, new_ids
            allowed = set(new_ids)
            value["primary_users"] = [ref for ref in value.get("primary_users") or [] if ref in allowed]
            value["proactive_targets"] = [ref for ref in value.get("proactive_targets") or [] if ref in allowed]
            changed = True
        private_refs = {ref for ref, item in ids.items() if item["kind"] == "private"}
        if "primary_users" in patch:
            refs = list(dict.fromkeys(patch["primary_users"]))
            if any(ref not in private_refs for ref in refs):
                raise ChannelError("PRIMARY_USER_SCOPE_INVALID", step="primary_user")
            # An empty list is the explicit skip of 「这就是我」 (D1); choosing someone undoes it.
            value["primary_users"], value["primary_user_skipped"] = refs, not refs
            changed = True
        if "primary_user_min_tier" in patch:
            # Not a channel configuration change: no restart, applied by the caller (D16).
            value["primary_user_min_tier"] = patch["primary_user_min_tier"]
        if "proactive_targets" in patch:
            refs = list(dict.fromkeys(patch["proactive_targets"]))
            if any(ref not in private_refs for ref in refs):
                raise ChannelError("PRIMARY_USER_SCOPE_INVALID", step="primary_user")
            value["proactive_targets"] = refs
            changed = True
        if "proactive_enabled" in patch and bool(patch["proactive_enabled"]) != bool(value.get("proactive_enabled")):
            value["proactive_enabled"] = bool(patch["proactive_enabled"])
            changed = True
        if "advanced" in patch and patch["advanced"]:
            merged = {**(value.get("advanced") or {}), **patch["advanced"]}
            if merged != (value.get("advanced") or {}):
                value["advanced"] = merged
                changed = True
        if patch.get("enabled") is True:
            if not account_ref:
                raise ChannelError("WECHAT_ACCOUNT_SELECTION_REQUIRED", step="account")
            if not value.get("allowlist"):
                raise ChannelError("ALLOWLIST_REQUIRED", step="allowlist")
            if not primary_user_decided(value):
                raise ChannelError("PRIMARY_USER_REQUIRED", step="primary_user")
            if not value.get("enabled"):
                value["enabled"] = True
                changed = True
        secret_values["ids"] = ids
        return value, secret_values, changed

    async def patch_settings(self, patch: dict) -> dict:
        await run_in_threadpool(self._key)
        if patch.get("enabled") is False:
            # Immediate stop first (N8 §4.1); configuration and history are kept.
            def disable():
                settings, secret_values = self.store.load()
                settings["enabled"] = False
                self.store.save(settings, secret_values, mark_pending=False)
                return (secret_values.get("account") or {}).get("account")
            account = await run_in_threadpool(disable)
            await self.disable()
            await self._remove_account_state(account)
            rest = {key: item for key, item in patch.items() if key != "enabled"}
            if rest:
                # The channel is stopped; there is nothing for a restart to apply.
                await self._write_patch(rest, mark_pending=False)
            return await run_in_threadpool(self.read_settings)
        return await self._write_patch(patch, mark_pending=True)

    async def _write_patch(self, patch: dict, *, mark_pending: bool) -> dict:
        def write():
            _old, old_secrets = self.store.load()
            value, secret_values, changed = self._resolve_patch(patch)
            if changed:
                self.store.save(value, secret_values, mark_pending=mark_pending)
            elif primary_user_min_tier(value) != primary_user_min_tier(_old):
                self.store.save(value, secret_values, mark_pending=False)
            old_account = (old_secrets.get("account") or {}).get("account")
            new_account = (secret_values.get("account") or {}).get("account")
            return self.read_settings(), (old_account if old_account and old_account != new_account else None)
        result, replaced = await run_in_threadpool(write)
        # D16: the saved 「这就是我」 and its minimum tier take effect at once.
        await run_in_threadpool(self.sync_relationship_min_tiers)
        await run_in_threadpool(self.refresh_origin_labels)  # D24: group names may have changed
        if replaced and replaced != self._account_in_use:
            await self._remove_account_state(replaced)
        return result

    async def _remove_account_state(self, account: str | None) -> None:
        await run_in_threadpool(self._purge_identities, account)
        remove = getattr(self.bridge(), "remove_account_state", None)
        if not account or not callable(remove):
            return
        try:
            await run_in_threadpool(remove, account)
        except Exception as exc:
            logger.warning("channel_components_close_failed error_type=%s", type(exc).__name__)

    async def acknowledge_risk(self, text_version: str) -> dict:
        if text_version != RISK_TEXT_VERSION:
            raise ChannelError("RISK_ACK_REQUIRED", step="risk_ack")
        now = _iso(_now(self.app))

        def write():
            settings, secret_values = self.store.load()
            settings["risk_ack"] = {"version": RISK_TEXT_VERSION, "acknowledged_at": now,
                                    "account_ref": (settings.get("account") or {}).get("ref")}
            self.store.save(settings, secret_values, mark_pending=False)
            return settings["risk_ack"]
        await run_in_threadpool(self._key)
        return await run_in_threadpool(write)

    # ---- plan --------------------------------------------------------------------------
    def _plan(self) -> tuple[dict, ChannelPlan | None, str | None]:
        """Saved settings resolved into a channel plan, or the blocking code. Worker thread."""
        settings, secret_values = self.store.load()
        if not settings.get("enabled"):
            return settings, None, None
        if not settings.get("account") or not secret_values.get("account"):
            return settings, None, "WECHAT_ACCOUNT_SELECTION_REQUIRED"
        ids = secret_values.get("ids") or {}
        if not settings.get("allowlist") or not ids:
            return settings, None, "ALLOWLIST_REQUIRED"
        primaries = [ids[ref]["id"] for ref in settings.get("primary_users") or []
                     if ref in ids and ids[ref]["kind"] == "private"]
        if not primaries and not settings.get("primary_user_skipped"):
            return settings, None, "PRIMARY_USER_REQUIRED"
        if not risk_ack_valid(settings):
            return settings, None, "RISK_ACK_REQUIRED"
        private_ids = tuple(item["id"] for item in ids.values() if item["kind"] == "private")
        targets = [ids[ref]["id"] for ref in settings.get("proactive_targets") or [] if ref in ids]
        role_names = ()
        registry = getattr(self.app.state, "role_registry", None)
        role_id = self._active_role()
        if registry is not None and role_id:
            try:
                name = str((registry.require_role(role_id) or {}).get("name") or "").strip()
                role_names = (name,) if name else ()
            except Exception:
                role_names = ()
        labels = {ids[item["conversation_ref"]]["id"]: item["label"]
                  for item in settings.get("allowlist") or [] if item["conversation_ref"] in ids}
        plan = ChannelPlan(
            sessions=tuple(item["id"] for item in ids.values()),
            private_ids=private_ids, primary_user_ids=tuple(dict.fromkeys(primaries)),
            proactive_enabled=bool(settings.get("proactive_enabled")),
            proactive_target_ids=tuple(dict.fromkeys(targets or primaries)),
            role_names=role_names, advanced={**ADVANCED_DEFAULTS, **(settings.get("advanced") or {})},
        )
        return {**settings, "_account": secret_values["account"], "_labels": labels, "_ids": dict(ids),
                "_client_version": secret_values.get("client_version", "")}, plan, None

    def blocking_code(self) -> str | None:
        _settings, _plan, code = self._plan()
        return code

    # ---- K36: the WeChat window must be the selected account ----------------------------
    ACCOUNT_WATCH_SECONDS = 10.0
    # K42: how often a start that found no readable login tries again.
    ACCOUNT_WAIT_SECONDS = 10.0

    def _login_code(self, account: dict) -> str | None:
        """None when exactly the selected account is logged in to WeChat, else the blocking code. Worker thread."""
        bridge = self.bridge()
        reader = getattr(bridge, "logged_in_wxids", None)
        try:
            logged_in = reader() if callable(reader) else None
        except Exception:
            logged_in = None
        code = login_check(account, logged_in)
        step = getattr(bridge, "identity_step", None)
        try:
            self._identity_step = (step() if callable(step) else None) if code == IDENTITY_UNAVAILABLE else None
        except Exception:
            self._identity_step = None
        return code

    async def _account_blocked(self, code: str, *, stage: str) -> None:
        """Land the blocked status for a failed login check (the channel is already local).

        K54 (Q29, N8 §5 D4 revised): another account no longer drops the risk acknowledgement;
        the channel waits like K42 and comes back by itself once the selected account is back."""
        self._proactive = False
        if code == ACCOUNT_MISMATCH:
            logger.warning("wechat_account_mismatch step=%s", stage, extra={"step": stage})
            self._set_status("awaiting_account", code)
            self._run_log("error", code, "电脑上登录的微信不是选定的账号，渠道已停下、不会发消息；换回选定账号后自动继续")
            self._start_account_wait()
        else:
            logger.warning("wechat_account_unverified step=%s", stage, extra={"step": stage})
            # K42: not a one-shot failure. Wait (still local: nothing is sent) and retry.
            self._set_status("awaiting_account", code)
            self._run_log("warning", code, "读不到电脑上登录的微信账号，渠道已停下、不会发消息；读到后自动继续")
            self._start_account_wait()

    def _start_account_wait(self) -> None:
        current = self._account_wait
        if current is not None and not current.done():
            return
        self._last_auto_recheck = None
        self._account_wait = asyncio.create_task(self._wait_for_account(), name="stella-wechat-account-wait")

    def _stop_account_wait(self) -> None:
        task, self._account_wait = self._account_wait, None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _waiting_for_account(self) -> bool:
        return self.status == "awaiting_account" and self.reason_code in {IDENTITY_UNAVAILABLE, ACCOUNT_MISMATCH}

    async def _wait_for_account(self) -> None:
        """K42 / K54: re-read the login every 10 seconds while the channel waits for its account.

        Exactly the selected account → start again through ``apply`` (the risk acknowledgement
        is still there); another account or nothing readable → keep waiting, sending nothing."""
        generation = self._stop_generation
        while True:
            await asyncio.sleep(self.ACCOUNT_WAIT_SECONDS)
            if generation != self._stop_generation or not self._waiting_for_account():
                return
            if self._account_checking:
                continue  # a manual re-check is reading right now
            try:
                result = await self._recheck_account("auto")
            except Exception as exc:
                logger.warning("wechat_account_wait_failed error_type=%s", type(exc).__name__)
                continue
            if result is None or not self._waiting_for_account():
                return  # started, stopped, or no longer meant to run

    async def recheck_account(self) -> dict:
        """K54: ``POST …/account/recheck`` — read the logged-in account once, now.

        Only while the channel waits for its account; a call that arrives while a check is
        running does not queue a second read. Returns the same view as ``GET …/status``."""
        if self._account_checking or not self._waiting_for_account():
            return self.status_view()
        try:
            await self._recheck_account("manual")
        except Exception as exc:
            logger.warning("wechat_account_wait_failed error_type=%s", type(exc).__name__)
        return self.status_view()

    async def _recheck_account(self, trigger: str) -> str | None:
        """One read of the logged-in account; ``matched`` / ``mismatch`` / ``unavailable``,
        or None when the channel is no longer meant to run. Never logs the wxid."""
        generation = self._stop_generation
        self._account_checking = True
        try:
            settings, plan, _blocked = await run_in_threadpool(self._plan)
            if plan is None or not settings.get("enabled"):
                return None
            code = await run_in_threadpool(self._login_code, settings["_account"])
        finally:
            self._account_checking = False
        result = "matched" if code is None else "mismatch" if code == ACCOUNT_MISMATCH else "unavailable"
        # Every manual check is logged; the 10-second loop only when its answer changes.
        if trigger == "manual" or result != self._last_auto_recheck:
            logger.info("wechat_account_recheck trigger=%s result=%s", trigger, result,
                        extra={"trigger": trigger, "result": result})
        if trigger == "auto":
            self._last_auto_recheck = result
        if generation != self._stop_generation or not self._waiting_for_account():
            return None
        if code is None:
            try:
                await self.apply()
            except Exception as exc:
                logger.warning("channel_start_failed error_type=%s", type(exc).__name__)
        elif code != self.reason_code:
            await self._account_blocked(code, stage="recheck")
        elif code == IDENTITY_UNAVAILABLE:
            self._set_status("awaiting_account", code)  # the identity step may have moved on
        return result

    def _guard_account(self, components, account: dict) -> None:
        """Check the logged-in account before every GUI send of these components.

        An unreadable login refuses that one send (nothing is typed; the part is retryable);
        another account stops the channel. Refusals are the bridge's definite ``BridgeError``.
        """
        adapter = components.adapter
        bridge = sys.modules.get(type(adapter).__module__)
        definite = getattr(bridge, "BridgeError", None) or _BridgeErrorFallback
        loop = asyncio.get_running_loop()
        lost = threading.Event()

        def refuse(code: str):
            if code == ACCOUNT_MISMATCH:
                self._sends_blocked = True
                if not lost.is_set():
                    lost.set()
                    loop.call_soon_threadsafe(self._spawn_account_lost, components, code, "send")
            else:
                logger.warning("wechat_account_unverified step=send", extra={"step": "send"})
            raise definite(ACCOUNT_NOT_VERIFIED)

        for name in GUI_SEND_METHODS:
            original = getattr(adapter, name, None)
            if not callable(original):
                continue

            def guarded(*args, _original=original, **kwargs):
                if lost.is_set():
                    raise definite(ACCOUNT_NOT_VERIFIED)
                code = self._login_code(account)
                if code is not None:
                    refuse(code)
                return _original(*args, **kwargs)
            setattr(adapter, name, guarded)

    def _spawn_account_lost(self, components, code: str, stage: str) -> None:
        task = asyncio.create_task(self._account_lost(components, code, stage), name="stella-wechat-account-lost")
        self._account_tasks.add(task)
        task.add_done_callback(self._account_tasks.discard)

    def _start_account_watch(self, components, account: dict) -> None:
        self._stop_account_watch()
        self._account_watch = asyncio.create_task(self._watch_account(components, account),
                                                  name="stella-wechat-account-watch")

    def _stop_account_watch(self) -> None:
        task, self._account_watch = self._account_watch, None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def _watch_account(self, components, account: dict) -> None:
        """Running channel: another account logged in (even without a send) stops it."""
        while self._components is components:
            await asyncio.sleep(self.ACCOUNT_WATCH_SECONDS)
            if self._components is not components:
                return
            code = await run_in_threadpool(self._login_code, account)
            if code == ACCOUNT_MISMATCH:
                await self._account_lost(components, code, "watch")
                return

    async def _account_lost(self, components, code: str, stage: str) -> None:
        """Stop listening, sending and proactive messages of a channel whose account changed."""
        self._sends_blocked = True
        self._proactive = False
        async with self._apply_lock:
            if self._components is not components:
                return  # already stopped or replaced by a newer start
            try:
                await self._to_local()
            except ChannelError:
                self._set_status("failed", "CHANNEL_CAPABILITY_DEGRADED")
                return
            self._forget_failures()  # D3: a stopped channel offers no retries
            await self._account_blocked(code, stage=stage)

    # ---- lifecycle --------------------------------------------------------------------
    async def _fallback_local(self, host, *, extra=None, budget: float = STOP_BUDGET_SECONDS) -> None:
        """Stop a running full host (lifecycle lock held) and install desktop-local."""
        from app.sidecar_runtime import local_service  # noqa: PLC0415
        deadline = asyncio.get_running_loop().time() + max(0.0, budget)
        self._stop_account_watch()
        await self._revoke_sends(max(0.0, deadline - asyncio.get_running_loop().time()))
        if isinstance(host, DesktopFullService):
            if not await host.stop_within(max(0.0, deadline - asyncio.get_running_loop().time())):
                raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")
        elif getattr(host, "_started", False):
            await host.stop()
        if not await self._finish_probes(max(0.0, deadline - asyncio.get_running_loop().time())):
            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")
        await self._close_components(max(0.0, deadline - asyncio.get_running_loop().time()))
        if extra is not None:
            try:
                await run_in_threadpool(extra.close)
            except Exception as exc:
                logger.warning("channel_components_close_failed error_type=%s", type(exc).__name__)
        self._running_ids, self._account_in_use = {}, None
        if isinstance(host, DesktopFullService):
            local = await run_in_threadpool(local_service, host.runtime, host.role_package)
            await run_in_threadpool(adopt, host, local)
        await host.start()

    async def _to_local(self, budget: float = STOP_BUDGET_SECONDS) -> None:
        host = self.host()
        if not isinstance(host, DesktopFullService):
            return
        deadline = asyncio.get_running_loop().time() + max(0.0, budget)
        try:
            await asyncio.wait_for(host._lifecycle_lock.acquire(), timeout=max(0.001, budget))
        except asyncio.TimeoutError:
            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED") from None
        try:
            await self._fallback_local(host, budget=max(0.0, deadline - asyncio.get_running_loop().time()))
        finally:
            host._lifecycle_lock.release()

    async def _revoke_sends(self, budget: float = STOP_BUDGET_SECONDS) -> None:
        self._sends_blocked = True
        components = self._components
        if components is not None and not getattr(components, "source_listener", None):
            components.source_listener = getattr(components.adapter, "_listener", None)
        sender = getattr(self._components, "sender", None)
        if sender is not None:
            if not await asyncio.to_thread(sender.revoke, min(1.0, max(0.0, budget))):
                raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")

    async def _finish_probes(self, budget: float) -> bool:
        tasks = tuple(self._probe_tasks)
        if not tasks:
            return True
        _done, pending = await asyncio.wait(tasks, timeout=max(0.0, budget))
        return not pending

    async def _close_components(self, budget: float = STOP_BUDGET_SECONDS) -> None:
        components = self._components
        if components is not None:
            deadline = asyncio.get_running_loop().time() + max(0.0, budget)
            source = getattr(components, "source_listener", None)
            if source is not None:
                threads = [getattr(source, "_thread", None),
                           *tuple(getattr(source, "_worker_threads", {}).values())]
                # The vendor stop joins per worker and may return with live users.
                def drain():
                    import time
                    until = time.monotonic() + max(0.0, budget)
                    for thread in threads:
                        if thread is not None and thread.is_alive():
                            thread.join(timeout=max(0.0, until - time.monotonic()))
                    return all(thread is None or not thread.is_alive() for thread in threads)
                if not await asyncio.to_thread(drain):
                    raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")
            if self._component_close_task is None:
                self._component_close_task = asyncio.create_task(run_in_threadpool(components.close))
            task = self._component_close_task
            done, _ = await asyncio.wait({task}, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            if not done:
                raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")
            self._component_close_task = None
            if task.cancelled() or task.exception() is not None:
                raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")
            self._components = None

    async def disable(self) -> None:
        self._stop_generation += 1
        self._stop_account_wait()
        deadline = asyncio.get_running_loop().time() + STOP_BUDGET_SECONDS
        acquired = False
        landed = False
        try:
            self._set_status("stopping")
            await self._revoke_sends(max(0.0, deadline - asyncio.get_running_loop().time()))
            await asyncio.wait_for(self._apply_lock.acquire(), timeout=max(0.001, deadline - asyncio.get_running_loop().time()))
            acquired = True
            if self.is_full():
                await self._to_local(max(0.0, deadline - asyncio.get_running_loop().time()))
            self._proactive = False
            self._forget_failures()  # D3: a stopped channel offers no retries
            self._set_status("disconnected")
            self._run_log("info", "CHANNEL_STOPPED", "已停止监听与发送")
            landed = True
        except asyncio.TimeoutError:
            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED") from None
        finally:
            if acquired:
                self._apply_lock.release()
            if not landed:
                self._set_status("failed", "CHANNEL_CAPABILITY_DEGRADED")

    async def apply(self) -> tuple[bool, str | None]:
        """Apply saved settings: desktop-full when complete, otherwise desktop-local."""
        async with self._apply_lock:
            generation = self._stop_generation
            self._stop_account_wait()
            await run_in_threadpool(self._key)
            settings, plan, blocked = await run_in_threadpool(self._plan)
            if plan is None:
                await self._to_local()
                self._proactive = False
                if not settings.get("enabled"):
                    self._set_status("disconnected")
                    return True, None
                status = {"WECHAT_ACCOUNT_SELECTION_REQUIRED": "awaiting_account",
                          "ALLOWLIST_REQUIRED": "awaiting_allowlist",
                          "PRIMARY_USER_REQUIRED": "awaiting_primary_user"}.get(blocked, "disconnected")
                self._set_status(status, blocked)
                return False, blocked
            # K36: never start on a WeChat window logged in to another (or no readable) account.
            login = await run_in_threadpool(self._login_code, settings["_account"])
            if login is not None:
                await self._to_local()
                await self._account_blocked(login, stage="start")
                return False, login
            self._set_status("starting")
            host = self.host()
            outcome: tuple[bool, str | None] | None = None
            try:
                # Stop the old listener before opening another DB in its cache.
                if isinstance(host, DesktopFullService):
                    async with host._lifecycle_lock:
                        await self._fallback_local(host)
                try:
                    components = await run_in_threadpool(
                        lambda: self.bridge().create_components(
                            account=settings["_account"]["account"], sessions=plan.sessions,
                            interval_seconds=float(plan.advanced["interval_seconds"]),
                            client_version=settings.get("_client_version", "")))
                except Exception as exc:
                    code = exc.code if isinstance(exc, ChannelError) else _CORE_ERRORS.get(str(exc), "CHANNEL_START_FAILED")
                    if isinstance(host, DesktopFullService):
                        # The previous listener must not keep running behind a failed status.
                        async with host._lifecycle_lock:
                            await self._fallback_local(host)
                    outcome = await self._start_failed(code)
                    return outcome
                if generation != self._stop_generation:
                    await run_in_threadpool(components.close)
                    outcome = (False, "CHANNEL_CAPABILITY_DEGRADED")
                    return outcome
                async with host._lifecycle_lock:
                    if isinstance(host, DesktopFullService):
                        try:
                            await self._fallback_local(host)
                        except ChannelError:
                            await run_in_threadpool(components.close)
                            outcome = (False, "CHANNEL_CAPABILITY_DEGRADED")
                            self._set_status("failed", outcome[1])
                            return outcome
                        await host.stop()
                    else:
                        await host.stop()
                    try:
                        from app.companion_drawing import make_draw_callback, make_guidance
                        from app.link_fetch import make_link_reader
                        from app.bilibili import make_service as make_bilibili
                        from app.surfing import make_settings_provider
                        role_id = host.runtime.config.role_id
                        bilibili = await run_in_threadpool(make_bilibili, self.app)
                        draw = make_draw_callback(self.app, asyncio.get_running_loop(), host.runtime, role_id)
                        self._guard_account(components, settings["_account"])
                        candidate = await run_in_threadpool(build_full_service, host.runtime, host.role_package,
                                                            components, plan, self.core_event, draw,
                                                            make_guidance(self.app, host.runtime, role_id),
                                                            make_link_reader(getattr(host.runtime, "data_dir", None),
                                                                             bilibili=bilibili.read_link,
                                                                             bilibili_short=bilibili.expand_short),
                                                            make_settings_provider(self.app), bilibili.browse, bilibili)
                        await run_in_threadpool(adopt, host, candidate)
                        # Ownership precedes start: a partially started host may retain DB users.
                        self._components = components
                        self._install_send_audit(components, host.runtime, role_id)
                        self._account_in_use = settings["_account"]["account"]
                        await asyncio.wait_for(host.start(), timeout=LISTENER_START_SECONDS)
                        if generation != self._stop_generation:
                            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED")
                    except Exception as exc:
                        logger.warning("channel_start_failed error_type=%s", type(exc).__name__)
                        await self._fallback_local(host, extra=components if self._components is not components else None, budget=2.0)
                        outcome = await self._start_failed("CHANNEL_START_FAILED")
                        return outcome
                self._components = components
                self._labels = settings["_labels"]
                self._running_ids = settings["_ids"]
                self._account_in_use = settings["_account"]["account"]
                self._sends_blocked = False
                self._send_hold = None
                self._proactive = plan.proactive_enabled
                self._set_status("connected")
                self._start_account_watch(components, settings["_account"])
                await run_in_threadpool(self.refresh_origin_labels)  # D24: names for this service
                # D25 §2.2 item 2: everyone she knows, in the background, after the K36 check passed.
                known = await run_in_threadpool(self._role_entity_ids, self._active_role())
                self.schedule_identity_refresh([*(item["id"] for item in settings["_ids"].values()), *known],
                                               "start", force=True)
                self._run_log("info", "CHANNEL_CONNECTED", "微信渠道已连接")
                outcome = (True, None)
                return outcome
            finally:
                if outcome is None:
                    # Rollback itself raised or was cancelled: never stay "starting".
                    self._proactive = False
                    self._set_status("failed", "CHANNEL_START_FAILED")

    async def _start_failed(self, code: str) -> tuple[bool, str]:
        self._proactive = False
        self._set_status("failed", code)
        self._run_log("error", code, "微信渠道启动失败，已回到本地模式")
        return False, code

    async def startup(self) -> None:
        """Sidecar start: enter desktop-full only when the saved settings are complete.

        Bounded inside N7's startup budget; any failure (settings, DPAPI, bridge)
        leaves desktop-local so the sidecar still becomes ready.
        """
        try:
            await asyncio.wait_for(self._startup(), timeout=STARTUP_CHANNEL_SECONDS)
        except Exception as exc:
            logger.warning("channel_start_failed error_type=%s", type(exc).__name__)
            try:
                host = self.host()
                if isinstance(host, DesktopFullService):
                    async with host._lifecycle_lock:
                        await self._fallback_local(host, budget=2.0)
            except Exception as cleanup:
                logger.warning("channel_components_close_failed error_type=%s", type(cleanup).__name__)
            self._proactive = False
            self._set_status("failed", "CHANNEL_START_FAILED")

    async def _startup(self) -> None:
        settings, _plan, _blocked = await run_in_threadpool(self._plan)
        if settings.get("enabled"):
            await self.apply()

    async def shutdown(self, budget: float) -> bool:
        self._stop_generation += 1
        self._stop_account_watch()
        self._stop_account_wait()
        deadline = asyncio.get_running_loop().time() + max(0.0, budget)
        try:
            await self._revoke_sends(max(0.0, deadline - asyncio.get_running_loop().time()))
        except ChannelError:
            return False
        tasks = [task for task in self._restart_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            if pending:
                return False
        host = self.host()
        if isinstance(host, DesktopFullService):
            try:
                await asyncio.wait_for(host._lifecycle_lock.acquire(), timeout=max(0.001, deadline - asyncio.get_running_loop().time()))
            except asyncio.TimeoutError:
                return False
            try:
                if not await host.stop_within(max(0.0, deadline - asyncio.get_running_loop().time())):
                    return False
                if not await self._finish_probes(max(0.0, deadline - asyncio.get_running_loop().time())):
                    return False
                await self._close_components(max(0.0, deadline - asyncio.get_running_loop().time()))
            except ChannelError:
                return False
            finally:
                host._lifecycle_lock.release()
        return True

    # ---- restart job -----------------------------------------------------------------
    async def restart(self) -> dict:
        from app.person_scope import require_data_ready
        require_data_ready(self.app)  # D24 §6.1: no channel while the data upgrade has not completed
        jobs = self.app.state.restart_jobs
        current = await run_in_threadpool(jobs.current_task)
        if current is not None:
            snapshot = await run_in_threadpool(jobs.snapshot, current["job_id"])
            if snapshot and snapshot.get("channel") == CHANNEL_KIND:
                return {"job_id": current["job_id"], "estimated_seconds": 5, "reused": True}
        code = await run_in_threadpool(self.blocking_code)
        if code is not None:
            raise ChannelError(code, step="activate")
        result = await run_in_threadpool(lambda: jobs.create_external(
            kind="restart", stage_label="等待启用微信渠道", result={"channel": CHANNEL_KIND}))
        job_id = result["job_id"]
        task = asyncio.create_task(self._run_restart(job_id), name=f"stella-restart-{job_id}")
        self._restart_tasks[job_id] = task
        task.add_done_callback(lambda _task: self._restart_tasks.pop(job_id, None))
        return {**result, "reused": False}

    async def _run_restart(self, job_id: str) -> None:
        jobs, desktop = self.app.state.restart_jobs, self.app.state.desktop
        captured = await run_in_threadpool(desktop.pending_restarts)
        await run_in_threadpool(lambda: jobs.update_job(job_id, status="running", stage="starting_channel",
                                                         stage_label="正在启动微信渠道"))
        try:
            ok, code = await self.apply()
            if ok:
                applied = [item for item in captured if item.get("kind") == "channel_settings"]
                cleared = await run_in_threadpool(desktop.clear_applied_pending_restarts, applied)
                label = "微信渠道已启用" if self.status == "connected" else "微信渠道已停止，处于本地模式"
                await run_in_threadpool(lambda: jobs.update_job(
                    job_id, status="succeeded", stage="completed", stage_label=label,
                    error=None, rolled_back=False, applied_pending_restart=cleared, channel_status=self.status))
            else:
                await run_in_threadpool(lambda: jobs.update_job(
                    job_id, status="failed", stage="failed", stage_label="微信渠道未能启用",
                    error={"code": code, "message": "微信渠道未能启用，已回到本地模式"}, rolled_back=True,
                    channel_status=self.status))
        except asyncio.CancelledError:
            await asyncio.shield(run_in_threadpool(lambda: jobs.update_job(
                job_id, status="failed", stage="failed", stage_label="微信渠道启用被取消",
                error={"code": "CHANNEL_START_FAILED", "message": "任务被取消"}, rolled_back=False)))
            raise
        except Exception as exc:
            logger.warning("channel_restart_failed error_type=%s", type(exc).__name__)
            await run_in_threadpool(lambda: jobs.update_job(
                job_id, status="failed", stage="failed", stage_label="微信渠道未能启用",
                error={"code": "CHANNEL_START_FAILED", "message": "微信渠道未能启用"}, rolled_back=False))

    # ---- diagnostic probe ----------------------------------------------------------
    PROBE_TIMEOUT_SECONDS = 30.0

    def _block_sends(self, host) -> None:
        """Outcome unknown: stop every further send until the channel is restarted."""
        self._sends_blocked = True
        channel = getattr(host, "channel", None)
        if channel is not None and hasattr(channel, "_send_blocked_reason"):
            channel._send_blocked_reason = "probe_outcome_unknown"
        self._set_status("degraded", "WECHAT_SEND_UNCONFIRMED")

    async def probe(self, conversation_ref: str, probe_text: str) -> dict:
        host = self.host()
        if not isinstance(host, DesktopFullService) or self.status != "connected" or self._sends_blocked:
            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED", retryable=True)
        # Only conversations the running listener was started with, not newer saved settings.
        target = self._running_ids.get(conversation_ref)
        if target is None:
            raise ChannelError("WECHAT_SESSION_NOT_RESOLVED", step="allowlist")
        scope = PERSON_SCOPE
        try:
            receipt = await self._send_bounded(host, scope, target["id"], probe_text, definite_ok=False)
        except _DefiniteSendFailure:
            # K29: proved undelivered (input box empty); sending stays open, the test can run again.
            raise ChannelError("WECHAT_SEND_FAILED", retryable=True) from None
        return {"verified": True, "reply_id": str(receipt)}

    async def _send_bounded(self, host, scope: str, target_id: str, text: str, *, definite_ok: bool = True):
        """One readback-verified send with the probe deadline; an unknown outcome stops further sends.

        With ``definite_ok`` an error the bridge raised before touching WeChat (RETRYABLE_SEND_ERRORS)
        is reported as ``_DefiniteSendFailure`` and leaves later sends allowed; the diagnostic probe
        keeps its original rule that every failure blocks sending.
        """
        task = asyncio.create_task(asyncio.to_thread(host.channel.send_text, scope, target_id, text))
        self._probe_tasks.add(task)

        def finished(done):
            self._probe_tasks.discard(done)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)
        try:
            receipt = await asyncio.wait_for(asyncio.shield(task), timeout=self.PROBE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            # The GUI send may still complete: treat it like the bridge's unknown outcome.
            self._block_sends(host)
            await self._revoke_sends()
            raise ChannelError("WECHAT_SEND_UNCONFIRMED") from None
        except Exception as exc:
            undelivered = str(exc) == NOT_DELIVERED  # K29: proved undelivered, never latches
            if ((definite_ok or undelivered) and type(exc).__name__ in RETRYABLE_SEND_ERRORS
                    and not self._sends_blocked):
                raise _DefiniteSendFailure() from None
            self._block_sends(host)
            raise ChannelError("WECHAT_SEND_UNCONFIRMED") from None
        if not receipt or self._sends_blocked or self.status != "connected":
            self._block_sends(host)
            raise ChannelError("WECHAT_SEND_UNCONFIRMED")
        return receipt

    # ---- K29 「我已核对，继续发送」 ----------------------------------------------------------
    async def resume_sends(self) -> dict:
        """Reopen sending after an unconfirmed send the user has checked in WeChat (N8 §7, Q15 = B).

        Only while the running channel is held on ``WECHAT_SEND_UNCONFIRMED``; otherwise
        nothing changes and ``resumed`` is false. The unconfirmed text is never resent.
        """
        host = self.host()
        if not isinstance(host, DesktopFullService) or self._components is None:
            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED", retryable=True)
        if (self.status, self.reason_code) != ("degraded", "WECHAT_SEND_UNCONFIRMED"):
            return {**self.status_view(), "resumed": False}
        sender = getattr(self._components, "sender", None)
        if sender is not None and not await asyncio.to_thread(sender.resume):
            # A reconciliation worker is still running; it settles on its own.
            raise ChannelError("CHANNEL_CAPABILITY_DEGRADED", retryable=True)
        adapter = getattr(self._components, "adapter", None)
        clear = getattr(adapter, "clear_unknown_send", None)
        if callable(clear):
            await asyncio.to_thread(clear)
        self._sends_blocked = False
        self._send_hold = None
        logger.info("wechat_send_resumed trigger=manual", extra={"trigger": "manual"})
        self._set_status("connected")
        self._run_log("info", "WECHAT_SEND_RESUMED", "已核对微信，恢复发送")
        return {**self.status_view(), "resumed": True}

    # ---- status ------------------------------------------------------------------------
    def status_view(self) -> dict:
        return {"status": self.status, "reason_code": self.reason_code, "capabilities": self.capabilities(),
                "bridge_revision": BRIDGE_REVISION, "send_hold_reason": self._hold_reason(),
                "identity_step": self._identity_step_view()}

    def _identity_step_view(self) -> str | None:
        """K42: where reading the logged-in account stopped, while that is why the channel waits."""
        return self._identity_step if self.reason_code == IDENTITY_UNAVAILABLE else None

    def _hold_reason(self) -> str | None:
        """K30: why sending is held (a K29 check code such as ``foreign_input``), else None."""
        if (self.status, self.reason_code) != ("degraded", "WECHAT_SEND_UNCONFIRMED"):
            return None
        return getattr(self, "_send_hold", None)

    def _install_send_audit(self, components, runtime, role_id: str) -> None:
        """K30: every settled unconfirmed send leaves an audit row (diagnostics page)."""
        sender = getattr(components, "sender", None)
        if sender is None:
            return

        def settled(outcome: str, check: str, step: str, info: dict) -> None:
            if outcome == "held":
                self._send_hold = check
            runtime.record_diagnostic("wechat_send_reconciled", role_id,
                                {"outcome": outcome, "reason": check, "step": step, **info})
        sender.on_settled = settled


def _localize(value) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return _iso(parsed)
    except ValueError:
        return None


# --------------------------------------------------------------------------------------
# Guided setup (wizard) — persisted per wizard_id; the current step is derived from
# saved facts so a refresh always resumes at the same step.
# --------------------------------------------------------------------------------------
class ChannelWizard:
    def __init__(self, manager: ChannelManager) -> None:
        self.manager = manager

    def create(self) -> dict:
        now = _iso(_now(self.manager.app))
        record = {"wizard_id": "wiz_" + secrets.token_hex(12), "created_at": now, "updated_at": now,
                  "discovered": False, "errors": {}, "first_message": None, "role_id": self.manager._active_role()}
        self.manager.store.save_wizard(record)
        return self.view(record)

    def load(self, wizard_id: str) -> dict:
        record = self.manager.store.wizard(wizard_id) if isinstance(wizard_id, str) else None
        if record is None:
            raise HTTPException(404, detail={"code": "NOT_FOUND"})
        return record

    def record_error(self, wizard_id: str | None, step: str, code: str | None) -> None:
        if not wizard_id:
            return
        record = self.load(wizard_id)
        errors = dict(record.get("errors") or {})
        if code is None:
            errors.pop(step, None)
        else:
            errors[step] = code
        record.update(errors=errors, updated_at=_iso(_now(self.manager.app)))
        if step == "discover" and code is None:
            record["discovered"] = True
        self.manager.store.save_wizard(record)

    def start_first_message(self, wizard_id: str, *, job_id: str | None = None) -> None:
        record = self.load(wizard_id)
        if job_id:
            record["activate_job_id"] = job_id
        feed = self.manager.app.state.event_feed
        _items, cursor = feed.read(role_id=self.manager._active_role(), scope_id=None, after=None)
        now = _now(self.manager.app)
        record["first_message"] = {"started_at": _iso(now), "deadline": _iso(now + FIRST_MESSAGE_WINDOW),
                                   "after_seq": cursor, "role_id": self.manager._active_role()}
        record["errors"] = {key: item for key, item in (record.get("errors") or {}).items()
                            if key != "first_message"}
        record["updated_at"] = _iso(now)
        self.manager.store.save_wizard(record)

    def _first_message_state(self, record: dict) -> tuple[bool, str | None, dict | None]:
        first = record.get("first_message")
        if not first:
            return False, None, None
        feed = self.manager.app.state.event_feed
        items, cursor = [], int(first["after_seq"])
        try:
            while True:
                page, cursor = feed.read(role_id=first["role_id"], scope_id=None, after=cursor, limit=EVENT_PAGE)
                items.extend(item for item in page
                             if item["event"] in {"wechat.inbound_message", "wechat.reply_sent", "run.log"})
                if len(page) < EVENT_PAGE:
                    break
        except Exception:
            pass
        inbound_ids = {item["data"].get("message_id") for item in items if item["event"] == "wechat.inbound_message"}
        progress = {"received": bool(inbound_ids), "replied": False, "deadline": first["deadline"]}
        if any(item["event"] == "wechat.reply_sent" and item["data"].get("verified") is True
               and inbound_ids & set(item["data"].get("source_message_ids") or []) for item in items):
            progress["replied"] = True
            return True, None, progress
        if inbound_ids and any(item["event"] == "run.log" and item["data"].get("code") == "WECHAT_SEND_UNCONFIRMED"
                               for item in items):
            return False, "WECHAT_SEND_UNCONFIRMED", progress
        # Without a verified reply the window always applies, even after an
        # unanswered inbound (group message without a mention, unread reply).
        deadline = datetime.fromisoformat(first["deadline"])
        if _now(self.manager.app) > deadline:
            return False, "WECHAT_FIRST_MESSAGE_TIMEOUT", progress
        return False, None, progress

    def view(self, record: dict) -> dict:
        manager = self.manager
        settings, _secret_values = manager.store.load()
        facts = {
            "prepare": True,
            "discover": bool(record.get("discovered")),
            "account": bool(settings.get("account")),
            "allowlist": bool(settings.get("allowlist")),
            "primary_user": primary_user_decided(settings),
            "risk_ack": risk_ack_valid(settings),
            "activate": manager.is_full() and manager.status in {"connected", "degraded"},
        }
        passed, first_error, progress = self._first_message_state(record)
        facts["first_message"] = passed
        step = next((name for name in WIZARD_STEPS if not facts[name]), "completed")
        errors = dict(record.get("errors") or {})
        if first_error:
            errors["first_message"] = first_error
        job_id = record.get("activate_job_id")
        if step == "activate" and job_id and "activate" not in errors:
            job = manager.app.state.restart_jobs.snapshot(job_id)
            if job and job.get("status") == "failed" and isinstance(job.get("error"), dict):
                errors["activate"] = job["error"].get("code") or "CHANNEL_START_FAILED"
        error = errors.get(step) if step != "completed" else None
        return {
            "wizard_id": record["wizard_id"], "step": step, "completed_steps": [name for name in WIZARD_STEPS
                                                                                if facts[name]],
            "error": ({"step": step, "reason_code": error,
                       "retryable": error in {"WECHAT_FIRST_MESSAGE_TIMEOUT", "WECHAT_NOT_RUNNING",
                                              "WECHAT_NOT_LOGGED_IN"}} if error else None),
            "first_message": progress, "risk_text_version": RISK_TEXT_VERSION,
            "status": manager.status, "bridge_revision": BRIDGE_REVISION,
            "created_at": record["created_at"], "updated_at": record["updated_at"],
        }


__all__ = ["ChannelError", "ChannelManager", "ChannelWizard", "RealWeChatBridge", "RISK_TEXT",
           "RISK_TEXT_VERSION", "LOCAL_CAPABILITIES", "BRIDGE_REVISION", "make_ref", "risk_ack_valid",
           "primary_user_decided"]
