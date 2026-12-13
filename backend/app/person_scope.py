"""Desktop D24: one data scope per role (``wechatauto``), and the v1.1.8 scope aliases.

- ``PERSON_SCOPE`` is the only scope role data lives in after the D24 migration.
- Callers may omit ``scope_id``; the old values ``desktop`` / ``wechatauto-private`` /
  ``wechatauto-group`` are accepted in v1.1.8 only and read as ``wechatauto``
  (``role_scope_alias_used`` is logged once per value).
- The startup migration runs before channels and background work; if it fails, the
  app stays up for diagnostics but role data answers 503 ``DATA_UPGRADE_FAILED``.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import HTTPException

PERSON_SCOPE = "wechatauto"
SCOPE_ALIASES = frozenset({"desktop", "wechatauto-private", "wechatauto-group"})
MIGRATION_VERSION = "d24-person-unified"
UPGRADE_BACKUP_DIR = "upgrade-backups"
logger = logging.getLogger("stella_desktop_api.person_scope")
_aliases_seen: set[str] = set()
_alias_lock = threading.Lock()
# Conversation ID → display label (group names from the channel's allowlist).
ORIGIN_LABELS: dict[str, str] = {}
# D25 §3.4: group ID → group name read from WeChat for the saved account (preferred over the
# allowlist label for memory origins only; prompts keep using the allowlist label).
GROUP_NAMES: dict[str, str] = {}


def normalize_scope(value: Any) -> Any:
    """An alias becomes ``wechatauto`` (logged once per value); anything else is unchanged."""
    if isinstance(value, str) and value.strip() in SCOPE_ALIASES:
        alias = value.strip()
        with _alias_lock:
            first = alias not in _aliases_seen
            _aliases_seen.add(alias)
        if first:
            logger.info("role_scope_alias_used scope_alias=%s", alias, extra={"scope_alias": alias})
        return PERSON_SCOPE
    return value


def origins_view(metadata: Any) -> list[dict[str, str]]:
    """D24 §7.4: where a memory was said, as labels; never raw IDs."""
    raw = metadata.get("origins") if isinstance(metadata, dict) else None
    seen: list[dict[str, str]] = []
    keys: set[tuple[str, str]] = set()
    for item in raw or ():
        if not isinstance(item, dict):
            continue
        kind = item.get("conversation_kind")
        conversation = str(item.get("conversation_id") or "")
        if kind not in {"private", "group"} or not conversation:
            continue
        label = "私聊" if kind == "private" else (GROUP_NAMES.get(conversation) or ORIGIN_LABELS.get(conversation)
                                                 or "一个群")
        if (kind, label + conversation) in keys:
            continue
        keys.add((kind, label + conversation))
        seen.append({"conversation_kind": kind, "label": label})
    return seen


# ---- startup migration --------------------------------------------------------------------------
def ok_state() -> dict[str, Any]:
    return {"state": "ok", "migration": MIGRATION_VERSION, "error_type": None, "failed_at": None}


def run_startup_migration(runtime) -> dict[str, Any]:
    """Worker thread. Backs up, merges, and reports; never raises (fail-closed state instead)."""
    from stella.person_migration import MigrationError, migrate
    try:
        report = migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("d24_migration_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": MIGRATION_VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        after = report.get("after") or {}
        logger.info("d24_migration_completed count=%s", sum(int(value or 0) for value in after.values()),
                    extra={"count": sum(int(value or 0) for value in after.values())})
    return _run_turn_events_migration(runtime)


def _run_turn_events_migration(runtime) -> dict[str, Any]:
    """K37: retire the duplicate ``turn:`` events (kept, excluded from consolidation); same rules as D24."""
    from stella import turn_event_migration
    from stella.person_migration import MigrationError
    try:
        report = turn_event_migration.migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("turn_events_migration_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": turn_event_migration.VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        count = int(report.get("turn_events") or 0)
        logger.info("turn_events_migration_completed count=%s", count, extra={"count": count})
    return _run_episode_rebuild(runtime)


def _run_episode_rebuild(runtime) -> dict[str, Any]:
    """K43: rewrite episodes built from duplicate turn events or placeholders (after K37's marks); same rules as D24."""
    from stella import episode_rebuild
    from stella.person_migration import MigrationError
    try:
        report = episode_rebuild.migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("episode_rebuild_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": episode_rebuild.VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        counts = {name: int(report.get(name) or 0) for name in ("rebuilt", "skipped", "unchanged")}
        logger.info("episode_rebuild_completed rebuilt=%s skipped=%s unchanged=%s",
                    counts["rebuilt"], counts["skipped"], counts["unchanged"], extra=counts)
    return _run_closures_migration(runtime)


def _run_closures_migration(runtime) -> dict[str, Any]:
    """D26 (K39): the conversation_closures table; same rules as D24 §6.1 (backup, one transaction, fail-closed)."""
    from stella import closure_migration
    from stella.person_migration import MigrationError
    try:
        report = closure_migration.migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("closures_migration_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": closure_migration.VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        logger.info("closures_migration_completed")
    return _run_thought_pool_migration(runtime)


def _run_thought_pool_migration(runtime) -> dict[str, Any]:
    """D27 (K49): the thought_pool table; same rules as D24 §6.1 (backup, one transaction, fail-closed)."""
    from stella.person_migration import MigrationError
    from stella.surfing import migration as thought_pool_migration
    try:
        report = thought_pool_migration.migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("thought_pool_migration_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": thought_pool_migration.VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        logger.info("thought_pool_migration_completed")
    return _run_thought_watched_migration(runtime)


def _run_thought_watched_migration(runtime) -> dict[str, Any]:
    """D28 §5 (K59): thought_pool.watched; same rules as D24 §6.1 (backup, one transaction, fail-closed)."""
    from stella.person_migration import MigrationError
    from stella.surfing import watched_migration
    try:
        report = watched_migration.migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("thought_watched_migration_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": watched_migration.VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        logger.info("thought_watched_migration_completed rows=%s", report.get("rows"),
                    extra={"count": int(report.get("rows") or 0)})
    return _run_fact_dedupe(runtime)


def _run_fact_dedupe(runtime) -> dict[str, Any]:
    """K55: fold the old English ``user / likes`` twins of user facts; same rules as D24 §6.1."""
    from stella import fact_dedupe_migration
    from stella.person_migration import MigrationError
    try:
        report = fact_dedupe_migration.migrate(runtime.store, backup_dir=runtime.data_dir / UPGRADE_BACKUP_DIR)
    except Exception as exc:
        step = str(exc) if isinstance(exc, MigrationError) else "transaction"
        logger.error("fact_dedupe_failed error_type=%s step=%s", type(exc).__name__, step,
                     extra={"error_type": type(exc).__name__, "step": step})
        return {"state": "failed", "migration": fact_dedupe_migration.VERSION, "error_type": type(exc).__name__,
                "failed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if report.get("state") == "migrated":
        counts = {name: int(report.get(name) or 0) for name in ("merged", "relabeled")}
        logger.info("fact_dedupe_completed merged=%s relabeled=%s", counts["merged"], counts["relabeled"],
                    extra=counts)
    return ok_state()


def upgrade_failed(app) -> bool:
    state = getattr(app.state, "data_upgrade", None)
    return isinstance(state, dict) and state.get("state") == "failed"


def data_upgrade_error() -> HTTPException:
    return HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE", "message": "数据升级没完成",
                                      "reason_code": "DATA_UPGRADE_FAILED"})


def require_data_ready(app) -> None:
    if upgrade_failed(app):
        raise data_upgrade_error()


# ---- request rewriting --------------------------------------------------------------------------
class PersonScopeMiddleware:
    """ASGI: fill a missing required ``scope_id`` and turn aliases into ``wechatauto``.

    Only API routes that declare a required ``scope_id`` query parameter get one filled in
    (so the event stream's optional filter is left alone); the ``/roles/{id}/scope/{scope}/``
    path segment is rewritten when it holds an alias."""

    def __init__(self, app, api_app=None, prefix: str = "/api"):
        self.app = app
        self.api_app = api_app
        self.prefix = prefix
        self._routes = None

    def _required_routes(self):
        if self._routes is None:
            from fastapi.routing import APIRoute
            found = []
            for route in getattr(self.api_app, "routes", ()):
                if not isinstance(route, APIRoute):
                    continue
                if any(param.name == "scope_id" and param.required for param in route.dependant.query_params):
                    found.append(route)
            self._routes = found
        return self._routes

    # D24 §7.7: the event stream's scope_id names the kind of conversation, not a data scope.
    _UNTOUCHED = ("/events/stream",)

    async def __call__(self, scope, receive, send):
        path = str(scope.get("path", ""))
        if (scope.get("type") == "http" and path.startswith(self.prefix + "/")
                and not path.endswith(self._UNTOUCHED)):
            scope = self._rewrite(scope)
        await self.app(scope, receive, send)

    def _rewrite(self, scope):
        from starlette.routing import Match
        path = scope["path"]
        parts = path.split("/")
        if "scope" in parts:
            index = parts.index("scope")
            if index + 1 < len(parts) and parts[index + 1] in SCOPE_ALIASES:
                parts[index + 1] = normalize_scope(parts[index + 1])
                path = "/".join(parts)
                scope = {**scope, "path": path, "raw_path": path.encode("utf-8")}
        pairs = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        changed = False
        if any(key == "scope_id" for key, _ in pairs):
            rewritten = [(key, normalize_scope(value) if key == "scope_id" else value) for key, value in pairs]
            changed = rewritten != pairs
            pairs = rewritten
        else:
            for route in self._required_routes():
                if route.matches(scope)[0] is Match.FULL:
                    pairs.append(("scope_id", PERSON_SCOPE))
                    changed = True
                    break
        if changed:
            scope = {**scope, "query_string": urlencode(pairs).encode("latin-1")}
        return scope


__all__ = ["ORIGIN_LABELS", "PERSON_SCOPE", "PersonScopeMiddleware", "SCOPE_ALIASES", "data_upgrade_error",
           "normalize_scope", "ok_state", "origins_view", "require_data_ready", "run_startup_migration",
           "upgrade_failed"]
