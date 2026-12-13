"""Desktop D28 §5 (K59): ``thought_pool.watched``.

How she took in a Bilibili video: ``native`` (the whole video, picture and sound), ``frames``
(a storyboard, the videoshot fallback included) or ``text_only``; NULL for a link someone sent
and for rows written before K59. Same rules as K49: the database is backed up first
(``stella-pre-k59.sqlite3``, once, only when there is data to protect), the column is added in
ONE transaction, the run is recorded in ``role_scope_contract_migrations`` (version
``k59-thought-watched``), and a failure raises ``MigrationError`` (the host fails closed).
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
from tempfile import TemporaryDirectory
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..person_migration import MigrationError
from . import migration as table_migration

VERSION = "k59-thought-watched"
BACKUP_NAME = "stella-pre-k59.sqlite3"
WATCHED = ("native", "frames", "text_only")
COLUMN = ("ALTER TABLE thought_pool ADD COLUMN watched TEXT "
          "CHECK(watched IS NULL OR watched IN ('native','frames','text_only'))")


def _done(conn) -> bool:
    return conn.execute("SELECT 1 FROM role_scope_contract_migrations WHERE version=?", (VERSION,)).fetchone() is not None


def has_column(conn) -> bool:
    return any(row[1] == "watched" for row in conn.execute("PRAGMA table_info(thought_pool)").fetchall())


def _backup(store, target: Path) -> None:
    """Publish a complete pre-upgrade snapshot. A failed copy stays out of the retry path."""
    try:
        if target.exists():
            with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)) as snapshot:
                snapshot.execute("SELECT thought_id FROM thought_pool LIMIT 0")
                if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise MigrationError("backup_failed")
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as temporary:
            copy = Path(temporary) / target.name
            store.backup(copy)
            copy.rename(target)
    except (OSError, sqlite3.Error) as exc:
        raise MigrationError("backup_failed") from exc


def migrate(store, *, backup_dir: str | Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Add the column (or report the plan). Needs the K49 table first."""
    conn = store._ensure_open()
    with store._lock:
        if _done(conn):
            if not has_column(conn):
                raise MigrationError("watched_column_missing")
            return {"state": "done", "version": VERSION, "dry_run": dry_run}
        if not table_migration.ready(store):
            raise MigrationError("thought_pool_missing")
        rows = conn.execute("SELECT COUNT(*) FROM thought_pool").fetchone()[0]
        present = has_column(conn)
        report = {"state": "planned" if dry_run else "migrated", "version": VERSION, "dry_run": dry_run,
                  "rows": int(rows), "column_added": not present}
        if dry_run:
            return report
        has_data = table_migration._has_data(conn) or rows > 0
        if backup_dir is not None and has_data:
            _backup(store, Path(backup_dir) / BACKUP_NAME)
            report["backup"] = BACKUP_NAME
        with store.transaction() as tx:
            if not present:
                tx.execute(COLUMN)
            tx.execute("INSERT INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                       (VERSION, store.default_role_id, datetime.now(timezone.utc).isoformat()))
    return report


def ready(store) -> bool:
    conn = store._ensure_open()
    with store._lock:
        return _done(conn) and has_column(conn)


__all__ = ["BACKUP_NAME", "VERSION", "WATCHED", "has_column", "migrate", "ready"]
