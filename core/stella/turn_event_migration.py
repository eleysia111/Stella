"""Desktop K37: retire the duplicate ``turn:`` source events of earlier versions.

Before K37 every inbound turn wrote its messages' source events (``source-event:<message_id>``)
and then the whole turn once more (``source-event:turn:…``), so consolidated episodes
repeated each sentence. New turns no longer write the ``turn:`` event. The existing ones are
kept (nothing is deleted) and marked ``consolidation_excluded = "k37_duplicate_turn"`` so the
consolidation worker never uses them again.

``migrate(store, backup_dir=..., dry_run=...)`` follows the D24 §6.1 rules: a dry run only
counts; otherwise the database is backed up first (``stella-pre-k37.sqlite3``, once), all
rows change in ONE transaction, and a completed run is recorded in
``role_scope_contract_migrations`` (version ``k37-turn-events``) so later calls return
``state="done"`` at once. The report holds counts only.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .person_migration import MigrationError

VERSION = "k37-turn-events"
BACKUP_NAME = "stella-pre-k37.sqlite3"
EXCLUDED = "k37_duplicate_turn"


def _done(conn) -> bool:
    return conn.execute("SELECT 1 FROM role_scope_contract_migrations WHERE version=?", (VERSION,)).fetchone() is not None


def _targets(conn) -> list[tuple[str, str, str]]:
    """(memory_id, lifecycle, metadata_json) of every not yet marked ``turn:`` source event."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"events", "memories"} <= tables:
        return []
    rows = conn.execute(
        """SELECT m.memory_id, m.lifecycle, m.metadata_json FROM events e JOIN memories m ON m.memory_id=e.memory_id
           WHERE e.event_id LIKE 'turn:%' AND m.source='user_message' AND m.layer='event'
           ORDER BY m.memory_id""").fetchall()
    found = []
    for memory_id, lifecycle, metadata_json in rows:
        try:
            metadata = json.loads(metadata_json or "{}")
        except ValueError:
            metadata = {}
        if metadata.get("consolidation_excluded") != EXCLUDED:
            found.append((str(memory_id), str(lifecycle), metadata_json))
    return found


def mark(conn) -> int:
    """Mark every not yet marked ``turn:`` event on ``conn`` (no commit, no backup); returns the count.

    The data import applies it to its staged copy too, so an old database imported later
    compares equal to (and never brings back) events this migration already retired."""
    targets = _targets(conn)
    for memory_id, _lifecycle, metadata_json in targets:
        try:
            metadata = json.loads(metadata_json or "{}")
        except ValueError:
            metadata = {}
        metadata["consolidation_excluded"] = EXCLUDED
        conn.execute("UPDATE memories SET metadata_json=? WHERE memory_id=?",
                     (json.dumps(metadata, ensure_ascii=False), memory_id))
    return len(targets)


def migrate(store, *, backup_dir: str | Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Mark (or count) the old ``turn:`` events. Raises ``MigrationError`` with a fixed code."""
    conn = store._ensure_open()
    with store._lock:
        if _done(conn):
            return {"state": "done", "version": VERSION, "dry_run": dry_run}
        targets = _targets(conn)
        report = {"state": "planned" if dry_run else "migrated", "version": VERSION, "dry_run": dry_run,
                  "turn_events": len(targets),
                  "turn_events_unconsolidated": sum(1 for _id, lifecycle, _m in targets if lifecycle == "active")}
        if dry_run:
            return report
    if backup_dir is not None and targets:
        target = Path(backup_dir) / BACKUP_NAME
        if not target.exists():
            try:
                store.backup(target)
            except Exception as exc:
                raise MigrationError("backup_failed") from exc
        report["backup"] = BACKUP_NAME
    with store.transaction() as tx:
        mark(tx)
        tx.execute("INSERT OR IGNORE INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                   (VERSION, store.default_role_id, datetime.now(timezone.utc).isoformat()))
    return report


__all__ = ["BACKUP_NAME", "EXCLUDED", "VERSION", "mark", "migrate"]
