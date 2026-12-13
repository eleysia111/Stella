"""N8 §7 (K4b): one-time import of an existing Core data directory (``stella-v1``).

Preview first, then confirm; a background job imports everything for **one**
confirmed role inside a single Core store transaction, so any conflict rolls
the whole import back. The source directory is never opened by SQLite: it is
copied to a snapshot under this data directory and Core's own migrations
upgrade the copy. Only reason codes, table names and counts leave this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from stella.timezone import get_timezone

FORMAT = "stella-v1"
DB_NAME = "stella.sqlite3"
SOURCE_FILES = (DB_NAME, DB_NAME + "-wal")
CHANNEL_SCOPES = {"private": "wechatauto-private", "group": "wechatauto-group"}
PERSON_SCOPE = "wechatauto"  # D24: where imported private and group data ends up
CHANNEL_PREFIX = "wechatauto"
PREVIEW_TTL_SECONDS = 1800
SNAPSHOT_DIR = "imports"
JOB_TABLE = "desktop_data_import_jobs"
AUDIT_ACTION = "data_import"
AUDIT_ROLLBACK = "data_import_rolled_back"
SHANGHAI = get_timezone("Asia/Shanghai")
_SCOPE = re.compile(r"^(?P<prefix>[A-Za-z0-9_.-]+?)-(?P<kind>private|group)$")

# (table, role column or None, ownerless rows allowed). Order is insertion order.
ROLE_SCOPED: tuple[tuple[str, str | None, bool], ...] = (
    ("memories", "role_id", True),
    ("commitments", "role_id", False),
    ("conversation_messages", "role_id", False),
    ("conversation_context_summaries", "role_id", False),
    # D26: a chat's closure travels with its history.
    ("conversation_closures", "role_id", False),
    ("emotion_events", "role_id", False),
    ("emotion_states", "role_id", False),
    ("mood_daily", "role_id", False),
    ("relationship_tier_state", "role_id", False),
    ("tier_transition", "role_id", False),
    ("beliefs", "observer_role_id", False),
    ("relationships", "observer_role_id", False),
    ("relationship_evidence", "observer_role_id", False),
    ("belief_projection_events", "observer_role_id", False),
    ("events", None, False),
)
# Rows that hang off memories: imported only when every referenced memory ends up in the target.
MEMORY_CHILDREN: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("memory_entities", ("memory_id",)),
    ("memory_retention", ("memory_id",)),
    ("facts", ("memory_id",)),
    ("vector_index", ("memory_id",)),
    ("vector_representations", ("canonical_memory_id",)),
    ("consolidation_sources", ("source_memory_id", "summary_memory_id")),
    ("memory_promotions", ("semantic_id", "episodic_id")),
)
# Queues, pending deliveries, per-day derived state and bookkeeping: importing them would
# re-run work, reply to old messages, send stale proactive shares or collide with today's state.
NOT_IMPORTED = frozenset({
    "extraction_jobs", "consolidation_jobs", "memory_promotion_jobs", "memory_promotion_scope_state",
    "conversation_inbox", "proactive_share_events", "proactive_daily_usage",
    "world_day_plan", "world_day_generation", "mood_role_daily", "mood_role_expression_budget",
    "mood_role_expressions", "audit_log", "index_meta", "vector_index_meta", "role_context_roles",
    "role_scope_bindings", "role_scope_contract_migrations", "service_checkpoints",
    # D27 (K49): what she read this week and who got it; importing would share stale links again.
    "thought_pool",
})
IMPORTED_TABLES = tuple(name for name, _role, _null in ROLE_SCOPED) + tuple(name for name, _refs in MEMORY_CHILDREN)

logger = logging.getLogger("stella_desktop_api")


class ImportError_(Exception):
    """A safe, coded import failure (``DATA_IMPORT_INVALID`` or ``DATA_IMPORT_CONFLICT``)."""

    def __init__(self, code: str, reason_code: str, *, table: str | None = None, count: int | None = None) -> None:
        super().__init__(reason_code)
        self.code, self.reason_code, self.table, self.count = code, reason_code, table, count

    def detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"code": self.code, "reason_code": self.reason_code}
        if self.table:
            detail["table"] = self.table
        if self.count is not None:
            detail["count"] = self.count
        return detail

    def http(self) -> HTTPException:
        return HTTPException(409 if self.code != "DATA_IMPORT_INVALID" else 422, detail=self.detail())


def invalid(reason_code: str, **extra: Any) -> ImportError_:
    return ImportError_("DATA_IMPORT_INVALID", reason_code, **extra)


def _now() -> datetime:
    return datetime.now(SHANGHAI)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


# ---- source directory ------------------------------------------------------------------

def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _install_roots() -> list[Path]:
    import stella
    roots = [Path(__file__).resolve().parents[1], Path(stella.__file__).resolve().parents[1]]
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
        if getattr(sys, "_MEIPASS", None):
            roots.append(Path(sys._MEIPASS).resolve())
    return roots


def validate_source(raw: str, data_dir: Path) -> Path:
    """The user-chosen source directory, or ``DATA_IMPORT_INVALID`` with a reason code."""
    path = Path(raw)
    if not raw or not path.is_absolute() or ".." in path.parts:
        raise invalid("SOURCE_PATH_INVALID")
    if any(_is_link(item) for item in (path, *path.parents) if item.exists() or item.is_symlink()):
        raise invalid("SOURCE_PATH_LINK")
    if not path.is_dir():
        raise invalid("SOURCE_NOT_FOUND")
    resolved = path.resolve()
    data = Path(data_dir).resolve()
    if resolved == data or resolved.is_relative_to(data) or data.is_relative_to(resolved):
        raise invalid("SOURCE_IS_DATA_DIR")
    if any(resolved.is_relative_to(root) for root in _install_roots()):
        raise invalid("SOURCE_IS_INSTALL_DIR")
    database = resolved / DB_NAME
    if _is_link(database) or not database.is_file():
        raise invalid("SOURCE_FORMAT_INVALID")
    for name in SOURCE_FILES[1:]:
        if _is_link(resolved / name):
            raise invalid("SOURCE_PATH_LINK")
    if _locked_by_sidecar(resolved):
        raise invalid("SOURCE_LOCKED")
    return resolved


def _locked_by_sidecar(directory: Path) -> bool:
    """Probe another sidecar's data-directory lock without creating or writing anything."""
    lock = directory / ".sidecar.lock"
    if not lock.is_file() or _is_link(lock):
        return False
    try:
        handle = lock.open("r+b")
    except OSError:
        return True
    try:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def source_revision(directory: Path) -> str:
    digest = hashlib.sha256()
    for name in SOURCE_FILES:
        path = directory / name
        digest.update(name.encode())
        if path.is_file():
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
        else:
            digest.update(b"\0absent")
    return digest.hexdigest()


def take_snapshot(source: Path, target: Path, revision: str, role_id: str) -> Path:
    """Copy the source database into ``target`` and upgrade the copy with Core's migrations."""
    target.mkdir(parents=True, exist_ok=False)
    for name in SOURCE_FILES:
        if (source / name).is_file():
            shutil.copyfile(source / name, target / name)
    if source_revision(target) != revision:
        raise invalid("SOURCE_CHANGED")
    from stella.history import ConversationHistoryStore
    from stella.memory.store import MemoryStore
    try:
        MemoryStore(target / DB_NAME, default_role_id=role_id).open().close()
        ConversationHistoryStore(target / DB_NAME, default_role_id=role_id).open().close()
    except Exception as exc:
        logger.warning("data_import_snapshot_invalid error_type=%s", type(exc).__name__)
        raise invalid("SOURCE_SCHEMA_INVALID") from None
    return target / DB_NAME


# ---- plan --------------------------------------------------------------------------------

def _columns(conn: sqlite3.Connection, table: str) -> tuple[list[str], list[str]]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    columns = [row[1] for row in rows]
    pk = [row[1] for row in sorted((row for row in rows if row[5]), key=lambda row: row[5])]
    return columns, pk


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not row[0].startswith("sqlite_")}


def _same(column: str, left: Any, right: Any) -> bool:
    if column.endswith("_json") and isinstance(left, str) and isinstance(right, str):
        try:
            return json.loads(left) == json.loads(right)
        except ValueError:
            return left == right
    return left == right


def source_scopes(src: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    tables = _tables(src)
    for table, _role, _null in ROLE_SCOPED:
        if table not in tables:
            continue
        for scope, count in src.execute(f'SELECT scope_id, COUNT(*) FROM "{table}" GROUP BY scope_id'):
            if isinstance(scope, str):
                counts[scope] = counts.get(scope, 0) + int(count)
    return counts


def resolve_scopes(found: dict[str, int], requested: dict[str, str] | None,
                   target_scope: str | None) -> tuple[list[dict], dict[str, str], list[str]]:
    """(scope rows for the preview, source→target mapping to import, blocking reason codes)."""
    requested = dict(requested or {})
    for source, target in requested.items():
        match = _SCOPE.match(source)
        # D24 §8: the user confirms a source; its target is the one person scope (the old
        # split names are still accepted from v1.1.7 clients).
        if source not in found or match is None or target not in {CHANNEL_SCOPES[match["kind"]], PERSON_SCOPE}:
            raise invalid("SCOPE_MAPPING_INVALID")
    rows, mapping, blocking = [], {}, []
    for scope in sorted(found):
        match = _SCOPE.match(scope)
        row = {"source_scope": scope, "rows": found[scope], "kind": match["kind"] if match else None,
               "target_scope": None, "mapping": "not_importable"}
        if match is not None:
            # Rows land in their split scope first and are merged into PERSON_SCOPE in the
            # same transaction (D24 §8); the preview only ever shows the person scope.
            target = CHANNEL_SCOPES[match["kind"]]
            if match["prefix"] == CHANNEL_PREFIX:
                row.update(target_scope=PERSON_SCOPE, mapping="identity")
            elif scope in requested:
                row.update(target_scope=PERSON_SCOPE, mapping="confirmed")
            else:
                row.update(target_scope=PERSON_SCOPE, mapping="required")
                if target_scope in (None, target, PERSON_SCOPE):
                    blocking.append("SCOPE_MAPPING_REQUIRED")
            if row["mapping"] in {"identity", "confirmed"}:
                if target_scope not in (None, target, PERSON_SCOPE):
                    row["mapping"] = "not_selected"
                else:
                    mapping[scope] = target
        rows.append(row)
    if len(set(mapping.values())) != len(mapping):
        raise invalid("SCOPE_MAPPING_INVALID")  # two source scopes would merge into one
    return rows, mapping, sorted(set(blocking))


def source_roles(src: sqlite3.Connection, mapping: dict[str, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not mapping:
        return counts
    marks = ",".join("?" for _ in mapping)
    tables = _tables(src)
    for table, role_column, _null in ROLE_SCOPED:
        if role_column is None or table not in tables:
            continue
        for role, count in src.execute(
                f'SELECT "{role_column}", COUNT(*) FROM "{table}" WHERE scope_id IN ({marks}) GROUP BY 1',
                tuple(mapping)):
            key = role if isinstance(role, str) else ""
            counts[key] = counts.get(key, 0) + int(count)
    return counts


def _map_row(columns: list[str], row: tuple, mapping: dict[str, str]) -> tuple:
    values = list(row)
    for index, column in enumerate(columns):
        if column in {"scope_id", "conversation_id"} and values[index] in mapping:
            values[index] = mapping[values[index]]
    return tuple(values)


def stage_person_scope(src: sqlite3.Connection, mapping: dict[str, str]) -> tuple[sqlite3.Connection, dict[str, str]]:
    """D24 §8: an in-memory copy of the source with the selected private and group scopes
    already merged into ``wechatauto`` by the startup migration's rules.

    Comparing and inserting in the merged shape keeps deduplication, conflict detection and
    rollback row-exact; the merge is deterministic, so importing the same source again finds
    only duplicates. Unselected scopes are dropped from the copy so the merge never touches them."""
    from stella.person_migration import merge_split_scopes
    from stella.closure_migration import SCHEMA as CLOSURES_SCHEMA
    staged = sqlite3.connect(":memory:")
    src.backup(staged)
    # D26 (K39): a source from before v1.1.9 has no closure table; it then simply has no records.
    staged.execute(CLOSURES_SCHEMA)
    if not mapping:
        return staged, {}
    marks = ",".join("?" for _ in mapping)
    with staged:
        for table in _tables(staged):
            columns = {row[1] for row in staged.execute(f'PRAGMA table_info("{table}")')}
            if "scope_id" not in columns:
                continue
            staged.execute(f'DELETE FROM "{table}" WHERE scope_id NOT IN ({marks})', tuple(mapping))
            for source, target in mapping.items():
                if source == target:
                    continue
                for column in ("scope_id", "conversation_id"):
                    if column in columns:
                        staged.execute(f'UPDATE "{table}" SET "{column}"=? WHERE "{column}"=?', (target, source))
        merge_split_scopes(staged)
        # K37: old turn events arrive already retired, exactly as the startup migration left them.
        from stella.turn_event_migration import mark
        mark(staged)
        # K43: and their episodes arrive already rewritten.
        from stella.episode_rebuild import rebuild
        rebuild(staged)
    return staged, {PERSON_SCOPE: PERSON_SCOPE}


class Plan:
    """What an import would do against one target connection; ``rows`` are ready to insert."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, int]] = {}
        self.rows: dict[str, tuple[list[str], list[str], list[tuple]]] = {}
        self.conflicts: dict[str, int] = {}

    @property
    def totals(self) -> dict[str, int]:
        return {key: sum(item[key] for item in self.tables.values()) for key in ("new", "duplicate", "conflict")}


def build_plan(src: sqlite3.Connection, dst: sqlite3.Connection, role_id: str, mapping: dict[str, str]) -> Plan:
    plan = Plan()
    src_tables, dst_tables = _tables(src), _tables(dst)
    present: set[str] = set()  # memory ids that will exist in the target (new or duplicate)
    src.execute("CREATE TEMP TABLE IF NOT EXISTS import_memory_ids(memory_id TEXT PRIMARY KEY)")
    src.execute("DELETE FROM import_memory_ids")
    marks = ",".join("?" for _ in mapping)

    def compare(table: str, select: str, params: tuple) -> None:
        columns, pk = _columns(dst, table)
        if table not in src_tables or table not in dst_tables:
            raise invalid("SOURCE_SCHEMA_INVALID", table=table)
        # Compare names, not positions: Core migrations ALTER-append columns, so an upgraded
        # old database has the same columns in another order. Reads and writes below name the
        # target's columns explicitly, so the order never matters; a missing or extra column does.
        if set(_columns(src, table)[0]) != set(columns) or not pk:
            raise invalid("SOURCE_SCHEMA_INVALID", table=table)
        counts = {"new": 0, "duplicate": 0, "conflict": 0}
        new_rows: list[tuple] = []
        quoted = ",".join(f'"{column}"' for column in columns)
        where = " AND ".join(f'"{column}"=?' for column in pk)
        positions = [columns.index(column) for column in pk]
        for raw in src.execute(f'SELECT {quoted} FROM "{table}" {select}', params):
            row = _map_row(columns, raw, mapping)
            existing = dst.execute(f'SELECT {quoted} FROM "{table}" WHERE {where}',
                                   tuple(row[i] for i in positions)).fetchone()
            if existing is None:
                counts["new"] += 1
                new_rows.append(row)
            elif all(_same(column, a, b) for column, a, b in zip(columns, row, existing)):
                counts["duplicate"] += 1
            else:
                counts["conflict"] += 1
                continue
            if table == "memories":
                present.add(row[columns.index("memory_id")])
        plan.tables[table] = counts
        plan.rows[table] = (columns, pk, new_rows)
        if counts["conflict"]:
            plan.conflicts[table] = counts["conflict"]

    for table, role_column, nullable in ROLE_SCOPED:
        if not mapping:
            plan.tables[table] = {"new": 0, "duplicate": 0, "conflict": 0}
            continue
        clauses, params = [f"scope_id IN ({marks})"], list(mapping)
        if role_column is not None:
            clauses.append(f'("{role_column}"=?' + (f' OR "{role_column}" IS NULL)' if nullable else ")"))
            params.append(role_id)
        compare(table, "WHERE " + " AND ".join(clauses), tuple(params))
    src.executemany("INSERT OR IGNORE INTO import_memory_ids(memory_id) VALUES(?)", [(item,) for item in present])
    for table, refs in MEMORY_CHILDREN:
        joins = " AND ".join(f'"{ref}" IN (SELECT memory_id FROM import_memory_ids)' for ref in refs)
        extra, params = "", ()
        if table == "vector_representations":
            extra = f' AND scope_id IN ({marks}) AND (role_id=? OR role_id IS NULL)' if mapping else " AND 0"
            params = (*mapping, role_id) if mapping else ()
        compare(table, f"WHERE {joins}{extra}", params)
    return plan


# ---- jobs (Core database, so a success and its audit commit together) --------------------

def ensure_schema(store) -> None:
    with store.transaction() as tx:
        tx.execute(f"""CREATE TABLE IF NOT EXISTS {JOB_TABLE} (
            job_id TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed')),
            stage TEXT NOT NULL,
            error_json TEXT,
            rolled_back INTEGER NOT NULL DEFAULT 0,
            result_json TEXT NOT NULL DEFAULT '{{}}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")


def _decode(row) -> dict[str, Any] | None:
    if row is None:
        return None
    value = json.loads(row[5] or "{}")
    value.update({"job_id": row[0], "status": row[1], "stage": row[2],
                  "error": json.loads(row[3]) if row[3] else None, "rolled_back": bool(row[4]),
                  "created_at": row[6], "updated_at": row[7]})
    return value


def get_job(store, job_id: str) -> dict[str, Any] | None:
    ensure_schema(store)
    with store.transaction() as tx:
        row = tx.execute(f"SELECT job_id,status,stage,error_json,rolled_back,result_json,created_at,updated_at "
                         f"FROM {JOB_TABLE} WHERE job_id=?", (job_id,)).fetchone()
    return _decode(row)


def _write_job(tx, job_id: str, **changes: Any) -> dict[str, Any]:
    row = tx.execute(f"SELECT job_id,status,stage,error_json,rolled_back,result_json,created_at,updated_at "
                     f"FROM {JOB_TABLE} WHERE job_id=?", (job_id,)).fetchone()
    current = _decode(row)
    fixed = {"job_id", "status", "stage", "error", "rolled_back", "created_at", "updated_at"}
    updated = {**current, **changes, "updated_at": _iso(_now())}
    result = {key: value for key, value in updated.items() if key not in fixed}
    tx.execute(f"UPDATE {JOB_TABLE} SET status=?,stage=?,error_json=?,rolled_back=?,result_json=?,updated_at=? "
               f"WHERE job_id=?",
               (updated["status"], updated["stage"],
                json.dumps(updated["error"], ensure_ascii=False) if updated.get("error") else None,
                int(bool(updated["rolled_back"])), json.dumps(result, ensure_ascii=False),
                updated["updated_at"], job_id))
    return updated


def update_job(store, job_id: str, **changes: Any) -> dict[str, Any]:
    with store.transaction() as tx:
        return _write_job(tx, job_id, **changes)


def _active_job(tx) -> str | None:
    row = tx.execute(f"SELECT job_id FROM {JOB_TABLE} WHERE status IN ('pending','running') LIMIT 1").fetchone()
    return row[0] if row else None


def _audit(tx, job_id: str) -> dict[str, Any] | None:
    row = tx.execute("SELECT detail_json FROM audit_log WHERE action=? AND subject_id=? ORDER BY audit_id DESC "
                     "LIMIT 1", (AUDIT_ACTION, job_id)).fetchone()
    return json.loads(row[0]) if row else None


def recover(store, data_dir: Path) -> None:
    """After a process restart: a job whose transaction committed has its audit row; others never landed."""
    ensure_schema(store)
    with store.transaction() as tx:
        for (job_id,) in tx.execute(f"SELECT job_id FROM {JOB_TABLE} WHERE status IN ('pending','running')").fetchall():
            audit = _audit(tx, job_id)
            if audit is not None:
                _write_job(tx, job_id, status="succeeded", stage="completed",
                           imported_at=audit.get("imported_at"),
                           deduplicated_count=audit.get("deduplicated_count"), recovered_after_process_restart=True)
            else:
                _write_job(tx, job_id, status="failed", stage="failed", rolled_back=True, deduplicated_count=0,
                           error={"code": "DATA_IMPORT_INVALID", "reason_code": "INTERRUPTED"},
                           recovered_after_process_restart=True)
    shutil.rmtree(Path(data_dir) / SNAPSHOT_DIR, ignore_errors=True)


# ---- the manager ---------------------------------------------------------------------------

class DataImportManager:
    """Previews live in memory for 30 minutes; jobs and audits live in the Core database."""

    def __init__(self, app) -> None:
        self.app = app
        self._previews: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._tasks: set[asyncio.Task] = set()

    def _runtime(self):
        runtime = getattr(self.app.state, "stella_runtime", None)
        if runtime is None:
            raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
        return runtime

    def _expire(self) -> None:
        now = time.time()
        with self._lock:
            stale = [key for key, item in self._previews.items() if item["expires"] <= now]
            dropped = [self._previews.pop(key) for key in stale]
        for item in dropped:
            shutil.rmtree(item["snapshot"].parent, ignore_errors=True)

    # Worker thread.
    def preview(self, body: dict[str, Any]) -> dict[str, Any]:
        runtime = self._runtime()
        self._expire()
        role_id = body["target_role_id"]
        registry = getattr(self.app.state, "role_registry", None)
        try:
            if registry is None or not registry.require_role(role_id):
                raise invalid("TARGET_ROLE_NOT_FOUND")
        except HTTPException:
            raise invalid("TARGET_ROLE_NOT_FOUND") from None
        data_dir = Path(runtime.data_dir)
        source = validate_source(body["source_dir"], data_dir)
        revision = source_revision(source)
        preview_id = "imp_" + secrets.token_hex(12)
        folder = data_dir / SNAPSHOT_DIR / preview_id
        try:
            snapshot = take_snapshot(source, folder, revision, role_id)
            result = self._inspect(runtime, snapshot, role_id, body)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)  # never leave a half-made copy of the source
            raise
        token = secrets.token_urlsafe(24)
        expires = time.time() + PREVIEW_TTL_SECONDS
        with self._lock:
            self._previews[preview_id] = {
                "token": token, "source": str(source), "revision": revision, "role_id": role_id,
                "mapping": result.pop("_mapping"), "snapshot": snapshot, "expires": expires,
                "can_import": result["can_import"]}
        return {"preview_id": preview_id, "confirm_token": token, "format": FORMAT,
                "source_revision": revision, "target_role_id": role_id,
                "expires_at": _iso(datetime.fromtimestamp(expires, SHANGHAI)), **result}

    def _inspect(self, runtime, snapshot: Path, role_id: str, body: dict[str, Any]) -> dict[str, Any]:
        src = sqlite3.connect(snapshot)
        dst = sqlite3.connect(f"file:{Path(runtime.data_dir) / DB_NAME}?mode=ro", uri=True)
        try:
            scopes, mapping, blocking = resolve_scopes(source_scopes(src), body.get("scope_mapping"),
                                                       body.get("target_scope_id"))
            roles = source_roles(src, mapping)
            if not mapping:
                if not blocking:
                    blocking.append("NO_IMPORTABLE_SCOPE")
            elif not roles.get(role_id):
                blocking.append("SOURCE_ROLE_EMPTY")
            staged, person_mapping = stage_person_scope(src, mapping)
            try:
                plan = build_plan(staged, dst, role_id, person_mapping)
            finally:
                staged.close()
            if plan.conflicts:
                blocking.append("CONFLICT")
            skipped = sorted(table for table in _tables(src) if table not in IMPORTED_TABLES)
        finally:
            src.close()
            dst.close()
        return {"scopes": scopes, "roles": [{"role_id": key or None, "rows": value} for key, value in sorted(roles.items())],
                "tables": [{"table": table, **plan.tables[table]} for table in IMPORTED_TABLES],
                "totals": plan.totals, "deduplicated_count": plan.totals["duplicate"], "conflicts": [{"table": key, "count": value} for key, value in plan.conflicts.items()],
                "skipped_tables": skipped, "blocking": blocking, "can_import": not blocking, "_mapping": mapping}

    # Worker thread.
    def start(self, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        runtime = self._runtime()
        self._expire()
        with self._lock:
            preview = self._previews.get(body["preview_id"])
            if preview is None or not hmac.compare_digest(preview["token"], body["confirm_token"]):
                raise invalid("PREVIEW_NOT_FOUND")
            try:
                same = Path(body["confirm_source_dir"]).resolve() == Path(preview["source"])
            except OSError:
                same = False
            if not same or not Path(body["confirm_source_dir"]).is_absolute():
                raise invalid("SOURCE_CONFIRMATION_MISMATCH")
            if not preview["can_import"]:
                raise invalid("PREVIEW_BLOCKED")
            jobs = getattr(self.app.state, "restart_jobs", None)
            if jobs is not None and jobs.current_task() is not None:
                raise ImportError_("DATA_IMPORT_IN_PROGRESS", "LIFECYCLE_TASK_RUNNING")
            ensure_schema(runtime.store)
            job_id, now = uuid4().hex, _iso(_now())
            with runtime.store.transaction() as tx:
                if _active_job(tx) is not None:
                    raise ImportError_("DATA_IMPORT_IN_PROGRESS", "IMPORT_RUNNING")
                tx.execute(f"INSERT INTO {JOB_TABLE}(job_id,status,stage,error_json,rolled_back,result_json,"
                           f"created_at,updated_at) VALUES(?, 'pending','queued',NULL,0,?,?,?)",
                           (job_id, json.dumps({"source_revision": preview["revision"],
                                                "target_role_id": preview["role_id"],
                                                "scope_mapping": preview["mapping"]}, ensure_ascii=False),
                            now, now))
            self._previews.pop(body["preview_id"], None)  # one confirmation per preview
        return job_id, preview

    def launch(self, job_id: str, preview: dict[str, Any]) -> None:
        task = asyncio.create_task(self._run(job_id, preview), name=f"stella-data-import-{job_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, job_id: str, preview: dict[str, Any]) -> None:
        runtime = self._runtime()
        try:
            await run_in_threadpool(self._import, runtime, job_id, preview)
            # D25 §2.2 item 4: names and avatars of the people the import brought, if the channel runs.
            manager = getattr(self.app.state, "channel_manager", None)
            if manager is not None and manager.status in {"connected", "degraded"}:
                try:
                    known = await run_in_threadpool(manager._role_entity_ids, preview["role_id"])
                    manager.schedule_identity_refresh(known, "import")
                except Exception:  # the import itself succeeded; names come with the next refresh
                    logger.warning("channel_identity_refresh_failed reason_code=%s step=%s count=%d",
                                   "IDENTITY_SCHEDULE_FAILED", "import", 0,
                                   extra={"reason_code": "IDENTITY_SCHEDULE_FAILED", "step": "import", "count": 0})
        except Exception as exc:  # recorded on the job; never raised into the event loop
            logger.warning("data_import_failed error_type=%s", type(exc).__name__)
        finally:
            shutil.rmtree(preview["snapshot"].parent, ignore_errors=True)

    # Worker thread.
    def _import(self, runtime, job_id: str, preview: dict[str, Any]) -> None:
        store = runtime.store
        update_job(store, job_id, status="running", stage="validating")
        try:
            if source_revision(Path(preview["source"])) != preview["revision"]:
                raise invalid("SOURCE_CHANGED")
            update_job(store, job_id, stage="importing")
            raw = sqlite3.connect(preview["snapshot"])
            try:
                src, person_mapping = stage_person_scope(raw, preview["mapping"])
            finally:
                raw.close()
            try:
                with store.transaction() as tx:
                    plan = build_plan(src, tx, preview["role_id"], person_mapping)
                    if plan.conflicts:
                        table, count = next(iter(plan.conflicts.items()))
                        raise ImportError_("DATA_IMPORT_CONFLICT", "ROW_CONFLICT", table=table, count=count)
                    # N2 binding first: imported rows reference the (role, scope) binding (D24: one scope).
                    for target in sorted(set(person_mapping.values())):
                        store._register_role_scope_tx(tx, role_id=preview["role_id"], scope_id=target)
                    inserted = self._insert(tx, plan)
                    imported_at = _iso(_now())
                    detail = {"job_id": job_id, "source_revision": preview["revision"],
                              "imported_at": imported_at, "target_role_id": preview["role_id"],
                              "scope_mapping": preview["mapping"], "inserted": inserted,
                              "deduplicated_count": plan.totals["duplicate"]}
                    tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                               (imported_at, AUDIT_ACTION, job_id, json.dumps(detail, ensure_ascii=False)))
                    _write_job(tx, job_id, status="succeeded", stage="completed", imported_at=imported_at,
                               counts=plan.tables, totals=plan.totals,
                               deduplicated_count=plan.totals["duplicate"], conflicts=[])
            finally:
                src.close()
        except ImportError_ as error:
            conflicts = [{"table": error.table, "count": error.count}] if error.table and error.count else []
            update_job(store, job_id, status="failed", stage="failed", rolled_back=True, deduplicated_count=0, error=error.detail(),
                       conflicts=conflicts)
            raise
        except sqlite3.IntegrityError:
            # A secondary unique key (e.g. an event idempotency key) already belongs to another row.
            update_job(store, job_id, status="failed", stage="failed", rolled_back=True, deduplicated_count=0,
                       error={"code": "DATA_IMPORT_CONFLICT", "reason_code": "UNIQUE_CONFLICT"})
            raise
        except Exception:
            update_job(store, job_id, status="failed", stage="failed", rolled_back=True, deduplicated_count=0,
                       error={"code": "DATA_IMPORT_INVALID", "reason_code": "IMPORT_FAILED"})
            raise

    @staticmethod
    def _insert(tx, plan: Plan) -> dict[str, list[list[Any]]]:
        inserted: dict[str, list[list[Any]]] = {}
        for table in IMPORTED_TABLES:
            columns, pk, rows = plan.rows[table]
            if not rows:
                continue
            quoted = ",".join(f'"{column}"' for column in columns)
            marks = ",".join("?" for _ in columns)
            tx.executemany(f'INSERT INTO "{table}" ({quoted}) VALUES ({marks})', rows)
            positions = [columns.index(column) for column in pk]
            inserted[table] = [[row[i] for i in positions] for row in rows]
        return inserted

    # Worker thread.
    def rollback(self, job_id: str) -> dict[str, Any]:
        """N8 §7 rule 5: remove exactly the rows this job inserted; deduplicated rows stay."""
        store = self._runtime().store
        ensure_schema(store)
        with store.transaction() as tx:
            row = tx.execute(f"SELECT job_id,status,stage,error_json,rolled_back,result_json,created_at,updated_at "
                             f"FROM {JOB_TABLE} WHERE job_id=?", (job_id,)).fetchone()
            job = _decode(row)
            if job is None:
                raise HTTPException(404, detail={"code": "NOT_FOUND"})
            if job["status"] != "succeeded" or job.get("rolled_back_at"):
                raise invalid("JOB_NOT_ROLLBACKABLE")
            audit = _audit(tx, job_id)
            if audit is None:
                raise invalid("AUDIT_MISSING")
            for table in reversed(IMPORTED_TABLES):
                keys = audit["inserted"].get(table) or []
                if not keys:
                    continue
                pk = _columns(tx, table)[1]
                where = " AND ".join(f'"{column}"=?' for column in pk)
                tx.executemany(f'DELETE FROM "{table}" WHERE {where}', [tuple(key) for key in keys])
            rolled_at = _iso(_now())
            tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                       (rolled_at, AUDIT_ROLLBACK, job_id,
                        json.dumps({"job_id": job_id, "rolled_back_at": rolled_at}, ensure_ascii=False)))
            return _write_job(tx, job_id, rolled_back=True, rolled_back_at=rolled_at)

    async def drain(self) -> None:
        """Lifespan exit: an import holds the Core store until it ends; wait for it."""
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)


def public_job(job: dict[str, Any]) -> dict[str, Any]:
    fields = ("job_id", "status", "stage", "error", "rolled_back", "created_at", "updated_at", "source_revision",
              "target_role_id", "scope_mapping", "imported_at", "rolled_back_at", "counts", "totals",
              "deduplicated_count", "conflicts",
              "recovered_after_process_restart")
    return {key: job.get(key) for key in fields}


__all__ = ["DataImportManager", "ImportError_", "FORMAT", "ROLE_SCOPED", "MEMORY_CHILDREN", "NOT_IMPORTED",
           "IMPORTED_TABLES", "public_job", "recover", "validate_source"]
