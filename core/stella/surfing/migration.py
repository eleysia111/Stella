"""Desktop D27 (K49): the ``thought_pool`` table.

Same rules as D24 §6.1, K37 and K39: the database is backed up first (``stella-pre-k49.sqlite3``,
once, only when there is data to protect), the table is created in ONE transaction, and a
completed run is recorded in ``role_scope_contract_migrations`` (version
``k49-thought-pool``). A failure raises ``MigrationError`` with a fixed code; the
host stops channels and background work until it is fixed (fail-closed).
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..person_migration import MigrationError

VERSION = "k49-thought-pool"
BACKUP_NAME = "stella-pre-k49.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS thought_pool (
    role_id TEXT NOT NULL, thought_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('user_shared','bilibili')),
    from_entity_id TEXT,
    url TEXT NOT NULL, title TEXT NOT NULL, excerpt TEXT NOT NULL, thought TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','shared','expired')),
    shared_to TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    -- D28 §5 (K59): a new table has it from the start; older ones get it from k59-thought-watched.
    watched TEXT CHECK(watched IS NULL OR watched IN ('native','frames','text_only')),
    PRIMARY KEY(role_id, thought_id)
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
