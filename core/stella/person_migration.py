"""Desktop D24 §6: merge each role's ``<prefix>-private`` and ``<prefix>-group`` data into
the one person scope ``<prefix>``.

``migrate(store, backup_dir=..., dry_run=...)``:

- dry-run only counts (per table before/after, group memories attributed or kept on the
  group, relationship conflicts) and never writes;
- otherwise it backs the database up first (``stella-pre-d24.sqlite3``, once), then
  rewrites every table in ONE transaction; any error rolls everything back;
- it is idempotent: a completed run is recorded in ``role_scope_contract_migrations``
  (version ``d24-person-unified``) and later calls return ``state="done"`` at once.

The report holds counts and table names only, never message text or contact IDs.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .person import merge_origins

VERSION = "d24-person-unified"
BACKUP_NAME = "stella-pre-d24.sqlite3"
_SUFFIXES = ("-private", "-group")
_TIERS = ("stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance")
# Role data that must be empty in the retired ``desktop`` scope (D24 §6.2).
_DESKTOP_CHECK = ("memories", "conversation_messages", "relationships", "relationship_evidence",
                  "emotion_states", "mood_daily", "commitments", "beliefs")
_COUNTED = ("memories", "events", "conversation_messages", "conversation_inbox", "conversation_context_summaries",
            "relationships", "relationship_evidence", "relationship_tier_state", "tier_transition",
            "emotion_states", "emotion_events", "mood_daily", "commitments", "beliefs", "role_scope_bindings")


class MigrationError(RuntimeError):
    """A fixed step code (``d24_desktop_scope_not_empty``, ``backup_failed``, …); never data."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tables(conn) -> dict[str, list[str]]:
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return {name: [row[1] for row in conn.execute(f"PRAGMA table_info({name})")] for name in names}


def _split_scopes(conn, tables) -> dict[str, str]:
    """Every ``X-private`` / ``X-group`` scope value in use → ``X``."""
    values: set[str] = set()
    for name, columns in tables.items():
        if "scope_id" in columns:
            values.update(row[0] for row in conn.execute(f"SELECT DISTINCT scope_id FROM {name}") if row[0])
    mapping = {}
    for value in values:
        for suffix in _SUFFIXES:
            if value.endswith(suffix) and len(value) > len(suffix):
                mapping[value] = value[: -len(suffix)]
    return mapping


def _done(conn) -> bool:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='role_scope_contract_migrations'").fetchone()
    return bool(exists) and conn.execute("SELECT 1 FROM role_scope_contract_migrations WHERE version=?",
                                         (VERSION,)).fetchone() is not None


def _counts(conn, tables, scopes) -> dict[str, int]:
    out = {}
    for name in _COUNTED:
        if name in tables and "scope_id" in tables[name] and scopes:
            marks = ",".join("?" * len(scopes))
            out[name] = conn.execute(f"SELECT COUNT(*) FROM {name} WHERE scope_id IN ({marks})", tuple(scopes)).fetchone()[0]
    return out


def _desktop_rows(conn, tables) -> int:
    return sum(conn.execute(f"SELECT COUNT(*) FROM {name} WHERE scope_id='desktop'").fetchone()[0]
               for name in _DESKTOP_CHECK if name in tables and "scope_id" in tables[name])


def _memory_sources(conn, memory_id: str, provenance: dict) -> list[tuple[str, str]]:
    """(sender_id, conversation_kind) of the messages a memory came from."""
    message_ids: list[str] = []
    for event_id in provenance.get("source_event_ids") or ():
        message_ids.append(str(event_id))
        row = conn.execute("SELECT payload_json FROM events WHERE event_id=?", (str(event_id),)).fetchone()
        if row:
            try:
                payload = json.loads(row[0])
            except ValueError:
                payload = {}
            message_ids.extend(str(item) for item in payload.get("source_message_ids") or ())
    found = []
    for message_id in dict.fromkeys(message_ids):
        for sender, metadata, turn in conn.execute(
                "SELECT sender_id, metadata_json, json_extract(metadata_json,'$.turn_id') FROM conversation_messages "
                "WHERE (message_id=? OR json_extract(metadata_json,'$.turn_id')=?) AND role='user'",
                (message_id, message_id)):
            try:
                kind = json.loads(metadata).get("conversation_kind") or "private"
            except ValueError:
                kind = "private"
            found.append((str(sender or ""), kind))
    return found


def _attribute_group_memories(conn, scope_map, *, write: bool) -> tuple[int, int]:
    """D24 §6.3: a group memory whose sources all come from one other speaker moves to them."""
    moved = kept = 0
    group_scopes = [old for old in scope_map if old.endswith("-group")]
    if not group_scopes:
        return 0, 0
    marks = ",".join("?" * len(group_scopes))
    rows = conn.execute(f"SELECT memory_id, provenance_json, metadata_json FROM memories WHERE scope_id IN ({marks})",
                        tuple(group_scopes)).fetchall()
    for memory_id, provenance_json, metadata_json in rows:
        entities = [row[0] for row in conn.execute("SELECT entity_id FROM memory_entities WHERE memory_id=?", (memory_id,))]
        groups = [item for item in entities if item.endswith("@chatroom")]
        group_id = groups[0] if groups else (entities[0] if entities else "")
        try:
            provenance = json.loads(provenance_json or "{}")
        except ValueError:
            provenance = {}
        senders = {sender for sender, _kind in _memory_sources(conn, memory_id, provenance) if sender}
        self_like = {sender for sender in senders if sender == group_id}
        target = next(iter(senders)) if len(senders) == 1 and not self_like else ""
        if target and target.endswith("@chatroom"):
            target = ""
        if target:
            moved += 1
        else:
            kept += 1
        if not write:
            continue
        if target:
            conn.execute("DELETE FROM memory_entities WHERE memory_id=?", (memory_id,))
            conn.execute("INSERT OR IGNORE INTO memory_entities(memory_id, entity_id) VALUES(?,?)", (memory_id, target))
        if group_id:
            _set_origins(conn, memory_id, metadata_json, [{"conversation_kind": "group", "conversation_id": group_id}])
    return moved, kept


def _set_origins(conn, memory_id: str, metadata_json: str | None, origins: list[dict[str, str]]) -> None:
    try:
        metadata = json.loads(metadata_json or "{}")
    except ValueError:
        metadata = {}
    metadata["origins"] = merge_origins(metadata.get("origins"), origins)
    conn.execute("UPDATE memories SET metadata_json=? WHERE memory_id=?",
                 (json.dumps(metadata, ensure_ascii=False), memory_id))


def _backfill_private_origins(conn, scope_map) -> None:
    private = [old for old in scope_map if old.endswith("-private")]
    if not private:
        return
    marks = ",".join("?" * len(private))
    for memory_id, metadata_json in conn.execute(
            f"SELECT memory_id, metadata_json FROM memories WHERE scope_id IN ({marks})", tuple(private)).fetchall():
        entities = [row[0] for row in conn.execute("SELECT entity_id FROM memory_entities WHERE memory_id=?", (memory_id,))]
        origins = [{"conversation_kind": "private", "conversation_id": entity} for entity in entities[:1]]
        if origins:
            _set_origins(conn, memory_id, metadata_json, origins)


def _consolidated_origins(conn) -> None:
    """Summaries made by consolidation: the union of their sources' origins (D24 §6.3)."""
    for (summary_id,) in conn.execute("SELECT DISTINCT summary_memory_id FROM consolidation_sources").fetchall():
        sources = [row[0] for row in conn.execute(
            "SELECT m.metadata_json FROM consolidation_sources c JOIN memories m ON m.memory_id=c.source_memory_id "
            "WHERE c.summary_memory_id=?", (summary_id,))]
        merged = merge_origins(*((json.loads(item or "{}").get("origins")) for item in sources))
        row = conn.execute("SELECT metadata_json FROM memories WHERE memory_id=?", (summary_id,)).fetchone()
        if row and merged:
            _set_origins(conn, summary_id, row[0], merged)


def _relationship_fold(evidence_rows, *, now: str):
    """Replay evidence with the runtime's step rule and its 30-day decay between steps."""
    state = {"trust": 0.0, "affection": 0.0, "attachment": 0.0, "romantic_attraction": 0.0, "tension": 0.0}
    last = None
    for valence, importance, occurred_at, appraisal_json in sorted(evidence_rows, key=lambda row: row[2]):
        when = datetime.fromisoformat(str(occurred_at).replace("Z", "+00:00"))
        if last is not None:
            factor = math.exp(-max(0.0, (when - last).total_seconds() / 86_400) / 30.0)
            state = {key: value * factor for key, value in state.items()}
        last = when
        try:
            hints = json.loads(appraisal_json or "{}").get("dimension_hints") or {}
        except ValueError:
            hints = {}
        step = float(valence) * float(importance) * 0.12
        defaults = {"trust": step, "affection": step, "attachment": step * 0.6,
                    "romantic_attraction": step * 0.25, "tension": -step * 0.5}
        state = {key: max(0.0, min(1.0, state[key] + float(hints.get(key, defaults[key])))) for key in state}
    if last is not None:
        end = datetime.fromisoformat(now.replace("Z", "+00:00"))
        factor = math.exp(-max(0.0, (end - last).total_seconds() / 86_400) / 30.0)
        state = {key: value * factor for key, value in state.items()}
    return state


def _merge_keyed(conn, table: str, key_columns: tuple[str, ...], old: str, new: str, *, prefer, conflicts: list) -> None:
    """Move rows of ``old`` scope to ``new``; when the target row exists, ``prefer`` decides."""
    columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    for row in conn.execute(f"SELECT * FROM {table} WHERE scope_id=?", (old,)).fetchall():
        values = dict(zip(columns, row))
        where = " AND ".join(f"{column}=?" for column in key_columns)
        key = tuple(values[column] for column in key_columns)
        existing = conn.execute(f"SELECT * FROM {table} WHERE scope_id=? AND {where}", (new, *key)).fetchone()
        if existing is None:
            conn.execute(f"UPDATE {table} SET scope_id=? WHERE scope_id=? AND {where}", (new, old, *key))
            continue
        conflicts.append(table)
        merged = prefer(dict(zip(columns, existing)), values)
        assignments = ", ".join(f"{column}=?" for column in columns if column != "scope_id")
        conn.execute(f"UPDATE {table} SET {assignments} WHERE scope_id=? AND {where}",
                     (*(merged[column] for column in columns if column != "scope_id"), new, *key))
        conn.execute(f"DELETE FROM {table} WHERE scope_id=? AND {where}", (old, *key))


def _newer(first: dict, second: dict) -> dict:
    return second if str(second.get("updated_at") or "") > str(first.get("updated_at") or "") else first


def migrate(store, *, backup_dir: str | Path | None = None, dry_run: bool = False,
            default_scope: str = "wechatauto") -> dict[str, Any]:
    """Run (or count) the D24 merge on an open ``MemoryStore``. Raises ``MigrationError``."""
    conn = store._ensure_open()
    with store._lock:
        tables = _tables(conn)
        if _done(conn):
            return {"state": "done", "version": VERSION, "dry_run": dry_run}
        scope_map = _split_scopes(conn, tables)
        targets = sorted(set(scope_map.values()))
        before = _counts(conn, tables, list(scope_map))
        desktop = _desktop_rows(conn, tables)
        moved, kept = _attribute_group_memories(conn, scope_map, write=False)
        conflict_pairs = 0
        if "relationships" in tables:
            seen: dict[tuple, set] = {}
            for scope, role, subject in conn.execute("SELECT scope_id, observer_role_id, subject_entity_id FROM relationships"):
                target = scope_map.get(scope, scope if scope in targets else None)
                if target:
                    seen.setdefault((target, role, subject), set()).add(scope)
            conflict_pairs = sum(1 for scopes in seen.values() if len(scopes) > 1)
        report = {"state": "planned" if dry_run else "migrated", "version": VERSION, "dry_run": dry_run,
                  "scopes": {old: new for old, new in sorted(scope_map.items())}, "before": before,
                  "group_memories_to_person": moved, "group_memories_kept_on_group": kept,
                  "relationship_conflicts": conflict_pairs, "desktop_rows": desktop}
        if desktop:
            if dry_run:
                report["blocked"] = "d24_desktop_scope_not_empty"
                return report
            raise MigrationError("d24_desktop_scope_not_empty")
        if dry_run:
            # Run the real merge on an in-memory copy, so "after" is exactly what migrating would leave.
            shadow = sqlite3.connect(":memory:")
            try:
                conn.backup(shadow)
                shadow.row_factory = conn.row_factory
                with shadow:
                    _write(shadow, tables, scope_map, targets or [default_scope])
                report["after"] = _counts(shadow, tables, targets)
            finally:
                shadow.close()
            return report
    # Backup outside the write lock (the backup API takes the store lock itself).
    if backup_dir is not None:
        target = Path(backup_dir) / BACKUP_NAME
        if not target.exists():
            try:
                store.backup(target)
            except Exception as exc:
                raise MigrationError("backup_failed") from exc
        report["backup"] = BACKUP_NAME
    with store.transaction() as tx:
        _write(tx, tables, scope_map, targets or [default_scope])
        tx.execute("INSERT OR IGNORE INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                   (VERSION, store.default_role_id, _now()))
    report["after"] = _counts(conn, tables, targets)
    return report


def _write(conn, tables, scope_map, targets) -> None:
    conflicts: list[str] = []
    _attribute_group_memories(conn, scope_map, write=True)
    _backfill_private_origins(conn, scope_map)
    # Relationship state: recompute from the evidence union when a person has both.
    for old, new in sorted(scope_map.items()):
        if "relationships" in tables:
            for role, subject in conn.execute("SELECT observer_role_id, subject_entity_id FROM relationships WHERE scope_id=?",
                                              (old,)).fetchall():
                existing = conn.execute("SELECT state_json FROM relationships WHERE scope_id=? AND observer_role_id=? "
                                        "AND subject_entity_id=?", (new, role, subject)).fetchone()
                if existing is None:
                    conn.execute("UPDATE relationships SET scope_id=? WHERE scope_id=? AND observer_role_id=? AND subject_entity_id=?",
                                 (new, old, role, subject))
                    continue
                conflicts.append("relationships")
                evidence = conn.execute(
                    "SELECT valence, importance, occurred_at, appraisal_json FROM relationship_evidence "
                    "WHERE observer_role_id=? AND subject_entity_id=? AND scope_id IN (?,?)", (role, subject, old, new)).fetchall()
                rows = [json.loads(existing[0])] + [json.loads(item[0]) for item in conn.execute(
                    "SELECT state_json FROM relationships WHERE scope_id=? AND observer_role_id=? AND subject_entity_id=?",
                    (old, role, subject))]
                now = max(str(item.get("updated_at") or "") for item in rows) or _now()
                folded = _relationship_fold(evidence, now=now)
                state = {**rows[0], **{key: round(value, 6) for key, value in folded.items()},
                         "evidence_count": len(evidence), "updated_at": now}
                conn.execute("UPDATE relationships SET state_json=?, updated_at=? WHERE scope_id=? AND observer_role_id=? "
                             "AND subject_entity_id=?", (json.dumps(state, ensure_ascii=False), now, new, role, subject))
                conn.execute("DELETE FROM relationships WHERE scope_id=? AND observer_role_id=? AND subject_entity_id=?",
                             (old, role, subject))
        if "relationship_tier_state" in tables:
            def higher(first, second):
                rank = lambda row: _TIERS.index(row["tier"]) if row["tier"] in _TIERS else 0  # noqa: E731
                best = first if rank(first) >= rank(second) else second
                return {**best, "pending_tier": best["tier"], "pending_count": 0,
                        "ever_close": int(bool(first.get("ever_close")) or bool(second.get("ever_close"))),
                        "updated_at": max(str(first.get("updated_at") or ""), str(second.get("updated_at") or ""))}
            _merge_keyed(conn, "relationship_tier_state", ("role_id", "subject_entity_id"), old, new,
                         prefer=higher, conflicts=conflicts)
        if "emotion_states" in tables:
            _merge_keyed(conn, "emotion_states", ("role_id", "subject_entity_id"), old, new, prefer=_newer,
                         conflicts=conflicts)
        if "beliefs" in tables:
            _merge_keyed(conn, "beliefs", ("observer_role_id", "subject_entity_id"), old, new, prefer=_newer,
                         conflicts=conflicts)
        if "mood_daily" in tables:
            private_first = old.endswith("-group")

            def keep_private(existing, incoming):
                base, other = (existing, incoming) if private_first else (incoming, existing)
                return {**base, "sent": int(base.get("sent") or 0) + int(other.get("sent") or 0)}
            _merge_keyed(conn, "mood_daily", ("role_id", "subject_entity_id", "day_key"), old, new,
                         prefer=keep_private, conflicts=conflicts)
        if "memory_promotion_scope_state" in tables:
            def later(first, second):
                return second if str(second.get("last_promoted_at") or "") > str(first.get("last_promoted_at") or "") else first
            _merge_keyed(conn, "memory_promotion_scope_state", ("role_key",), old, new, prefer=later, conflicts=conflicts)
        for table in ("tier_transition", "emotion_events"):
            if table in tables:
                conn.execute(f"UPDATE OR IGNORE {table} SET scope_id=? WHERE scope_id=?", (new, old))
                conn.execute(f"DELETE FROM {table} WHERE scope_id=?", (old,))  # exact duplicates of the union
        for table, columns in tables.items():
            if "scope_id" not in columns or table in {"relationships", "relationship_tier_state", "emotion_states",
                                                      "beliefs", "mood_daily", "memory_promotion_scope_state",
                                                      "tier_transition", "emotion_events", "role_scope_bindings"}:
                continue
            if table == "desktop_documents":
                # Host-owned documents (contacts) keyed by scope: on an id clash the private copy
                # wins and the other stays where it was, unread but not deleted.
                conn.execute(f"UPDATE OR IGNORE {table} SET scope_id=? WHERE scope_id=?", (new, old))
                continue
            conn.execute(f"UPDATE {table} SET scope_id=? WHERE scope_id=?", (new, old))
        # Scope values inside stored JSON (replayable inbox payloads, queued extraction requests).
        for table, column in (("conversation_inbox", "payload"), ("extraction_jobs", "request_json")):
            if table in tables and column in tables[table]:
                for rowid, raw in conn.execute(f"SELECT rowid, {column} FROM {table}").fetchall():
                    try:
                        value = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(value, dict) and value.get("scope_id") == old:
                        value["scope_id"] = new
                        conn.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?",
                                     (json.dumps(value, ensure_ascii=False), rowid))
    _consolidated_origins(conn)
    # Bindings: every role binds only the person scope(s); desktop and the split scopes go.
    if "role_scope_bindings" in tables:
        roles = {row[0] for row in conn.execute("SELECT role_id FROM role_scope_bindings")}
        if "role_context_roles" in tables:
            roles |= {row[0] for row in conn.execute("SELECT role_id FROM role_context_roles")}
        retired = ["desktop", *scope_map]
        marks = ",".join("?" * len(retired))
        conn.execute(f"DELETE FROM role_scope_bindings WHERE scope_id IN ({marks})", tuple(retired))
        for role in sorted(roles):
            for target in targets:
                conn.execute("INSERT OR IGNORE INTO role_scope_bindings(role_id, scope_id, bound_at) VALUES(?,?,?)",
                             (role, target, _now()))


def merge_split_scopes(conn) -> dict[str, str]:
    """Merge any ``X-private`` / ``X-group`` rows into ``X`` inside the caller's transaction.

    Used after a K4b import (D24 §8): production data lands in its split scopes first and
    is merged here with the same rules as the startup migration. Returns the mapping."""
    tables = _tables(conn)
    scope_map = _split_scopes(conn, tables)
    if scope_map:
        _write(conn, tables, scope_map, sorted(set(scope_map.values())))
    return scope_map


__all__ = ["BACKUP_NAME", "MigrationError", "VERSION", "merge_split_scopes", "migrate"]
