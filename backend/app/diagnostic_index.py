"""API-owned public log sequence, deliberately outside business backup/restore.

Only readers touch SQLite. Runtime bodies stay in RuntimeLogBuffer; the sidecar
stores their IDs and loss markers, plus already-redacted audit projections.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

MAX_PUBLIC_ID = (1 << 53) - 1
INDEX_BATCH_SIZE = 500
# D19 (v1.1.5): warning and error runtime entries keep their (already redacted) body
# on disk, so they survive a restart and reach the export. Kept 30 days (contract: ≥ 7).
PERSISTED_RUNTIME_LEVELS = ("warn", "error")
RUNTIME_RETENTION_DAYS = 30
_CREATE_LOCK = threading.Lock()


def _unavailable() -> HTTPException:
    return HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})


def _timestamp(item: dict) -> float:
    try:
        parsed = datetime.fromisoformat(item.get("occurred_at") or "")
        return parsed.astimezone(timezone.utc).timestamp() if parsed.tzinfo else float("-inf")
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def _index_path(store) -> str:
    if str(store.path) == ":memory:":
        return ":memory:"
    path = Path(store.path)
    root = path.parent
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        raise _unavailable()
    index = root.resolve() / f".{path.name}.diagnostic-index.sqlite3"
    for candidate in (index, Path(str(index) + "-journal"), Path(str(index) + "-wal"), Path(str(index) + "-shm")):
        if (candidate.is_symlink() or getattr(candidate, "is_junction", lambda: False)()
                or (candidate.exists() and not candidate.is_file())):
            raise _unavailable()
    return str(index)


def index_for(runtime) -> "DiagnosticIndex":
    # Attached to the store, not the app: rebuilding the API preserves an in-memory
    # database's sequence too. A reopened persistent store reads the same sidecar.
    with _CREATE_LOCK:
        index = getattr(runtime.store, "_diagnostic_public_index", None)
        if index is None:
            try:
                index = DiagnosticIndex(_index_path(runtime.store))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
                raise _unavailable() from None
            runtime.store._diagnostic_public_index = index
        return index


class DiagnosticIndex:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self._source_state = None
        self._project_audit = None
        self._runtime_items: dict[int, dict] = {}
        self.connection = None
        self._session_depth = 0
        with self.session():
            self.connection.executescript("""
                CREATE TABLE IF NOT EXISTS diagnostic_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                INSERT OR IGNORE INTO diagnostic_meta VALUES ('highwater', '0');
                CREATE TABLE IF NOT EXISTS diagnostic_entries (
                    public_id INTEGER PRIMARY KEY, first_id INTEGER NOT NULL,
                    stream TEXT NOT NULL, source_key TEXT UNIQUE NOT NULL,
                    raw_id INTEGER, buffer_id TEXT, payload TEXT, gap_reason TEXT, level TEXT
                );
                CREATE INDEX IF NOT EXISTS diagnostic_runtime
                    ON diagnostic_entries(stream, buffer_id, raw_id);
                CREATE INDEX IF NOT EXISTS diagnostic_available_id
                    ON diagnostic_entries(public_id) WHERE gap_reason IS NULL;
                CREATE INDEX IF NOT EXISTS diagnostic_available_stream
                    ON diagnostic_entries(stream, public_id) WHERE gap_reason IS NULL;
            """)
            if "level" not in {row[1] for row in self.connection.execute("PRAGMA table_info(diagnostic_entries)")}:
                self.connection.execute("ALTER TABLE diagnostic_entries ADD COLUMN level TEXT")
                self.connection.commit()

    @contextmanager
    def session(self):
        with self.lock:
            if self.connection is None:
                try:
                    self.connection = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
                    self.connection.row_factory = sqlite3.Row
                    self.connection.execute("PRAGMA temp_store=" + ("MEMORY" if self.path == ":memory:" else "FILE"))
                    self.connection.execute("PRAGMA temp.cache_size=-1024")
                except (OSError, sqlite3.Error):
                    if self.connection is not None:
                        self.connection.close()
                        self.connection = None
                    raise _unavailable() from None
            self._session_depth += 1
            try:
                yield self
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
                raise _unavailable() from None
            finally:
                self._session_depth -= 1
                if self._session_depth == 0:
                    # Do not keep an extra historical runtime-body cache after
                    # the owning ring buffer has advanced or been overwritten.
                    self._runtime_items = {}
                    if self.path != ":memory:":
                        self.connection.close()
                        self.connection = None

    def _meta(self, key: str, default: str = "0") -> str:
        row = self.connection.execute("SELECT value FROM diagnostic_meta WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else default

    def _set_meta(self, key: str, value: object) -> None:
        self.connection.execute(
            "INSERT INTO diagnostic_meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
            "WHERE diagnostic_meta.value IS NOT excluded.value", (key, str(value)),
        )

    def _reserve(self, count: int = 1) -> tuple[int, int]:
        previous = int(self._meta("highwater"))
        if count < 1 or previous < 0 or previous + count > MAX_PUBLIC_ID:
            raise _unavailable()
        self._set_meta("highwater", previous + count)
        return previous + 1, previous + count

    @contextmanager
    def _audit_scan(self, runtime):
        """API-owned counters track audit mutations from every SQLite connection.

        Counters accompany the business snapshot; public IDs do not. Reopening,
        restoring older counters, or replacing history reconciles the source.
        INSERT OR REPLACE at an old ID is a rewrite even without DELETE triggers.
        """
        with runtime.store.transaction() as tx:
            if not tx.in_transaction:
                tx.execute("BEGIN")
            required_schema = {"api_diagnostic_audit_revision", "api_diagnostic_audit_insert",
                               "api_diagnostic_audit_update", "api_diagnostic_audit_delete"}
            installed = {row[0] for row in tx.execute(
                "SELECT name FROM sqlite_master WHERE name IN (?,?,?,?)", tuple(required_schema),
            )}
            install = installed != required_schema
            if install:
                tx.execute("CREATE TABLE IF NOT EXISTS api_diagnostic_audit_revision "
                           "(singleton INTEGER PRIMARY KEY, epoch TEXT NOT NULL, inserts INTEGER NOT NULL, "
                           "rewrites INTEGER NOT NULL, last_id INTEGER NOT NULL)")
            revision = tx.execute("SELECT epoch,inserts,rewrites,last_id FROM api_diagnostic_audit_revision "
                                  "WHERE singleton=1").fetchone()
            if revision is None:
                maximum = tx.execute("SELECT MAX(audit_id) FROM audit_log").fetchone()[0] or 0
                revision = (uuid4().hex, 0, 0, maximum)
                tx.execute("INSERT INTO api_diagnostic_audit_revision VALUES (1,?,?,?,?)", revision)
            elif install:
                # A missing trigger leaves a tracking discontinuity; reconcile it.
                revision = (uuid4().hex, *revision[1:])
                tx.execute("UPDATE api_diagnostic_audit_revision SET epoch=? WHERE singleton=1", (revision[0],))
            if install:
                tx.execute("CREATE TRIGGER IF NOT EXISTS api_diagnostic_audit_insert AFTER INSERT ON audit_log BEGIN "
                           "UPDATE api_diagnostic_audit_revision SET inserts=inserts+1, "
                           "rewrites=rewrites+(NEW.audit_id<=last_id), last_id=MAX(last_id,NEW.audit_id) "
                           "WHERE singleton=1; END")
                for operation in ("UPDATE", "DELETE"):
                    tx.execute(f"CREATE TRIGGER IF NOT EXISTS api_diagnostic_audit_{operation.lower()} "
                               f"AFTER {operation} ON audit_log BEGIN UPDATE api_diagnostic_audit_revision "
                               "SET rewrites=rewrites+1 WHERE singleton=1; END")
            epoch, inserts, rewrites, _maximum = revision
            old = self._source_state
            reconcile = (old is None or tx is not old[0] or epoch != old[1]
                         or rewrites != old[3] or inserts < old[2])
            unchanged = not reconcile and inserts == old[2]
            after = 0 if reconcile else old[4]
            state = [tx, epoch, inserts, rewrites, after]

            def rows():
                if unchanged:
                    return
                cursor = after
                while True:
                    batch = tx.execute(
                        "SELECT audit_id, occurred_at, action, detail_json, subject_id FROM audit_log "
                        "WHERE audit_id>? ORDER BY audit_id LIMIT ?", (cursor, INDEX_BATCH_SIZE),
                    ).fetchall()
                    for row in batch:
                        state[4] = row[0]
                        yield row
                    if len(batch) < INDEX_BATCH_SIZE:
                        return
                    cursor = batch[-1][0]
            yield rows(), reconcile, state

    def _stage(self, item, key, raw_id, buffer_id):
        persisted = item["stream"] == "audit" or item.get("level") in PERSISTED_RUNTIME_LEVELS
        self.connection.execute(
            "INSERT INTO diagnostic_pending VALUES (?,?,?,?,?,?,?)",
            (_timestamp(item), item["stream"], key, raw_id, buffer_id,
             json.dumps(item, ensure_ascii=False) if persisted else None,
             item["level"] if item["stream"] == "runtime" else None),
        )

    def _expire_runtime(self) -> bool:
        """Persisted runtime bodies older than the retention window become loss markers."""
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RUNTIME_RETENTION_DAYS)).timestamp()
        expired = [row[0] for row in self.connection.execute(
            "SELECT public_id, payload FROM diagnostic_entries WHERE stream='runtime' AND payload IS NOT NULL "
            "AND gap_reason IS NULL").fetchall()
            if _timestamp(json.loads(row[1])) < cutoff]
        for public_id in expired:
            self.connection.execute(
                "UPDATE diagnostic_entries SET payload=NULL,gap_reason='retention_expired' WHERE public_id=?",
                (public_id,))
        return bool(expired)

    def _compact_runtime_gaps(self):
        """Keep one row per adjacent loss interval without crossing any audit ID."""
        run = None

        def flush():
            if run is None or run[3] < 2:
                return
            first, last, reason, _count = run
            self.connection.execute(
                "UPDATE diagnostic_entries SET first_id=?,source_key=?,raw_id=NULL,buffer_id=NULL,level=NULL "
                "WHERE public_id=?", (first, f"gap:{first}:{last}:{reason}", last),
            )
            self.connection.execute(
                "DELETE FROM diagnostic_entries WHERE public_id>=? AND public_id<? "
                "AND stream='runtime' AND gap_reason=?", (first, last, reason),
            )

        after = 0
        while True:
            batch = self.connection.execute(
                "SELECT public_id,first_id,gap_reason FROM diagnostic_entries "
                "WHERE public_id>? AND stream='runtime' AND gap_reason IS NOT NULL "
                "ORDER BY public_id LIMIT ?", (after, INDEX_BATCH_SIZE),
            ).fetchall()
            for row in batch:
                if run is not None and run[1] + 1 == row["first_id"] and run[2] == row["gap_reason"]:
                    run = (run[0], row["public_id"], run[2], run[3] + 1)
                else:
                    flush()
                    run = (row["first_id"], row["public_id"], row["gap_reason"], 1)
            if len(batch) < INDEX_BATCH_SIZE:
                break
            after = batch[-1]["public_id"]
        flush()

    def sync(self, runtime, buffer, project_audit) -> None:
        with self.session():
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                highwater = self.highwater
                highest = self.connection.execute("SELECT MAX(public_id) FROM diagnostic_entries").fetchone()[0]
                if highest is not None and (highest < 1 or highest > highwater):
                    raise _unavailable()
                buffer_id, record_count, retained = buffer.index_snapshot()
                seen = int(self._meta(f"runtime_seen:{buffer_id}"))
                if not 0 <= seen <= record_count:
                    raise _unavailable()
                self.connection.execute("CREATE TEMP TABLE IF NOT EXISTS diagnostic_pending "
                                        "(occurred REAL, stream TEXT, source_key TEXT, raw_id INTEGER, buffer_id TEXT, payload TEXT, level TEXT)")
                self.connection.execute("DELETE FROM diagnostic_pending")
                with self._audit_scan(runtime) as (rows, reconcile, source_state):
                    if reconcile:
                        self.connection.execute(
                            "UPDATE diagnostic_entries SET payload=NULL,gap_reason='audit_reset' WHERE stream='audit'"
                        )
                    for row in rows:
                        item = project_audit(row)
                        fingerprint = hashlib.sha256(json.dumps(list(row), ensure_ascii=False).encode()).hexdigest()
                        key = f"audit:{row[0]}:{fingerprint}"
                        existing = self.connection.execute(
                            "SELECT public_id FROM diagnostic_entries WHERE source_key=?", (key,),
                        ).fetchone()
                        if existing:
                            item["id"] = existing[0]
                            self.connection.execute(
                                "UPDATE diagnostic_entries SET payload=?,gap_reason=? WHERE public_id=?",
                                (json.dumps(item, ensure_ascii=False) if item["occurred_at"] else None,
                                 None if item["occurred_at"] else "invalid_record", existing[0]),
                            )
                        else:
                            self._stage(item, key, row[0], None)
                gaps_changed = False
                if self._meta("runtime_buffer", "") != buffer_id:
                    # Persisted (warning+) entries survive the restart; the rest are lost.
                    changed = self.connection.execute(
                        "UPDATE diagnostic_entries SET gap_reason='runtime_restart' "
                        "WHERE stream='runtime' AND gap_reason IS NULL AND payload IS NULL"
                    )
                    gaps_changed = changed.rowcount > 0
                first_retained = retained[0][0] if retained else record_count + 1
                changed = self.connection.execute(
                    "UPDATE diagnostic_entries SET gap_reason='buffer_overrun' "
                    "WHERE stream='runtime' AND buffer_id=? AND raw_id<? AND gap_reason IS NULL AND payload IS NULL",
                    (buffer_id, first_retained),
                )
                gaps_changed = gaps_changed or changed.rowcount > 0
                missed = max(0, first_retained - seen - 1)
                if missed:
                    first, last = self._reserve(missed)
                    self.connection.execute(
                        "INSERT INTO diagnostic_entries VALUES (?,?, 'runtime', ?,NULL,?,NULL,'buffer_overrun',NULL)",
                        (last, first, f"gap:{buffer_id}:{seen}:{first_retained}", buffer_id),
                    )
                    gaps_changed = True
                for ordinal, item in retained:
                    if ordinal > seen:
                        self._stage(item, f"runtime:{buffer_id}:{ordinal}", ordinal, buffer_id)
                # Only redacted audit payloads and runtime metadata enter staging.
                # SQLite may spill the sort to disk; Python reads at most 500 rows.
                pending = self.connection.execute(
                    "SELECT * FROM diagnostic_pending ORDER BY occurred,stream,raw_id"
                )
                while True:
                    batch = pending.fetchmany(INDEX_BATCH_SIZE)
                    if not batch:
                        break
                    for row in batch:
                        first, public_id = self._reserve()
                        item = json.loads(row["payload"]) if row["payload"] else None
                        invalid = item is not None and item["stream"] == "audit" and item["occurred_at"] is None
                        if item is not None:
                            item["id"] = public_id
                        self.connection.execute(
                            "INSERT INTO diagnostic_entries VALUES (?,?,?,?,?,?,?,?,?)",
                            (public_id, first, row["stream"], row["source_key"], row["raw_id"], row["buffer_id"],
                             json.dumps(item, ensure_ascii=False) if item is not None and not invalid else None,
                             "invalid_record" if invalid else None, row["level"]),
                        )
                self.connection.execute("DELETE FROM diagnostic_pending")
                gaps_changed = self._expire_runtime() or gaps_changed
                if gaps_changed:
                    self._compact_runtime_gaps()
                self._set_meta("runtime_buffer", buffer_id)
                self._set_meta(f"runtime_seen:{buffer_id}", record_count)
                runtime_by_ordinal = dict(retained)
                # Persisted entries the ring buffer no longer holds are read from their payload.
                mappings = [row for row in self.connection.execute(
                    "SELECT public_id,raw_id,level FROM diagnostic_entries "
                    "WHERE stream='runtime' AND buffer_id=? AND gap_reason IS NULL", (buffer_id,),
                ).fetchall() if row["raw_id"] in runtime_by_ordinal]
                runtime_items = {row[0]: dict(runtime_by_ordinal[row[1]], id=row[0]) for row in mappings}
                # Fill metadata for an older derived-index schema only when needed.
                self.connection.executemany(
                    "UPDATE diagnostic_entries SET level=? WHERE public_id=?",
                    [(runtime_items[row[0]]["level"], row[0]) for row in mappings
                     if row["level"] != runtime_items[row[0]]["level"]],
                )
                self.connection.commit()
                self._source_state = tuple(source_state)
                self._project_audit = project_audit
                self._runtime_items = runtime_items
            except (OSError, sqlite3.Error, ValueError, KeyError):
                self.connection.rollback()
                raise _unavailable() from None
            except BaseException:
                self.connection.rollback()
                raise

    @property
    def highwater(self) -> int:
        value = int(self._meta("highwater"))
        if not 0 <= value <= MAX_PUBLIC_ID:
            raise _unavailable()
        return value

    def _item(self, row) -> dict | None:
        if row["gap_reason"]:
            return None
        if row["stream"] == "runtime":
            item = self._runtime_items.get(row["public_id"])
            if item is None and row["payload"]:
                item = json.loads(row["payload"])
                if (not isinstance(item, dict) or item.get("stream") != "runtime"
                        or item.get("level") not in PERSISTED_RUNTIME_LEVELS
                        or not isinstance(item.get("detail"), dict)):
                    raise _unavailable()
                item = dict(item, id=row["public_id"])
            if item is None:
                raise _unavailable()
            return item
        item = json.loads(row["payload"]) if row["payload"] else None
        if (not isinstance(item, dict) or type(item.get("id")) is not int
                or item["id"] != row["public_id"] or item.get("stream") != "audit"
                or not isinstance(item.get("occurred_at"), str)
                or not isinstance(item.get("action"), str) or not isinstance(item.get("detail"), dict)
                or self._project_audit is None):
            raise _unavailable()
        projected = self._project_audit((item["id"], item["occurred_at"], item["action"], json.dumps(item["detail"])))
        if projected != item or projected["occurred_at"] is None:
            raise _unavailable()
        return item

    def page(self, limit, offset, predicate=None, *, before_id=None, source=None, levels=None):
        before = before_id if before_id is not None else MAX_PUBLIC_ID + 1
        conditions, parameters = ["gap_reason IS NULL"], []
        if source in {"audit", "runtime"}:
            conditions.append("stream=?")
            parameters.append(source)
        if levels:
            conditions.extend(["stream='runtime'", "level IN (" + ",".join("?" for _ in levels) + ")"])
            parameters.extend(levels)
        where = " AND ".join(conditions)
        if predicate is None:
            total = self.connection.execute(
                f"SELECT COUNT(*) FROM diagnostic_entries WHERE {where} AND public_id<?", (*parameters, before),
            ).fetchone()[0]
            rows = self.connection.execute(
                f"SELECT * FROM diagnostic_entries WHERE {where} AND public_id<? "
                "ORDER BY public_id DESC LIMIT ? OFFSET ?", (*parameters, before, limit, offset),
            ).fetchall()
            return {"items": [self._item(row) for row in rows], "total": total, "offset": offset, "limit": limit}
        total, selected = 0, []
        while True:
            rows = self.connection.execute(
                f"SELECT * FROM diagnostic_entries WHERE {where} AND public_id<? "
                "ORDER BY public_id DESC LIMIT ?", (*parameters, before, INDEX_BATCH_SIZE),
            ).fetchall()
            for row in rows:
                item = self._item(row)
                if item is not None and predicate(item):
                    if offset <= total < offset + limit:
                        selected.append(item)
                    total += 1
            if len(rows) < INDEX_BATCH_SIZE:
                break
            before = rows[-1]["public_id"]
        return {"items": selected, "total": total, "offset": offset, "limit": limit}

    def after(self, cursor: int, limit: int):
        rows = self.connection.execute(
            "SELECT * FROM diagnostic_entries WHERE public_id>? ORDER BY public_id LIMIT ?", (cursor, limit),
        ).fetchall()
        return [(row["public_id"], self._item(row), {
            "stream": row["stream"], "reason": row["gap_reason"],
            "from_id": max(cursor + 1, row["first_id"]), "through_id": row["public_id"],
        }) for row in rows]
