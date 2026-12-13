from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import signal
import sqlite3
from pathlib import Path

from .adapters import WeChatPadProAdapter, WeChatPadProSettings, WeChatPadProSyncListener
from .adapters.wechatauto_runtime import (
    WeChatAutoComponents,
    WeChatAutoSettings,
    create_wechat_auto_components,
)
from .proactive import PollConfig, ProactiveTarget
from .proactive import JsonShareEventSource
from .providers import OpenAICompatibleProvider
from .runtime import StellaConfig, StellaRuntime
from .service import StellaService, StellaServiceConfig
from .roles import load_role_package
from .conversation_context import ContextConfig


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, str(default)).strip()
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"invalid_integer:{name}") from exc


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name, str(default)).strip()
    try:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError
        return parsed
    except ValueError as exc:
        raise RuntimeError(f"invalid_float:{name}") from exc


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0").strip().casefold() in {"1", "true", "yes", "on"}


def _consolidation_narrative_settings() -> dict[str, object]:
    return {
        "consolidation_narrative_enabled": _env_bool("STELLA_CONSOLIDATION_NARRATIVE_ENABLED", True),
        "consolidation_narrative_timeout_seconds": _env_float("STELLA_CONSOLIDATION_NARRATIVE_TIMEOUT_SECONDS", 30.0),
        "consolidation_narrative_max_chars": _env_int("STELLA_CONSOLIDATION_NARRATIVE_MAX_CHARS", 800),
    }


def _targets(scope_prefix: str) -> tuple[ProactiveTarget, ...]:
    raw = os.environ.get("STELLA_PROACTIVE_TARGET_WXIDS", "")
    ids = tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    return tuple(ProactiveTarget(f"{scope_prefix}-private", item, item, "private") for item in ids)


def _desktop_api_settings() -> tuple[bool, str, str, int]:
    enabled = _env_bool("STELLA_DESKTOP_API_ENABLED", False)
    if not enabled:
        return False, "", "127.0.0.1", 8765
    key = os.environ.get("STELLA_API_KEY", "")
    host = os.environ.get("STELLA_API_HOST", "127.0.0.1").strip()
    port = _env_int("STELLA_API_PORT", 8765)
    if len(key) < 32:
        raise RuntimeError("invalid_environment:STELLA_API_KEY")
    if host not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("invalid_environment:STELLA_API_HOST_must_be_loopback")
    if not 1 <= port <= 65535:
        raise RuntimeError("invalid_environment:STELLA_API_PORT")
    return enabled, key, host, port


def _create_wechat_backend(
    backend: str,
    *,
    api_url: str,
    sync_url: str,
    credential: str,
    scope_prefix: str,
    data_dir: Path,
) -> tuple[object, object, WeChatAutoComponents | None]:
    if backend == "padpro":
        if not credential:
            raise RuntimeError("missing_environment:STELLA_WECHATPAD_ACCESS_TOKEN")
        adapter = WeChatPadProAdapter(WeChatPadProSettings(
            api_url,
            credential,
            timeout_seconds=float(_env_int("STELLA_HTTP_TIMEOUT_SECONDS", 30)),
            account_wxid=os.environ.get("STELLA_WECHAT_WXID", "").strip(),
        ))
        listener = WeChatPadProSyncListener(
            api_base_url=api_url,
            sync_base_url=sync_url,
            authcode=credential,
            timeout_seconds=float(_env_int("STELLA_SYNC_TIMEOUT_SECONDS", 30)),
            heartbeat_seconds=float(_env_int("STELLA_SYNC_HEARTBEAT_SECONDS", 25)),
        )
        return adapter, listener, None
    if backend == "wechatauto":
        settings = WeChatAutoSettings.from_environment(scope_prefix=scope_prefix)
        components = create_wechat_auto_components(settings, data_dir=data_dir)
        return components.adapter, components.listener, components
    raise RuntimeError("invalid_environment:STELLA_WECHAT_BACKEND")


async def _start_desktop_api(service, runtime, *, api_key: str, host: str, port: int):
    try:
        import uvicorn
        from app.main import create_app
    except ImportError as exc:
        raise RuntimeError("desktop_api_dependencies_unavailable") from exc
    app = create_app(stella_service=service, stella_runtime=runtime, api_key=api_key)
    server = uvicorn.Server(uvicorn.Config(
        app, host=host, port=port,
        log_level=os.environ.get("STELLA_API_LOG_LEVEL", "warning").casefold(),
        access_log=False, lifespan="on",
    ))
    # Core owns process signals; embedded Uvicorn must not replace or replay them.
    from contextlib import contextmanager

    @contextmanager
    def no_signal_capture():
        yield

    server.capture_signals = no_signal_capture
    task = asyncio.create_task(server.serve(), name="stella-desktop-api")
    loop = asyncio.get_running_loop()
    startup_deadline = loop.time() + 15
    while not server.started and not task.done() and loop.time() < startup_deadline:
        await asyncio.sleep(0.05)
    if task.done():
        await task
        raise RuntimeError("desktop_api_stopped_during_startup")
    if not server.started:
        server.should_exit = True
        await asyncio.gather(task, return_exceptions=True)
        raise RuntimeError("desktop_api_start_timeout")
    return server, task


async def _stop_desktop_api(server, task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=10)
    except asyncio.TimeoutError:
        server.force_exit = True
        await asyncio.gather(task, return_exceptions=True)
    except Exception as exc:
        logging.getLogger("stella.desktop_api").warning(
            "desktop_api_shutdown_failed error_type=%s", type(exc).__name__
        )


def _load_role_package(data_dir: Path | None = None):
    configured_id = os.environ.get("STELLA_ROLE_PACKAGE", "shiroha").strip().casefold()
    resolved_data = data_dir or StellaConfig().resolved_data_dir()
    database = resolved_data / "stella.sqlite3"
    if database.is_file():
        try:
            connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
            try:
                table = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='role_registry'").fetchone()
                if table:
                    row = connection.execute("SELECT payload_json FROM role_registry WHERE status='active'").fetchone()
                    if row is None:
                        raise RuntimeError("active_role_registry_entry_missing")
                    entry = json.loads(row[0])
                    role_id = str(entry.get("role_id", ""))
                    source = str(entry.get("source", ""))
                    if source == "bundled":
                        root = Path(__file__).parent / "roles" / role_id
                        roles_root = resolved_data / "roles"
                        override = roles_root / role_id
                        if roles_root.exists() and (roles_root.is_symlink() or not roles_root.resolve().is_relative_to(resolved_data.resolve())):
                            raise RuntimeError("active_role_package_path_unsafe")
                        if override.exists():
                            if override.is_symlink() or not override.resolve().is_relative_to(resolved_data.resolve()):
                                raise RuntimeError("active_role_package_path_unsafe")
                            root = override
                    elif source in {"imported", "created"}:
                        root = resolved_data / "roles" / role_id
                    else:
                        raise RuntimeError("active_role_source_invalid")
                    if entry.get("package_available") is not True or not root.is_dir() or root.is_symlink():
                        raise RuntimeError("active_role_package_unavailable")
                    return load_role_package(role_id, override_path=root)
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise RuntimeError("active_role_registry_unavailable") from exc
    role_path_value = os.environ.get("STELLA_ROLE_PROMPT", "").strip()
    role_path = Path(role_path_value).expanduser() if role_path_value else None
    if role_path is None:
        default_override = Path(__file__).parent / "roles" / "shiroha" / "wechat_persona_prompt.override.txt"
        if default_override.is_file():
            role_path = default_override
    return load_role_package(configured_id, override_path=role_path)


def _runtime_config(role_package=None) -> StellaConfig:
    embedding_url = os.environ.get("STELLA_EMBEDDING_API_URL", "").strip() or None
    embedding_model = os.environ.get("STELLA_EMBEDDING_MODEL", "").strip() or ("text-embedding-3-small" if embedding_url else "stella-hash")
    try:
        configured = json.loads(os.environ.get("STELLA_RELATIONSHIP_MIN_TIERS", "[]"))
        if not isinstance(configured, list) or any(not isinstance(row, dict) or set(row) != {"scope_id", "entity_id", "tier"} for row in configured):
            raise ValueError
        minimum_tiers = tuple((row["scope_id"], row["entity_id"], row["tier"]) for row in configured)
        StellaConfig(relationship_min_tiers=minimum_tiers)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("invalid_environment:STELLA_RELATIONSHIP_MIN_TIERS") from exc
    return StellaConfig(
        timezone_name=os.environ.get("STELLA_TIMEZONE", "Asia/Shanghai"),
        role_id=role_package.role_id if role_package else os.environ.get("STELLA_ROLE_ID", "stella"),
        world_role_id=role_package.role_id if role_package else "shiroha",
        role_package=role_package,
        role_package_root=role_package.root if role_package else None,
        embedding_model=embedding_model,
        embedding_version=os.environ.get("STELLA_EMBEDDING_VERSION", "1").strip() or "1",
        embedding_api_url=embedding_url,
        embedding_api_key=os.environ.get("STELLA_EMBEDDING_API_KEY", ""),
        embedding_timeout_seconds=_env_float("STELLA_EMBEDDING_TIMEOUT_SECONDS", 60.0),
        embedding_retry_attempts=_env_int("STELLA_EMBEDDING_RETRY_ATTEMPTS", 3),
        embedding_retry_backoff_seconds=_env_float("STELLA_EMBEDDING_RETRY_BACKOFF_SECONDS", 1.0),
        relationship_min_tiers=minimum_tiers,
        context_config=ContextConfig(
            recent_tokens=_env_int("STELLA_CONTEXT_RECENT_TOKENS", 16_384),
            request_tokens=_env_int("STELLA_CONTEXT_REQUEST_TOKENS", 32_768),
            summary_tokens=_env_int("STELLA_CONTEXT_SUMMARY_TOKENS", 2_048),
            recent_media_count=_env_int("STELLA_CONTEXT_MEDIA_COUNT", 3),
        ),
    )


async def _serve() -> None:
    backend = os.environ.get("STELLA_WECHAT_BACKEND", "wechatauto").strip().casefold() or "wechatauto"
    if backend not in {"padpro", "wechatauto"}:
        raise RuntimeError("invalid_environment:STELLA_WECHAT_BACKEND")
    credential = os.environ.get("STELLA_WECHATPAD_ACCESS_TOKEN", "").strip()
    api_url = os.environ.get("STELLA_WECHATPAD_BASE_URL", "http://127.0.0.1:28062").rstrip("/")
    sync_url = os.environ.get("STELLA_WECHATPAD_SYNC_BASE_URL", "http://127.0.0.1:28089").rstrip("/")
    llm_url = os.environ.get("STELLA_LLM_API_URL", "").strip()
    model = os.environ.get("STELLA_LLM_MODEL", "").strip()
    if backend == "padpro" and not credential:
        raise RuntimeError("missing_environment:STELLA_WECHATPAD_ACCESS_TOKEN")
    if not llm_url or not model:
        raise RuntimeError("missing_environment:STELLA_LLM_API_URL_or_STELLA_LLM_MODEL")

    desktop_api_enabled, desktop_api_key, api_host, api_port = _desktop_api_settings()

    default_scope_prefix = "wechatpadpro" if backend == "padpro" else "wechatauto"
    scope_prefix = os.environ.get("STELLA_SCOPE_PREFIX", default_scope_prefix).strip() or default_scope_prefix
    role_package = _load_role_package()
    primary_user_ids = tuple(dict.fromkeys(item.strip() for item in os.environ.get("STELLA_PRIMARY_USER_IDS", "").split(",") if item.strip()))
    runtime = StellaRuntime(_runtime_config(role_package))
    components = None
    try:
        adapter, listener, components = _create_wechat_backend(
            backend,
            api_url=api_url,
            sync_url=sync_url,
            credential=credential,
            scope_prefix=scope_prefix,
            data_dir=runtime.data_dir,
        )
    except BaseException:
        runtime.close()
        raise
    provider = OpenAICompatibleProvider(
        llm_url,
        os.environ.get("STELLA_LLM_API_KEY", ""),
        timeout_seconds=float(_env_int("STELLA_LLM_TIMEOUT_SECONDS", 120)),
        retry_attempts=_env_int("STELLA_LLM_RETRY_ATTEMPTS", 2),
        retry_backoff_seconds=_env_float("STELLA_LLM_RETRY_BACKOFF_SECONDS", 1.0),
    )
    scheduled = tuple(item.strip() for item in os.environ.get("STELLA_PROACTIVE_SCHEDULE", "").split(",") if item.strip())
    poll_config = PollConfig(
        enabled=_env_bool("STELLA_PROACTIVE_ENABLED", True),
        interval_seconds=_env_int("STELLA_PROACTIVE_INTERVAL_SECONDS", 30),
        cooldown_seconds=_env_int("STELLA_PROACTIVE_COOLDOWN_SECONDS", 900),
        silence_after_seconds=_env_int("STELLA_PROACTIVE_SILENCE_SECONDS", 3_600),
        memory_revisit_window_seconds=_env_int("STELLA_PROACTIVE_MEMORY_WINDOW_SECONDS", 14_400),
        role_daily_hard_cap=_env_int("STELLA_PROACTIVE_ROLE_DAILY_HARD_CAP", 6),
        quiet_start_minute=_env_int("STELLA_QUIET_START_MINUTE", 23 * 60),
        quiet_end_minute=_env_int("STELLA_QUIET_END_MINUTE", 7 * 60),
        scheduled_local_times=scheduled,
        timezone_name=os.environ.get("STELLA_TIMEZONE", "Asia/Shanghai"),
    )
    poller = runtime.create_proactive_poller(provider, adapter, model=model, config=poll_config, role_package=role_package, primary_user_ids=primary_user_ids)
    share_feed = os.environ.get("STELLA_SHARE_EVENT_FEED", "").strip()
    service = StellaService(
        runtime,
        provider,
        adapter,
        config=StellaServiceConfig(
            model=model,
            role_package=role_package,
            primary_user_ids=primary_user_ids,
            scope_prefix=scope_prefix,
            # The listener only reads the configured sessions; proactive
            # messages may only reach the private chats among them.
            inbound_allowed_conversation_ids=components.sessions if components is not None else None,
            proactive_allowed_entity_ids=(tuple(item for item in components.sessions
                                                if not item.casefold().endswith("@chatroom"))
                                          if components is not None else None),
            proactive_discover_existing=_env_bool("STELLA_PROACTIVE_DISCOVER_EXISTING", False),
            memory_extraction_enabled=_env_bool("STELLA_MEMORY_EXTRACTION_ENABLED", True),
            belief_extraction_enabled=_env_bool("STELLA_BELIEF_EXTRACTION_ENABLED", True),
            consolidation_enabled=_env_bool("STELLA_CONSOLIDATION_ENABLED", True),
            consolidation_interval_seconds=_env_float("STELLA_CONSOLIDATION_INTERVAL_SECONDS", 60.0),
            consolidation_min_age_seconds=_env_int("STELLA_CONSOLIDATION_MIN_AGE_SECONDS", 300),
            consolidation_batch_size=_env_int("STELLA_CONSOLIDATION_BATCH_SIZE", 20),
            consolidation_max_attempts=_env_int("STELLA_CONSOLIDATION_MAX_ATTEMPTS", 3),
            consolidation_retry_delay_seconds=_env_int("STELLA_CONSOLIDATION_RETRY_DELAY_SECONDS", 60),
            consolidation_cluster_window_seconds=_env_int("STELLA_CONSOLIDATION_CLUSTER_WINDOW_SECONDS", 86_400),
            **_consolidation_narrative_settings(),
            embedding_index_enabled=_env_bool("STELLA_EMBEDDING_INDEX_ENABLED", True),
            embedding_index_interval_seconds=_env_float("STELLA_EMBEDDING_INDEX_INTERVAL_SECONDS", 30.0),
            embedding_index_batch_size=_env_int("STELLA_EMBEDDING_INDEX_BATCH_SIZE", 16),
            document_failure_grace_seconds=_env_float("STELLA_DOCUMENT_FAILURE_GRACE_SECONDS", 15.0),
            document_duplicate_window_seconds=_env_float("STELLA_DOCUMENT_DUPLICATE_WINDOW_SECONDS", 10.0),
            turn_quiet_seconds=_env_float("STELLA_TURN_QUIET_SECONDS", 2.0),
            turn_active_seconds=_env_float("STELLA_TURN_ACTIVE_SECONDS", 5.0),
            turn_continuation_seconds=_env_float("STELLA_TURN_CONTINUATION_SECONDS", 2.0),
            turn_max_seconds=_env_float("STELLA_TURN_MAX_SECONDS", 8.0),
            media_prepare_timeout_seconds=_env_float("STELLA_MEDIA_PREPARE_TIMEOUT_SECONDS", 90.0),
            conversation_concurrency=_env_int("STELLA_CONVERSATION_CONCURRENCY", 4),
            turn_max_regenerations=_env_int("STELLA_TURN_MAX_REGENERATIONS", 2),
        ),
        poller=poller,
        proactive_targets=_targets(scope_prefix),
        listener=listener,
        share_event_source=JsonShareEventSource(Path(share_feed)) if share_feed else None,
    )
    loop = asyncio.get_running_loop()
    stop_requested = asyncio.Event()
    installed_signals = []
    api_server = None
    api_task = None
    stop_task = None
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stop_requested.set)
            installed_signals.append(signum)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
    try:
        await service.start()
        if desktop_api_enabled:
            api_server, api_task = await _start_desktop_api(
                service, runtime, api_key=desktop_api_key, host=api_host, port=api_port
            )
        print(
            f"STELLA_SERVICE_READY backend={backend} "
            "proactive_poller=managed websocket_listener=managed",
            flush=True,
        )
        stop_task = asyncio.create_task(stop_requested.wait(), name="stella-stop-wait")
        wait_set = {stop_task}
        if api_task is not None:
            wait_set.add(api_task)
        done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
        if api_task is not None and api_task in done and not stop_requested.is_set():
            await api_task
            raise RuntimeError("desktop_api_stopped_unexpectedly")
    finally:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        if api_server is not None and api_task is not None:
            await _stop_desktop_api(api_server, api_task)
        try:
            await service.stop()
        finally:
            try:
                if components is not None:
                    components.close()
            finally:
                for signum in installed_signals:
                    loop.remove_signal_handler(signum)
                runtime.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="stella")
    parser.add_argument("--serve", action="store_true", help="run the configured standalone service until stopped")
    parser.add_argument("--health", action="store_true", help="print local health and exit")
    args = parser.parse_args(argv)
    if args.serve or _env_bool("STELLA_SERVICE", False):
        logging.basicConfig(level=os.environ.get("STELLA_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
        try:
            asyncio.run(_serve())
        except KeyboardInterrupt:
            logging.getLogger("stella.service").info("stella_service_interrupted")
        except (OSError, RuntimeError, ValueError) as exc:
            logging.getLogger("stella.service").error("stella_service_start_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
            raise SystemExit(2) from None
        return
    with StellaRuntime(_runtime_config(_load_role_package())) as runtime:
        print(runtime.health())


if __name__ == "__main__":
    main()

