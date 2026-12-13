"""Desktop K49 (D27 §1–§4): the thought pool.

What she read (a link someone sent her, later a Bilibili video), one first-person thought
about it, kept 7 days. One row per role and cleaned URL: receiving the same link again only
refreshes ``expires_at``. ``excerpt`` stays in this table (never in memory) so she can talk
about it later without making things up. ``shared_to`` lists who got it and how
(``proactive`` or ``asked``); the same person never gets the same thought twice.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from . import migration
from .watched_migration import WATCHED, has_column

KEEP_DAYS = 7
TITLE_MAX_CHARS = 120
EXCERPT_MAX_CHARS = 600
THOUGHT_MAX_CHARS = 120
SOURCES = ("user_shared", "bilibili")
STATUSES = ("pending", "shared", "expired")
SHARE_VIA = ("proactive", "asked")


def thought_id(role_id: str, url: str) -> str:
    return hashlib.sha256(f"{role_id}{url}".encode("utf-8")).hexdigest()[:16]


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Thought:
    thought_id: str
    role_id: str
    source: str
    from_entity_id: str | None
    url: str
    title: str
    excerpt: str
    thought: str
    status: str
    shared_to: tuple[dict[str, str], ...]
    created_at: str
    expires_at: str
    # D28 §5 (K59): native / frames / text_only for a video she watched; None otherwise.
    watched: str | None = None

    def shared_with(self, entity_id: str) -> bool:
        return any(item.get("entity_id") == entity_id for item in self.shared_to)


class ThoughtPool:
    """Reads and writes ``thought_pool`` on the runtime's SQLite store."""

    def __init__(self, store) -> None:
        self.store = store

    def ready(self) -> bool:
        try:
            conn = self.store._ensure_open()
        except Exception:
            return False
        with self.store._lock:
            # K59: the table and its ``watched`` column (added by the k59 startup migration).
            return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thought_pool'").fetchone() \
                is not None and has_column(conn)

    def _rows(self, sql: str, args: tuple[Any, ...]) -> list[Thought]:
        if not self.ready():
            return []
        conn = self.store._ensure_open()
        with self.store._lock:
            rows = conn.execute(sql, args).fetchall()
        return [self._thought(row) for row in rows]

    @staticmethod
    def _thought(row) -> Thought:
        try:
            shared = tuple(item for item in json.loads(row[9] or "[]") if isinstance(item, dict))
        except ValueError:
            shared = ()
        return Thought(thought_id=row[1], role_id=row[0], source=row[2], from_entity_id=row[3], url=row[4],
                       title=row[5], excerpt=row[6], thought=row[7], status=row[8], shared_to=shared,
                       created_at=row[10], expires_at=row[11], watched=row[12])

    _COLUMNS = ("role_id,thought_id,source,from_entity_id,url,title,excerpt,thought,status,shared_to,"
                "created_at,expires_at,watched")

    def add(self, *, role_id: str, source: str, url: str, title: str, excerpt: str, thought: str,
            from_entity_id: str | None, now: datetime, watched: str | None = None) -> tuple[Thought, bool]:
        """Insert, or refresh ``expires_at`` of the same role + URL. Returns (thought, created)."""
        if source not in SOURCES:
            raise ValueError("thought_source_invalid")
        if watched is not None and watched not in WATCHED:
            raise ValueError("thought_watched_invalid")
        if not self.ready():
            raise RuntimeError("thought_pool_schema_missing")
        key = thought_id(role_id, url)
        expires = _iso(now + timedelta(days=KEEP_DAYS))
        with self.store.transaction() as tx:
            row = tx.execute("SELECT status FROM thought_pool WHERE role_id=? AND thought_id=?", (role_id, key)).fetchone()
            if row is None:
                tx.execute(f"INSERT INTO thought_pool({self._COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (role_id, key, source, from_entity_id, url, title[:TITLE_MAX_CHARS],
                            excerpt[:EXCERPT_MAX_CHARS], thought[:THOUGHT_MAX_CHARS], "pending", "[]", _iso(now),
                            expires, watched))
                created = True
            else:
                # Seen again: keep the first thought; only the 7 days start over (and it is live again).
                status = "pending" if row[0] == "expired" else row[0]
                tx.execute("UPDATE thought_pool SET expires_at=?, status=? WHERE role_id=? AND thought_id=?",
                           (expires, status, role_id, key))
                created = False
        return self.get(role_id, key), created

    def get(self, role_id: str, key: str) -> Thought | None:
        found = self._rows(f"SELECT {self._COLUMNS} FROM thought_pool WHERE role_id=? AND thought_id=?", (role_id, key))
        return found[0] if found else None

    def live(self, role_id: str, *, now: datetime, limit: int = 50) -> list[Thought]:
        """Not expired, newest first."""
        return self._rows(f"SELECT {self._COLUMNS} FROM thought_pool WHERE role_id=? AND status IN ('pending','shared') "
                          "AND expires_at>? ORDER BY created_at DESC LIMIT ?", (role_id, _iso(now), int(limit)))

    def listing(self, role_id: str, *, status: str | None = None, limit: int = 50) -> list[Thought]:
        if status is not None and status not in STATUSES:
            raise ValueError("thought_status_invalid")
        if status is None:
            return self._rows(f"SELECT {self._COLUMNS} FROM thought_pool WHERE role_id=? ORDER BY created_at DESC LIMIT ?",
                              (role_id, int(limit)))
        return self._rows(f"SELECT {self._COLUMNS} FROM thought_pool WHERE role_id=? AND status=? "
                          "ORDER BY created_at DESC LIMIT ?", (role_id, status, int(limit)))

    def counts(self, role_id: str) -> dict[str, int]:
        result = {status: 0 for status in STATUSES}
        if not self.ready():
            return result
        conn = self.store._ensure_open()
        with self.store._lock:
            for status, count in conn.execute("SELECT status, COUNT(*) FROM thought_pool WHERE role_id=? GROUP BY status",
                                              (role_id,)).fetchall():
                if status in result:
                    result[status] = int(count)
        return result

    def for_recipient(self, role_id: str, entity_id: str, *, now: datetime) -> list[Thought]:
        """Live thoughts this person may get: not theirs, not already given to them."""
        return [item for item in self.live(role_id, now=now)
                if item.from_entity_id != entity_id and not item.shared_with(entity_id)]

    def record_share(self, role_id: str, key: str, entity_id: str, *, via: str, now: datetime) -> bool:
        """Remember that ``entity_id`` got this thought. False when it already had it."""
        if via not in SHARE_VIA:
            raise ValueError("thought_share_via_invalid")
        if not self.ready():
            return False
        with self.store.transaction() as tx:
            row = tx.execute("SELECT shared_to, status FROM thought_pool WHERE role_id=? AND thought_id=?",
                             (role_id, key)).fetchone()
            if row is None:
                return False
            try:
                shared = [item for item in json.loads(row[0] or "[]") if isinstance(item, dict)]
            except ValueError:
                shared = []
            if any(item.get("entity_id") == entity_id for item in shared):
                return False
            shared.append({"entity_id": entity_id, "via": via, "at": _iso(now)})
            status = "shared" if row[1] == "pending" else row[1]
            tx.execute("UPDATE thought_pool SET shared_to=?, status=? WHERE role_id=? AND thought_id=?",
                       (json.dumps(shared, ensure_ascii=False), status, role_id, key))
        return True

    def proactive_shares_since(self, role_id: str, since: datetime) -> int:
        """How many proactive shares (all people together) happened at or after ``since``."""
        cutoff = _iso(since)
        total = 0
        for item in self._rows(f"SELECT {self._COLUMNS} FROM thought_pool WHERE role_id=? AND shared_to!='[]'", (role_id,)):
            total += sum(1 for share in item.shared_to if share.get("via") == "proactive"
                         and str(share.get("at") or "") >= cutoff)
        return total

    def expire(self, *, now: datetime) -> dict[str, int]:
        """Mark everything past its 7 days ``expired``; returns the count per role."""
        if not self.ready():
            return {}
        current = _iso(now)
        with self.store.transaction() as tx:
            rows = tx.execute("SELECT role_id, COUNT(*) FROM thought_pool WHERE status!='expired' AND expires_at<=? "
                              "GROUP BY role_id", (current,)).fetchall()
            if rows:
                tx.execute("UPDATE thought_pool SET status='expired' WHERE status!='expired' AND expires_at<=?", (current,))
        return {str(role): int(count) for role, count in rows}


__all__ = ["EXCERPT_MAX_CHARS", "KEEP_DAYS", "SHARE_VIA", "SOURCES", "STATUSES", "THOUGHT_MAX_CHARS", "Thought",
           "ThoughtPool", "thought_id", "migration"]
