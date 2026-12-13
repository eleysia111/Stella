"""Optional production registration for the wechatauto desktop backend."""

from __future__ import annotations

import importlib
import asyncio
import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class WeChatAutoSettings:
    """Explicit bridge configuration; callers own where every value comes from.

    The desktop sidecar builds this from its saved channel settings and never
    reads ``STELLA_*``; ``from_environment`` only serves the standalone CLI.
    No account, bridge root or client version has a built-in default: an
    unset account must resolve to exactly one logged-in candidate.
    """

    sessions: tuple[str, ...]
    account: str = ""
    source_root: Path | None = None
    state_dir: Path | None = None
    client_version: str = ""
    interval_seconds: float = 1.0
    scope_prefix: str = "wechatauto"
    # Sessions taken from discovery are already stable usernames/chatroom IDs;
    # they must not be re-resolved by display name.
    sessions_are_ids: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.sessions, tuple) or not self.sessions:
            raise ValueError("sessions must be a non-empty tuple")
        if any(not isinstance(item, str) or not item.strip() for item in self.sessions):
            raise ValueError("sessions must contain non-empty strings")
        if not isinstance(self.scope_prefix, str) or not self.scope_prefix.strip():
            raise ValueError("scope_prefix must be non-empty")
        interval = float(self.interval_seconds)
        if not 0.1 <= interval <= 30:
            raise ValueError("interval_seconds out of range")

    @classmethod
    def from_environment(cls, *, scope_prefix: str = "wechatauto") -> "WeChatAutoSettings":
        raw_sessions = os.environ.get("STELLA_WECHATAUTO_SESSIONS", "")
        sessions = tuple(dict.fromkeys(item.strip() for item in raw_sessions.split(",") if item.strip()))
        if not sessions:
            raise RuntimeError("missing_environment:STELLA_WECHATAUTO_SESSIONS")
        try:
            interval = float(os.environ.get("STELLA_WECHATAUTO_INTERVAL_SECONDS", "1"))
        except ValueError as exc:
            raise RuntimeError("invalid_environment:STELLA_WECHATAUTO_INTERVAL_SECONDS") from exc
        if not 0.1 <= interval <= 30:
            raise RuntimeError("invalid_environment:STELLA_WECHATAUTO_INTERVAL_SECONDS")

        source_root = os.environ.get("STELLA_WECHATAUTO_ROOT", "").strip()
        state_dir = os.environ.get("STELLA_WECHATAUTO_STATE_DIR", "").strip()
        account = os.environ.get("STELLA_WECHATAUTO_ACCOUNT", "").strip()
        client_version = os.environ.get("STELLA_WECHATAUTO_CLIENT_VERSION", "").strip()
        return cls(
            sessions=sessions,
            account=account,
            source_root=Path(source_root).expanduser() if source_root else None,
            state_dir=Path(state_dir).expanduser() if state_dir else None,
            client_version=client_version,
            interval_seconds=interval,
            scope_prefix=scope_prefix.strip(),
        )


@dataclass
class WeChatAutoComponents:
    adapter: Any
    listener: Any
    database: Any = None
    account_wxid: str = ""
    account_nickname: str = ""
    sessions: tuple[str, ...] = ()
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self.adapter, "close", None)
            if callable(close):
                close()
        finally:
            close = getattr(self.database, "close", None)
            if callable(close):
                close()


class _ReadyWeChatAutoListener:
    """Expose the synchronous database thread's startup as an async signal."""

    task_name = "stella-wechatauto-listener"

    def __init__(self, listener: Any, adapter: Any) -> None:
        self._listener = listener
        self._adapter = adapter
        self._ready = asyncio.Event()
        self._run_task: asyncio.Task | None = None

    def capability_status(self):
        return self._listener.capability_status()

    async def run_forever(self, on_event, *, stop_event: asyncio.Event) -> None:
        self._run_task = asyncio.current_task()
        self._ready = asyncio.Event()
        run_task = asyncio.create_task(
            self._listener.run_forever(on_event, stop_event=stop_event),
            name="wechatauto-listener-runner",
        )
        try:
            while not run_task.done():
                source_listener = getattr(self._adapter, "_listener", None)
                source_thread = getattr(source_listener, "_thread", None)
                if source_thread is not None and source_thread.is_alive():
                    self._ready.set()
                    break
                await asyncio.sleep(0.05)
            await run_task
        finally:
            if not run_task.done():
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)

    async def wait_until_ready(self, *, timeout_seconds: float = 20.0) -> None:
        if not 0.1 <= float(timeout_seconds) <= 120:
            raise ValueError("listener_start_timeout_out_of_range")
        deadline = asyncio.get_running_loop().time() + float(timeout_seconds)
        while not self._ready.is_set():
            task = self._run_task
            if task is not None and task.done():
                error = task.exception() if not task.cancelled() else None
                if error is not None:
                    raise RuntimeError("wechatauto_listener_start_failed") from error
                raise RuntimeError("wechatauto_listener_stopped_before_ready")
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError("wechatauto_listener_start_timeout")
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=min(0.05, remaining))
            except asyncio.TimeoutError:
                continue

    async def reconnect(self) -> None:
        await self._listener.reconnect()

    async def stop(self) -> None:
        await self._listener.stop()


def _load_dependencies(source_root: Path | None) -> tuple[Any, ...]:
    if source_root is not None:
        package_dir = source_root / "wechatauto"
        if not (package_dir / "stella_bridge.py").is_file():
            raise RuntimeError("invalid_environment:STELLA_WECHATAUTO_ROOT")
        source_value = str(source_root.resolve())
        if source_value in sys.path:
            sys.path.remove(source_value)
        sys.path.insert(0, source_value)

    try:
        db_module = importlib.import_module("wechatauto.db")
        gui_module = importlib.import_module("wechatauto.guia")
        bridge_module = importlib.import_module("wechatauto.stella_bridge")
        param_module = importlib.import_module("wechatauto.param")
        logger_module = importlib.import_module("wechatauto.logger")
    except ImportError as exc:
        raise RuntimeError("wechatauto_dependencies_unavailable") from exc
    return (
        db_module.WeChatDB,
        db_module.list_accounts,
        gui_module.WeChatGUI,
        bridge_module.WeChatAutoStellaAdapter,
        bridge_module.WeChatAutoStellaListener,
        param_module.WxParam,
        logger_module.wxlog,
    )


def account_workdir(state_dir: Path, account: str) -> Path:
    """The single per-account directory for decrypted databases and keys."""
    return Path(state_dir) / "accounts" / hashlib.sha256(account.encode("utf-8")).hexdigest()[:16]


def _resolve_account(accounts: list[dict[str, Any]], requested: str) -> str:
    matches = [row for row in accounts if str(row.get("account") or "") == requested] if requested else accounts
    if len(matches) != 1:
        raise RuntimeError("wechat_account_selection_required")
    account = str(matches[0].get("account") or "").strip()
    if not account:
        raise RuntimeError("wechat_account_identity_unavailable")
    return account


def _resolve_sessions(db: Any, sessions: tuple[str, ...], *, already_ids: bool = False) -> tuple[str, ...]:
    resolved = []
    for value in sessions:
        if already_ids or value.casefold().endswith("@chatroom") or value.startswith("wxid_") or value == "filehelper":
            username = value
        else:
            try:
                username = db.group_name_to_id(value)
            except Exception:
                username = None
            if not username:
                raise RuntimeError("wechat_session_not_resolved")
        if username in resolved:
            raise RuntimeError("duplicate_wechat_session")
        resolved.append(username)
    return tuple(resolved)


def _report_media_reasons(adapter, resolver) -> None:
    """Wrap ``hydrate_for_llm`` so a photo the resolver could not read keeps its reason."""
    reason_for = getattr(resolver, "failure_reason", None)
    original = getattr(adapter, "hydrate_for_llm", None)
    if not callable(reason_for) or not callable(original):
        return
    from dataclasses import replace
    from ..media import MediaKind
    from ..media.unavailable import MEDIA_STATUS_REASONS

    def hydrate_for_llm(inbound):
        result = original(inbound)
        conversation = str(result.metadata.get("conversation_id") or "")
        attachments, changed = [], False
        for item in result.attachments:
            reason = None
            if item.kind is MediaKind.IMAGE and not item.url:
                reason = reason_for(conversation, item.metadata.get("source_local_id"))
            if reason in MEDIA_STATUS_REASONS:
                item = replace(item, metadata={**item.metadata, "media_status_reason": reason,
                                               "media_preparation_error": reason})
                changed = True
            attachments.append(item)
        return replace(result, attachments=tuple(attachments)) if changed else result

    adapter.hydrate_for_llm = hydrate_for_llm


def create_wechat_auto_components(
    settings: WeChatAutoSettings,
    *,
    data_dir: Path,
    dependencies: tuple[Any, ...] | None = None,
    media_resolver_factory: Any = None,
) -> WeChatAutoComponents:
    """Create one account-scoped database adapter and its sole Listener.

    ``media_resolver_factory(db)`` (desktop K22 step 3) returns the adapter's
    ``media_resolver``; when it also offers ``failure_reason(conversation_id, local_id)``
    the reason of a photo that could not be read is copied onto the attachment (D17).
    """

    (WeChatDB, list_accounts, WeChatGUI, Adapter, Listener, WxParam, wxlog) = (
        dependencies if dependencies is not None else _load_dependencies(settings.source_root)
    )
    WxParam.ENABLE_FILE_LOGGER = False
    console_handler = getattr(wxlog, "console_handler", None)
    if console_handler is not None:
        console_handler.setLevel(30)

    account = _resolve_account(list_accounts(), settings.account)
    state_dir = (settings.state_dir or (data_dir / "wechatauto")).expanduser().resolve()
    db_workdir = account_workdir(state_dir, account)
    key_file = db_workdir / "keys.json"
    bridge_state = state_dir / "bridge"
    state_dir.mkdir(parents=True, exist_ok=True)
    db = WeChatDB(workdir=str(db_workdir), keys_file=str(key_file), account=account)
    adapter = None
    try:
        sessions = _resolve_sessions(db, settings.sessions, already_ids=settings.sessions_are_ids)
        self_info = db.get_self_info() or {}
        self_wxid = str(self_info.get("username") or db.wxid or "")
        if not self_wxid:
            raise RuntimeError("wechat_account_identity_unavailable")
        media_resolver = media_resolver_factory(db) if media_resolver_factory is not None else None
        adapter = Adapter(
            **({"media_resolver": media_resolver} if media_resolver is not None else {}),
            db=db,
            sender_factory=WeChatGUI,
            state_dir=bridge_state,
            account_wxid=self_wxid,
            client_version=settings.client_version,
            scope_prefix=settings.scope_prefix,
            interval=settings.interval_seconds,
            max_retries=0,
        )
        if media_resolver is not None:
            _report_media_reasons(adapter, media_resolver)
        listener = Listener(adapter, sessions=sessions, discover=False)
        ready_listener = _ReadyWeChatAutoListener(listener, adapter)
        nickname = str(self_info.get("nickname") or self_info.get("nick_name") or "").strip()
        return WeChatAutoComponents(adapter=adapter, listener=ready_listener, database=db,
                                    account_wxid=self_wxid, account_nickname=nickname, sessions=sessions)
    except Exception:
        if adapter is not None:
            adapter.close()
        close = getattr(db, "close", None)
        if callable(close):
            close()
        raise


__all__ = [
    "WeChatAutoComponents",
    "WeChatAutoSettings",
    "create_wechat_auto_components",
]
