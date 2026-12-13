from __future__ import annotations

import json
import hashlib
import math
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .fact_dedupe import merge_source_tx, same_object_fact_tx
from .models import BeliefState, FactRecord, Lifecycle, MemoryLayer, MemoryRecord, MemoryTier, RelationshipEvidence, RelationshipState, ScopeKind, utc_now


class WorldScheduleConflict(RuntimeError):
    """A model-schedule write lost a race or exceeded a limit (N9 §12 code)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# Desktop K37 / K44: the episodes the micro-story backfill looks at (SQL on alias ``m``):
# consolidated ones and the oldest batch, which was written as ``consolidation`` and left active.
_BACKFILL_EPISODES = (
    "m.layer='episodic'",
    "m.source IN ('stella.consolidation','consolidation')",
    "m.lifecycle IN ('consolidated','active')",
)


class MemoryStore:
    """Small local-first SQLite store owned by Stella, not Sakura."""

    def __init__(self, path: str | Path, *, default_role_id: str = "stella") -> None:
        self.path = Path(path).expanduser() if str(path) != ":memory:" else Path(":memory:")
        self.default_role_id = _normalize_context_id(default_role_id, "default_role_id")
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> "MemoryStore":
        with self._lock:
            if self._conn is not None:
                return self
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.create_function("stella_casefold", 1, lambda value: str(value or "").casefold(), deterministic=True)
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    memory_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, content TEXT NOT NULL,
                    layer TEXT NOT NULL, tier TEXT NOT NULL, source TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, valid_at TEXT,
                    invalid_at TEXT, importance REAL NOT NULL, confidence REAL NOT NULL,
                    lifecycle TEXT NOT NULL, metadata_json TEXT NOT NULL,
                    provenance_json TEXT NOT NULL, access_count INTEGER NOT NULL,
                    scope_kind TEXT NOT NULL DEFAULT 'user_global', role_id TEXT,
                    audience_json TEXT NOT NULL DEFAULT '[]', origin_memory_id TEXT,
                    expires_at TEXT
                );
                CREATE TABLE IF NOT EXISTS memory_entities (
                    memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    entity_id TEXT NOT NULL, PRIMARY KEY(memory_id, entity_id)
                );
                CREATE TABLE IF NOT EXISTS beliefs (
                    scope_id TEXT NOT NULL, observer_role_id TEXT NOT NULL,
                    subject_entity_id TEXT NOT NULL, state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, observer_role_id, subject_entity_id)
                );
                CREATE TABLE IF NOT EXISTS belief_projection_events (
                    projection_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL,
                    observer_role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS relationships (
                    scope_id TEXT NOT NULL, observer_role_id TEXT NOT NULL,
                    subject_entity_id TEXT NOT NULL, state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, observer_role_id, subject_entity_id)
                );
                CREATE TABLE IF NOT EXISTS emotion_states (
                    scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL,
                    state_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, role_id, subject_entity_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
                    scope_id TEXT NOT NULL, content_hash TEXT NOT NULL,
                    memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    occurred_at TEXT NOT NULL, payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS facts (
                    fact_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    subject TEXT NOT NULL, predicate TEXT NOT NULL, object_json TEXT NOT NULL,
                    valid_from TEXT NOT NULL, valid_to TEXT, confidence REAL NOT NULL,
                    provenance_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS relationship_evidence (
                    evidence_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE,
                    scope_id TEXT NOT NULL, observer_role_id TEXT NOT NULL,
                    subject_entity_id TEXT NOT NULL, valence REAL NOT NULL,
                    importance REAL NOT NULL, occurred_at TEXT NOT NULL,
                    source_event_ids_json TEXT NOT NULL, source_memory_ids_json TEXT NOT NULL,
                    appraisal_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS emotion_events (
                    scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, event_id TEXT NOT NULL,
                    appraisal_json TEXT NOT NULL, previous_json TEXT NOT NULL,
                    current_json TEXT NOT NULL, occurred_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, role_id, subject_entity_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS vector_index (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id) ON DELETE CASCADE,
                    embedding_model TEXT NOT NULL, embedding_version TEXT NOT NULL,
                    generation INTEGER NOT NULL, vector_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL, indexed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS index_meta (
                    embedding_model TEXT NOT NULL, embedding_version TEXT NOT NULL,
                    generation INTEGER NOT NULL, rebuilt_at TEXT NOT NULL,
                    PRIMARY KEY(embedding_model, embedding_version)
                );
                CREATE TABLE IF NOT EXISTS vector_representations (
                    representation_key TEXT PRIMARY KEY, canonical_memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    namespace TEXT NOT NULL, representation_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL, role_id TEXT, source_revision TEXT NOT NULL,
                    embedding_model TEXT NOT NULL, embedding_version TEXT NOT NULL,
                    generation INTEGER NOT NULL, vector_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL, indexed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS vector_index_meta (
                    embedding_model TEXT NOT NULL, embedding_version TEXT NOT NULL,
                    generation INTEGER NOT NULL, rebuilt_at TEXT NOT NULL,
                    PRIMARY KEY(embedding_model, embedding_version)
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL,
                    action TEXT NOT NULL, subject_id TEXT NOT NULL, detail_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS consolidation_jobs (
                    job_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL UNIQUE REFERENCES memories(memory_id) ON DELETE CASCADE,
                    scope_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                    available_at TEXT NOT NULL, locked_at TEXT, last_error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS consolidation_sources (
                    source_memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id) ON DELETE CASCADE,
                    summary_memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    job_id TEXT NOT NULL, linked_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS extraction_jobs (
                    job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_event_id TEXT NOT NULL,
                    request_json TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                    available_at TEXT NOT NULL, locked_at TEXT, last_error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
                    UNIQUE(kind, source_event_id)
                );
                CREATE TABLE IF NOT EXISTS service_checkpoints (
                    checkpoint_id TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tier_transition (
                    scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL,
                    tier_from TEXT NOT NULL, tier_to TEXT NOT NULL, closeness REAL NOT NULL,
                    reasons_json TEXT NOT NULL, occurred_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, role_id, subject_entity_id, occurred_at)
                );
                CREATE TABLE IF NOT EXISTS relationship_tier_state (
                    scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL,
                    tier TEXT NOT NULL, pending_tier TEXT NOT NULL, pending_count INTEGER NOT NULL,
                    ever_close INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, role_id, subject_entity_id)
                );
                CREATE TABLE IF NOT EXISTS mood_daily (
                    scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL,
                    day_key TEXT NOT NULL, mood REAL NOT NULL, appetite_json TEXT NOT NULL,
                    quota INTEGER NOT NULL, sent INTEGER NOT NULL, components_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, role_id, subject_entity_id, day_key)
                );
                CREATE TABLE IF NOT EXISTS mood_role_daily (
                    role_id TEXT NOT NULL, day_key TEXT NOT NULL, mood REAL NOT NULL,
                    components_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(role_id, day_key)
                );
                CREATE TABLE IF NOT EXISTS mood_role_expressions (
                    role_id TEXT NOT NULL, day_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    prompt_version TEXT NOT NULL, model TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','ready','failed')),
                    text TEXT, source_event_ids_json TEXT NOT NULL,
                    generated_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(role_id, day_key, fingerprint, prompt_version)
                );
                CREATE TABLE IF NOT EXISTS mood_role_expression_budget (
                    role_id TEXT NOT NULL, day_key TEXT NOT NULL,
                    started_calls INTEGER NOT NULL CHECK(started_calls>=0),
                    updated_at TEXT NOT NULL, PRIMARY KEY(role_id, day_key)
                );
                CREATE TABLE IF NOT EXISTS proactive_daily_usage (
                    role_id TEXT NOT NULL, day_key TEXT NOT NULL, sent INTEGER NOT NULL,
                    updated_at TEXT NOT NULL, PRIMARY KEY(role_id, day_key)
                );
                CREATE TABLE IF NOT EXISTS commitments (
                    commitment_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, role_id TEXT NOT NULL,
                    subject_entity_id TEXT NOT NULL, kind TEXT NOT NULL, participants_json TEXT NOT NULL,
                    window_json TEXT, place TEXT, certainty REAL NOT NULL, source_event_id TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS world_day_plan (
                    role_id TEXT NOT NULL, world_id TEXT NOT NULL, day_key TEXT NOT NULL, season TEXT NOT NULL,
                    weather TEXT NOT NULL, day_kind TEXT NOT NULL, festivals_json TEXT NOT NULL,
                    entries_json TEXT NOT NULL, seed INTEGER NOT NULL, generated_at TEXT NOT NULL,
                    PRIMARY KEY(role_id, world_id, day_key)
                );
                """
            )
            self._ensure_memory_columns()
            self._ensure_schema_migrations()
            self._ensure_memory_runtime_tables(self._conn)
            self._ensure_role_scope_contract(self._conn)
            self._conn.commit()
            return self

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.commit()
                self._conn.close()
                self._conn = None

    def register_role(self, role_id: str) -> None:
        normalized = _normalize_context_id(role_id, "role_id")
        with self.transaction() as tx:
            tx.execute(
                "INSERT OR IGNORE INTO role_context_roles(role_id,registered_at) VALUES(?,?)",
                (normalized, utc_now()),
            )

    @staticmethod
    def purge_role_data_tx(tx: sqlite3.Connection, role_id: str) -> int:
        """Delete rows owned by one role using the caller's registry transaction."""
        normalized = _normalize_context_id(role_id, "role_id")
        tables = [row[0] for row in tx.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()]
        deleted = 0
        for table in tables:
            escaped = table.replace('"', '""')
            columns = {row[1] for row in tx.execute(f'PRAGMA table_info("{escaped}")').fetchall()}
            owner_columns = [name for name in ("role_id", "observer_role_id") if name in columns]
            if not owner_columns:
                continue
            clause = " OR ".join(f'"{name}"=?' for name in owner_columns)
            cursor = tx.execute(f'DELETE FROM "{escaped}" WHERE {clause}', (normalized,) * len(owner_columns))
            deleted += max(0, cursor.rowcount)
        for table in ("role_scope_bindings", "role_context_roles"):
            if table in tables:
                escaped = table.replace('"', '""')
                tx.execute(f'DELETE FROM "{escaped}" WHERE role_id=?', (normalized,))
        return deleted

    def register_role_scope(self, *, role_id: str, scope_id: str) -> None:
        normalized_role = _normalize_context_id(role_id, "role_id")
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=normalized_role, scope_id=normalized_scope)

    def role_exists(self, role_id: str) -> bool:
        normalized = _normalize_context_id(role_id, "role_id")
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT 1 FROM role_context_roles WHERE role_id=?",
                (normalized,),
            ).fetchone()
        return row is not None

    def role_scope_is_bound(self, *, role_id: str, scope_id: str) -> bool:
        normalized_role = _normalize_context_id(role_id, "role_id")
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT 1 FROM role_scope_bindings WHERE role_id=? AND scope_id=?",
                (normalized_role, normalized_scope),
            ).fetchone()
        return row is not None

    def list_role_contexts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._ensure_open().execute(
                """SELECT r.role_id,r.registered_at,b.scope_id,b.bound_at
                   FROM role_context_roles r
                   LEFT JOIN role_scope_bindings b ON b.role_id=r.role_id
                   ORDER BY r.role_id,b.scope_id"""
            ).fetchall()
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = result.setdefault(str(row["role_id"]), {
                "role_id": str(row["role_id"]),
                "registered_at": str(row["registered_at"]),
                "scope_ids": [],
            })
            if row["scope_id"] is not None:
                item["scope_ids"].append(str(row["scope_id"]))
        return list(result.values())

    @staticmethod
    def _register_role_scope_tx(tx: sqlite3.Connection, *, role_id: str, scope_id: str) -> None:
        now = utc_now()
        tx.execute(
            "INSERT OR IGNORE INTO role_context_roles(role_id,registered_at) VALUES(?,?)",
            (role_id, now),
        )
        tx.execute(
            "INSERT OR IGNORE INTO role_scope_bindings(role_id,scope_id,bound_at) VALUES(?,?,?)",
            (role_id, scope_id, now),
        )

    def __enter__(self) -> "MemoryStore":
        return self.open()

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._ensure_open()
        with self._lock:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def put(self, record: MemoryRecord) -> None:
        with self.transaction() as tx:
            self._put_tx(tx, record)

    def put_event(
        self,
        record: MemoryRecord,
        *,
        event_id: str,
        idempotency_key: str,
        scope_id: str,
        content_hash: str,
        occurred_at: str,
        payload: Mapping[str, Any],
    ) -> str:
        """Atomically commit a memory and its event identity.

        The existing idempotency key wins under concurrent writers. A reused
        key with different content is rejected instead of creating an orphan
        memory row.
        """
        role_id = _normalize_context_id(record.role_id or self.default_role_id, "role_id")
        scope_id = _normalize_context_id(scope_id, "scope_id")
        if scope_id != _normalize_context_id(record.scope_id, "scope_id"):
            raise ValueError("event scope does not match memory scope")
        with self.transaction() as tx:
            existing = tx.execute(
                """SELECT e.event_id,e.memory_id,e.content_hash FROM events e
                   JOIN memories m ON m.memory_id=e.memory_id
                   WHERE e.idempotency_key=? AND e.scope_id=? AND m.role_id=?""",
                (idempotency_key, scope_id, role_id),
            ).fetchone()
            if existing:
                if existing[2] != content_hash:
                    raise ValueError("idempotency key was reused with different event content")
                return existing[1]
            conflict = tx.execute(
                "SELECT 1 FROM events WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if conflict:
                raise ValueError("idempotency key belongs to another role or scope")
            self._put_tx(tx, record)
            tx.execute(
                "INSERT INTO events VALUES(?,?,?,?,?,?,?)",
                (event_id, idempotency_key, scope_id, content_hash, record.memory_id, occurred_at, json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)),
            )
            self._audit_tx(tx, "event_commit", event_id, {"memory_id": record.memory_id, "scope_id": scope_id})
            return record.memory_id

    def _put_tx(self, tx: sqlite3.Connection, record: MemoryRecord) -> None:
        role_id = _normalize_context_id(record.role_id or self.default_role_id, "role_id")
        scope_id = _normalize_context_id(record.scope_id, "scope_id")
        owner = tx.execute(
            "SELECT scope_id,role_id FROM memories WHERE memory_id=?",
            (record.memory_id,),
        ).fetchone()
        if owner is not None and (owner[0] != scope_id or owner[1] != role_id):
            raise ValueError("memory owner boundary cannot change")
        self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
        tx.execute(
            """INSERT INTO memories(
               memory_id,scope_id,content,layer,tier,source,created_at,updated_at,valid_at,
               invalid_at,importance,confidence,lifecycle,metadata_json,provenance_json,
               access_count,scope_kind,role_id,audience_json,origin_memory_id,expires_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(memory_id) DO UPDATE SET scope_id=excluded.scope_id,
               content=excluded.content, layer=excluded.layer, tier=excluded.tier,
               source=excluded.source, updated_at=excluded.updated_at, valid_at=excluded.valid_at,
               invalid_at=excluded.invalid_at, importance=excluded.importance,
               confidence=excluded.confidence, lifecycle=excluded.lifecycle,
               metadata_json=excluded.metadata_json, provenance_json=excluded.provenance_json,
               access_count=excluded.access_count, scope_kind=excluded.scope_kind,
               role_id=excluded.role_id, audience_json=excluded.audience_json,
               origin_memory_id=excluded.origin_memory_id, expires_at=excluded.expires_at""",
            (
                record.memory_id, scope_id, record.content, record.layer.value, record.tier.value,
                record.source, record.created_at, record.updated_at, record.valid_at, record.invalid_at,
                record.importance, record.confidence, record.lifecycle.value,
                json.dumps(dict(record.metadata), ensure_ascii=False, sort_keys=True),
                json.dumps(dict(record.provenance), ensure_ascii=False, sort_keys=True), record.access_count,
                record.scope_kind.value, role_id,
                json.dumps(list(record.audience), ensure_ascii=False), record.origin_memory_id, record.expires_at,
            ),
        )
        tx.execute("DELETE FROM memory_entities WHERE memory_id=?", (record.memory_id,))
        tx.executemany("INSERT INTO memory_entities VALUES(?,?)", [(record.memory_id, entity) for entity in record.entity_ids])
        tx.execute("DELETE FROM vector_index WHERE memory_id=?", (record.memory_id,))
        tx.execute("DELETE FROM vector_representations WHERE canonical_memory_id=?", (record.memory_id,))
        retention = "short" if record.layer in {MemoryLayer.EVENT, MemoryLayer.SESSION} else "mid" if record.layer is MemoryLayer.EPISODIC else "long"
        tx.execute("INSERT OR IGNORE INTO memory_retention(memory_id,retention) VALUES(?,?)", (record.memory_id, retention))
        self._enqueue_consolidation_tx(tx, record)
        self._audit_tx(tx, "memory_upsert", record.memory_id, {"layer": record.layer.value, "lifecycle": record.lifecycle.value})

    def get(self, memory_id: str) -> MemoryRecord | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT * FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
            return self._row_to_record(row) if row else None

    def list(self, *, scope_id: str | None = None, entity_ids: Sequence[str] = (), role_id: str | None = None, scope_kinds: Sequence[ScopeKind] = (), include_tombstoned: bool = False, include_invalidated: bool = False, include_expired: bool = False, include_dormant: bool = False) -> list[MemoryRecord]:
        conn = self._ensure_open()
        clauses: list[str] = []
        args: list[Any] = []
        if scope_id is not None:
            clauses.append("scope_id=?")
            args.append(scope_id)
        if role_id is not None:
            clauses.append("role_id=?")
            args.append(_normalize_context_id(role_id, "role_id"))
        if scope_kinds:
            normalized_kinds = tuple(kind.value if isinstance(kind, ScopeKind) else ScopeKind(kind).value for kind in scope_kinds)
            clauses.append("scope_kind IN (" + ",".join("?" for _ in normalized_kinds) + ")")
            args.extend(normalized_kinds)
        if not include_tombstoned:
            clauses.append("lifecycle != ?")
            args.append(Lifecycle.TOMBSTONED.value)
        if not include_invalidated:
            clauses.append("invalid_at IS NULL")
        if not include_expired:
            clauses.append("(expires_at IS NULL OR expires_at > ?)")
            args.append(utc_now())
        if not include_dormant:
            clauses.append("NOT EXISTS (SELECT 1 FROM memory_retention r WHERE r.memory_id=memories.memory_id AND r.dormant_at IS NOT NULL)")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            rows = conn.execute(f"SELECT * FROM memories{where} ORDER BY updated_at DESC, memory_id DESC", args).fetchall()
            records = [self._row_to_record(row) for row in rows]
            if entity_ids:
                wanted = set(entity_ids)
                records = [record for record in records if wanted.intersection(record.entity_ids)]
            return records

    def list_memory_page(
        self,
        *,
        scope_id: str,
        role_id: str,
        page: int,
        page_size: int,
        search: str = "",
        tags: Sequence[str] = (),
        sort_by: str = "updatedAt",
        sort_order: str = "desc",
        retention: str | None = None,
        include_dormant: bool = False,
        layers: Sequence[str] = (),
    ) -> dict[str, Any]:
        """One page of a role's memories; ``layers`` (empty: all) filters before counting ``total``.

        Desktop K43: the duplicate ``turn:`` events K37 retired only appear when the event
        layer is asked for explicitly."""
        if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 100:
            raise ValueError("invalid memory page")
        layer_values = tuple(dict.fromkeys(layers))
        valid_layers = {item.value for item in MemoryLayer}
        if any(value not in valid_layers for value in layer_values):
            raise ValueError("invalid memory layer")
        sort_columns = {
            "createdAt": "m.created_at",
            "updatedAt": "m.updated_at",
            "title": "CASE WHEN json_type(m.metadata_json,'$.title')='text' "
                     "THEN json_extract(m.metadata_json,'$.title') ELSE substr(m.content,1,80) END",
        }
        if sort_by not in sort_columns or sort_order not in {"asc", "desc"}:
            raise ValueError("invalid memory sort")
        if retention is not None and retention not in {"short", "mid", "long"}:
            raise ValueError("invalid retention")
        clauses = ["m.scope_id=?", "m.lifecycle!=?", "m.invalid_at IS NULL", "(m.expires_at IS NULL OR m.expires_at>?)"]
        args: list[Any] = [scope_id, Lifecycle.TOMBSTONED.value, utc_now()]
        clauses.append("m.role_id=?")
        args.append(_normalize_context_id(role_id, "role_id"))
        if not include_dormant:
            clauses.append("COALESCE(r.dormant_at,'')=''")
        if retention is not None:
            clauses.append("r.retention=?")
            args.append(retention)
        if layer_values:
            clauses.append("m.layer IN (" + ",".join("?" for _ in layer_values) + ")")
            args.extend(layer_values)
        if MemoryLayer.EVENT.value not in layer_values:
            clauses.append("COALESCE(json_extract(m.metadata_json,'$.consolidation_excluded'),'')<>'k37_duplicate_turn'")
        if search:
            clauses.append("(instr(stella_casefold(m.content),?)>0 OR "
                           "instr(stella_casefold(COALESCE(json_extract(m.metadata_json,'$.title'),'')),?)>0)")
            normalized_search = search.strip().casefold()
            args.extend((normalized_search, normalized_search))
        for tag in dict.fromkeys(tags):
            clauses.append("EXISTS (SELECT 1 FROM json_each(m.metadata_json,'$.tags') t WHERE t.value=?)")
            args.append(tag)
        where = " AND ".join(clauses)
        offset = (page - 1) * page_size
        direction = sort_order.upper()
        with self._lock:
            conn = self._ensure_open()
            total = int(conn.execute(
                "SELECT COUNT(*) FROM memories m LEFT JOIN memory_retention r ON r.memory_id=m.memory_id WHERE " + where,
                args,
            ).fetchone()[0])
            rows = conn.execute(
                "SELECT m.* FROM memories m LEFT JOIN memory_retention r ON r.memory_id=m.memory_id WHERE " + where
                + f" ORDER BY {sort_columns[sort_by]} {direction}, m.memory_id {direction} LIMIT ? OFFSET ?",
                (*args, page_size, offset),
            ).fetchall()
            records = [self._row_to_record(row) for row in rows]
            retentions = self._retention_map_tx(conn, [record.memory_id for record in records])
        return {"records": records, "retentions": retentions, "total": total, "page": page, "pageSize": page_size}

    def retention_values(self, memory_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        ids = tuple(dict.fromkeys(item for item in memory_ids if isinstance(item, str) and item))
        if not ids:
            return {}
        with self._lock:
            return self._retention_map_tx(self._ensure_open(), ids)

    def constellation_snapshot(
        self,
        *,
        scope_id: str,
        role_id: str,
        limit: int = 300,
        include_dormant: bool = False,
    ) -> dict[str, Any]:
        """Read one exact role/scope graph snapshot without touching memory state."""

        scope_id = _normalize_context_id(scope_id, "scope_id")
        role_id = _normalize_context_id(role_id, "role_id")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        if type(include_dormant) is not bool:
            raise TypeError("include_dormant must be a boolean")

        base_where = """m.scope_id=? AND m.role_id=?
            AND m.lifecycle IN ('active','consolidated')
            AND m.invalid_at IS NULL
            AND (m.expires_at IS NULL OR m.expires_at>?)"""
        where = base_where + " AND (? OR r.dormant_at IS NULL)"
        occurred_at = """COALESCE(
            (SELECT MIN(e.occurred_at)
             FROM events e
             WHERE e.memory_id=m.memory_id AND e.scope_id=m.scope_id),
            (SELECT MIN(e.occurred_at)
             FROM events e JOIN memories source ON source.memory_id=e.memory_id
             WHERE e.scope_id=m.scope_id AND source.scope_id=m.scope_id
               AND source.role_id=m.role_id AND source.lifecycle!='tombstoned'
               AND source.invalid_at IS NULL
               AND e.event_id IN (
                   SELECT value FROM json_each(m.provenance_json,'$.source_event_ids')
                   UNION SELECT value FROM json_each(m.provenance_json,'$.evidence_ids')
                   UNION SELECT json_extract(m.provenance_json,'$.source_event_id')
                         WHERE json_type(m.provenance_json,'$.source_event_id')='text'
               )),
            (SELECT MIN(e.occurred_at)
             FROM events e JOIN memories source ON source.memory_id=e.memory_id
             WHERE e.scope_id=m.scope_id AND source.scope_id=m.scope_id
               AND source.role_id=m.role_id AND source.lifecycle!='tombstoned'
               AND source.invalid_at IS NULL
               AND e.memory_id IN (
                   SELECT value FROM json_each(m.provenance_json,'$.source_memory_ids')
               )),
            (SELECT MIN(e.occurred_at)
             FROM consolidation_sources cs
             JOIN events e ON e.memory_id=cs.source_memory_id
             JOIN memories source ON source.memory_id=e.memory_id
             WHERE cs.summary_memory_id=m.memory_id AND e.scope_id=m.scope_id
               AND source.scope_id=m.scope_id AND source.role_id=m.role_id
               AND source.lifecycle!='tombstoned' AND source.invalid_at IS NULL),
            m.valid_at,
            m.created_at
        )"""

        with self._lock:
            conn = self._ensure_open()
            owns_read_transaction = not conn.in_transaction
            if owns_read_transaction:
                conn.execute("BEGIN")
            try:
                now = utc_now()
                base_args: tuple[Any, ...] = (scope_id, role_id, now)
                args = (*base_args, int(include_dormant))
                missing_sidecar = conn.execute(
                    "SELECT 1 FROM memories m LEFT JOIN memory_retention r ON r.memory_id=m.memory_id WHERE "
                    + base_where + " AND r.memory_id IS NULL LIMIT 1",
                    base_args,
                ).fetchone()
                if missing_sidecar is not None:
                    raise ValueError("constellation memory is missing retention state")
                dormant_rows = conn.execute(
                    "SELECT r.dormant_at FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id WHERE "
                    + base_where + " AND r.dormant_at IS NOT NULL",
                    base_args,
                ).fetchall()
                for dormant_row in dormant_rows:
                    dormant_at = dormant_row["dormant_at"]
                    if not isinstance(dormant_at, str):
                        raise ValueError("dormant_at must be an ISO 8601 timestamp")
                    try:
                        _normalize_store_timestamp(dormant_at)
                    except ValueError as exc:
                        raise ValueError("dormant_at must be an ISO 8601 timestamp") from exc

                total = int(conn.execute(
                    "SELECT COUNT(*) FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id WHERE " + where,
                    args,
                ).fetchone()[0])
                rows = conn.execute(
                    "SELECT m.*,r.retention,r.retention_score,r.dormant_at," + occurred_at + " AS constellation_occurred_at "
                    "FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id WHERE " + where
                    + " ORDER BY m.importance DESC,m.updated_at DESC,m.memory_id ASC LIMIT ?",
                    (*args, limit),
                ).fetchall()
                ids = [str(row["memory_id"]) for row in rows]
                entities = self._entities_by_memory_tx(conn, ids)
                nodes: list[dict[str, Any]] = []
                records: dict[str, MemoryRecord] = {}
                for row in rows:
                    memory_id = str(row["memory_id"])
                    record = self._row_to_record(row, entity_ids=entities.get(memory_id, ()))
                    records[memory_id] = record
                    score = row["retention_score"]
                    nodes.append({
                        "record": record,
                        "retention": str(row["retention"]),
                        "retention_score": None if score is None else float(score),
                        "dormant": row["dormant_at"] is not None,
                        "occurred_at": str(row["constellation_occurred_at"]),
                    })

                if not ids:
                    return {"nodes": [], "edges": [], "total_estimate": total}

                selected = set(ids)
                selected_json = json.dumps(ids, ensure_ascii=False)
                selected_cte = "WITH selected(memory_id) AS (SELECT value FROM json_each(?)) "
                consolidation_rows = conn.execute(
                    selected_cte
                    + "SELECT cs.source_memory_id,cs.summary_memory_id FROM consolidation_sources cs "
                    "JOIN memories source ON source.memory_id=cs.source_memory_id "
                    "JOIN memories target ON target.memory_id=cs.summary_memory_id "
                    "WHERE cs.source_memory_id IN (SELECT memory_id FROM selected) "
                    "AND cs.summary_memory_id IN (SELECT memory_id FROM selected) "
                    "AND source.layer='event' AND target.layer='episodic' "
                    "ORDER BY cs.source_memory_id,cs.summary_memory_id",
                    (selected_json,),
                ).fetchall()
                promotion_rows = conn.execute(
                    selected_cte
                    + "SELECT p.episodic_id,p.semantic_id FROM memory_promotions p "
                    "JOIN memories source ON source.memory_id=p.episodic_id "
                    "JOIN memories target ON target.memory_id=p.semantic_id "
                    "WHERE p.episodic_id IN (SELECT memory_id FROM selected) "
                    "AND p.semantic_id IN (SELECT memory_id FROM selected) "
                    "AND source.layer='episodic' AND target.layer='semantic' "
                    "ORDER BY p.episodic_id,p.semantic_id",
                    (selected_json,),
                ).fetchall()
                event_rows = conn.execute(
                    selected_cte
                    + "SELECT e.event_id,e.memory_id FROM events e JOIN memories m ON m.memory_id=e.memory_id "
                    "WHERE e.memory_id IN (SELECT memory_id FROM selected) AND e.scope_id=? "
                    "AND m.scope_id=? AND m.role_id=? AND m.layer='event' "
                    "AND m.lifecycle!='tombstoned' AND m.invalid_at IS NULL "
                    "ORDER BY e.event_id,e.memory_id",
                    (selected_json, scope_id, scope_id, role_id),
                ).fetchall()
            finally:
                if owns_read_transaction:
                    conn.rollback()

        edges: list[tuple[str, str, str]] = []
        for row in consolidation_rows:
            source, target = str(row[0]), str(row[1])
            if source in selected and target in selected:
                edges.append(("consolidation", source, target))
        for row in promotion_rows:
            source, target = str(row[0]), str(row[1])
            if source in selected and target in selected:
                edges.append(("promotion", source, target))

        event_to_memory = {str(row[0]): str(row[1]) for row in event_rows}
        for target, record in records.items():
            provenance = record.provenance
            if not isinstance(provenance, dict):
                continue
            metadata = record.metadata if isinstance(record.metadata, dict) else {}
            extraction_metadata = metadata.get("extraction")
            is_extraction = (
                isinstance(extraction_metadata, dict)
                or isinstance(provenance.get("extraction_schema"), str)
            )
            if record.layer is MemoryLayer.EPISODIC and not is_extraction:
                kind = "consolidation"
            elif is_extraction:
                kind = "extraction"
            else:
                continue
            source_ids: list[str] = []
            for key in ("source_event_ids", "evidence_ids"):
                values = provenance.get(key, ())
                if isinstance(values, (list, tuple)):
                    source_ids.extend(event_to_memory[value] for value in values if isinstance(value, str) and value in event_to_memory)
            single = provenance.get("source_event_id")
            if isinstance(single, str) and single in event_to_memory:
                source_ids.append(event_to_memory[single])
            memory_ids = provenance.get("source_memory_ids", ())
            if isinstance(memory_ids, (list, tuple)):
                source_ids.extend(
                    value for value in memory_ids
                    if isinstance(value, str)
                    and value in selected
                    and records[value].layer is MemoryLayer.EVENT
                )
            for source in dict.fromkeys(source_ids):
                if source != target:
                    edges.append((kind, source, target))
        return {"nodes": nodes, "edges": edges, "total_estimate": total}

    def list_episode_page(
        self,
        *,
        scope_id: str,
        role_id: str,
        limit: int = 20,
        before: tuple[str, str] | None = None,
        entity_id: str | None = None,
        include_dormant: bool = False,
        occurred_after: str | None = None,
        occurred_before: str | None = None,
        importance_min: float | None = None,
        importance_max: float | None = None,
    ) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError("scope_id must be non-empty")
        role_id = _normalize_context_id(role_id, "role_id")
        occurred_after = _normalize_store_timestamp(occurred_after) if occurred_after is not None else None
        occurred_before = _normalize_store_timestamp(occurred_before) if occurred_before is not None else None
        if occurred_after and occurred_before and occurred_after > occurred_before:
            raise ValueError("occurred_after must not be after occurred_before")
        for name, value in (("importance_min", importance_min), ("importance_max", importance_max)):
            if value is not None and (not math.isfinite(float(value)) or not 0 <= float(value) <= 1):
                raise ValueError(f"{name} must be between 0 and 1")
        if importance_min is not None and importance_max is not None and importance_min > importance_max:
            raise ValueError("importance_min must not exceed importance_max")

        source_role = " AND sm.role_id=?"
        source_args: list[Any] = [role_id]
        now = utc_now()
        cte = f"""WITH episode_rows AS (
            SELECT m.*,
                COALESCE(
                    (SELECT MIN(e.occurred_at)
                     FROM json_each(m.provenance_json,'$.source_memory_ids') p
                     JOIN events e ON e.memory_id=p.value AND e.scope_id=m.scope_id
                     JOIN memories sm ON sm.memory_id=e.memory_id
                     WHERE sm.layer='event' AND sm.lifecycle!='tombstoned' AND sm.invalid_at IS NULL{source_role}),
                    (SELECT MIN(e.occurred_at)
                     FROM json_each(m.provenance_json,'$.source_event_ids') p
                     JOIN events e ON e.event_id=p.value AND e.scope_id=m.scope_id
                     JOIN memories sm ON sm.memory_id=e.memory_id
                     WHERE sm.layer='event' AND sm.lifecycle!='tombstoned' AND sm.invalid_at IS NULL{source_role}),
                    (SELECT MIN(e.occurred_at)
                     FROM consolidation_sources cs
                     JOIN events e ON e.memory_id=cs.source_memory_id AND e.scope_id=m.scope_id
                     JOIN memories sm ON sm.memory_id=e.memory_id
                     WHERE cs.summary_memory_id=m.memory_id AND sm.layer='event'
                       AND sm.lifecycle!='tombstoned' AND sm.invalid_at IS NULL{source_role}),
                    m.created_at
                ) AS occurred_at,
                r.retention_score AS retention_score,
                r.dormant_at AS dormant_at,
                (SELECT COUNT(DISTINCT e.event_id)
                 FROM (
                    SELECT 'memory' AS source_kind,value AS source_id FROM json_each(m.provenance_json,'$.source_memory_ids')
                    UNION SELECT 'memory',source_memory_id FROM consolidation_sources WHERE summary_memory_id=m.memory_id
                    UNION SELECT 'event',value FROM json_each(m.provenance_json,'$.source_event_ids')
                 ) src JOIN events e ON ((src.source_kind='memory' AND e.memory_id=src.source_id)
                                         OR (src.source_kind='event' AND e.event_id=src.source_id))
                    AND e.scope_id=m.scope_id
                 JOIN memories sm ON sm.memory_id=e.memory_id
                 WHERE sm.layer='event' AND sm.lifecycle!='tombstoned' AND sm.invalid_at IS NULL{source_role}) AS evidence_count,
                (SELECT COUNT(DISTINCT p.semantic_id)
                 FROM memory_promotions p JOIN memories sm ON sm.memory_id=p.semantic_id
                 WHERE p.episodic_id=m.memory_id AND sm.scope_id=m.scope_id
                   AND sm.lifecycle!='tombstoned' AND sm.invalid_at IS NULL
                   AND sm.role_id=?) AS promoted_semantic_count
            FROM memories m LEFT JOIN memory_retention r ON r.memory_id=m.memory_id
            WHERE m.scope_id=? AND m.layer='episodic'
              AND m.lifecycle IN ('active','consolidated') AND m.invalid_at IS NULL
              AND (m.expires_at IS NULL OR m.expires_at>?)
              AND m.role_id=?
              AND (? OR r.dormant_at IS NULL)
        )"""
        where_parts: list[str] = []
        filter_args: list[Any] = []
        if entity_id is not None:
            where_parts.append("EXISTS (SELECT 1 FROM memory_entities e WHERE e.memory_id=episode_rows.memory_id AND e.entity_id=?)")
            filter_args.append(entity_id)
        if occurred_after is not None:
            where_parts.append("occurred_at>=?")
            filter_args.append(occurred_after)
        if occurred_before is not None:
            where_parts.append("occurred_at<=?")
            filter_args.append(occurred_before)
        if importance_min is not None:
            where_parts.append("importance>=?")
            filter_args.append(float(importance_min))
        if importance_max is not None:
            where_parts.append("importance<=?")
            filter_args.append(float(importance_max))
        base_args = [*source_args, *source_args, *source_args, *source_args,
                     role_id, scope_id, now, role_id, int(include_dormant)]
        where = " WHERE " + " AND ".join(where_parts) if where_parts else ""
        conn = self._ensure_open()
        with self._lock:
            total = int(conn.execute(cte + " SELECT COUNT(*) FROM episode_rows" + where, (*base_args, *filter_args)).fetchone()[0])
            page_where = where_parts.copy()
            page_args = list(filter_args)
            if before is not None:
                page_where.append("(occurred_at<? OR (occurred_at=? AND memory_id<?))")
                page_args.extend((before[0], before[0], before[1]))
            page_clause = " WHERE " + " AND ".join(page_where) if page_where else ""
            rows = conn.execute(
                cte + " SELECT * FROM episode_rows" + page_clause
                + " ORDER BY occurred_at DESC,memory_id DESC LIMIT ?",
                (*base_args, *page_args, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            records = [self._row_to_record(row) for row in rows]
            items = []
            for record, row in zip(records, rows):
                items.append({
                    "record": record,
                    "occurred_at": str(row["occurred_at"]),
                    "retention_score": row["retention_score"],
                    "dormant": row["dormant_at"] is not None,
                    "evidence_count": int(row["evidence_count"] or 0),
                    "promoted_semantic_count": int(row["promoted_semantic_count"] or 0),
                })
        next_cursor = None
        if has_more and items:
            tail = items[-1]
            next_cursor = (tail["occurred_at"], tail["record"].memory_id)
        return {"items": items, "next_cursor": next_cursor, "total_estimate": total}

    def get_episode_evidence(
        self,
        episode_id: str,
        *,
        scope_id: str,
        role_id: str,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        if type(offset) is not int or not 0 <= offset <= 100_000:
            raise ValueError("offset must be between 0 and 100000")
        role_id = _normalize_context_id(role_id, "role_id")
        conn = self._ensure_open()
        visibility = " AND m.role_id=?"
        visibility_args: list[Any] = [role_id]
        with self._lock:
            episode = conn.execute(
                "SELECT m.scope_id FROM memories m WHERE m.memory_id=? AND m.scope_id=? AND m.layer='episodic' "
                "AND m.lifecycle IN ('active','consolidated') AND m.invalid_at IS NULL"
                + visibility,
                (episode_id, scope_id, *visibility_args),
            ).fetchone()
            if episode is None:
                return None
            source_query = """WITH source_ids AS (
                SELECT 'memory' AS source_kind,value AS source_id FROM memories m,json_each(m.provenance_json,'$.source_memory_ids')
                WHERE m.memory_id=? AND m.scope_id=?
                UNION SELECT 'memory',source_memory_id FROM consolidation_sources WHERE summary_memory_id=?
                UNION SELECT 'event',value FROM memories m,json_each(m.provenance_json,'$.source_event_ids')
                WHERE m.memory_id=? AND m.scope_id=?
            ), visible_events AS (
                SELECT DISTINCT e.event_id,e.memory_id,e.occurred_at,sm.content
                FROM source_ids s JOIN events e ON ((s.source_kind='memory' AND e.memory_id=s.source_id)
                                                    OR (s.source_kind='event' AND e.event_id=s.source_id))
                JOIN memories sm ON sm.memory_id=e.memory_id
                WHERE e.scope_id=? AND sm.scope_id=? AND sm.layer='event'
                  AND sm.lifecycle!='tombstoned' AND sm.invalid_at IS NULL
            """
            role_filter = " AND sm.role_id=?"
            role_args = [role_id]
            total = int(conn.execute(
                source_query + role_filter + ") SELECT COUNT(*) FROM visible_events",
                (episode_id, scope_id, episode_id, episode_id, scope_id, scope_id, scope_id, *role_args),
            ).fetchone()[0])
            rows = conn.execute(
                source_query + role_filter + ") SELECT * FROM visible_events "
                "ORDER BY occurred_at DESC,event_id DESC LIMIT ? OFFSET ?",
                (episode_id, scope_id, episode_id, episode_id, scope_id, scope_id, scope_id, *role_args, limit, offset),
            ).fetchall()
            ids = [str(row["memory_id"]) for row in rows]
            entities = self._entities_by_memory_tx(conn, ids)
            items = [{
                "id": str(row["event_id"]),
                "memory_id": str(row["memory_id"]),
                "occurred_at": str(row["occurred_at"]),
                "content": str(row["content"]),
                "entity_ids": entities.get(str(row["memory_id"]), []),
            } for row in rows]
        return {"items": items, "total": total, "count": len(items), "limit": limit, "offset": offset}

    def get_memory_trace(self, memory_id: str, *, scope_id: str, role_id: str) -> dict[str, Any] | None:
        role_id = _normalize_context_id(role_id, "role_id")
        conn = self._ensure_open()
        now = utc_now()
        visibility = " AND role_id=?"
        visibility_args: list[Any] = [role_id]
        with self._lock:
            memory_row = conn.execute(
                "SELECT * FROM memories WHERE memory_id=? AND scope_id=? AND lifecycle!='tombstoned' "
                "AND invalid_at IS NULL AND (expires_at IS NULL OR expires_at>?)" + visibility,
                (memory_id, scope_id, now, *visibility_args),
            ).fetchone()
            if memory_row is None:
                return None
            memory = self._row_to_record(memory_row)
            if memory.layer is not MemoryLayer.SEMANTIC:
                return {"memory": memory, "episodes": [], "events": [], "path_types": [], "complete": False}
            role_clause = " AND child.role_id=?"
            role_args: list[Any] = [role_id]
            episode_rows = conn.execute(
                "SELECT DISTINCT child.* FROM memory_promotions p JOIN memories child ON child.memory_id=p.episodic_id "
                "WHERE p.semantic_id=? AND child.scope_id=? AND child.layer='episodic' "
                "AND child.lifecycle IN ('active','consolidated') AND child.invalid_at IS NULL" + role_clause
                + " ORDER BY child.created_at,child.memory_id",
                (memory_id, scope_id, *role_args),
            ).fetchall()
            episodes = [self._row_to_record(row) for row in episode_rows]
            event_rows: dict[str, sqlite3.Row] = {}
            source_sets: list[tuple[str, Sequence[str], bool]] = []
            provenance = memory.provenance
            direct_ids: list[str] = []
            if isinstance(provenance, dict):
                for key in ("source_event_ids", "evidence_ids"):
                    values = provenance.get(key, ())
                    if isinstance(values, (tuple, list)):
                        direct_ids.extend(item for item in values if isinstance(item, str) and item)
                singular = provenance.get("source_event_id")
                if isinstance(singular, str) and singular:
                    direct_ids.append(singular)
            source_sets.append(("extraction", tuple(dict.fromkeys(direct_ids)), True))
            for episode in episodes:
                ids = episode.provenance.get("source_memory_ids", ()) if isinstance(episode.provenance, dict) else ()
                if not isinstance(ids, (tuple, list)):
                    ids = ()
                source_sets.append(("promotion", ids, False))
                event_ids = episode.provenance.get("source_event_ids", ()) if isinstance(episode.provenance, dict) else ()
                if isinstance(event_ids, (tuple, list)):
                    source_sets.append(("promotion", event_ids, True))
                linked = conn.execute(
                    "SELECT source_memory_id FROM consolidation_sources WHERE summary_memory_id=?",
                    (episode.memory_id,),
                ).fetchall()
                source_sets.append(("promotion", [str(row[0]) for row in linked], False))
            path_types: set[str] = set()
            for path_type, ids, are_event_ids in source_sets:
                if are_event_ids:
                    event_ids = tuple(dict.fromkeys(item for item in ids if isinstance(item, str) and item))
                    if not event_ids:
                        continue
                    placeholders = ",".join("?" for _ in event_ids)
                    event_role_clause = " AND sm.role_id=?"
                    rows = conn.execute(
                        "SELECT e.event_id,e.memory_id,e.occurred_at,sm.content FROM events e "
                        "JOIN memories sm ON sm.memory_id=e.memory_id WHERE e.event_id IN (" + placeholders + ") "
                        "AND e.scope_id=? AND sm.scope_id=? AND sm.layer='event' AND sm.lifecycle!='tombstoned' "
                        "AND sm.invalid_at IS NULL" + event_role_clause,
                        (*event_ids, scope_id, scope_id, *role_args),
                    ).fetchall()
                else:
                    source_ids = tuple(dict.fromkeys(item for item in ids if isinstance(item, str) and item))
                    if not source_ids:
                        continue
                    placeholders = ",".join("?" for _ in source_ids)
                    event_role_clause = " AND sm.role_id=?"
                    rows = conn.execute(
                        "SELECT e.event_id,e.memory_id,e.occurred_at,sm.content FROM events e "
                        "JOIN memories sm ON sm.memory_id=e.memory_id WHERE e.memory_id IN (" + placeholders + ") "
                        "AND e.scope_id=? AND sm.scope_id=? AND sm.layer='event' AND sm.lifecycle!='tombstoned' "
                        "AND sm.invalid_at IS NULL" + event_role_clause,
                        (*source_ids, scope_id, scope_id, *role_args),
                    ).fetchall()
                if rows:
                    path_types.add(path_type)
                    event_rows.update({str(row["event_id"]): row for row in rows})
            event_ids = [str(row["memory_id"]) for row in event_rows.values()]
            entities = self._entities_by_memory_tx(conn, event_ids)
            events = [{
                "id": str(row["event_id"]),
                "memory_id": str(row["memory_id"]),
                "occurred_at": str(row["occurred_at"]),
                "content": str(row["content"]),
                "entity_ids": entities.get(str(row["memory_id"]), []),
            } for row in sorted(event_rows.values(), key=lambda item: (str(item["occurred_at"]), str(item["event_id"])), reverse=True)]
        return {"memory": memory, "episodes": episodes, "events": events, "path_types": sorted(path_types), "complete": bool(events)}

    @staticmethod
    def _entities_by_memory_tx(conn: sqlite3.Connection, memory_ids: Sequence[str]) -> dict[str, list[str]]:
        ids = tuple(dict.fromkeys(item for item in memory_ids if isinstance(item, str) and item))
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT memory_id,entity_id FROM memory_entities WHERE memory_id IN ({placeholders}) ORDER BY memory_id,entity_id",
            ids,
        ).fetchall()
        result: dict[str, list[str]] = {}
        for row in rows:
            result.setdefault(str(row["memory_id"]), []).append(str(row["entity_id"]))
        return result

    def evaluate_retention(self, *, now: str | None = None, limit: int = 1_000) -> dict[str, int]:
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise ValueError("limit must be between 1 and 10000")
        current = _normalize_store_timestamp(now or utc_now())
        current_dt = datetime.fromisoformat(current.replace("Z", "+00:00"))
        today = current[:10]
        yesterday = (current_dt - timedelta(days=1)).date().isoformat()
        with self.transaction() as tx:
            rows = tx.execute(
                """SELECT m.memory_id,m.importance,m.updated_at,r.low_score_streak,r.last_evaluated_day
                   FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id
                   WHERE m.layer='episodic' AND m.lifecycle IN ('active','consolidated')
                     AND m.invalid_at IS NULL AND r.retention='mid' AND r.dormant_at IS NULL
                     AND (m.expires_at IS NULL OR m.expires_at>?)
                     AND (r.last_evaluated_day IS NULL OR r.last_evaluated_day<?)
                   ORDER BY CASE WHEN r.low_score_streak=1 AND r.last_evaluated_day=? THEN 0 ELSE 1 END,
                            COALESCE(r.last_evaluated_day,''),m.updated_at,m.memory_id LIMIT ?""",
                (current, today, yesterday, limit),
            ).fetchall()
            evaluated = dormant = skipped = 0
            for row in rows:
                if row["last_evaluated_day"] == today:
                    skipped += 1
                    continue
                updated_at = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
                age_days = max(0.0, (current_dt - updated_at).total_seconds() / 86_400)
                importance = float(row["importance"])
                score = 0.55 * importance + 0.45 * math.exp(-age_days / 30.0)
                qualifies = score < 0.25 and importance < 0.4 and age_days > 14.0
                previous_day = row["last_evaluated_day"]
                previous_streak = int(row["low_score_streak"] or 0)
                streak = previous_streak + 1 if qualifies and previous_day == yesterday else 1 if qualifies else 0
                dormant_at = current if qualifies and streak >= 2 else None
                tx.execute(
                    """UPDATE memory_retention
                       SET retention_score=?,scored_at=?,dormant_at=COALESCE(dormant_at,?),
                           low_score_streak=?,last_evaluated_day=? WHERE memory_id=?""",
                    (score, current, dormant_at, streak, today, row["memory_id"]),
                )
                evaluated += 1
                dormant += int(dormant_at is not None)
            if evaluated:
                self._audit_tx(tx, "memory_retention_evaluated", "daily", {
                    "evaluated": evaluated,
                    "newly_dormant": dormant,
                    "skipped_same_day": skipped,
                    "day": today,
                })
        return {"evaluated": evaluated, "newly_dormant": dormant, "skipped_same_day": skipped}

    def retention_candidates(self, *, limit: int = 1_000) -> list[MemoryRecord]:
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise ValueError("limit must be between 1 and 10000")
        with self._lock:
            rows = self._ensure_open().execute(
                """SELECT m.* FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id
                   WHERE m.layer='episodic' AND m.lifecycle IN ('active','consolidated')
                     AND m.invalid_at IS NULL AND r.retention='mid' AND r.dormant_at IS NULL
                   ORDER BY m.updated_at,m.memory_id LIMIT ?""",
                (limit,),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]

    def schedule_due_promotion_jobs(
        self,
        *,
        role_id: str,
        now: str | None = None,
        batch_size: int = 20,
        threshold: int = 8,
        interval_seconds: int = 86_400,
    ) -> int:
        if type(batch_size) is not int or not 1 <= batch_size <= 1_000:
            raise ValueError("batch_size must be between 1 and 1000")
        if type(threshold) is not int or not 1 <= threshold <= 1_000:
            raise ValueError("threshold must be between 1 and 1000")
        if type(interval_seconds) is not int or interval_seconds < 1:
            raise ValueError("interval_seconds must be positive")
        role_id = _normalize_context_id(role_id, "role_id")
        current = _normalize_store_timestamp(now or utc_now())
        role_key = role_id
        role_filter = " AND m.role_id=?"
        source_exists = self._visible_episode_source_event_sql(role_id=role_id)
        with self.transaction() as tx:
            scopes = tx.execute(
                """SELECT m.scope_id,COUNT(*) AS pending_count,MIN(m.created_at) AS oldest_at,
                          COALESCE(s.last_promoted_at,'') AS last_promoted_at
                   FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id
                   LEFT JOIN memory_promotion_scope_state s ON s.scope_id=m.scope_id AND s.role_key=?
                   WHERE m.layer='episodic' AND m.lifecycle='consolidated' AND m.invalid_at IS NULL
                     AND r.retention='mid' AND r.dormant_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM memory_promotion_jobs j WHERE j.episode_id=m.memory_id AND j.role_key=?)
                     AND """ + source_exists + role_filter + " GROUP BY m.scope_id",
                (role_key, role_key, role_id, role_id),
            ).fetchall()
            queued = 0
            eligible_before = _shift_timestamp(current, -interval_seconds)
            for scope in scopes:
                last = str(scope["last_promoted_at"] or "")
                due_by_count = int(scope["pending_count"]) >= threshold
                due_by_time = (last <= eligible_before) if last else (str(scope["oldest_at"]) <= eligible_before)
                if not (due_by_count or due_by_time):
                    continue
                rows = tx.execute(
                    """SELECT m.memory_id FROM memories m JOIN memory_retention r ON r.memory_id=m.memory_id
                       WHERE m.scope_id=? AND m.layer='episodic' AND m.lifecycle='consolidated'
                         AND m.invalid_at IS NULL AND r.retention='mid' AND r.dormant_at IS NULL
                         AND NOT EXISTS (SELECT 1 FROM memory_promotion_jobs j WHERE j.episode_id=m.memory_id AND j.role_key=?)
                         AND """ + source_exists + role_filter + " ORDER BY m.created_at,m.memory_id LIMIT ?",
                    (scope["scope_id"], role_key, role_id, role_id, batch_size),
                ).fetchall()
                for row in rows:
                    episode_id = str(row["memory_id"])
                    job_id = "promotion:" + hashlib.sha256(f"{scope['scope_id']}\0{role_key}\0{episode_id}".encode("utf-8")).hexdigest()
                    cursor = tx.execute(
                        """INSERT OR IGNORE INTO memory_promotion_jobs(
                               job_id,episode_id,scope_id,role_key,status,attempts,available_at,locked_at,last_error,
                               result_count,created_at,updated_at,completed_at
                           ) VALUES(?,?,?,?,'pending',0,?,NULL,NULL,0,?,?,NULL)""",
                        (job_id, episode_id, scope["scope_id"], role_key, current, current, current),
                    )
                    queued += int(cursor.rowcount > 0)
            if queued:
                self._audit_tx(tx, "memory_promotion_jobs_enqueued", role_key, {"count": queued, "now": current})
        return queued

    def claim_promotion_jobs(
        self,
        *,
        role_id: str,
        limit: int = 20,
        now: str | None = None,
        lease_seconds: int = 300,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        role_id = _normalize_context_id(role_id, "role_id")
        current = _normalize_store_timestamp(now or utc_now())
        stale_before = _shift_timestamp(current, -lease_seconds)
        role_key = role_id
        role_filter = " AND m.role_id=?"
        source_exists = self._visible_episode_source_event_sql(role_id=role_id)
        claimed: list[dict[str, Any]] = []
        with self.transaction() as tx:
            tx.execute(
                "UPDATE memory_promotion_jobs SET status='pending',locked_at=NULL,updated_at=? "
                "WHERE status='running' AND role_key=? AND locked_at IS NOT NULL AND locked_at<?",
                (current, role_key, stale_before),
            )
            rows = tx.execute(
                """SELECT j.* FROM memory_promotion_jobs j JOIN memories m ON m.memory_id=j.episode_id
                   JOIN memory_retention r ON r.memory_id=m.memory_id
                   WHERE j.status='pending' AND j.available_at<=? AND j.role_key=?
                     AND m.scope_id=j.scope_id AND m.layer='episodic' AND m.lifecycle='consolidated'
                     AND m.invalid_at IS NULL AND r.retention='mid' AND r.dormant_at IS NULL
                     AND """ + source_exists + role_filter + " ORDER BY j.available_at,j.created_at,j.job_id LIMIT ?",
                (current, role_key, role_id, role_id, limit),
            ).fetchall()
            for row in rows:
                updated = tx.execute(
                    "UPDATE memory_promotion_jobs SET status='running',attempts=attempts+1,locked_at=?,updated_at=? WHERE job_id=? AND status='pending'",
                    (current, current, row["job_id"]),
                )
                if not updated.rowcount:
                    continue
                episode_row = tx.execute("SELECT * FROM memories WHERE memory_id=?", (row["episode_id"],)).fetchone()
                claimed.append({
                    **dict(row),
                    "status": "running",
                    "attempts": int(row["attempts"]) + 1,
                    "locked_at": current,
                    "updated_at": current,
                    "episode": self._row_to_record(episode_row),
                })
                self._audit_tx(tx, "memory_promotion_job_claimed", str(row["job_id"]), {"episode_id": row["episode_id"], "attempts": int(row["attempts"]) + 1})
        return claimed

    def retry_promotion_job(
        self,
        job_id: str,
        *,
        claim_token: str,
        error_code: str,
        now: str | None = None,
        retry_delay_seconds: int = 300,
    ) -> None:
        if not isinstance(error_code, str) or not error_code or len(error_code) > 100:
            raise ValueError("error_code must be a short non-empty code")
        if type(retry_delay_seconds) is not int or not 1 <= retry_delay_seconds <= 86_400:
            raise ValueError("retry_delay_seconds must be between 1 and 86400")
        current = _normalize_store_timestamp(now or utc_now())
        available = _shift_timestamp(current, retry_delay_seconds)
        with self.transaction() as tx:
            changed = tx.execute(
                "UPDATE memory_promotion_jobs SET status='pending',available_at=?,locked_at=NULL,last_error=?,updated_at=? "
                "WHERE job_id=? AND status='running' AND locked_at=?",
                (available, error_code, current, job_id, claim_token),
            )
            if changed.rowcount:
                self._audit_tx(tx, "memory_promotion_retry_scheduled", job_id, {"error_code": error_code, "available_at": available})

    def list_promotion_jobs(self, *, status: str | None = None, role_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if status is not None and status not in {"pending", "running", "completed", "failed"}:
            raise ValueError("invalid promotion job status")
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            clauses.append("status=?")
            args.append(status)
        if role_id is not None:
            clauses.append("role_key=?")
            args.append(role_id or "__unassigned__")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            rows = self._ensure_open().execute(
                f"SELECT * FROM memory_promotion_jobs{where} ORDER BY created_at,job_id LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_episode_promotion(
        self,
        job_id: str,
        *,
        role_id: str,
        claim_token: str,
        outputs: Sequence[tuple[MemoryRecord, FactRecord]],
        now: str | None = None,
        retry_error_code: str | None = None,
        retry_delay_seconds: int = 300,
    ) -> int:
        if retry_error_code is not None and (not isinstance(retry_error_code, str) or not retry_error_code or len(retry_error_code) > 100):
            raise ValueError("retry_error_code must be a short non-empty code")
        if retry_error_code is not None and (type(retry_delay_seconds) is not int or not 1 <= retry_delay_seconds <= 86_400):
            raise ValueError("retry_delay_seconds must be between 1 and 86400")
        role_id = _normalize_context_id(role_id, "role_id")
        current = _normalize_store_timestamp(now or utc_now())
        role_key = role_id
        retry_at = _shift_timestamp(current, retry_delay_seconds) if retry_error_code is not None else None
        with self.transaction() as tx:
            job = tx.execute("SELECT * FROM memory_promotion_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                raise KeyError(job_id)
            if job["status"] == "completed":
                return int(job["result_count"])
            if job["status"] != "running" or job["role_key"] != role_key or job["locked_at"] != claim_token:
                raise RuntimeError("promotion_job_not_claimed")
            episode_id = str(job["episode_id"])
            episode_row = tx.execute(
                "SELECT * FROM memories WHERE memory_id=? AND scope_id=? AND layer='episodic' "
                "AND lifecycle='consolidated' AND invalid_at IS NULL",
                (episode_id, job["scope_id"]),
            ).fetchone()
            if episode_row is None or episode_row["role_id"] != role_id:
                raise RuntimeError("promotion_episode_unavailable")
            dormant = tx.execute("SELECT dormant_at FROM memory_retention WHERE memory_id=?", (episode_id,)).fetchone()
            if dormant is None or dormant[0] is not None:
                raise RuntimeError("promotion_episode_unavailable")
            episode = self._row_to_record(episode_row)
            reachable = self._has_visible_episode_event_tx(tx, episode_id, scope_id=str(job["scope_id"]), role_id=role_id)
            if not reachable:
                raise RuntimeError("promotion_episode_has_no_reachable_event")
            source_times = self._episode_event_occurrence_times_tx(
                tx,
                episode_id,
                scope_id=str(job["scope_id"]),
                role_id=role_id,
                include_legacy_singular=True,
            )
            if not source_times:
                raise RuntimeError("promotion_episode_has_no_reachable_event")
            valid_from = min(
                source_times,
                key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp(),
            )
            for semantic, fact in outputs:
                semantic = replace(semantic, valid_at=valid_from)
                fact = replace(fact, valid_from=valid_from)
                if semantic.layer is not MemoryLayer.SEMANTIC or semantic.scope_id != episode.scope_id or semantic.role_id != role_id:
                    raise ValueError("promotion output escaped its scope or role")
                if set(semantic.entity_ids) - set(episode.entity_ids):
                    raise ValueError("promotion output escaped its entity boundary")
                if fact.memory_id != semantic.memory_id:
                    raise ValueError("promotion fact must belong to its semantic output")
                existing = tx.execute("SELECT layer,scope_id,role_id FROM memories WHERE memory_id=?", (semantic.memory_id,)).fetchone()
                if existing is None:
                    # Desktop K55: the same thing already known about this person → add the source only.
                    same = same_object_fact_tx(tx, scope_id=semantic.scope_id, role_id=role_id,
                                               entity_ids=semantic.entity_ids, object_value=fact.object_value,
                                               predicate=fact.predicate)
                    if same is not None:
                        merge_source_tx(tx, same, provenance=fact.provenance, confidence=fact.confidence,
                                        reason="promotion")
                        continue
                    conflict = self._promotion_fact_conflict_tx(tx, semantic, fact, role_id)
                    if conflict:
                        metadata = dict(semantic.metadata)
                        promotion = dict(metadata.get("promotion", {}))
                        promotion["conflict"] = True
                        metadata["promotion"] = promotion
                        semantic = replace(semantic, metadata=metadata)
                    self._put_tx(tx, semantic)
                    self._save_fact_tx(tx, fact)
                else:
                    if existing["layer"] != MemoryLayer.SEMANTIC.value or existing["scope_id"] != semantic.scope_id or existing["role_id"] != semantic.role_id:
                        raise RuntimeError("promotion_id_collision")
                    stored_fact = tx.execute("SELECT 1 FROM facts WHERE fact_id=? AND memory_id=?", (fact.fact_id, semantic.memory_id)).fetchone()
                    if stored_fact is None:
                        self._save_fact_tx(tx, fact)
                tx.execute(
                    "INSERT OR IGNORE INTO memory_promotions(semantic_id,episodic_id,created_at) VALUES(?,?,?)",
                    (semantic.memory_id, episode_id, current),
                )
            result_role_filter = " AND sm.role_id=?"
            result_args: list[Any] = [episode_id, str(job["scope_id"]), role_id]
            result_count = int(tx.execute(
                "SELECT COUNT(DISTINCT p.semantic_id) FROM memory_promotions p "
                "JOIN memories sm ON sm.memory_id=p.semantic_id "
                "WHERE p.episodic_id=? AND sm.scope_id=? AND sm.layer='semantic'" + result_role_filter,
                result_args,
            ).fetchone()[0])
            if retry_error_code is not None:
                tx.execute(
                    """UPDATE memory_promotion_jobs SET status='pending',available_at=?,locked_at=NULL,last_error=?,
                       result_count=?,updated_at=?,completed_at=NULL WHERE job_id=? AND status='running' AND locked_at=?""",
                    (retry_at, retry_error_code, result_count, current, job_id, claim_token),
                )
                self._audit_tx(tx, "memory_promotion_retry_scheduled", job_id, {
                    "error_code": retry_error_code,
                    "available_at": retry_at,
                    "result_count": result_count,
                })
            else:
                tx.execute(
                    """UPDATE memory_promotion_jobs SET status='completed',locked_at=NULL,last_error=NULL,
                       result_count=?,updated_at=?,completed_at=? WHERE job_id=? AND status='running' AND locked_at=?""",
                    (result_count, current, current, job_id, claim_token),
                )
                tx.execute(
                    """INSERT INTO memory_promotion_scope_state(scope_id,role_key,last_promoted_at,updated_at)
                       VALUES(?,?,?,?) ON CONFLICT(scope_id,role_key) DO UPDATE SET last_promoted_at=excluded.last_promoted_at,updated_at=excluded.updated_at""",
                    (job["scope_id"], role_key, current, current),
                )
                self._audit_tx(tx, "memory_promotion_job_completed", job_id, {"episode_id": episode_id, "result_count": result_count})
        return result_count

    def _promotion_fact_conflict_tx(self, tx: sqlite3.Connection, semantic: MemoryRecord, fact: FactRecord, role_id: str) -> bool:
        role_clause = " AND m.role_id=?"
        args: list[Any] = [semantic.scope_id, fact.subject, fact.predicate, semantic.memory_id, role_id]
        rows = tx.execute(
            """SELECT f.object_json FROM facts f JOIN memories m ON m.memory_id=f.memory_id
               WHERE m.scope_id=? AND f.subject=? AND f.predicate=? AND m.memory_id!=?
                 AND m.layer='semantic' AND m.lifecycle!='tombstoned' AND m.invalid_at IS NULL
                 AND f.valid_to IS NULL""" + role_clause,
            args,
        ).fetchall()
        wanted = _normalized_fact_object(fact.object_value)
        for row in rows:
            try:
                current = json.loads(row["object_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if _normalized_fact_object(current) != wanted:
                return True
        return False

    def _has_visible_episode_event_tx(self, tx: sqlite3.Connection, episode_id: str, *, scope_id: str, role_id: str) -> bool:
        args: list[Any] = [episode_id, scope_id, role_id]
        row = tx.execute(
            "SELECT 1 FROM memories m WHERE m.memory_id=? AND m.scope_id=? AND "
            + self._visible_episode_source_event_sql(role_id=role_id),
            args,
        ).fetchone()
        return row is not None

    def episode_event_occurrence_times(self, episode_id: str, *, scope_id: str, role_id: str) -> tuple[str, ...]:
        with self._lock:
            return self._episode_event_occurrence_times_tx(
                self._ensure_open(), episode_id, scope_id=scope_id, role_id=role_id,
                include_legacy_singular=True,
            )

    def _episode_event_occurrence_times_tx(
        self,
        tx: sqlite3.Connection,
        episode_id: str,
        *,
        scope_id: str,
        role_id: str,
        include_legacy_singular: bool,
    ) -> tuple[str, ...]:
        args: list[Any] = [episode_id, scope_id, role_id]
        rows = tx.execute(
            """SELECT DISTINCT e.occurred_at FROM memories m
               JOIN events e ON e.scope_id=m.scope_id
               JOIN memories ev ON ev.memory_id=e.memory_id
               WHERE m.memory_id=? AND m.scope_id=? AND """
            + self._visible_source_event_clause_sql(role_id=role_id)
            + " AND " + self._episode_source_event_match_sql(include_legacy_singular=include_legacy_singular)
            + " ORDER BY e.occurred_at,e.event_id",
            args,
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    @staticmethod
    def _visible_episode_source_event_sql(*, role_id: str) -> str:
        return "EXISTS (SELECT 1 FROM events e JOIN memories ev ON ev.memory_id=e.memory_id " \
            "WHERE e.scope_id=m.scope_id AND " + MemoryStore._visible_source_event_clause_sql(role_id=role_id) \
            + " AND " + MemoryStore._episode_source_event_match_sql() + ")"

    @staticmethod
    def _visible_source_event_clause_sql(*, role_id: str) -> str:
        role_clause = " AND ev.role_id=?"
        return "ev.scope_id=m.scope_id AND ev.layer='event' AND ev.lifecycle!='tombstoned' AND ev.invalid_at IS NULL" + role_clause

    @staticmethod
    def _episode_source_event_match_sql(*, include_legacy_singular: bool = False) -> str:
        event_match = "e.event_id IN (SELECT value FROM json_each(m.provenance_json,'$.source_event_ids'))"
        if include_legacy_singular:
            event_match += " OR e.event_id=json_extract(m.provenance_json,'$.source_event_id')"
        return (
            "(e.memory_id IN ("
            "SELECT value FROM json_each(m.provenance_json,'$.source_memory_ids') "
            "UNION SELECT source_memory_id FROM consolidation_sources WHERE summary_memory_id=m.memory_id) "
            "OR (" + event_match + "))"
        )

    @staticmethod
    def _retention_map_tx(conn: sqlite3.Connection, memory_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        placeholders = ",".join("?" for _ in memory_ids)
        rows = conn.execute(
            f"SELECT memory_id,retention,retention_score,scored_at,dormant_at FROM memory_retention WHERE memory_id IN ({placeholders})",
            tuple(memory_ids),
        ).fetchall()
        return {str(row["memory_id"]): dict(row) for row in rows}

    def touch(self, memory_id: str) -> None:
        with self.transaction() as tx:
            # Access accounting must not change the content revision. Otherwise
            # every retrieval invalidates the vector index it just used.
            tx.execute("UPDATE memories SET access_count=access_count+1 WHERE memory_id=?", (memory_id,))

    def record_event(self, *, event_id: str, idempotency_key: str, scope_id: str, content_hash: str, memory_id: str, occurred_at: str, payload: Mapping[str, Any]) -> str | None:
        """Record a committed event, returning the prior memory for an idempotent replay."""
        conn = self._ensure_open()
        with self.transaction() as tx:
            owner = tx.execute("SELECT role_id,scope_id FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
            if owner is None:
                raise ValueError("event memory does not exist")
            normalized_scope = _normalize_context_id(scope_id, "scope_id")
            if owner[1] != normalized_scope:
                raise ValueError("event scope does not match memory scope")
            existing = tx.execute(
                """SELECT e.event_id,e.memory_id,e.content_hash FROM events e
                   JOIN memories m ON m.memory_id=e.memory_id
                   WHERE e.idempotency_key=? AND e.scope_id=? AND m.role_id=?""",
                (idempotency_key, normalized_scope, owner[0]),
            ).fetchone()
            if existing:
                if existing[2] != content_hash:
                    raise ValueError("idempotency key was reused with different event content")
                return existing[1]
            if tx.execute("SELECT 1 FROM events WHERE idempotency_key=?", (idempotency_key,)).fetchone():
                raise ValueError("idempotency key belongs to another role or scope")
            tx.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)", (event_id, idempotency_key, normalized_scope, content_hash, memory_id, occurred_at, json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)))
            self._audit_tx(tx, "event_commit", event_id, {"memory_id": memory_id, "scope_id": normalized_scope})
            return None

    def existing_event(self, idempotency_key: str, *, role_id: str, scope_id: str) -> tuple[str, str, str] | None:
        conn = self._ensure_open()
        normalized_role = _normalize_context_id(role_id, "role_id")
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        with self._lock:
            row = conn.execute(
                """SELECT e.event_id,e.memory_id,e.content_hash FROM events e
                   JOIN memories m ON m.memory_id=e.memory_id
                   WHERE e.idempotency_key=? AND e.scope_id=? AND m.role_id=?""",
                (idempotency_key, normalized_scope, normalized_role),
            ).fetchone()
            if row is None and conn.execute(
                "SELECT 1 FROM events WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone():
                raise ValueError("idempotency key belongs to another role or scope")
        return (row[0], row[1], row[2]) if row else None

    def event_exists(self, event_id: str) -> bool:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT 1 FROM events WHERE event_id=?", (event_id,)).fetchone()
        return row is not None

    def event_occurrence_times(
        self,
        memory_ids: Sequence[str],
        *,
        scope_id: str,
        role_id: str,
        source_event_ids: Mapping[str, Sequence[str]] | None = None,
        source_memory_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        """Return source event times, falling back to events attached to each memory."""
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        normalized_role = _normalize_context_id(role_id, "role_id")
        ids = tuple(dict.fromkeys(item for item in memory_ids if isinstance(item, str) and item))
        if not ids:
            return {}
        def normalize_source_map(source_map: Mapping[str, Sequence[str]] | None) -> dict[str, tuple[str, ...]]:
            return {
                memory_id: tuple(dict.fromkeys(value for value in values if isinstance(value, str) and value))
                for memory_id, values in (source_map or {}).items()
                if memory_id in ids
            }

        event_sources = normalize_source_map(source_event_ids)
        memory_sources = normalize_source_map(source_memory_ids)
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            linked_rows = self._ensure_open().execute(
                f"""SELECT cs.summary_memory_id,cs.source_memory_id
                    FROM consolidation_sources cs
                    JOIN memories summary ON summary.memory_id=cs.summary_memory_id
                    JOIN memories source ON source.memory_id=cs.source_memory_id
                    WHERE cs.summary_memory_id IN ({placeholders})
                      AND summary.scope_id=? AND summary.role_id=?
                      AND source.scope_id=? AND source.role_id=?""",
                (*ids, normalized_scope, normalized_role, normalized_scope, normalized_role),
            ).fetchall()
        linked: dict[str, list[str]] = {}
        for row in linked_rows:
            linked.setdefault(str(row["summary_memory_id"]), []).append(str(row["source_memory_id"]))
        for memory_id, values in linked.items():
            memory_sources[memory_id] = tuple(dict.fromkeys((*memory_sources.get(memory_id, ()), *values)))
        event_ids = tuple(dict.fromkeys(event_id for values in event_sources.values() for event_id in values))
        source_ids = tuple(dict.fromkeys(source_id for values in memory_sources.values() for source_id in values))
        fallback_ids = tuple(item for item in ids if not event_sources.get(item) and not memory_sources.get(item))
        clauses: list[str] = []
        args: list[str] = []
        if event_ids:
            clauses.append("e.event_id IN (" + ",".join("?" for _ in event_ids) + ")")
            args.extend(event_ids)
        memory_lookup_ids = tuple(dict.fromkeys((*source_ids, *fallback_ids)))
        if memory_lookup_ids:
            clauses.append("e.memory_id IN (" + ",".join("?" for _ in memory_lookup_ids) + ")")
            args.extend(memory_lookup_ids)
        if not clauses:
            return {}
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute(
                """SELECT e.event_id,e.memory_id,e.occurred_at FROM events e
                   JOIN memories m ON m.memory_id=e.memory_id
                   WHERE (""" + " OR ".join(clauses) + ") AND m.scope_id=? AND m.role_id=?",
                (*args, normalized_scope, normalized_role),
            ).fetchall()
        by_event: dict[str, list[str]] = {}
        by_memory: dict[str, list[str]] = {}
        for row in rows:
            by_event.setdefault(str(row["event_id"]), []).append(str(row["occurred_at"]))
            by_memory.setdefault(str(row["memory_id"]), []).append(str(row["occurred_at"]))

        def earliest(values: Sequence[str]) -> str:
            return min(values, key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())

        result: dict[str, str] = {}
        for memory_id in ids:
            values = [value for event_id in event_sources.get(memory_id, ()) for value in by_event.get(event_id, ())]
            values.extend(value for source_id in memory_sources.get(memory_id, ()) for value in by_memory.get(source_id, ()))
            if not values:
                values = by_memory.get(memory_id, [])
            if values:
                result[memory_id] = earliest(values)
        return result

    def enqueue_extraction_job(self, *, kind: str, source_event_id: str, request: Mapping[str, Any]) -> str:
        if kind not in {"memory", "belief"}:
            raise ValueError("invalid extraction job kind")
        if not isinstance(source_event_id, str) or not source_event_id.strip():
            raise ValueError("source_event_id must be non-empty")
        job_id = f"{kind}:{source_event_id.strip()}"
        with self.transaction() as tx:
            self._enqueue_extraction_job_tx(tx, kind=kind, source_event_id=source_event_id.strip(), request=request)
        return job_id

    def _enqueue_extraction_job_tx(self, tx: sqlite3.Connection, *, kind: str, source_event_id: str, request: Mapping[str, Any]) -> bool:
        now = utc_now()
        job_id = f"{kind}:{source_event_id}"
        cursor = tx.execute(
            """INSERT OR IGNORE INTO extraction_jobs(
               job_id,kind,source_event_id,request_json,status,attempts,available_at,
               locked_at,last_error,created_at,updated_at,completed_at
               ) VALUES(?,?,?,?, 'pending',0,?,NULL,NULL,?,?,NULL)""",
            (job_id, kind, source_event_id, json.dumps(dict(request), ensure_ascii=False, sort_keys=True), now, now, now),
        )
        if cursor.rowcount:
            self._audit_tx(tx, "extraction_job_enqueued", job_id, {"kind": kind, "source_event_id": source_event_id})
            return True
        return False

    def recover_unqueued_extraction_jobs(
        self,
        *,
        role_id: str,
        memory_enabled: bool,
        belief_enabled: bool,
        now: str | None = None,
    ) -> dict[str, int]:
        """Reconcile confirmed message events committed just before a process crash."""
        current = _normalize_store_timestamp(now or utc_now())
        recovered = {"memory": 0, "belief": 0}
        with self.transaction() as tx:
            normalized_role = _normalize_context_id(role_id, "role_id")
            checkpoint_id = f"extraction_reconcile:{normalized_role}"
            checkpoint = tx.execute(
                "SELECT value FROM service_checkpoints WHERE checkpoint_id=?",
                (checkpoint_id,),
            ).fetchone()
            if checkpoint is None:
                checkpoint = tx.execute(
                    "SELECT value FROM service_checkpoints WHERE checkpoint_id='extraction_reconcile'"
                ).fetchone()
            previous = checkpoint[0] if checkpoint else None
            if previous is not None and (memory_enabled or belief_enabled):
                events = tx.execute(
                    """SELECT e.event_id,m.* FROM events e JOIN memories m ON m.memory_id=e.memory_id
                       WHERE m.source='user_message' AND m.created_at>=? AND m.role_id=?
                       ORDER BY m.created_at,e.event_id""",
                    (previous, normalized_role),
                ).fetchall()
                for row in events:
                    record = self._row_to_record(row)
                    if record.metadata.get("extraction_via_turn"):
                        continue
                    if not record.entity_ids:
                        continue
                    event_id = str(row["event_id"])
                    if memory_enabled:
                        inserted = self._enqueue_extraction_job_tx(
                            tx,
                            kind="memory",
                            source_event_id=event_id,
                            request={
                                "text": record.content,
                                "scope_id": record.scope_id,
                                "entity_ids": list(record.entity_ids),
                                "role_id": normalized_role,
                                "scope_kind": record.scope_kind.value,
                            },
                        )
                        recovered["memory"] += int(inserted)
                    if belief_enabled:
                        inserted = self._enqueue_extraction_job_tx(
                            tx,
                            kind="belief",
                            source_event_id=event_id,
                            request={
                                "text": record.content,
                                "scope_id": record.scope_id,
                                "observer_role_id": normalized_role,
                                "subject_entity_id": record.entity_ids[0],
                                "evidence_ids": [event_id],
                                "scope_kind": record.scope_kind.value,
                            },
                        )
                        recovered["belief"] += int(inserted)
            tx.execute(
                """INSERT INTO service_checkpoints VALUES(?,?,?)
                   ON CONFLICT(checkpoint_id) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (checkpoint_id, current, current),
            )
            if any(recovered.values()):
                self._audit_tx(tx, "extraction_jobs_recovered", "service", recovered)
        return recovered

    def claim_extraction_job(self, *, kind: str, role_id: str, lease_seconds: int = 300, now: str | None = None) -> dict[str, Any] | None:
        if kind not in {"memory", "belief"}:
            raise ValueError("invalid extraction job kind")
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        current = _normalize_store_timestamp(now or utc_now())
        normalized_role = _normalize_context_id(role_id, "role_id")
        owner_path = "$.role_id" if kind == "memory" else "$.observer_role_id"
        stale_before = (datetime.fromisoformat(current.replace("Z", "+00:00")) - timedelta(seconds=lease_seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.transaction() as tx:
            row = tx.execute(
                """SELECT * FROM extraction_jobs WHERE kind=?
                   AND json_extract(request_json,?)=? AND (
                     (status='pending' AND available_at<=?) OR
                     (status='running' AND locked_at IS NOT NULL AND locked_at<=?)
                   ) ORDER BY available_at,created_at,job_id LIMIT 1""",
                (kind, owner_path, normalized_role, current, stale_before),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            tx.execute(
                "UPDATE extraction_jobs SET status='running',attempts=?,locked_at=?,updated_at=? WHERE job_id=?",
                (attempts, current, current, row["job_id"]),
            )
            self._audit_tx(tx, "extraction_job_claimed", row["job_id"], {"kind": kind, "attempts": attempts})
            result = dict(row)
            result.update(status="running", attempts=attempts, locked_at=current, updated_at=current)
            result["request"] = json.loads(result.pop("request_json"))
            return result

    def finish_extraction_job(
        self,
        job_id: str,
        *,
        success: bool,
        error: str | None = None,
        max_attempts: int = 5,
        retry_delay_seconds: int = 30,
    ) -> str:
        if type(max_attempts) is not int or max_attempts < 1 or type(retry_delay_seconds) is not int or retry_delay_seconds < 0:
            raise ValueError("invalid extraction retry policy")
        now = utc_now()
        with self.transaction() as tx:
            row = tx.execute("SELECT attempts FROM extraction_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if success:
                status = "done"
                available_at = now
                completed_at = now
            elif int(row[0]) < max_attempts:
                status = "pending"
                available_at = (datetime.now(timezone.utc) + timedelta(seconds=retry_delay_seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")
                completed_at = None
            else:
                status = "failed"
                available_at = now
                completed_at = now
            tx.execute(
                "UPDATE extraction_jobs SET status=?,available_at=?,locked_at=NULL,last_error=?,updated_at=?,completed_at=? WHERE job_id=?",
                (status, available_at, error, now, completed_at, job_id),
            )
            self._audit_tx(tx, "extraction_job_finished", job_id, {"status": status, "error": error or ""})
            return status

    def extraction_job_count(self, *, kind: str, status: str = "pending") -> int:
        if kind not in {"memory", "belief"} or status not in {"pending", "running", "done", "failed"}:
            raise ValueError("invalid extraction job filter")
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT COUNT(*) FROM extraction_jobs WHERE kind=? AND status=?", (kind, status)).fetchone()
        return int(row[0])

    def list_extraction_jobs(self, *, kind: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if kind is not None and kind not in {"memory", "belief"}:
            raise ValueError("invalid extraction job kind")
        if status is not None and status not in {"pending", "running", "done", "failed"}:
            raise ValueError("invalid extraction job status")
        clauses: list[str] = []
        args: list[Any] = []
        if kind is not None:
            clauses.append("kind=?")
            args.append(kind)
        if status is not None:
            clauses.append("status=?")
            args.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute(f"SELECT * FROM extraction_jobs{where} ORDER BY created_at,job_id LIMIT ?", (*args, limit)).fetchall()
        result = [dict(row) for row in rows]
        for item in result:
            item["request"] = json.loads(item.pop("request_json"))
        return result

    def evidence_matches(self, evidence_id: str, *, scope_id: str, entity_id: str, role_id: str) -> bool:
        """Return whether evidence belongs to the requested scope and entity."""
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                """SELECT 1 FROM memories m
                   LEFT JOIN events e ON e.memory_id=m.memory_id
                   JOIN memory_entities me ON me.memory_id=m.memory_id
                   WHERE (m.memory_id=? OR e.event_id=? OR e.idempotency_key=?)
                     AND m.scope_id=? AND m.role_id=? AND me.entity_id=?
                   LIMIT 1""",
                (evidence_id, evidence_id, evidence_id, scope_id,
                 _normalize_context_id(role_id, "role_id"), entity_id),
            ).fetchone()
        return row is not None

    def save_fact(self, fact: FactRecord) -> None:
        with self.transaction() as tx:
            self._save_fact_tx(tx, fact)

    def save_memory_with_fact(self, record: MemoryRecord, fact: FactRecord) -> str:
        if record.memory_id != fact.memory_id or record.layer is not MemoryLayer.SEMANTIC:
            raise ValueError("fact must belong to its semantic memory")
        with self.transaction() as tx:
            self._put_tx(tx, record)
            self._save_fact_tx(tx, fact)
        return record.memory_id

    def save_event_with_fact(
        self,
        record: MemoryRecord,
        fact: FactRecord,
        *,
        event_id: str,
        idempotency_key: str,
        content_hash: str,
        occurred_at: str,
        payload: Mapping[str, Any],
    ) -> str:
        if record.memory_id != fact.memory_id or record.layer is not MemoryLayer.SEMANTIC:
            raise ValueError("fact must belong to its semantic memory")
        role_id = _normalize_context_id(record.role_id or self.default_role_id, "role_id")
        with self.transaction() as tx:
            existing = tx.execute(
                """SELECT e.memory_id,e.content_hash,e.scope_id FROM events e
                   JOIN memories m ON m.memory_id=e.memory_id
                   WHERE e.idempotency_key=? AND e.scope_id=? AND m.role_id=?""",
                (idempotency_key, record.scope_id, role_id),
            ).fetchone()
            if existing:
                if existing[1] != content_hash or existing[2] != record.scope_id:
                    raise ValueError("idempotency key was reused with different event identity")
                existing_id = str(existing[0])
                encoded_object = json.dumps(
                    fact.object_value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                )
                stored_fact = tx.execute(
                    "SELECT subject,predicate,object_json,valid_from FROM facts WHERE memory_id=? LIMIT 1",
                    (existing_id,),
                ).fetchone()
                if stored_fact is not None:
                    if (stored_fact[0], stored_fact[1], stored_fact[2], stored_fact[3]) != (
                        fact.subject, fact.predicate, encoded_object, fact.valid_from
                    ):
                        raise ValueError("idempotency key was reused with different fact identity")
                else:
                    self._save_fact_tx(tx, replace(fact, fact_id=f"fact_{existing_id}", memory_id=existing_id))
                return existing_id
            if tx.execute("SELECT 1 FROM events WHERE idempotency_key=?", (idempotency_key,)).fetchone():
                raise ValueError("idempotency key belongs to another role or scope")
            self._put_tx(tx, record)
            tx.execute(
                "INSERT INTO events VALUES(?,?,?,?,?,?,?)",
                (event_id, idempotency_key, record.scope_id, content_hash, record.memory_id, occurred_at,
                 json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)),
            )
            self._save_fact_tx(tx, fact)
            self._audit_tx(tx, "event_commit", event_id, {"memory_id": record.memory_id, "scope_id": record.scope_id})
        return record.memory_id

    def _save_fact_tx(self, tx: sqlite3.Connection, fact: FactRecord) -> None:
        memory = tx.execute(
            "SELECT layer FROM memories WHERE memory_id=?",
            (fact.memory_id,),
        ).fetchone()
        if memory is None:
            raise ValueError("fact memory does not exist")
        if memory[0] != MemoryLayer.SEMANTIC.value:
            raise ValueError("facts can only be attached to semantic memories")
        tx.execute(
            "INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(fact_id) DO UPDATE SET valid_to=excluded.valid_to, confidence=excluded.confidence, provenance_json=excluded.provenance_json",
            (fact.fact_id, fact.memory_id, fact.subject, fact.predicate, json.dumps(fact.object_value, ensure_ascii=False, sort_keys=True, allow_nan=False), fact.valid_from, fact.valid_to, fact.confidence, json.dumps(dict(fact.provenance), ensure_ascii=False, sort_keys=True)),
        )
        self._audit_tx(tx, "fact_upsert", fact.fact_id, {"memory_id": fact.memory_id, "subject": fact.subject, "predicate": fact.predicate})

    def merge_same_object_fact(self, *, scope_id: str, role_id: str | None, entity_ids: Sequence[str],
                               object_value: Any, predicate: str | None, provenance: Mapping[str, Any] | None,
                               confidence: float) -> str | None:
        """Desktop K55: when this person already has a valid fact with this object, add the
        source to it (higher confidence wins) and return its memory id; else None."""
        with self.transaction() as tx:
            row = same_object_fact_tx(tx, scope_id=scope_id, role_id=role_id, entity_ids=entity_ids,
                                      object_value=object_value, predicate=predicate)
            if row is None:
                return None
            merge_source_tx(tx, row, provenance=dict(provenance or {}), confidence=confidence, reason="extraction")
            return str(row["memory_id"])

    def list_facts(self, *, memory_id: str | None = None, subject: str | None = None, include_invalidated: bool = False) -> list[FactRecord]:
        conn = self._ensure_open()
        clauses: list[str] = []
        args: list[Any] = []
        if memory_id is not None:
            clauses.append("memory_id=?")
            args.append(memory_id)
        if subject is not None:
            clauses.append("subject=?")
            args.append(subject)
        if not include_invalidated:
            clauses.append("valid_to IS NULL")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            rows = conn.execute(f"SELECT * FROM facts{where} ORDER BY valid_from DESC, fact_id DESC", args).fetchall()
        return [FactRecord(fact_id=row["fact_id"], memory_id=row["memory_id"], subject=row["subject"], predicate=row["predicate"], object_value=json.loads(row["object_json"]), valid_from=row["valid_from"], valid_to=row["valid_to"], confidence=row["confidence"], provenance=json.loads(row["provenance_json"])) for row in rows]

    def list_visible_facts(
        self,
        *,
        scope_id: str,
        role_id: str,
        entity_id: str,
        include_invalidated: bool = False,
    ) -> list[FactRecord]:
        """Read facts through the same exact owner boundary as their semantic memories."""
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        normalized_role = _normalize_context_id(role_id, "role_id")
        normalized_entity = _normalize_context_id(entity_id, "entity_id")
        clauses = [
            "m.scope_id=?", "m.role_id=?", "me.entity_id=?", "m.layer='semantic'",
            "m.lifecycle!='tombstoned'", "m.invalid_at IS NULL",
            "(m.expires_at IS NULL OR m.expires_at>?)",
            "NOT EXISTS (SELECT 1 FROM memory_retention r "
            "WHERE r.memory_id=m.memory_id AND r.dormant_at IS NOT NULL)",
        ]
        args: list[Any] = [normalized_scope, normalized_role, normalized_entity, utc_now()]
        if not include_invalidated:
            clauses.append("f.valid_to IS NULL")
        with self._lock:
            rows = self._ensure_open().execute(
                """SELECT f.* FROM facts f
                   JOIN memories m ON m.memory_id=f.memory_id
                   JOIN memory_entities me ON me.memory_id=m.memory_id
                   WHERE """ + " AND ".join(clauses)
                + " ORDER BY f.valid_from DESC,f.fact_id DESC",
                args,
            ).fetchall()
        return [
            FactRecord(
                fact_id=row["fact_id"], memory_id=row["memory_id"], subject=row["subject"],
                predicate=row["predicate"], object_value=json.loads(row["object_json"]),
                valid_from=row["valid_from"], valid_to=row["valid_to"],
                confidence=row["confidence"], provenance=json.loads(row["provenance_json"]),
            )
            for row in rows
        ]

    def has_visible_facts_for_other_role(
        self, *, scope_id: str, role_id: str, entity_id: str,
    ) -> bool:
        """Check sibling ownership without returning any fact payload."""
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        normalized_role = _normalize_context_id(role_id, "role_id")
        normalized_entity = _normalize_context_id(entity_id, "entity_id")
        with self._lock:
            row = self._ensure_open().execute(
                """SELECT 1 FROM facts f
                   JOIN memories m ON m.memory_id=f.memory_id
                   JOIN memory_entities me ON me.memory_id=m.memory_id
                   WHERE m.scope_id=? AND m.role_id!=? AND me.entity_id=?
                     AND m.layer='semantic' AND m.lifecycle!='tombstoned'
                     AND m.invalid_at IS NULL AND (m.expires_at IS NULL OR m.expires_at>?)
                     AND f.valid_to IS NULL
                     AND NOT EXISTS (SELECT 1 FROM memory_retention r
                                     WHERE r.memory_id=m.memory_id AND r.dormant_at IS NOT NULL)
                   LIMIT 1""",
                (normalized_scope, normalized_role, normalized_entity, utc_now()),
            ).fetchone()
        return row is not None

    def save_relationship_evidence(self, evidence: RelationshipEvidence) -> bool:
        with self.transaction() as tx:
            self._register_role_scope_tx(
                tx, role_id=evidence.observer_role_id, scope_id=evidence.scope_id,
            )
            existing = tx.execute("SELECT signal_id FROM relationship_evidence WHERE signal_id=?", (evidence.signal_id,)).fetchone()
            if existing:
                return False
            tx.execute(
                "INSERT INTO relationship_evidence VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (evidence.evidence_id, evidence.signal_id, evidence.scope_id, evidence.observer_role_id, evidence.subject_entity_id, evidence.valence, evidence.importance, evidence.occurred_at, json.dumps(list(evidence.source_event_ids)), json.dumps(list(evidence.source_memory_ids)), json.dumps(dict(evidence.appraisal), ensure_ascii=False, sort_keys=True)),
            )
            self._audit_tx(tx, "relationship_evidence", evidence.evidence_id, {"signal_id": evidence.signal_id})
            return True

    def relationship_evidence_hints(self, *, scope_id: str, observer_role_id: str, subject_entity_id: str,
                                    signal_prefix: str) -> list[dict[str, float]]:
        """Dimension hints of the evidence whose signal id starts with ``signal_prefix``."""
        conn = self._ensure_open()
        pattern = signal_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._lock:
            rows = conn.execute(
                "SELECT appraisal_json FROM relationship_evidence WHERE scope_id=? AND observer_role_id=? "
                "AND subject_entity_id=? AND signal_id LIKE ? ESCAPE '\\'",
                (scope_id, observer_role_id, subject_entity_id, pattern)).fetchall()
        hints = []
        for row in rows:
            try:
                value = json.loads(row[0]).get("dimension_hints") or {}
            except (TypeError, ValueError, AttributeError):
                continue
            hints.append({key: float(item) for key, item in value.items() if isinstance(item, (int, float))})
        return hints

    def list_relationship_evidence(self, *, scope_id: str | None = None, observer_role_id: str | None = None, subject_entity_id: str | None = None) -> list[RelationshipEvidence]:
        conn = self._ensure_open()
        clauses: list[str] = []
        args: list[Any] = []
        for name, value in (("scope_id", scope_id), ("observer_role_id", observer_role_id), ("subject_entity_id", subject_entity_id)):
            if value is not None:
                clauses.append(f"{name}=?")
                args.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            rows = conn.execute(f"SELECT * FROM relationship_evidence{where} ORDER BY occurred_at ASC, evidence_id ASC", args).fetchall()
        return [RelationshipEvidence(evidence_id=row["evidence_id"], signal_id=row["signal_id"], scope_id=row["scope_id"], observer_role_id=row["observer_role_id"], subject_entity_id=row["subject_entity_id"], valence=row["valence"], importance=row["importance"], occurred_at=row["occurred_at"], source_event_ids=tuple(json.loads(row["source_event_ids_json"])), source_memory_ids=tuple(json.loads(row["source_memory_ids_json"])), appraisal=json.loads(row["appraisal_json"])) for row in rows]

    def emotion_event(self, *, scope_id: str, role_id: str, subject_entity_id: str, event_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT appraisal_json, previous_json, current_json FROM emotion_events WHERE scope_id=? AND role_id=? AND subject_entity_id=? AND event_id=?", (scope_id, role_id, subject_entity_id, event_id)).fetchone()
        return (json.loads(row[0]), json.loads(row[1]), json.loads(row[2])) if row else None

    def list_emotion_events(self, *, scope_id: str, role_id: str, subject_entity_id: str) -> list[dict[str, Any]]:
        """Return the persisted affect ledger through a public read boundary."""
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute(
                "SELECT event_id, appraisal_json, previous_json, current_json, occurred_at "
                "FROM emotion_events WHERE scope_id=? AND role_id=? AND subject_entity_id=? ORDER BY occurred_at ASC, rowid ASC",
                (scope_id, role_id, subject_entity_id),
            ).fetchall()
        return [
            {
                "event_id": row[0],
                "appraisal": json.loads(row[1]),
                "previous": json.loads(row[2]),
                "current": json.loads(row[3]),
                "occurred_at": row[4],
            }
            for row in rows
        ]

    def save_emotion_event(self, *, scope_id: str, role_id: str, subject_entity_id: str, event_id: str, appraisal: Mapping[str, Any], previous: Mapping[str, Any], current: Mapping[str, Any], occurred_at: str) -> bool:
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            existing = tx.execute("SELECT 1 FROM emotion_events WHERE scope_id=? AND role_id=? AND subject_entity_id=? AND event_id=?", (scope_id, role_id, subject_entity_id, event_id)).fetchone()
            if existing:
                return False
            tx.execute("INSERT INTO emotion_events VALUES(?,?,?,?,?,?,?,?)", (scope_id, role_id, subject_entity_id, event_id, json.dumps(dict(appraisal), ensure_ascii=False, sort_keys=True), json.dumps(dict(previous), ensure_ascii=False, sort_keys=True), json.dumps(dict(current), ensure_ascii=False, sort_keys=True), occurred_at))
            return True

    def commit_emotion_transition(
        self,
        *,
        scope_id: str,
        role_id: str,
        subject_entity_id: str,
        event_id: str,
        appraisal: Mapping[str, Any],
        previous: Mapping[str, Any],
        current: Mapping[str, Any],
        occurred_at: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool]:
        """Atomically persist state and its ledger entry.

        The returned boolean is false when another writer already committed
        the same event. In that case the returned payload is the canonical
        persisted transition.
        """
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            existing = tx.execute(
                "SELECT appraisal_json, previous_json, current_json FROM emotion_events WHERE scope_id=? AND role_id=? AND subject_entity_id=? AND event_id=?",
                (scope_id, role_id, subject_entity_id, event_id),
            ).fetchone()
            if existing:
                stored_appraisal = json.loads(existing[0])
                if stored_appraisal != dict(appraisal):
                    raise ValueError("emotion event id was reused with different appraisal")
                return json.loads(existing[0]), json.loads(existing[1]), json.loads(existing[2]), False
            tx.execute(
                "INSERT INTO emotion_states VALUES(?,?,?,?,?) ON CONFLICT(scope_id,role_id,subject_entity_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (scope_id, role_id, subject_entity_id, json.dumps(dict(current), ensure_ascii=False, sort_keys=True), str(current["updated_at"])),
            )
            tx.execute(
                "INSERT INTO emotion_events VALUES(?,?,?,?,?,?,?,?)",
                (scope_id, role_id, subject_entity_id, event_id, json.dumps(dict(appraisal), ensure_ascii=False, sort_keys=True), json.dumps(dict(previous), ensure_ascii=False, sort_keys=True), json.dumps(dict(current), ensure_ascii=False, sort_keys=True), occurred_at),
            )
            self._audit_tx(tx, "emotion_transition", event_id, {"scope_id": scope_id, "role_id": role_id, "subject_entity_id": subject_entity_id, "version": current.get("version")})
            return dict(appraisal), dict(previous), dict(current), True

    def find_duplicate(
        self,
        *,
        scope_id: str,
        layer: MemoryLayer,
        content: str,
        entity_ids: Sequence[str],
        role_id: str | None = None,
    ) -> MemoryRecord | None:
        wanted = set(entity_ids)
        candidates = self.list(scope_id=scope_id, role_id=role_id)
        for record in candidates:
            if record.layer is layer and record.content == content and wanted.intersection(record.entity_ids):
                return record
        return None

    def enqueue_consolidation(self, memory_id: str, *, available_at: str | None = None) -> bool:
        """Persist a consolidation job for an existing hot event memory."""
        record = self.get(memory_id)
        if record is None:
            raise KeyError(memory_id)
        with self.transaction() as tx:
            inserted = self._enqueue_consolidation_tx(tx, record, available_at=available_at)
        return inserted

    def _enqueue_consolidation_tx(self, tx: sqlite3.Connection, record: MemoryRecord, *, available_at: str | None = None) -> bool:
        if record.layer is not MemoryLayer.EVENT or record.tier is not MemoryTier.HOT or record.lifecycle is not Lifecycle.ACTIVE:
            return False
        now = utc_now()
        job_id = f"consolidation:{record.memory_id}"
        cursor = tx.execute(
            """INSERT OR IGNORE INTO consolidation_jobs(
                job_id,memory_id,scope_id,status,attempts,available_at,locked_at,last_error,
                created_at,updated_at,completed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, record.memory_id, record.scope_id, "pending", 0, available_at or record.created_at, None, None, now, now, None),
        )
        if cursor.rowcount:
            self._audit_tx(tx, "consolidation_job_enqueued", record.memory_id, {"job_id": job_id})
            return True
        return False

    def enqueue_missing_consolidation_jobs(self, *, scope_id: str | None = None, max_items: int = 100) -> int:
        if type(max_items) is not int or not 1 <= max_items <= 1_000:
            raise ValueError("max_items must be between 1 and 1000")
        records = self.list(scope_id=scope_id, include_expired=True)
        queued = 0
        for record in records:
            if (record.layer is MemoryLayer.EVENT and record.tier is MemoryTier.HOT and record.lifecycle is Lifecycle.ACTIVE
                    and not record.metadata.get("consolidation_excluded")):
                queued += int(self.enqueue_consolidation(record.memory_id))
                if queued >= max_items:
                    break
        return queued

    def claim_consolidation_jobs(
        self,
        *,
        limit: int = 20,
        now: str | None = None,
        lease_seconds: int = 300,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        current = _normalize_store_timestamp(now or utc_now())
        stale_before = _shift_timestamp(current, -lease_seconds)
        claimed: list[dict[str, Any]] = []
        with self.transaction() as tx:
            tx.execute(
                "UPDATE consolidation_jobs SET status='pending', locked_at=NULL, updated_at=? WHERE status='running' AND locked_at IS NOT NULL AND locked_at < ?",
                (current, stale_before),
            )
            rows = tx.execute(
                "SELECT * FROM consolidation_jobs WHERE status='pending' AND available_at <= ? ORDER BY available_at, created_at, job_id LIMIT ?",
                (current, limit),
            ).fetchall()
            for row in rows:
                tx.execute(
                    "UPDATE consolidation_jobs SET status='running', attempts=attempts+1, locked_at=?, updated_at=? WHERE job_id=? AND status='pending'",
                    (current, current, row["job_id"]),
                )
                claimed.append({**dict(row), "status": "running", "attempts": int(row["attempts"]) + 1, "locked_at": current, "updated_at": current})
                self._audit_tx(tx, "consolidation_job_claimed", row["job_id"], {"memory_id": row["memory_id"], "attempts": int(row["attempts"]) + 1})
        return claimed

    def defer_consolidation_job(self, job_id: str, *, available_at: str, error: str | None = None) -> None:
        timestamp = _normalize_store_timestamp(available_at)
        with self.transaction() as tx:
            tx.execute(
                "UPDATE consolidation_jobs SET status='pending', available_at=?, locked_at=NULL, last_error=?, updated_at=? WHERE job_id=?",
                (timestamp, error, utc_now(), job_id),
            )
            self._audit_tx(tx, "consolidation_job_deferred", job_id, {"available_at": timestamp, "error": error or ""})

    def finish_consolidation_job(self, job_id: str, *, success: bool, error: str | None = None) -> None:
        status = "done" if success else "failed"
        now = utc_now()
        with self.transaction() as tx:
            tx.execute(
                "UPDATE consolidation_jobs SET status=?, locked_at=NULL, last_error=?, updated_at=?, completed_at=? WHERE job_id=?",
                (status, error, now, now, job_id),
            )
            self._audit_tx(tx, "consolidation_job_finished", job_id, {"status": status, "error": error or ""})

    def list_consolidation_jobs(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        conn = self._ensure_open()
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            if status not in {"pending", "running", "done", "failed"}:
                raise ValueError("invalid consolidation job status")
            clauses.append("status=?")
            args.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            rows = conn.execute(f"SELECT * FROM consolidation_jobs{where} ORDER BY created_at, job_id LIMIT ?", (*args, limit)).fetchall()
        return [dict(row) for row in rows]

    def find_derived_memory(self, *, origin_memory_id: str, layer: MemoryLayer) -> MemoryRecord | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                "SELECT * FROM memories WHERE origin_memory_id=? AND layer=? AND lifecycle != ? ORDER BY created_at, memory_id LIMIT 1",
                (origin_memory_id, layer.value, Lifecycle.TOMBSTONED.value),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list_narrative_backfill(self, *, role_id: str | None = None, limit: int = 2,
                                max_attempts: int = 3) -> list[MemoryRecord]:
        """Desktop K37: oldest episodes still without a generated micro-story.

        Episodes from before the feature (no narrative fields) and the ones whose story
        failed (timeout, provider error, …) qualify until ``max_attempts`` backfill tries.
        Desktop K44: the oldest batch too (``source='consolidation'``, still ``active``, often
        without any consolidation metadata); their story is written from their own text.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        clauses = [
            *_BACKFILL_EPISODES,
            "COALESCE(json_extract(m.metadata_json,'$.consolidation.narrative_status'),'')<>'generated'",
            "COALESCE(json_extract(m.metadata_json,'$.consolidation.narrative_backfill_attempts'),0)<?",
        ]
        args: list[Any] = [max_attempts]
        if role_id is not None:
            clauses.append("m.role_id=?")
            args.append(_normalize_context_id(role_id, "role_id"))
        with self._lock:
            rows = self._ensure_open().execute(
                "SELECT m.* FROM memories m WHERE " + " AND ".join(clauses) + " ORDER BY m.created_at,m.memory_id LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def narrative_status_counts(self, *, role_id: str | None = None, max_attempts: int = 3) -> dict[str, int]:
        """Desktop K44: how many episodes have a micro-story, are waiting for one, or ran out of tries.

        Only the episodes the backfill looks at count. ``failed`` means no story and
        ``max_attempts`` backfill tries used; everything else without a story is ``pending``."""
        clauses = list(_BACKFILL_EPISODES)
        args: list[Any] = []
        if role_id is not None:
            clauses.append("m.role_id=?")
            args.append(_normalize_context_id(role_id, "role_id"))
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT "
                "SUM(CASE WHEN json_extract(m.metadata_json,'$.consolidation.narrative_status')='generated' THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN COALESCE(json_extract(m.metadata_json,'$.consolidation.narrative_status'),'')<>'generated' "
                "AND COALESCE(json_extract(m.metadata_json,'$.consolidation.narrative_backfill_attempts'),0)>=? THEN 1 ELSE 0 END),"
                "COUNT(*) FROM memories m WHERE " + " AND ".join(clauses),
                (max_attempts, *args),
            ).fetchone()
        generated, failed, total = (int(value or 0) for value in row)
        return {"pending": total - generated - failed, "generated": generated, "failed": failed}

    def narrative_backfilled_since(self, *, since: str, role_id: str | None = None) -> int:
        """Desktop K47: micro-stories the backfill wrote at or after ``since`` (UTC ISO, ``Z``)."""
        clauses = [*_BACKFILL_EPISODES,
                   "json_extract(m.metadata_json,'$.consolidation.narrative_status')='generated'",
                   "json_extract(m.metadata_json,'$.consolidation.narrative_backfilled_at')>=?"]
        args: list[Any] = [str(since)]
        if role_id is not None:
            clauses.append("m.role_id=?")
            args.append(_normalize_context_id(role_id, "role_id"))
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT COUNT(*) FROM memories m WHERE " + " AND ".join(clauses), args).fetchone()
        return int(row[0] or 0)

    def set_episode_narrative(self, memory_id: str, values: Mapping[str, Any]) -> bool:
        """Desktop K37: merge backfill results into ``metadata.consolidation``; never over a generated story."""
        with self.transaction() as tx:
            row = tx.execute("SELECT metadata_json FROM memories WHERE memory_id=? AND layer=?",
                             (memory_id, MemoryLayer.EPISODIC.value)).fetchone()
            if row is None:
                return False
            try:
                metadata = json.loads(row[0] or "{}")
            except ValueError:
                return False
            if not isinstance(metadata, dict):
                return False
            consolidation = metadata.get("consolidation")
            if consolidation is None:
                # Desktop K44: the oldest episodes have no consolidation metadata at all.
                consolidation = metadata["consolidation"] = {}
            if not isinstance(consolidation, dict) or consolidation.get("narrative_status") == "generated":
                return False
            consolidation.update(values)
            if consolidation.get("narrative_status") == "generated":
                consolidation.pop("narrative_reason", None)
            tx.execute("UPDATE memories SET metadata_json=? WHERE memory_id=?",
                       (json.dumps(metadata, ensure_ascii=False), memory_id))
        return True

    def find_consolidation_for_source(self, source_memory_id: str) -> MemoryRecord | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                "SELECT m.* FROM consolidation_sources s JOIN memories m ON m.memory_id=s.summary_memory_id WHERE s.source_memory_id=? AND m.lifecycle != ?",
                (source_memory_id, Lifecycle.TOMBSTONED.value),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list_consolidation_candidates(
        self,
        *,
        scope_id: str,
        role_id: str,
        entity_ids: Sequence[str],
        created_after: str,
        created_before: str,
        limit: int,
    ) -> list[MemoryRecord]:
        """Return unprocessed hot events in an explicit consolidation window."""
        if not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        clauses = [
            "m.scope_id=?", "m.role_id=?", "m.layer=?", "m.tier=?", "m.lifecycle=?",
            "m.created_at>=?", "m.created_at<=?",
            "NOT EXISTS (SELECT 1 FROM consolidation_sources s WHERE s.source_memory_id=m.memory_id)",
            # Desktop K37: retired duplicate turn events never join an episode.
            "json_extract(m.metadata_json,'$.consolidation_excluded') IS NULL",
        ]
        args: list[Any] = [scope_id, _normalize_context_id(role_id, "role_id"), MemoryLayer.EVENT.value,
                           MemoryTier.HOT.value, Lifecycle.ACTIVE.value, created_after, created_before]
        if entity_ids:
            placeholders = ",".join("?" for _ in entity_ids)
            clauses.append("(SELECT COUNT(*) FROM memory_entities e WHERE e.memory_id=m.memory_id AND e.entity_id IN (" + placeholders + "))=?")
            args.extend(entity_ids)
            args.append(len(set(entity_ids)))
            clauses.append("NOT EXISTS (SELECT 1 FROM memory_entities e WHERE e.memory_id=m.memory_id AND e.entity_id NOT IN (" + placeholders + "))")
            args.extend(entity_ids)
        else:
            clauses.append("NOT EXISTS (SELECT 1 FROM memory_entities e WHERE e.memory_id=m.memory_id)")
        with self._lock:
            rows = self._ensure_open().execute(
                "SELECT m.* FROM memories m WHERE " + " AND ".join(clauses) + " ORDER BY m.created_at,m.memory_id LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def save_consolidation_cluster(
        self,
        sources: Sequence[MemoryRecord],
        summary: MemoryRecord,
        *,
        job_id: str,
        expected_sources: Sequence[MemoryRecord] | None = None,
    ) -> str:
        """Atomically persist an episode and its complete source membership."""
        if not sources:
            raise ValueError("consolidation cluster must contain source memories")
        source_ids = tuple(dict.fromkeys(source.memory_id for source in sources))
        if len(source_ids) != len(sources):
            raise ValueError("consolidation cluster contains duplicate sources")
        if any(source.scope_id != summary.scope_id for source in sources):
            raise ValueError("consolidation cluster cannot cross scopes")
        if summary.role_id is None or any(source.role_id != summary.role_id for source in sources):
            raise ValueError("consolidation cluster cannot cross roles")
        expected_by_id = {source.memory_id: source for source in expected_sources or ()}
        if expected_sources is not None and set(expected_by_id) != set(source_ids):
            raise ValueError("expected consolidation sources must match source memories")
        timestamp = utc_now()
        with self.transaction() as tx:
            placeholders = ",".join("?" for _ in source_ids)
            existing = tx.execute(
                f"SELECT DISTINCT summary_memory_id FROM consolidation_sources WHERE source_memory_id IN ({placeholders})",
                source_ids,
            ).fetchall()
            existing_ids = {str(row[0]) for row in existing}
            if len(existing_ids) > 1:
                raise RuntimeError("consolidation_sources_already_split")
            if existing_ids:
                existing_summary_id = next(iter(existing_ids))
                linked_count = tx.execute(
                    f"SELECT COUNT(*) FROM consolidation_sources WHERE summary_memory_id=? AND source_memory_id IN ({placeholders})",
                    (existing_summary_id, *source_ids),
                ).fetchone()[0]
                if int(linked_count) != len(source_ids):
                    raise RuntimeError("consolidation_cluster_changed_retry")
                return existing_summary_id
            if expected_sources is not None:
                current_rows = tx.execute(
                    f"SELECT * FROM memories WHERE memory_id IN ({placeholders})",
                    source_ids,
                ).fetchall()
                if len(current_rows) != len(source_ids):
                    raise RuntimeError("consolidation_cluster_changed_retry")
                for row in current_rows:
                    current = self._row_to_record(row)
                    if current != expected_by_id[current.memory_id]:
                        raise RuntimeError("consolidation_cluster_changed_retry")
            self._put_tx(tx, summary)
            for source in sources:
                self._put_tx(tx, source)
                tx.execute(
                    "INSERT INTO consolidation_sources VALUES(?,?,?,?) ON CONFLICT(source_memory_id) DO NOTHING",
                    (source.memory_id, summary.memory_id, job_id, timestamp),
                )
            self._audit_tx(tx, "memory_cluster_consolidated", summary.memory_id, {"job_id": job_id, "source_memory_ids": list(source_ids), "source_count": len(source_ids)})
        return summary.memory_id

    def save_consolidation(self, source: MemoryRecord, summary: MemoryRecord, *, job_id: str) -> None:
        """Atomically persist the derived summary and mark its source event."""
        with self.transaction() as tx:
            self._put_tx(tx, summary)
            self._put_tx(tx, source)
            self._audit_tx(tx, "memory_consolidated", source.memory_id, {"job_id": job_id, "summary_memory_id": summary.memory_id})

    def invalidate(self, memory_id: str, *, invalid_at: str | None = None, reason: str = "superseded") -> bool:
        record = self.get(memory_id)
        if record is None:
            return False
        updated = replace(record, invalid_at=invalid_at or utc_now(), updated_at=utc_now(), metadata={**record.metadata, "invalid_reason": reason})
        self.put(updated)
        self.audit("memory_invalidate", memory_id, {"reason": reason, "invalid_at": updated.invalid_at})
        return True

    def tombstone(self, memory_id: str, *, reason: str, actor: str = "user") -> bool:
        record = self.get(memory_id)
        if record is None:
            return False
        updated = replace(record, lifecycle=Lifecycle.TOMBSTONED, updated_at=utc_now(), metadata={**record.metadata, "tombstone_reason": reason})
        self.put(updated)
        self.audit("memory_tombstone", memory_id, {"reason": reason, "actor": actor})
        return True

    def save_belief(self, state: BeliefState, *, scope_id: str, projection_id: str | None = None) -> bool:
        with self.transaction() as tx:
            self._register_role_scope_tx(
                tx, role_id=state.observer_role_id, scope_id=scope_id,
            )
            if projection_id is not None:
                exists = tx.execute("SELECT 1 FROM belief_projection_events WHERE projection_id=?", (projection_id,)).fetchone()
                if exists:
                    return False
            tx.execute(
                "INSERT INTO beliefs VALUES(?,?,?,?,?) ON CONFLICT(scope_id,observer_role_id,subject_entity_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (scope_id, state.observer_role_id, state.subject_entity_id, json.dumps(state.to_dict(), ensure_ascii=False, sort_keys=True, allow_nan=False), state.updated_at),
            )
            if projection_id is not None:
                tx.execute(
                    "INSERT INTO belief_projection_events VALUES(?,?,?,?,?)",
                    (projection_id, scope_id, state.observer_role_id, state.subject_entity_id, utc_now()),
                )
            self._audit_tx(tx, "belief_update", f"{scope_id}:{state.observer_role_id}:{state.subject_entity_id}", {})
            return True

    def get_belief(self, *, scope_id: str, observer_role_id: str, subject_entity_id: str) -> BeliefState | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT state_json FROM beliefs WHERE scope_id=? AND observer_role_id=? AND subject_entity_id=?", (scope_id, observer_role_id, subject_entity_id)).fetchone()
        return BeliefState(**json.loads(row[0])) if row else None

    def list_beliefs(self, *, scope_id: str, observer_role_id: str) -> list[BeliefState]:
        normalized_scope = _normalize_context_id(scope_id, "scope_id")
        normalized_role = _normalize_context_id(observer_role_id, "observer_role_id")
        with self._lock:
            rows = self._ensure_open().execute(
                """SELECT state_json FROM beliefs
                   WHERE scope_id=? AND observer_role_id=?
                   ORDER BY updated_at DESC,subject_entity_id ASC""",
                (normalized_scope, normalized_role),
            ).fetchall()
        return [BeliefState(**json.loads(row[0])) for row in rows]

    def save_relationship(self, state: RelationshipState, *, scope_id: str) -> None:
        with self.transaction() as tx:
            self._register_role_scope_tx(
                tx, role_id=state.observer_role_id, scope_id=scope_id,
            )
            tx.execute(
                "INSERT INTO relationships VALUES(?,?,?,?,?) ON CONFLICT(scope_id,observer_role_id,subject_entity_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (scope_id, state.observer_role_id, state.subject_entity_id, json.dumps(state.to_dict(), ensure_ascii=False, sort_keys=True), state.updated_at),
            )
            self._audit_tx(tx, "relationship_projection", f"{scope_id}:{state.observer_role_id}:{state.subject_entity_id}", {"parameter_version": state.parameter_version})

    def get_relationship(self, *, scope_id: str, observer_role_id: str, subject_entity_id: str) -> RelationshipState | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT state_json FROM relationships WHERE scope_id=? AND observer_role_id=? AND subject_entity_id=?", (scope_id, observer_role_id, subject_entity_id)).fetchone()
        return RelationshipState(**json.loads(row[0])) if row else None

    def list_relationship_rows(self, *, scope_id: str, observer_role_id: str) -> list[dict[str, Any]]:
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute("SELECT scope_id, observer_role_id, subject_entity_id, state_json, updated_at FROM relationships WHERE scope_id=? AND observer_role_id=?", (scope_id, observer_role_id)).fetchall()
        return [{"scope_id": row[0], "observer_role_id": row[1], "subject_entity_id": row[2], "state": json.loads(row[3]), "updated_at": row[4]} for row in rows]

    def get_latest_tier_transition(self, *, scope_id: str, role_id: str, subject_entity_id: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                "SELECT tier_from, tier_to, closeness, reasons_json, occurred_at FROM tier_transition "
                "WHERE scope_id=? AND role_id=? AND subject_entity_id=? ORDER BY occurred_at DESC LIMIT 1",
                (scope_id, role_id, subject_entity_id),
            ).fetchone()
        if row is None:
            return None
        return {"tier_from": row[0], "tier_to": row[1], "closeness": float(row[2]), "reasons": tuple(json.loads(row[3])), "occurred_at": row[4]}

    def get_relationship_tier_state(self, *, scope_id: str, role_id: str, subject_entity_id: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT tier, pending_tier, pending_count, ever_close, updated_at FROM relationship_tier_state WHERE scope_id=? AND role_id=? AND subject_entity_id=?", (scope_id, role_id, subject_entity_id)).fetchone()
        return {"tier": row[0], "pending_tier": row[1], "pending_count": int(row[2]), "ever_close": bool(row[3]), "updated_at": row[4]} if row else None

    def update_relationship_tier_state(self, *, scope_id: str, role_id: str, subject_entity_id: str, tier: str, pending_tier: str = "", pending_count: int = 0, ever_close: bool = False, closeness: float = 0.0, reasons: Sequence[str] = (), occurred_at: str | None = None) -> None:
        timestamp = occurred_at or utc_now()
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            row = tx.execute("SELECT tier FROM relationship_tier_state WHERE scope_id=? AND role_id=? AND subject_entity_id=?", (scope_id, role_id, subject_entity_id)).fetchone()
            previous = row[0] if row else ""
            tx.execute("INSERT INTO relationship_tier_state VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(scope_id,role_id,subject_entity_id) DO UPDATE SET tier=excluded.tier, pending_tier=excluded.pending_tier, pending_count=excluded.pending_count, ever_close=excluded.ever_close, updated_at=excluded.updated_at", (scope_id, role_id, subject_entity_id, tier, pending_tier, int(pending_count), int(ever_close), timestamp))
            if previous and previous != tier:
                tx.execute("INSERT OR IGNORE INTO tier_transition VALUES(?,?,?,?,?,?,?,?)", (scope_id, role_id, subject_entity_id, previous, tier, float(closeness), json.dumps(list(reasons), ensure_ascii=False), timestamp))
                self._audit_tx(tx, "tier_transition", f"{scope_id}:{role_id}:{subject_entity_id}", {"from": previous, "to": tier, "closeness": float(closeness), "reasons": list(reasons)})
            self._audit_tx(tx, "tier_state_evaluated", f"{scope_id}:{role_id}:{subject_entity_id}", {"tier": tier, "pending_tier": pending_tier, "pending_count": int(pending_count)})

    def save_tier_transition(self, *, scope_id: str, role_id: str, subject_entity_id: str, tier_from: str, tier_to: str, closeness: float, reasons: Sequence[str], occurred_at: str | None = None) -> None:
        timestamp = occurred_at or utc_now()
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            tx.execute("INSERT OR IGNORE INTO tier_transition VALUES(?,?,?,?,?,?,?,?)", (scope_id, role_id, subject_entity_id, tier_from, tier_to, float(closeness), json.dumps(list(reasons), ensure_ascii=False), timestamp))
            self._audit_tx(tx, "tier_transition", f"{scope_id}:{role_id}:{subject_entity_id}", {"from": tier_from, "to": tier_to, "closeness": float(closeness)})

    def save_mood_daily(self, *, scope_id: str, role_id: str, subject_entity_id: str, day_key: str, mood: float, appetite: Mapping[str, Any], quota: int, sent: int, over_quota: int = 0, components: Mapping[str, Any] | None = None, updated_at: str | None = None) -> None:
        timestamp = updated_at or utc_now()
        appetite_json = json.dumps(dict(appetite), ensure_ascii=False, sort_keys=True)
        components_json = json.dumps({**dict(components or {}), "over_quota": int(over_quota)}, ensure_ascii=False, sort_keys=True)
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            current = tx.execute("SELECT mood, appetite_json, quota, sent, components_json FROM mood_daily WHERE scope_id=? AND role_id=? AND subject_entity_id=? AND day_key=?", (scope_id, role_id, subject_entity_id, day_key)).fetchone()
            if current and float(current[0]) == float(mood) and current[1] == appetite_json and int(current[2]) == int(quota) and int(current[3]) == int(sent) and current[4] == components_json:
                return
            tx.execute("INSERT INTO mood_daily VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(scope_id,role_id,subject_entity_id,day_key) DO UPDATE SET mood=excluded.mood, appetite_json=excluded.appetite_json, quota=excluded.quota, sent=excluded.sent, components_json=excluded.components_json, updated_at=excluded.updated_at", (scope_id, role_id, subject_entity_id, day_key, float(mood), appetite_json, int(quota), int(sent), components_json, timestamp))

    def get_mood_daily(self, *, scope_id: str, role_id: str, subject_entity_id: str, day_key: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT mood, appetite_json, quota, sent, components_json, updated_at FROM mood_daily WHERE scope_id=? AND role_id=? AND subject_entity_id=? AND day_key=?", (scope_id, role_id, subject_entity_id, day_key)).fetchone()
        if row is None:
            return None
        components = json.loads(row[4])
        return {"mood": float(row[0]), "appetite": json.loads(row[1]), "quota": int(row[2]), "sent": int(row[3]), "over_quota": int(components.get("over_quota", 0)), "components": components, "updated_at": row[5]}

    def save_role_mood_daily(self, *, role_id: str, day_key: str, mood: float, components: Mapping[str, Any], updated_at: str | None = None) -> None:
        timestamp = updated_at or utc_now()
        encoded = json.dumps(dict(components), ensure_ascii=False, sort_keys=True)
        with self.transaction() as tx:
            tx.execute(
                "INSERT OR IGNORE INTO role_context_roles(role_id,registered_at) VALUES(?,?)",
                (_normalize_context_id(role_id, "role_id"), timestamp),
            )
            current = tx.execute("SELECT mood, components_json FROM mood_role_daily WHERE role_id=? AND day_key=?", (role_id, day_key)).fetchone()
            if current and float(current[0]) == float(mood) and current[1] == encoded:
                return
            tx.execute("INSERT INTO mood_role_daily VALUES(?,?,?,?,?) ON CONFLICT(role_id,day_key) DO UPDATE SET mood=excluded.mood, components_json=excluded.components_json, updated_at=excluded.updated_at", (role_id, day_key, float(mood), encoded, timestamp))
            self._audit_tx(tx, "mood_role_daily", f"{role_id}:{day_key}", {"mood": float(mood)})

    def get_role_mood_daily(self, *, role_id: str, day_key: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT mood, components_json, updated_at FROM mood_role_daily WHERE role_id=? AND day_key=?", (role_id, day_key)).fetchone()
        return {"mood": float(row[0]), "components": json.loads(row[1]), "updated_at": row[2]} if row else None

    def claim_role_mood_expression(self, expression_input, *, stale_after_seconds: float = 30.0) -> bool:
        """Atomically reserve one unique input and one of two daily provider starts."""
        if not math.isfinite(float(stale_after_seconds)) or stale_after_seconds < 0:
            raise ValueError("stale_after_seconds must be finite and non-negative")
        timestamp = utc_now()
        with self.transaction() as tx:
            tx.execute("BEGIN IMMEDIATE")
            existing = tx.execute(
                "SELECT status,updated_at FROM mood_role_expressions WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=?",
                (expression_input.role_id, expression_input.day_key,
                 expression_input.fingerprint, expression_input.prompt_version),
            ).fetchone()
            if existing is not None:
                if existing["status"] == "pending":
                    try:
                        started = datetime.fromisoformat(str(existing["updated_at"]).replace("Z", "+00:00"))
                        age = (datetime.now(timezone.utc) - started.astimezone(timezone.utc)).total_seconds()
                    except (TypeError, ValueError):
                        age = stale_after_seconds + 1
                    if age > stale_after_seconds:
                        tx.execute(
                            """UPDATE mood_role_expressions SET status='failed',text=NULL,generated_at=NULL,updated_at=?
                               WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=? AND status='pending'""",
                            (timestamp, expression_input.role_id, expression_input.day_key,
                             expression_input.fingerprint, expression_input.prompt_version),
                        )
                return False
            budget = tx.execute(
                "SELECT started_calls FROM mood_role_expression_budget WHERE role_id=? AND day_key=?",
                (expression_input.role_id, expression_input.day_key),
            ).fetchone()
            if budget is not None and int(budget[0]) >= 2:
                return False
            tx.execute(
                "INSERT INTO mood_role_expressions VALUES(?,?,?,?,?,'pending',NULL,?,NULL,?,?)",
                (expression_input.role_id, expression_input.day_key,
                 expression_input.fingerprint, expression_input.prompt_version,
                 expression_input.model,
                 json.dumps(list(expression_input.source_event_ids), ensure_ascii=False),
                 timestamp, timestamp),
            )
            tx.execute(
                """INSERT INTO mood_role_expression_budget(role_id,day_key,started_calls,updated_at)
                   VALUES(?,?,1,?) ON CONFLICT(role_id,day_key) DO UPDATE SET
                   started_calls=started_calls+1,updated_at=excluded.updated_at""",
                (expression_input.role_id, expression_input.day_key, timestamp),
            )
            return True

    def fail_unstarted_role_mood_expression(self, expression_input) -> bool:
        """Record unavailable configuration without reserving a provider start."""
        timestamp = utc_now()
        with self.transaction() as tx:
            result = tx.execute(
                "INSERT OR IGNORE INTO mood_role_expressions VALUES(?,?,?,?,?,'failed',NULL,?,NULL,?,?)",
                (expression_input.role_id, expression_input.day_key,
                 expression_input.fingerprint, expression_input.prompt_version,
                 expression_input.model,
                 json.dumps(list(expression_input.source_event_ids), ensure_ascii=False),
                 timestamp, timestamp),
            )
            return result.rowcount == 1

    def finish_role_mood_expression(self, expression_input, *, status: str,
                                    text: str | None, generated_at: str | None) -> bool:
        if status not in {"ready", "failed"}:
            raise ValueError("invalid_role_mood_expression_status")
        with self.transaction() as tx:
            updated = tx.execute(
                """UPDATE mood_role_expressions SET status=?,text=?,generated_at=?,updated_at=?
                   WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=? AND status='pending'""",
                (status, text if status == "ready" else None,
                 generated_at if status == "ready" else None, utc_now(),
                 expression_input.role_id, expression_input.day_key,
                 expression_input.fingerprint, expression_input.prompt_version),
            )
            return updated.rowcount == 1

    def get_role_mood_expression(self, *, role_id: str, day_key: str,
                                 fingerprint: str, prompt_version: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                """SELECT role_id,day_key,fingerprint,prompt_version,model,status,text,
                          source_event_ids_json,generated_at,created_at,updated_at
                   FROM mood_role_expressions
                   WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=?""",
                (role_id, day_key, fingerprint, prompt_version),
            ).fetchone()
        if row is None:
            return None
        value = dict(row)
        try:
            source_event_ids = json.loads(value.pop("source_event_ids_json"))
        except (TypeError, ValueError):
            source_event_ids = None
        value["source_event_ids"] = (
            tuple(source_event_ids)
            if isinstance(source_event_ids, list)
            and all(isinstance(item, str) for item in source_event_ids)
            else None
        )
        return value

    def role_mood_expression_started_calls(self, *, role_id: str, day_key: str) -> int:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                "SELECT started_calls FROM mood_role_expression_budget WHERE role_id=? AND day_key=?",
                (role_id, day_key),
            ).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def mood_event_checkpoint_id(*, role_id: str, kind: str, event_id: str) -> str:
        digest = hashlib.sha256(f"{role_id}:{kind}:{event_id}".encode()).hexdigest()
        return f"mood:{digest}"

    def has_mood_event_claim(self, *, role_id: str, kind: str, event_id: str, day_key: str) -> bool:
        checkpoint_id = self.mood_event_checkpoint_id(role_id=role_id, kind=kind, event_id=event_id)
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                "SELECT 1 FROM service_checkpoints WHERE checkpoint_id=? AND value=?",
                (checkpoint_id, day_key),
            ).fetchone()
        return row is not None

    def get_previous_role_mood_daily(self, *, role_id: str, before_day_key: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT day_key, mood, components_json, updated_at FROM mood_role_daily WHERE role_id=? AND day_key<? ORDER BY day_key DESC LIMIT 1", (role_id, before_day_key)).fetchone()
        return {"day_key": row[0], "mood": float(row[1]), "components": json.loads(row[2]), "updated_at": row[3]} if row else None

    def save_commitment(self, commitment, *, scope_id: str, role_id: str, subject_entity_id: str) -> None:
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            tx.execute("INSERT INTO commitments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(commitment_id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, detail_json=excluded.detail_json", (commitment.commitment_id, scope_id, role_id, subject_entity_id, commitment.kind, json.dumps(list(commitment.participants), ensure_ascii=False), json.dumps(list(commitment.window) if commitment.window else None, ensure_ascii=False), commitment.place, float(commitment.certainty), commitment.source_event_id, commitment.status, commitment.created_at, commitment.updated_at, json.dumps(dict(commitment.detail or {}), ensure_ascii=False, sort_keys=True)))
            self._audit_tx(tx, "commitment_upsert", commitment.commitment_id, {"scope_id": scope_id, "subject_entity_id": subject_entity_id, "status": commitment.status})

    def get_commitment(self, commitment_id: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT * FROM commitments WHERE commitment_id=?", (commitment_id,)).fetchone()
        if row is None:
            return None
        values = dict(row)
        values["participants"] = tuple(json.loads(values.pop("participants_json")))
        window = json.loads(values.pop("window_json")) if values.get("window_json") else None
        values["window"] = tuple(window) if window else None
        values["detail"] = json.loads(values.pop("detail_json"))
        return {**values, "commitment": {"commitment_id": values["commitment_id"], "kind": values["kind"], "participants": values["participants"], "window": values["window"], "place": values["place"], "certainty": values["certainty"], "source_event_id": values["source_event_id"], "status": values["status"], "created_at": values["created_at"], "updated_at": values["updated_at"], "detail": values["detail"]}}

    def list_commitments(self, *, scope_id: str, role_id: str, subject_entity_id: str, statuses: Sequence[str] = ()) -> list[dict[str, Any]]:
        conn = self._ensure_open()
        clauses = ["scope_id=?", "role_id=?", "subject_entity_id=?"]
        args: list[Any] = [scope_id, role_id, subject_entity_id]
        wanted = tuple(dict.fromkeys(str(item) for item in statuses if str(item).strip()))
        if wanted:
            clauses.append("status IN (" + ",".join("?" for _ in wanted) + ")")
            args.extend(wanted)
        with self._lock:
            rows = conn.execute("SELECT * FROM commitments WHERE " + " AND ".join(clauses) + " ORDER BY updated_at DESC", args).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            values = dict(row)
            values["participants"] = tuple(json.loads(values.pop("participants_json")))
            raw_window = json.loads(values.pop("window_json")) if values.get("window_json") else None
            values["window"] = tuple(raw_window) if raw_window else None
            values["detail"] = json.loads(values.pop("detail_json"))
            values["commitment"] = {"commitment_id": values["commitment_id"], "kind": values["kind"], "participants": values["participants"], "window": values["window"], "place": values["place"], "certainty": values["certainty"], "source_event_id": values["source_event_id"], "status": values["status"], "created_at": values["created_at"], "updated_at": values["updated_at"], "detail": values["detail"]}
            result.append(values)
        return result

    def save_world_day_plan(self, *, world_id: str, day_key: str, season: str, weather: str, day_kind: str, festivals: Sequence[Sequence[str]], entries: Sequence[Mapping[str, Any]], seed: int, generated_at: str | None = None, role_id: str | None = None, config_revision: str | None = None) -> None:
        role_id = _normalize_context_id(self.default_role_id if role_id is None else role_id, "role_id")
        timestamp = generated_at or utc_now()
        with self.transaction() as tx:
            tx.execute(
                # A seed upsert never overwrites a committed model/fallback plan (N9 §3.1).
                "INSERT INTO world_day_plan(role_id,world_id,day_key,season,weather,day_kind,festivals_json,entries_json,seed,generated_at,config_revision,source,plan_revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,'seed',0) ON CONFLICT(role_id,world_id,day_key) DO UPDATE SET season=excluded.season, weather=excluded.weather, day_kind=excluded.day_kind, festivals_json=excluded.festivals_json, entries_json=excluded.entries_json, seed=excluded.seed, config_revision=excluded.config_revision WHERE world_day_plan.source='seed'",
                (role_id, world_id, day_key, season, weather, day_kind, json.dumps([list(item) for item in festivals], ensure_ascii=False), json.dumps([dict(item) for item in entries], ensure_ascii=False, sort_keys=True), int(seed), timestamp, config_revision),
            )
            self._audit_tx(tx, "world_day_plan_upsert", f"{role_id}:{world_id}:{day_key}", {"role_id": role_id, "entry_count": len(entries)})

    def get_world_day_plan(self, *, world_id: str, day_key: str, role_id: str | None = None) -> dict[str, Any] | None:
        role_id = _normalize_context_id(self.default_role_id if role_id is None else role_id, "role_id")
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT season, weather, day_kind, festivals_json, entries_json, seed, generated_at, config_revision, source, plan_revision, world_config_revision, fallback_reason_code FROM world_day_plan WHERE role_id=? AND world_id=? AND day_key=?", (role_id, world_id, day_key)).fetchone()
        if row is None:
            return None
        return {"role_id": role_id, "world_id": world_id, "day_key": day_key, "season": row[0], "weather": row[1], "day_kind": row[2], "festivals": tuple(tuple(item) for item in json.loads(row[3])), "entries": tuple(json.loads(row[4])), "seed": int(row[5]), "generated_at": row[6], "config_revision": row[7], "source": row[8], "plan_revision": int(row[9]), "world_config_revision": row[10], "fallback_reason_code": row[11]}

    # ---- N9 model schedule -------------------------------------------------

    @staticmethod
    def _world_generation_row(row: Any) -> dict[str, Any]:
        values = dict(row)
        values["preserved_entry_ids"] = tuple(json.loads(values.pop("preserved_entry_ids_json") or "[]"))
        values["commitment_ids"] = tuple(json.loads(values.pop("commitment_ids_json") or "[]"))
        raw_error = values.pop("error_json", None)
        values["error"] = json.loads(raw_error) if raw_error else None
        return values

    def get_world_day_generation(self, *, role_id: str, kind: str, operation_id: str) -> dict[str, Any] | None:
        role_id = _normalize_context_id(role_id, "role_id")
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute(
                "SELECT * FROM world_day_generation WHERE role_id=? AND kind=? AND operation_id=? ORDER BY started_at DESC LIMIT 1",
                (role_id, kind, operation_id),
            ).fetchone()
        return self._world_generation_row(row) if row is not None else None

    def list_world_day_generations(self, *, role_id: str, day_key: str) -> list[dict[str, Any]]:
        role_id = _normalize_context_id(role_id, "role_id")
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM world_day_generation WHERE role_id=? AND day_key=? ORDER BY started_at, operation_id",
                (role_id, day_key),
            ).fetchall()
        return [self._world_generation_row(row) for row in rows]

    def begin_world_day_generation(self, *, role_id: str, day_key: str, kind: str, operation_id: str,
                                   request_hash: str, cutoff_at: str, input_revision: str,
                                   world_config_revision: str, prompt_version: str,
                                   started_at: str | None = None, limit: int | None = None) -> tuple[str, dict[str, Any]]:
        """Reserve one generation attempt atomically.

        Returns ``("started", row)`` for a new running record, or
        ``("existing", row)`` when the same operation (or the day's single
        ``kind=day`` record) already exists. Raises ``WorldScheduleConflict``
        while any generation of the role is running, or when ``limit``
        attempts of this kind already exist for the day.
        """
        role_id = _normalize_context_id(role_id, "role_id")
        timestamp = started_at or utc_now()
        with self.transaction() as tx:
            existing = tx.execute(
                "SELECT * FROM world_day_generation WHERE role_id=? AND kind=? AND operation_id=?",
                (role_id, kind, operation_id),
            ).fetchone()
            if existing is None and kind == "day":
                existing = tx.execute(
                    "SELECT * FROM world_day_generation WHERE role_id=? AND day_key=? AND kind='day'",
                    (role_id, day_key),
                ).fetchone()
            if existing is not None:
                return "existing", self._world_generation_row(existing)
            if tx.execute("SELECT 1 FROM world_day_generation WHERE role_id=? AND status='running'", (role_id,)).fetchone():
                raise WorldScheduleConflict("SCHEDULE_GENERATION_IN_PROGRESS")
            if limit is not None:
                used = tx.execute(
                    "SELECT COUNT(*) FROM world_day_generation WHERE role_id=? AND day_key=? AND kind=?",
                    (role_id, day_key, kind),
                ).fetchone()[0]
                if used >= limit:
                    raise WorldScheduleConflict("SCHEDULE_REGENERATE_LIMIT_REACHED")
            tx.execute(
                "INSERT INTO world_day_generation(role_id,day_key,kind,operation_id,status,started_at,cutoff_at,input_revision,world_config_revision,prompt_version,request_hash) VALUES(?,?,?,?,'running',?,?,?,?,?,?)",
                (role_id, day_key, kind, operation_id, timestamp, cutoff_at, input_revision, world_config_revision, prompt_version, request_hash),
            )
            self._audit_tx(tx, "world_day_generation_started", f"{role_id}:{day_key}:{kind}", {"role_id": role_id, "kind": kind})
            row = tx.execute(
                "SELECT * FROM world_day_generation WHERE role_id=? AND day_key=? AND kind=? AND operation_id=?",
                (role_id, day_key, kind, operation_id),
            ).fetchone()
        return "started", self._world_generation_row(row)

    def count_world_day_generations(self, *, role_id: str, day_key: str, kind: str) -> int:
        role_id = _normalize_context_id(role_id, "role_id")
        conn = self._ensure_open()
        with self._lock:
            return int(conn.execute(
                "SELECT COUNT(*) FROM world_day_generation WHERE role_id=? AND day_key=? AND kind=?",
                (role_id, day_key, kind),
            ).fetchone()[0])

    def commit_world_day_plan(self, *, role_id: str, world_id: str, day_key: str, source: str,
                              season: str, weather: str, day_kind: str, festivals: Sequence[Sequence[str]],
                              entries: Sequence[Mapping[str, Any]], seed: int, config_revision: str,
                              expected_plan_revision: int | None, reason_code: str | None = None,
                              generation: Mapping[str, Any] | None = None,
                              finished_at: str | None = None) -> int:
        """Write the plan, its generation record and the audit row in one transaction.

        ``expected_plan_revision`` guards against a concurrent replacement;
        ``None`` means the caller saw no persisted row. Returns the new
        ``plan_revision``.
        """
        if source not in {"model", "seed_fallback"}:
            raise ValueError("world_day_plan_source_invalid")
        role_id = _normalize_context_id(role_id, "role_id")
        timestamp = finished_at or utc_now()
        with self.transaction() as tx:
            current = tx.execute(
                "SELECT plan_revision FROM world_day_plan WHERE role_id=? AND world_id=? AND day_key=?",
                (role_id, world_id, day_key),
            ).fetchone()
            current_revision = int(current[0]) if current is not None else None
            if current_revision != expected_plan_revision:
                raise WorldScheduleConflict("SCHEDULE_VERSION_CONFLICT")
            revision = (current_revision or 0) + 1
            tx.execute(
                "INSERT INTO world_day_plan(role_id,world_id,day_key,season,weather,day_kind,festivals_json,entries_json,seed,generated_at,config_revision,source,plan_revision,world_config_revision,fallback_reason_code) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(role_id,world_id,day_key) DO UPDATE SET season=excluded.season, weather=excluded.weather, day_kind=excluded.day_kind, festivals_json=excluded.festivals_json, entries_json=excluded.entries_json, seed=excluded.seed, config_revision=excluded.config_revision, source=excluded.source, plan_revision=excluded.plan_revision, world_config_revision=excluded.world_config_revision, fallback_reason_code=excluded.fallback_reason_code",
                (role_id, world_id, day_key, season, weather, day_kind,
                 json.dumps([list(item) for item in festivals], ensure_ascii=False),
                 json.dumps([dict(item) for item in entries], ensure_ascii=False, sort_keys=True),
                 int(seed), timestamp, config_revision, source, revision, config_revision,
                 reason_code if source == "seed_fallback" else None),
            )
            if generation is not None:
                cursor = tx.execute(
                    "UPDATE world_day_generation SET status=?, finished_at=?, reason_code=?, preserved_entry_ids_json=?, result_plan_revision=?, commitment_ids_json=? WHERE role_id=? AND day_key=? AND kind=? AND operation_id=? AND status='running'",
                    (source, timestamp, reason_code,
                     json.dumps(list(generation.get("preserved_entry_ids", ())), ensure_ascii=False),
                     revision, json.dumps(list(generation.get("commitment_ids", ())), ensure_ascii=False),
                     role_id, day_key, generation["kind"], generation["operation_id"]),
                )
                if cursor.rowcount != 1:
                    # The record was recovered as failed (or never reserved):
                    # roll the whole write back instead of leaving a plan
                    # without its generation record.
                    raise WorldScheduleConflict("SCHEDULE_WRITE_FAILED")
            self._audit_tx(tx, "world_day_plan_committed", f"{role_id}:{world_id}:{day_key}", {
                "role_id": role_id, "source": source, "plan_revision": revision,
                "entry_count": len(entries), "reason_code": reason_code or "",
            })
        return revision

    def update_world_day_plan_revalidated(self, *, role_id: str, world_id: str, day_key: str,
                                          plan_revision: int, world_config_revision: str) -> bool:
        """Record that a model plan passed validation under a new world config."""
        role_id = _normalize_context_id(role_id, "role_id")
        with self.transaction() as tx:
            cursor = tx.execute(
                "UPDATE world_day_plan SET world_config_revision=? WHERE role_id=? AND world_id=? AND day_key=? AND plan_revision=?",
                (world_config_revision, role_id, world_id, day_key, int(plan_revision)),
            )
            return cursor.rowcount == 1

    def fail_world_day_generation(self, *, role_id: str, day_key: str, kind: str, operation_id: str,
                                  reason_code: str, finished_at: str | None = None,
                                  error: Mapping[str, Any] | None = None) -> None:
        role_id = _normalize_context_id(role_id, "role_id")
        with self.transaction() as tx:
            tx.execute(
                "UPDATE world_day_generation SET status='failed', finished_at=?, reason_code=?, error_json=? WHERE role_id=? AND day_key=? AND kind=? AND operation_id=? AND status='running'",
                (finished_at or utc_now(), reason_code,
                 json.dumps(dict(error), ensure_ascii=False, sort_keys=True) if error is not None else None,
                 role_id, day_key, kind, operation_id),
            )
            self._audit_tx(tx, "world_day_generation_failed", f"{role_id}:{day_key}:{kind}", {"role_id": role_id, "reason_code": reason_code})

    def recover_world_day_generations(self, *, finished_at: str | None = None) -> int:
        """Startup recovery: an interrupted ``running`` attempt becomes ``failed`` and is never re-run."""
        with self.transaction() as tx:
            cursor = tx.execute(
                "UPDATE world_day_generation SET status='failed', finished_at=?, reason_code='SCHEDULE_WRITE_FAILED' WHERE status='running'",
                (finished_at or utc_now(),),
            )
            if cursor.rowcount:
                self._audit_tx(tx, "world_day_generation_recovered", "service", {"count": cursor.rowcount})
            return max(0, cursor.rowcount)

    def list_role_commitments(self, *, role_id: str, subject_entity_ids: Sequence[str],
                              statuses: Sequence[str] = ("accepted",)) -> list[dict[str, Any]]:
        """Commitments of the given subjects across every scope of one role."""
        role_id = _normalize_context_id(role_id, "role_id")
        subjects = tuple(dict.fromkeys(str(item) for item in subject_entity_ids if str(item).strip()))
        if not subjects:
            return []
        conn = self._ensure_open()
        with self._lock:
            scopes = [row[0] for row in conn.execute(
                "SELECT DISTINCT scope_id FROM commitments WHERE role_id=? AND subject_entity_id IN ("
                + ",".join("?" for _ in subjects) + ")",
                (role_id, *subjects),
            ).fetchall()]
        result: list[dict[str, Any]] = []
        for scope in sorted(scopes):
            for subject in subjects:
                result.extend(self.list_commitments(scope_id=scope, role_id=role_id,
                                                    subject_entity_id=subject, statuses=statuses))
        return result

    def recent_subject_memory_summaries(self, *, role_id: str, subject_entity_ids: Sequence[str],
                                        since: str, scope_ids: Sequence[str] = ("wechatauto-private",),
                                        limit: int = 8, max_chars: int = 2000,
                                        item_chars: int = 250) -> list[dict[str, Any]]:
        """Bounded summaries of a subject's recent active memories; never full bodies.

        Only this role's memories in the private-chat scope (N8 ``wechatauto-private``):
        ownerless and group-chat memories never reach the provider.
        """
        role_id = _normalize_context_id(role_id, "role_id")
        subjects = tuple(dict.fromkeys(str(item) for item in subject_entity_ids if str(item).strip()))
        scopes = tuple(dict.fromkeys(str(item) for item in scope_ids if str(item).strip()))
        if not subjects or not scopes:
            return []
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute(
                "SELECT DISTINCT m.memory_id, m.content, m.metadata_json, m.importance, m.created_at FROM memories m "
                "JOIN memory_entities e ON e.memory_id=m.memory_id "
                "WHERE m.role_id=? AND m.lifecycle='active' AND m.created_at>=? "
                "AND m.scope_id IN (" + ",".join("?" for _ in scopes) + ") "
                "AND e.entity_id IN (" + ",".join("?" for _ in subjects) + ") "
                "ORDER BY m.importance DESC, m.created_at DESC LIMIT ?",
                (role_id, since, *scopes, *subjects, int(limit)),
            ).fetchall()
        result: list[dict[str, Any]] = []
        used = 0
        for row in rows:
            try:
                metadata = json.loads(row[2] or "{}")
            except ValueError:
                metadata = {}
            summary = metadata.get("summary") if isinstance(metadata, dict) else None
            text = str(summary if isinstance(summary, str) and summary.strip() else row[1]).strip()[:item_chars]
            if not text:
                continue
            if used + len(text) > max_chars:
                break
            used += len(text)
            result.append({"memory_id": str(row[0]), "summary": text,
                           "importance": float(row[3]), "created_at": str(row[4])})
        return result

    def update_commitment_status(self, commitment_id: str, *, status: str, detail: Mapping[str, Any]) -> None:
        with self.transaction() as tx:
            current = tx.execute("SELECT detail_json FROM commitments WHERE commitment_id=?", (commitment_id,)).fetchone()
            if current is None:
                raise KeyError(commitment_id)
            merged = {**json.loads(current[0]), **dict(detail)}
            tx.execute("UPDATE commitments SET status=?, updated_at=?, detail_json=? WHERE commitment_id=?", (status, utc_now(), json.dumps(merged, ensure_ascii=False, sort_keys=True), commitment_id))
            self._audit_tx(tx, "commitment_transition", commitment_id, {"status": status, "detail": dict(detail)})

    def save_emotion(self, *, scope_id: str, role_id: str, subject_entity_id: str, state: Mapping[str, Any], updated_at: str) -> None:
        with self.transaction() as tx:
            self._register_role_scope_tx(tx, role_id=role_id, scope_id=scope_id)
            tx.execute(
                "INSERT INTO emotion_states VALUES(?,?,?,?,?) ON CONFLICT(scope_id,role_id,subject_entity_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
                (scope_id, role_id, subject_entity_id, json.dumps(dict(state), ensure_ascii=False, sort_keys=True), updated_at),
            )

    def get_emotion(self, *, scope_id: str, role_id: str, subject_entity_id: str) -> dict[str, Any] | None:
        conn = self._ensure_open()
        with self._lock:
            row = conn.execute("SELECT state_json FROM emotion_states WHERE scope_id=? AND role_id=? AND subject_entity_id=?", (scope_id, role_id, subject_entity_id)).fetchone()
        return json.loads(row[0]) if row else None

    def replace_vectors(
        self,
        *,
        model: str,
        version: str,
        vectors: Mapping[str, Sequence[float]],
        expected_revisions: Mapping[str, tuple[str, str]] | None = None,
    ) -> int:
        dimensions = {len(vector) for vector in vectors.values()}
        if len(dimensions) > 1 or (dimensions and next(iter(dimensions)) < 2):
            raise ValueError("embedding vectors must have one consistent dimension of at least two")
        if any(not math.isfinite(float(value)) for vector in vectors.values() for value in vector):
            raise ValueError("embedding vectors must contain only finite values")
        with self.transaction() as tx:
            row = tx.execute("SELECT generation FROM vector_index_meta WHERE embedding_model=? AND embedding_version=?", (model, version)).fetchone()
            generation = (int(row[0]) if row else 0) + 1
            tx.execute("DELETE FROM vector_representations WHERE embedding_model=? AND embedding_version=?", (model, version))
            for memory_id, vector in vectors.items():
                record = self.get(memory_id)
                if record is None or record.lifecycle is Lifecycle.TOMBSTONED:
                    continue
                content_hash = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
                expected = expected_revisions.get(memory_id) if expected_revisions is not None else None
                if expected is not None and expected != (record.updated_at, content_hash):
                    continue
                namespaces = ("memory", record.layer.value)
                for namespace in namespaces:
                    representation_id = f"{namespace}:{memory_id}"
                    representation_key = f"{model}:{version}:{generation}:{representation_id}"
                    tx.execute("INSERT INTO vector_representations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (representation_key, memory_id, namespace, representation_id, record.scope_id, record.role_id, record.updated_at, model, version, generation, json.dumps([float(v) for v in vector]), content_hash, utc_now()))
            tx.execute("INSERT INTO vector_index_meta VALUES(?,?,?,?) ON CONFLICT(embedding_model,embedding_version) DO UPDATE SET generation=excluded.generation, rebuilt_at=excluded.rebuilt_at", (model, version, generation, utc_now()))
            self._audit_tx(tx, "vector_index_rebuild", f"{model}:{version}", {"generation": generation, "count": len(vectors)})
            return generation

    def unindexed_memories(self, *, model: str, version: str, limit: int = 100, after_memory_id: str = "") -> list[MemoryRecord]:
        if type(limit) is not int or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        conn = self._ensure_open()
        now = utc_now()
        with self._lock:
            meta = conn.execute(
                "SELECT generation FROM vector_index_meta WHERE embedding_model=? AND embedding_version=?",
                (model, version),
            ).fetchone()
            generation = int(meta[0]) if meta else 0
            rows = conn.execute(
                """SELECT m.* FROM memories m
                   WHERE m.lifecycle != ? AND m.invalid_at IS NULL
                     AND (m.expires_at IS NULL OR m.expires_at > ?)
                     AND m.memory_id > ?
                     AND NOT EXISTS (
                         SELECT 1 FROM vector_representations v
                         WHERE v.canonical_memory_id=m.memory_id
                           AND v.embedding_model=? AND v.embedding_version=?
                           AND v.generation=? AND v.namespace='memory'
                           AND v.source_revision=m.updated_at
                     )
                   ORDER BY m.memory_id LIMIT ?""",
                (Lifecycle.TOMBSTONED.value, now, after_memory_id, model, version, generation, limit),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]

    def put_vector(
        self,
        *,
        model: str,
        version: str,
        record: MemoryRecord,
        vector: Sequence[float],
        content_hash: str,
    ) -> bool:
        values = tuple(float(value) for value in vector)
        if len(values) < 2 or any(not math.isfinite(value) for value in values):
            raise ValueError("embedding vector must contain at least two finite values")
        with self.transaction() as tx:
            row = tx.execute(
                "SELECT generation FROM vector_index_meta WHERE embedding_model=? AND embedding_version=?",
                (model, version),
            ).fetchone()
            generation = int(row[0]) if row else 1
            if row is None:
                tx.execute(
                    "INSERT INTO vector_index_meta VALUES(?,?,?,?)",
                    (model, version, generation, utc_now()),
                )
            current = tx.execute("SELECT * FROM memories WHERE memory_id=?", (record.memory_id,)).fetchone()
            if current is None:
                return False
            current_record = self._row_to_record(current)
            current_hash = hashlib.sha256(current_record.content.encode("utf-8")).hexdigest()
            if (
                current_record.updated_at != record.updated_at
                or current_hash != content_hash
                or current_record.lifecycle is Lifecycle.TOMBSTONED
                or current_record.invalid_at is not None
                or (current_record.expires_at is not None and current_record.expires_at <= utc_now())
            ):
                return False
            existing = tx.execute(
                "SELECT vector_json FROM vector_representations WHERE embedding_model=? AND embedding_version=? AND generation=? LIMIT 1",
                (model, version, generation),
            ).fetchone()
            if existing is not None and len(json.loads(existing[0])) != len(values):
                raise ValueError("embedding dimension changed without changing model version")
            tx.execute(
                "DELETE FROM vector_representations WHERE canonical_memory_id=? AND embedding_model=? AND embedding_version=?",
                (record.memory_id, model, version),
            )
            for namespace in ("memory", current_record.layer.value):
                representation_id = f"{namespace}:{record.memory_id}"
                representation_key = f"{model}:{version}:{generation}:{representation_id}"
                tx.execute(
                    "INSERT INTO vector_representations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        representation_key, record.memory_id, namespace, representation_id,
                        current_record.scope_id, current_record.role_id, current_record.updated_at,
                        model, version, generation, json.dumps(values), content_hash, utc_now(),
                    ),
                )
            return True

    def vector_rows(self, *, model: str, version: str) -> tuple[int, list[tuple[str, tuple[float, ...]]]]:
        generation, rows = self.vector_representation_rows(model=model, version=version)
        return generation, [(row[0], row[3]) for row in rows]

    def vector_representation_rows(self, *, model: str, version: str, scope_id: str | None = None, role_id: str | None = None) -> tuple[int, list[tuple[str, str, str, tuple[float, ...], str, str, str | None, str]]]:
        conn = self._ensure_open()
        with self._lock:
            meta = conn.execute("SELECT generation FROM vector_index_meta WHERE embedding_model=? AND embedding_version=?", (model, version)).fetchone()
            if not meta:
                return 0, []
            clauses = ["embedding_model=?", "embedding_version=?", "generation=?"]
            args: list[Any] = [model, version, meta[0]]
            if scope_id is not None:
                clauses.append("scope_id=?")
                args.append(scope_id)
            if role_id is not None:
                clauses.append("role_id=?")
                args.append(_normalize_context_id(role_id, "role_id"))
            rows = conn.execute("SELECT canonical_memory_id, namespace, representation_id, vector_json, source_revision, scope_id, role_id, content_hash FROM vector_representations WHERE " + " AND ".join(clauses), args).fetchall()
        return int(meta[0]), [(row[0], row[1], row[2], tuple(float(value) for value in json.loads(row[3])), row[4], row[5], row[6], row[7]) for row in rows]

    def audit(self, action: str, subject_id: str, detail: Mapping[str, Any]) -> None:
        with self.transaction() as tx:
            self._audit_tx(tx, action, subject_id, detail)

    def list_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0 or limit > 1_000:
            raise ValueError("limit must be between 1 and 1000")
        conn = self._ensure_open()
        with self._lock:
            rows = conn.execute("SELECT audit_id, occurred_at, action, subject_id, detail_json FROM audit_log ORDER BY audit_id DESC LIMIT ?", (limit,)).fetchall()
        return [{"audit_id": row[0], "occurred_at": row[1], "action": row[2], "subject_id": row[3], "detail": json.loads(row[4])} for row in rows]

    def backup(self, destination: str | Path) -> Path:
        self._ensure_open()
        target = Path(destination).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        backup_conn = sqlite3.connect(str(target))
        try:
            with self._lock:
                self._conn.backup(backup_conn)  # type: ignore[union-attr]
        finally:
            backup_conn.close()
        return target

    def restore(self, backup_path: str | Path) -> None:
        """Restore a SQLite snapshot into this open store after schema validation."""
        target = Path(backup_path).expanduser()
        if not target.is_file():
            raise FileNotFoundError(target)
        source = sqlite3.connect(str(target))
        try:
            tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "memories" not in tables or "audit_log" not in tables:
                raise ValueError("unsupported Stella SQLite snapshot")
            with self._lock:
                conn = self._ensure_open()
                conn.commit()
                source.backup(conn)
                self._ensure_runtime_tables(conn)
                conn.commit()
        finally:
            source.close()

    def _ensure_memory_columns(self) -> None:
        conn = self._ensure_open()
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
        additions = {
            "scope_kind": "TEXT NOT NULL DEFAULT 'user_global'",
            "role_id": "TEXT",
            "audience_json": "TEXT NOT NULL DEFAULT '[]'",
            "origin_memory_id": "TEXT",
            "expires_at": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {definition}")

    def _ensure_role_scope_contract(self, conn: sqlite3.Connection | None = None) -> None:
        target = conn or self._ensure_open()
        target.execute(
            """CREATE TABLE IF NOT EXISTS role_context_roles (
                role_id TEXT PRIMARY KEY,
                registered_at TEXT NOT NULL
            )"""
        )
        target.execute(
            """CREATE TABLE IF NOT EXISTS role_scope_bindings (
                role_id TEXT NOT NULL REFERENCES role_context_roles(role_id) ON DELETE CASCADE,
                scope_id TEXT NOT NULL,
                bound_at TEXT NOT NULL,
                PRIMARY KEY(role_id,scope_id)
            )"""
        )
        target.execute(
            """CREATE TABLE IF NOT EXISTS role_scope_contract_migrations (
                version TEXT PRIMARY KEY,
                default_role_id TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )"""
        )
        now = utc_now()
        target.execute(
            "INSERT OR IGNORE INTO role_context_roles(role_id,registered_at) VALUES(?,?)",
            (self.default_role_id, now),
        )
        migration_done = target.execute(
            "SELECT 1 FROM role_scope_contract_migrations WHERE version='v1' LIMIT 1"
        ).fetchone() is not None

        # Historical role-less memories belonged to the runtime that owned the
        # database at migration time. Backfilling changes no memory row count.
        if not migration_done:
            target.execute(
                "UPDATE memories SET role_id=? WHERE role_id IS NULL OR trim(role_id)=''",
                (self.default_role_id,),
            )
            target.execute(
                """UPDATE vector_representations
                   SET role_id=(SELECT m.role_id FROM memories m
                                WHERE m.memory_id=vector_representations.canonical_memory_id)
                   WHERE role_id IS NULL OR trim(role_id)=''"""
            )

        role_sources = (
            ("memories", "role_id"),
            ("beliefs", "observer_role_id"),
            ("belief_projection_events", "observer_role_id"),
            ("relationships", "observer_role_id"),
            ("relationship_evidence", "observer_role_id"),
            ("emotion_states", "role_id"),
            ("emotion_events", "role_id"),
            ("tier_transition", "role_id"),
            ("relationship_tier_state", "role_id"),
            ("mood_daily", "role_id"),
            ("mood_role_daily", "role_id"),
            ("commitments", "role_id"),
        )
        for table, role_column in role_sources:
            target.execute(
                f"""INSERT OR IGNORE INTO role_context_roles(role_id,registered_at)
                    SELECT DISTINCT {role_column},? FROM {table}
                    WHERE {role_column} IS NOT NULL AND trim({role_column})!=''""",
                (now,),
            )

        scoped_role_sources = tuple(item for item in role_sources if item[0] != "mood_role_daily")
        for table, role_column in scoped_role_sources:
            target.execute(
                f"""INSERT OR IGNORE INTO role_scope_bindings(role_id,scope_id,bound_at)
                    SELECT DISTINCT {role_column},scope_id,? FROM {table}
                    WHERE {role_column} IS NOT NULL AND trim({role_column})!=''
                      AND scope_id IS NOT NULL AND trim(scope_id)!=''""",
                (now,),
            )

        # The approved compatibility migration assigns every pre-existing
        # scope to the runtime role, even when the only historical row was an
        # event or a desktop document without a role column.
        scope_tables = (
            "memories", "beliefs", "belief_projection_events", "relationships",
            "relationship_evidence", "emotion_states", "emotion_events",
            "events", "consolidation_jobs", "tier_transition",
            "relationship_tier_state", "mood_daily", "commitments",
            "desktop_documents",
        )
        if not migration_done:
            for table in scope_tables:
                if target.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone() is None:
                    continue
                target.execute(
                    f"""INSERT OR IGNORE INTO role_scope_bindings(role_id,scope_id,bound_at)
                        SELECT DISTINCT ?,scope_id,? FROM {table}
                        WHERE scope_id IS NOT NULL AND trim(scope_id)!=''""",
                    (self.default_role_id, now),
                )
            target.execute(
                """INSERT OR IGNORE INTO role_scope_contract_migrations(
                       version,default_role_id,applied_at
                   ) VALUES('v1',?,?)""",
                (self.default_role_id, now),
            )

    def _ensure_runtime_tables(self, conn: sqlite3.Connection | None = None) -> None:
        target = conn or self._ensure_open()
        target.execute(
            """CREATE TABLE IF NOT EXISTS consolidation_jobs (
                job_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL UNIQUE REFERENCES memories(memory_id) ON DELETE CASCADE,
                scope_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                available_at TEXT NOT NULL, locked_at TEXT, last_error TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
            )"""
        )
        target.execute(
            """CREATE TABLE IF NOT EXISTS extraction_jobs (
                job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_event_id TEXT NOT NULL,
                request_json TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                available_at TEXT NOT NULL, locked_at TEXT, last_error TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
                UNIQUE(kind, source_event_id)
            )"""
        )
        target.execute(
            """CREATE TABLE IF NOT EXISTS belief_projection_events (
                projection_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL,
                observer_role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        target.execute(
            """CREATE TABLE IF NOT EXISTS service_checkpoints (
                checkpoint_id TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            )"""
        )
        target.execute("CREATE TABLE IF NOT EXISTS tier_transition (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, tier_from TEXT NOT NULL, tier_to TEXT NOT NULL, closeness REAL NOT NULL, reasons_json TEXT NOT NULL, occurred_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id, subject_entity_id, occurred_at))")
        target.execute("CREATE TABLE IF NOT EXISTS relationship_tier_state (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, tier TEXT NOT NULL, pending_tier TEXT NOT NULL, pending_count INTEGER NOT NULL, ever_close INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id, subject_entity_id))")
        target.execute("CREATE TABLE IF NOT EXISTS mood_daily (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, day_key TEXT NOT NULL, mood REAL NOT NULL, appetite_json TEXT NOT NULL, quota INTEGER NOT NULL, sent INTEGER NOT NULL, components_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id, subject_entity_id, day_key))")
        target.execute("CREATE TABLE IF NOT EXISTS mood_role_daily (role_id TEXT NOT NULL, day_key TEXT NOT NULL, mood REAL NOT NULL, components_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(role_id, day_key))")
        target.execute("CREATE TABLE IF NOT EXISTS mood_role_expressions (role_id TEXT NOT NULL, day_key TEXT NOT NULL, fingerprint TEXT NOT NULL, prompt_version TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','ready','failed')), text TEXT, source_event_ids_json TEXT NOT NULL, generated_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(role_id,day_key,fingerprint,prompt_version))")
        target.execute("CREATE TABLE IF NOT EXISTS mood_role_expression_budget (role_id TEXT NOT NULL, day_key TEXT NOT NULL, started_calls INTEGER NOT NULL CHECK(started_calls>=0), updated_at TEXT NOT NULL, PRIMARY KEY(role_id,day_key))")
        target.execute("CREATE TABLE IF NOT EXISTS proactive_daily_usage (role_id TEXT NOT NULL, day_key TEXT NOT NULL, sent INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(role_id, day_key))")
        target.execute("CREATE TABLE IF NOT EXISTS commitments (commitment_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, kind TEXT NOT NULL, participants_json TEXT NOT NULL, window_json TEXT, place TEXT, certainty REAL NOT NULL, source_event_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, detail_json TEXT NOT NULL)")
        target.execute("CREATE TABLE IF NOT EXISTS world_day_plan (role_id TEXT NOT NULL, world_id TEXT NOT NULL, day_key TEXT NOT NULL, season TEXT NOT NULL, weather TEXT NOT NULL, day_kind TEXT NOT NULL, festivals_json TEXT NOT NULL, entries_json TEXT NOT NULL, seed INTEGER NOT NULL, generated_at TEXT NOT NULL, PRIMARY KEY(role_id, world_id, day_key))")
        self._ensure_schema_migrations(target)
        self._ensure_memory_runtime_tables(target)
        self._ensure_role_scope_contract(target)

    def _ensure_memory_runtime_tables(self, conn: sqlite3.Connection | None = None) -> None:
        target = conn or self._ensure_open()
        target.execute("SAVEPOINT memory_runtime_migration")
        try:
            target.execute(
                """CREATE TABLE IF NOT EXISTS memory_retention (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id) ON DELETE CASCADE,
                    retention TEXT NOT NULL CHECK(retention IN ('short','mid','long')),
                    retention_score REAL CHECK(retention_score IS NULL OR (retention_score>=0 AND retention_score<=1)),
                    scored_at TEXT,
                    dormant_at TEXT,
                    low_score_streak INTEGER NOT NULL DEFAULT 0 CHECK(low_score_streak>=0),
                    last_evaluated_day TEXT
                )"""
            )
            target.execute(
                """CREATE TABLE IF NOT EXISTS memory_promotions (
                    semantic_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    episodic_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(semantic_id,episodic_id)
                )"""
            )
            target.execute(
                """CREATE TABLE IF NOT EXISTS memory_promotion_jobs (
                    job_id TEXT PRIMARY KEY,
                    episode_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
                    scope_id TEXT NOT NULL,
                    role_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','running','completed','failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at TEXT NOT NULL,
                    locked_at TEXT,
                    last_error TEXT,
                    result_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    UNIQUE(episode_id,role_key)
                )"""
            )
            target.execute(
                """CREATE TABLE IF NOT EXISTS memory_promotion_scope_state (
                    scope_id TEXT NOT NULL,
                    role_key TEXT NOT NULL,
                    last_promoted_at TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id,role_key)
                )"""
            )
            for statement in (
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_layer_lifecycle ON memories(scope_id,layer,lifecycle,updated_at DESC,memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_updated ON memories(scope_id,updated_at DESC,memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_entities_entity ON memory_entities(entity_id,memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_events_memory_time ON events(memory_id,occurred_at,event_id)",
                "CREATE INDEX IF NOT EXISTS idx_consolidation_sources_summary ON consolidation_sources(summary_memory_id,source_memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_retention_dormant ON memory_retention(dormant_at,retention,memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_retention_evaluation ON memory_retention(retention,dormant_at,last_evaluated_day,memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_promotions_episode ON memory_promotions(episodic_id,semantic_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_promotion_jobs_due ON memory_promotion_jobs(status,available_at,scope_id,role_key)",
            ):
                target.execute(statement)
            target.execute(
                """INSERT OR IGNORE INTO memory_retention(memory_id,retention)
                   SELECT memory_id,CASE WHEN layer IN ('event','session') THEN 'short'
                                         WHEN layer='episodic' THEN 'mid' ELSE 'long' END
                   FROM memories"""
            )
            episodes = target.execute(
                "SELECT memory_id,provenance_json,metadata_json,created_at FROM memories WHERE layer='episodic'"
            ).fetchall()
            for episode in episodes:
                try:
                    provenance = json.loads(episode["provenance_json"] or "{}")
                    if not isinstance(provenance, dict):
                        continue
                    source_ids = provenance.get("source_memory_ids", [])
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(source_ids, list):
                    continue
                try:
                    metadata = json.loads(episode["metadata_json"] or "{}")
                    if not isinstance(metadata, dict):
                        metadata = {}
                    consolidation = metadata.get("consolidation", {})
                    if not isinstance(consolidation, dict):
                        consolidation = {}
                    job_id = str(consolidation.get("job_id") or "migration")
                except (TypeError, json.JSONDecodeError):
                    job_id = "migration"
                for source_id in dict.fromkeys(item for item in source_ids if isinstance(item, str) and item):
                    exists = target.execute(
                        "SELECT 1 FROM memories WHERE memory_id=? AND layer='event'",
                        (source_id,),
                    ).fetchone()
                    if exists:
                        target.execute(
                            "INSERT OR IGNORE INTO consolidation_sources(source_memory_id,summary_memory_id,job_id,linked_at) VALUES(?,?,?,?)",
                            (source_id, episode["memory_id"], job_id, episode["created_at"]),
                        )
            target.execute("RELEASE SAVEPOINT memory_runtime_migration")
        except BaseException:
            target.execute("ROLLBACK TO SAVEPOINT memory_runtime_migration")
            target.execute("RELEASE SAVEPOINT memory_runtime_migration")
            raise

    def _ensure_schema_migrations(self, conn: sqlite3.Connection | None = None) -> None:
        """Migrate pre-entity affect tables without silently sharing legacy state."""
        target = conn or self._ensure_open()
        self._migrate_world_day_plan(target)
        plan_columns = {r[1] for r in target.execute("PRAGMA table_info(world_day_plan)")}
        if "config_revision" not in plan_columns:
            target.execute("ALTER TABLE world_day_plan ADD COLUMN config_revision TEXT")
        # N9 §3.1: plan provenance and the optimistic-concurrency revision.
        # Legacy rows are seed plans at revision 0.
        for column, ddl in (
            ("source", "ALTER TABLE world_day_plan ADD COLUMN source TEXT NOT NULL DEFAULT 'seed'"),
            ("plan_revision", "ALTER TABLE world_day_plan ADD COLUMN plan_revision INTEGER NOT NULL DEFAULT 0"),
            ("world_config_revision", "ALTER TABLE world_day_plan ADD COLUMN world_config_revision TEXT"),
            ("fallback_reason_code", "ALTER TABLE world_day_plan ADD COLUMN fallback_reason_code TEXT"),
        ):
            if column not in plan_columns:
                target.execute(ddl)
        # N9 §3.2: one row per generation attempt; kind=day at most once per day.
        target.execute(
            "CREATE TABLE IF NOT EXISTS world_day_generation (role_id TEXT NOT NULL, day_key TEXT NOT NULL, "
            "kind TEXT NOT NULL CHECK(kind IN ('day','commitment_reschedule','user_regenerate')), "
            "operation_id TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('running','model','seed_fallback','failed')), "
            "started_at TEXT NOT NULL, finished_at TEXT, cutoff_at TEXT NOT NULL, input_revision TEXT NOT NULL, "
            "world_config_revision TEXT NOT NULL, prompt_version TEXT NOT NULL, reason_code TEXT, "
            "preserved_entry_ids_json TEXT NOT NULL DEFAULT '[]', request_hash TEXT NOT NULL, "
            "result_plan_revision INTEGER, commitment_ids_json TEXT NOT NULL DEFAULT '[]', "
            "PRIMARY KEY(role_id, day_key, kind, operation_id))"
        )
        if "error_json" not in {r[1] for r in target.execute("PRAGMA table_info(world_day_generation)")}:
            # The user-facing error of a failed attempt, replayed verbatim for the same operation_id.
            target.execute("ALTER TABLE world_day_generation ADD COLUMN error_json TEXT")
        target.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS world_day_generation_one_day "
            "ON world_day_generation(role_id, day_key) WHERE kind='day'"
        )
        self._migrate_emotion_table(target, "emotion_states", ("scope_id", "role_id", "subject_entity_id", "state_json", "updated_at"), "state")
        self._migrate_emotion_table(target, "emotion_events", ("scope_id", "role_id", "subject_entity_id", "event_id", "appraisal_json", "previous_json", "current_json", "occurred_at"), "event")

    def _migrate_world_day_plan(self, conn: sqlite3.Connection) -> None:
        info = conn.execute("PRAGMA table_info(world_day_plan)").fetchall()
        primary_key = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
        if primary_key == ["role_id", "world_id", "day_key"]:
            conn.execute(
                "UPDATE world_day_plan SET role_id=? WHERE role_id IS NULL OR trim(role_id)=''",
                (self.default_role_id,),
            )
            return
        conn.execute("SAVEPOINT world_day_plan_role_migration")
        try:
            conn.execute(
                """CREATE TABLE world_day_plan_role_scoped (
                    role_id TEXT NOT NULL, world_id TEXT NOT NULL, day_key TEXT NOT NULL,
                    season TEXT NOT NULL, weather TEXT NOT NULL, day_kind TEXT NOT NULL,
                    festivals_json TEXT NOT NULL, entries_json TEXT NOT NULL,
                    seed INTEGER NOT NULL, generated_at TEXT NOT NULL,
                    PRIMARY KEY(role_id,world_id,day_key)
                )"""
            )
            role_expression = "COALESCE(NULLIF(trim(role_id),''),?)" if any(row[1] == "role_id" for row in info) else "?"
            conn.execute(
                f"""INSERT INTO world_day_plan_role_scoped
                    (rowid,role_id,world_id,day_key,season,weather,day_kind,festivals_json,entries_json,seed,generated_at)
                    SELECT rowid,{role_expression},world_id,day_key,season,weather,day_kind,festivals_json,entries_json,seed,generated_at
                    FROM world_day_plan""",
                (self.default_role_id,),
            )
            conn.execute("DROP TABLE world_day_plan")
            conn.execute("ALTER TABLE world_day_plan_role_scoped RENAME TO world_day_plan")
        except BaseException:
            conn.execute("ROLLBACK TO world_day_plan_role_migration")
            raise
        finally:
            conn.execute("RELEASE world_day_plan_role_migration")

    def _migrate_emotion_table(self, conn: sqlite3.Connection, table: str, columns: tuple[str, ...], kind: str) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not existing:
            return
        legacy = f"{table}_legacy_v1"
        legacy_tables = [name for name in (legacy, f"{table}_legacy_v1_recovery", f"{table}_legacy_v1_recovery_2") if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()]
        if "subject_entity_id" in existing:
            if not legacy_tables:
                return
            migrated = conn.execute("SELECT 1 FROM audit_log WHERE action='emotion_schema_migrated' AND subject_id=? LIMIT 1", (table,)).fetchone()
            if migrated:
                return
            source_tables = legacy_tables
            if kind == "state":
                for source in source_tables:
                    conn.execute(f"INSERT OR IGNORE INTO {table}(scope_id,role_id,subject_entity_id,state_json,updated_at) SELECT scope_id,role_id,?,state_json,updated_at FROM {source}", ("__legacy_global__",))
            else:
                for source in source_tables:
                    conn.execute(f"INSERT OR IGNORE INTO {table}(scope_id,role_id,subject_entity_id,event_id,appraisal_json,previous_json,current_json,occurred_at) SELECT scope_id,role_id,?,event_id,appraisal_json,previous_json,current_json,occurred_at FROM {source}", ("__legacy_global__",))
            self._audit_tx(conn, "emotion_schema_migrated", table, {"from": "scope_id+role_id", "to": "scope_id+role_id+subject_entity_id", "legacy_subject": "__legacy_global__", "recovered": True})
            return
        source_tables: list[str] = []
        legacy_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (legacy,)).fetchone()
        if not legacy_exists:
            conn.execute(f"ALTER TABLE {table} RENAME TO {legacy}")
            source_tables.append(legacy)
        else:
            # A process may have been interrupted after the old table was
            # copied to the legacy name but before the new schema was created.
            # Preserve both copies and migrate both instead of assuming the
            # existing legacy table is the only source of truth.
            recovery = f"{table}_legacy_v1_recovery"
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (recovery,)).fetchone():
                recovery = f"{table}_legacy_v1_recovery_2"
            conn.execute(f"ALTER TABLE {table} RENAME TO {recovery}")
            source_tables.extend((legacy, recovery))
        if kind == "state":
            conn.execute("CREATE TABLE IF NOT EXISTS emotion_states (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, state_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id, subject_entity_id))")
            for source in source_tables:
                conn.execute(f"INSERT OR IGNORE INTO emotion_states(scope_id,role_id,subject_entity_id,state_json,updated_at) SELECT scope_id,role_id,?,state_json,updated_at FROM {source}", ("__legacy_global__",))
        else:
            conn.execute("CREATE TABLE IF NOT EXISTS emotion_events (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, event_id TEXT NOT NULL, appraisal_json TEXT NOT NULL, previous_json TEXT NOT NULL, current_json TEXT NOT NULL, occurred_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id, subject_entity_id, event_id))")
            for source in source_tables:
                conn.execute(f"INSERT OR IGNORE INTO emotion_events(scope_id,role_id,subject_entity_id,event_id,appraisal_json,previous_json,current_json,occurred_at) SELECT scope_id,role_id,?,event_id,appraisal_json,previous_json,current_json,occurred_at FROM {source}", ("__legacy_global__",))
        self._audit_tx(conn, "emotion_schema_migrated", table, {"from": "scope_id+role_id", "to": "scope_id+role_id+subject_entity_id", "legacy_subject": "__legacy_global__"})

    def _ensure_open(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("MemoryStore is not open")
        return self._conn

    def _row_to_record(self, row: sqlite3.Row, *, entity_ids: Sequence[str] | None = None) -> MemoryRecord:
        conn = self._ensure_open()
        entities = tuple(entity_ids) if entity_ids is not None else tuple(
            item[0] for item in conn.execute(
                "SELECT entity_id FROM memory_entities WHERE memory_id=? ORDER BY entity_id",
                (row["memory_id"],),
            ).fetchall()
        )
        return MemoryRecord(memory_id=row["memory_id"], scope_id=row["scope_id"], content=row["content"], layer=MemoryLayer(row["layer"]), tier=MemoryTier(row["tier"]), source=row["source"], entity_ids=entities, created_at=row["created_at"], updated_at=row["updated_at"], valid_at=row["valid_at"], invalid_at=row["invalid_at"], importance=row["importance"], confidence=row["confidence"], lifecycle=Lifecycle(row["lifecycle"]), metadata=json.loads(row["metadata_json"]), provenance=json.loads(row["provenance_json"]), access_count=row["access_count"], scope_kind=ScopeKind(row["scope_kind"] or ScopeKind.USER_GLOBAL.value), role_id=row["role_id"], audience=tuple(json.loads(row["audience_json"] or "[]")), origin_memory_id=row["origin_memory_id"], expires_at=row["expires_at"])

    def _audit_tx(self, tx: sqlite3.Connection, action: str, subject_id: str, detail: Mapping[str, Any]) -> None:
        tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)", (utc_now(), action, subject_id, json.dumps(dict(detail), ensure_ascii=False, sort_keys=True)))


def _normalize_store_timestamp(value: str) -> str:
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_context_id(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized or len(normalized) > 256 or any(ord(char) < 32 for char in normalized):
        raise ValueError(f"{field_name} must contain 1-256 visible characters")
    return normalized


def _shift_timestamp(value: str, seconds: int) -> str:
    parsed = datetime.fromisoformat(_normalize_store_timestamp(value).replace("Z", "+00:00"))
    return (parsed + timedelta(seconds=seconds)).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalized_fact_object(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

