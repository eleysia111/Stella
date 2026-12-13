"""Desktop D26 (K39): the ``conversation_closures`` table.

Same rules as D24 §6.1 and K37: the database is backed up first (``stella-pre-k39.sqlite3``,
once, only when there is data to protect), the table is created in ONE transaction, and a
completed run is recorded in ``role_scope_contract_migrations`` (version
``k39-conversation-closures``). A failure raises ``MigrationError`` with a fixed code; the
host stops channels and background work until it is fixed (fail-closed).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .person_migration import MigrationError

VERSION = "k39-conversation-closures"
BACKUP_NAME = "stella-pre-k39.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_closures (
    role_id TEXT NOT NULL, scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('linger','closed')),
    reason TEXT NOT NULL,
    summary TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    proactive_hold_until TEXT,
    PRIMARY KEY(role_id, scope_id, conversation_id, entity_id)
)
"""


def _done(conn) -> bool:
    return conn.execute("SELECT 1 FROM role_scope_contract_migrations WHERE version=?", (VERSION,)).fetchone() is not None


def _has_data(conn) -> bool:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_messages'").fetchone()
    return bool(exists) and conn.execute("SELECT 1 FROM conversation_messages LIMIT 1").fetchone() is not None


def migrate(store, *, backup_dir: str | Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Create the table (or report the plan). Raises ``MigrationError`` with a fixed code."""
    conn = store._ensure_open()
    with store._lock:
        if _done(conn):
            return {"state": "done", "version": VERSION, "dry_run": dry_run}
        has_data = _has_data(conn)
        report = {"state": "planned" if dry_run else "migrated", "version": VERSION, "dry_run": dry_run}
        if dry_run:
            return report
    if backup_dir is not None and has_data:
        target = Path(backup_dir) / BACKUP_NAME
        if not target.exists():
            try:
                store.backup(target)
            except Exception as exc:
                raise MigrationError("backup_failed") from exc
        report["backup"] = BACKUP_NAME
    with store.transaction() as tx:
        tx.execute(SCHEMA)
        tx.execute("INSERT OR IGNORE INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                   (VERSION, store.default_role_id, datetime.now(timezone.utc).isoformat()))
    return report


def ready(store) -> bool:
    conn = store._ensure_open()
    with store._lock:
        return _done(conn)


__all__ = ["BACKUP_NAME", "SCHEMA", "VERSION", "migrate", "ready"]
