"""Desktop K55: fold the old English duplicates of user facts into their Chinese twins.

Before K55 the extraction path stored ``user / likes / 烤鸡腿`` beside the promotion path's
``用户 / 喜欢 / 烤鸡腿``. For every valid fact whose subject is the entity id ``user``:

- a valid fact of the same scope, role and person with the same object (same polarity) and a
  readable subject exists → the English one is merged into it: its sources are added to the
  Chinese fact (higher confidence wins), the English fact gets ``valid_to`` and its memory
  ``invalid_at`` with ``invalid_reason = k55_merged`` (kept, not deleted);
- otherwise its subject is rewritten to 「用户」 (``relabeled``); the predicate stays.

``migrate(store, backup_dir=..., dry_run=...)`` follows D24 §6.1 like K43: a dry run only
counts; otherwise the database is backed up first (``stella-pre-k55.sqlite3``, once, only when
something changes), every row changes in ONE transaction, and the run is recorded in
``role_scope_contract_migrations`` (version ``k55-fact-dedupe``). Reports hold counts only.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .memory.fact_dedupe import USER_ENTITY, USER_LABEL, is_entity_subject, merge_source_tx, same_object_fact_tx
from .person_migration import MigrationError

VERSION = "k55-fact-dedupe"
BACKUP_NAME = "stella-pre-k55.sqlite3"
INVALID_REASON = "k55_merged"


def _done(conn) -> bool:
    return conn.execute("SELECT 1 FROM role_scope_contract_migrations WHERE version=?", (VERSION,)).fetchone() is not None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _english_facts(conn) -> list[Any]:
    return conn.execute(
        """SELECT f.fact_id, f.memory_id, f.subject, f.predicate, f.object_json, f.confidence, f.provenance_json,
                  m.scope_id, m.role_id, m.metadata_json
             FROM facts f JOIN memories m ON m.memory_id=f.memory_id
            WHERE m.layer='semantic' AND m.lifecycle!='tombstoned' AND m.invalid_at IS NULL
              AND f.valid_to IS NULL AND lower(trim(f.subject))=?
            ORDER BY m.created_at, f.fact_id""",
        (USER_ENTITY,),
    ).fetchall()


def _entities(conn, memory_id: str) -> list[str]:
    return [row[0] for row in conn.execute("SELECT entity_id FROM memory_entities WHERE memory_id=? ORDER BY entity_id",
                                           (memory_id,))]


def _twin(conn, row) -> Any:
    entities = _entities(conn, row["memory_id"])
    try:
        object_value = json.loads(row["object_json"])
    except (TypeError, json.JSONDecodeError):
        return None
    twin = same_object_fact_tx(conn, scope_id=row["scope_id"], role_id=row["role_id"], entity_ids=entities,
                               object_value=object_value, predicate=row["predicate"],
                               exclude_memory_ids=(row["memory_id"],))
    if twin is None or is_entity_subject(twin["subject"], entities):
        return None
    return twin


def _plan(conn) -> list[tuple[Any, Any]]:
    return [(row, _twin(conn, row)) for row in _english_facts(conn)]


def dedupe(conn, *, now: str | None = None) -> dict[str, int]:
    """Merge or relabel on ``conn`` (no commit, no backup); returns the counts."""
    stamp = now or _now()
    counts = {"merged": 0, "relabeled": 0}
    for row, _ in _plan(conn):
        twin = _twin(conn, row)  # again: an earlier merge in this run may have changed things
        if twin is None:
            conn.execute("UPDATE facts SET subject=? WHERE fact_id=?", (USER_LABEL, row["fact_id"]))
            counts["relabeled"] += 1
            continue
        try:
            provenance = json.loads(row["provenance_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            provenance = {}
        provenance = {**(provenance if isinstance(provenance, dict) else {}), "merged_memory_id": row["memory_id"]}
        merge_source_tx(conn, twin, provenance=provenance, confidence=float(row["confidence"]), reason=VERSION)
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        metadata = {**(metadata if isinstance(metadata, dict) else {}), "invalid_reason": INVALID_REASON,
                    "merged_into": twin["memory_id"]}
        conn.execute("UPDATE facts SET valid_to=? WHERE fact_id=?", (stamp, row["fact_id"]))
        conn.execute("UPDATE memories SET invalid_at=?, updated_at=?, metadata_json=? WHERE memory_id=?",
                     (stamp, stamp, json.dumps(metadata, ensure_ascii=False, sort_keys=True), row["memory_id"]))
        conn.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                     (stamp, "memory_invalidate", row["memory_id"],
                      json.dumps({"reason": INVALID_REASON, "invalid_at": stamp}, sort_keys=True)))
        counts["merged"] += 1
    return counts


def migrate(store, *, backup_dir: str | Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Merge (or count) the English duplicates. Raises ``MigrationError`` with a fixed code."""
    conn = store._ensure_open()
    with store._lock:
        if _done(conn):
            return {"state": "done", "version": VERSION, "dry_run": dry_run}
        plan = _plan(conn)
        counts = {"merged": sum(1 for _row, twin in plan if twin is not None),
                  "relabeled": sum(1 for _row, twin in plan if twin is None)}
        report = {"state": "planned" if dry_run else "migrated", "version": VERSION, "dry_run": dry_run, **counts}
        if dry_run:
            return report
    if backup_dir is not None and plan:
        target = Path(backup_dir) / BACKUP_NAME
        if not target.exists():
            try:
                store.backup(target)
            except Exception as exc:
                raise MigrationError("backup_failed") from exc
        report["backup"] = BACKUP_NAME
    with store.transaction() as tx:
        report.update(dedupe(tx))
        tx.execute("INSERT OR IGNORE INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                   (VERSION, store.default_role_id, datetime.now(timezone.utc).isoformat()))
    return report


__all__ = ["BACKUP_NAME", "INVALID_REASON", "VERSION", "dedupe", "migrate"]
