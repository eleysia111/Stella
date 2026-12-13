"""Desktop K43: rebuild the text of episodes written from duplicate or placeholder events.

Before K37 every inbound turn wrote each message's source event and then the whole turn once
more (``turn:…``), and media placeholders such as 「[对方发来一个表情]」 entered source events.
Episodes consolidated from those repeat each sentence. K37 stopped both for new data and
marked the old ``turn:`` events; this one-time migration rewrites the episodes built from them.

Which episodes: a source is a K37-retired ``turn:`` event, the text repeats a sentence, or the
text carries a media placeholder. How: the text is recomputed from the episode's own source
events (retired ``turn:`` events left out), with placeholders removed and repeated statements
dropped, in the same ``；``-joined form and length limit as consolidation. Episodes with no
linked sources (the oldest batch) are cleaned from their own text the same way. A rewritten
episode's micro-story goes back to pending unless one was already generated. No source event
or episode is deleted.

``migrate(store, backup_dir=..., dry_run=...)`` follows D24 §6.1 like K37: a dry run only
counts; otherwise the database is backed up first (``stella-pre-k43.sqlite3``, once, only when
something changes), every row changes in ONE transaction, and the run is recorded in
``role_scope_contract_migrations`` (version ``k43-episode-rebuild``). Reports hold counts only.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .memory.pipeline import _aggregate_event_text
from .person_migration import MigrationError
from .turn_event_migration import EXCLUDED

VERSION = "k43-episode-rebuild"
BACKUP_NAME = "stella-pre-k43.sqlite3"
SUMMARY_MAX_CHARS = 600
EPISODE_SOURCES = ("stella.consolidation", "consolidation")

# What K37's ``memory_text`` never lets into memory: the conversation-only media placeholders
# (「[对方发来一个表情]」, 「…打不开，看不到内容」) and the bare attachment labels of older versions.
_PLACEHOLDER = re.compile(r"\[对方发来[^\[\]]*\]|\[(?:image|sticker)(?:\s[^\[\]]*)?\]")
_SPLIT = re.compile(r"[；;\n]+")
_KEY_NOISE = re.compile(r"[\s。！？!?，,、；;：:]+")
# Micro-story fields reset when the text under a story changes (a generated one stays).
_NARRATIVE_FIELDS = ("narrative", "narrative_kind", "narrative_reason", "narrative_timeout_seconds",
                     "narrative_backfill_attempts", "narrative_backfilled_at")


def _done(conn) -> bool:
    return conn.execute("SELECT 1 FROM role_scope_contract_migrations WHERE version=?", (VERSION,)).fetchone() is not None


def _key(text: str) -> str:
    return _KEY_NOISE.sub("", text).casefold()


def clean(text: str) -> str:
    """One statement without placeholders, on one line."""
    return " ".join(_PLACEHOLDER.sub(" ", text or "").split()).strip(" ；;")


def _statements(texts: list[str]) -> list[str]:
    """Cleaned, deduplicated statements in order.

    A statement that is only other statements put together (the old whole-turn event, its
    lines joined by spaces) is dropped too, so each sentence stays exactly once."""
    cleaned = [item for item in (clean(text) for text in texts) if _key(item)]
    keys = {_key(item) for item in cleaned}
    kept: list[str] = []
    seen: set[str] = set()
    for item in cleaned:
        key = _key(item)
        parts = [_key(part) for part in item.split()]
        parts = [part for part in parts if part]
        if len(parts) >= 2 and all(part in keys and part != key for part in parts):
            continue
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept


def _repeats(content: str) -> bool:
    """The text says one sentence more than once (as a statement or inside a joined one)."""
    fragments = [_key(part) for statement in _SPLIT.split(content or "") for part in statement.split()]
    fragments = [part for part in fragments if len(part) >= 2]
    return len(fragments) != len(set(fragments))


def _sources(conn, episode_id: str) -> list[tuple[str, dict, bool]]:
    """(content, metadata, retired) of the episode's linked source events, in the order they were said.

    The message time comes first: ``created_at`` has whole seconds only, so messages of one
    turn often share it."""
    rows = conn.execute(
        """SELECT m.memory_id, m.content, m.metadata_json,
                  EXISTS(SELECT 1 FROM events e WHERE e.memory_id=m.memory_id AND e.event_id LIKE 'turn:%')
           FROM consolidation_sources cs JOIN memories m ON m.memory_id=cs.source_memory_id
           WHERE cs.summary_memory_id=?
           ORDER BY COALESCE((SELECT MIN(e.occurred_at) FROM events e WHERE e.memory_id=m.memory_id), m.created_at),
                    m.created_at, m.memory_id""", (episode_id,)).fetchall()
    found = []
    for _memory_id, content, metadata_json, is_turn in rows:
        try:
            metadata = json.loads(metadata_json or "{}")
        except ValueError:
            metadata = {}
        found.append((str(content or ""), metadata, bool(is_turn) or metadata.get("consolidation_excluded") == EXCLUDED))
    return found


def _plan(conn) -> list[dict[str, Any]]:
    """Every episode with its decision: ``rebuilt`` (with new values), ``unchanged`` or ``skipped``."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"memories", "consolidation_sources", "events"} <= tables:
        return []
    marks = ",".join("?" for _ in EPISODE_SOURCES)
    rows = conn.execute(
        f"""SELECT memory_id, content, metadata_json FROM memories
            WHERE layer='episodic' AND lifecycle!='tombstoned' AND source IN ({marks})
            ORDER BY created_at, memory_id""", EPISODE_SOURCES).fetchall()
    plan = []
    for memory_id, content, metadata_json in rows:
        content = str(content or "")
        sources = _sources(conn, str(memory_id))
        retired = any(item[2] for item in sources)
        if not (retired or _repeats(content) or _PLACEHOLDER.search(content)):
            continue
        usable = [text for text, _metadata, is_retired in sources if not is_retired]
        inputs = usable if usable else _SPLIT.split(content)
        statements = _statements(inputs)
        if not statements:
            plan.append({"memory_id": memory_id, "action": "skipped"})  # nothing but placeholders
            continue
        text, unique, duplicates = _aggregate_event_text([SimpleNamespace(content=item) for item in statements],
                                                         SUMMARY_MAX_CHARS)
        if text == content:
            plan.append({"memory_id": memory_id, "action": "unchanged"})
            continue
        try:
            metadata = json.loads(metadata_json or "{}")
        except ValueError:
            metadata = {}
        written = sum(1 for item in inputs if _key(clean(item)))
        plan.append({"memory_id": memory_id, "action": "rebuilt", "content": text, "metadata": metadata,
                     "unique": unique, "duplicates": duplicates + written - len(statements)})
    return plan


def rebuild(conn, *, now: str | None = None) -> dict[str, int]:
    """Rewrite the episodes on ``conn`` (no commit, no backup); returns the counts.

    The data import applies it to its staged copy too, so an old database imported later
    compares equal to the episodes this migration already rewrote."""
    stamp = now or datetime.now(timezone.utc).isoformat()
    counts = {"rebuilt": 0, "skipped": 0, "unchanged": 0}
    for item in _plan(conn):
        counts[item["action"]] += 1
        if item["action"] != "rebuilt":
            continue
        metadata = item["metadata"]
        consolidation = metadata.get("consolidation")
        if not isinstance(consolidation, dict):
            consolidation = metadata["consolidation"] = {}
        consolidation.update({"unique_statement_count": item["unique"],
                              "duplicate_statement_count": max(0, item["duplicates"]),
                              "rebuilt_by": VERSION, "rebuilt_at": stamp})
        if consolidation.get("narrative_status") != "generated":
            for name in _NARRATIVE_FIELDS:
                consolidation.pop(name, None)
            consolidation["narrative_status"] = "pending"
        conn.execute("UPDATE memories SET content=?, metadata_json=? WHERE memory_id=?",
                     (item["content"], json.dumps(metadata, ensure_ascii=False), item["memory_id"]))
    return counts


def migrate(store, *, backup_dir: str | Path | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Rewrite (or count) the affected episodes. Raises ``MigrationError`` with a fixed code."""
    conn = store._ensure_open()
    with store._lock:
        if _done(conn):
            return {"state": "done", "version": VERSION, "dry_run": dry_run}
        plan = _plan(conn)
        counts = {action: sum(1 for item in plan if item["action"] == action)
                  for action in ("rebuilt", "skipped", "unchanged")}
        report = {"state": "planned" if dry_run else "migrated", "version": VERSION, "dry_run": dry_run, **counts}
        if dry_run:
            return report
    if backup_dir is not None and counts["rebuilt"]:
        target = Path(backup_dir) / BACKUP_NAME
        if not target.exists():
            try:
                store.backup(target)
            except Exception as exc:
                raise MigrationError("backup_failed") from exc
        report["backup"] = BACKUP_NAME
    with store.transaction() as tx:
        report.update(rebuild(tx))
        tx.execute("INSERT OR IGNORE INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                   (VERSION, store.default_role_id, datetime.now(timezone.utc).isoformat()))
    return report


__all__ = ["BACKUP_NAME", "VERSION", "clean", "migrate", "rebuild"]
