"""Persistent, conversation-scoped chat history owned by Stella.

Chat history is deliberately separate from long-term memory.  A message can
be useful for continuity without becoming a durable fact about the user.
"""

from __future__ import annotations

import hashlib
import base64
import json
import re
import sqlite3
import threading
import os
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


def _normalize_timestamp(value: str | None) -> str:
    if value is None or not str(value).strip():
        return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("occurred_at must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("occurred_at must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class ConversationMessage:
    message_id: str
    scope_id: str
    conversation_id: str
    entity_id: str
    role: str
    text: str
    occurred_at: str = ""
    sender_id: str = ""
    content_kinds: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    role_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("message_id", "scope_id", "conversation_id", "entity_id", "text"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            object.__setattr__(self, name, value.strip())
        if self.role not in {"user", "assistant", "system"}:
            raise ValueError("role must be user, assistant, or system")
        object.__setattr__(self, "occurred_at", _normalize_timestamp(self.occurred_at))
        object.__setattr__(self, "sender_id", str(self.sender_id or "").strip())
        object.__setattr__(self, "content_kinds", tuple(dict.fromkeys(str(item).strip() for item in self.content_kinds if str(item).strip())))
        object.__setattr__(self, "metadata", dict(self.metadata))
        if self.role_id is not None:
            if not isinstance(self.role_id, str) or not self.role_id.strip():
                raise ValueError("role_id must be non-empty when provided")
            object.__setattr__(self, "role_id", self.role_id.strip())


@dataclass(frozen=True)
class HistoryItem:
    message: ConversationMessage
    score: float = 0.0
    lexical_score: float = 0.0
    recency_score: float = 0.0


@dataclass(frozen=True)
class HistorySearchResult:
    status: str
    route_mode: str
    query: str
    items: tuple[HistoryItem, ...] = ()
    candidate_count: int = 0
    diagnostic: str | None = None


@dataclass(frozen=True)
class ConversationSummary:
    scope_id: str
    conversation_id: str
    entity_id: str
    conversation_kind: str
    last_inbound_at: str
    last_inbound_text: str


class ConversationHistoryStore:
    """A bounded local history index with strict conversation isolation."""

    def __init__(self, path: str | Path, *, default_role_id: str = "stella") -> None:
        self.path = Path(path).expanduser()
        self.default_role_id = self._normalize_role_id(default_role_id)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> "ConversationHistoryStore":
        with self._lock:
            if self._conn is not None:
                return self
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    message_id TEXT NOT NULL,
                    role_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    content_kinds_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    PRIMARY KEY(role_id, scope_id, conversation_id, entity_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS conversation_inbox (
                    role_id TEXT NOT NULL, scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    payload TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(role_id, scope_id, conversation_id, entity_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS conversation_context_summaries (
                    role_id TEXT NOT NULL, scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL, through_seq INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    PRIMARY KEY(role_id, scope_id, conversation_id, entity_id)
                );
                CREATE TABLE IF NOT EXISTS proactive_share_events (
                    role_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    details TEXT NOT NULL,
                    source TEXT NOT NULL,
                    url TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    expires_at TEXT,
                    share_value REAL NOT NULL DEFAULT 0,
                    tier_floor TEXT NOT NULL DEFAULT 'acquaintance',
                    mood_delta REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(role_id, event_id)
                );
                """
            )
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(proactive_share_events)").fetchall()}
            if "expires_at" not in columns:
                self._conn.execute("ALTER TABLE proactive_share_events ADD COLUMN expires_at TEXT")
            if "share_value" not in columns:
                self._conn.execute("ALTER TABLE proactive_share_events ADD COLUMN share_value REAL NOT NULL DEFAULT 0")
            if "tier_floor" not in columns:
                self._conn.execute("ALTER TABLE proactive_share_events ADD COLUMN tier_floor TEXT NOT NULL DEFAULT 'acquaintance'")
            if "mood_delta" not in columns:
                self._conn.execute("ALTER TABLE proactive_share_events ADD COLUMN mood_delta REAL NOT NULL DEFAULT 0")
            self._ensure_role_schema()
            self._conn.commit()
            return self

    def _ensure_role_schema(self) -> None:
        """Claim legacy rows once, retaining message rowids used as watermarks."""
        conn = self._ensure_open()
        tables = {
            "conversation_messages": ("scope_id,conversation_id,entity_id,message_id", "message_id TEXT NOT NULL,scope_id TEXT NOT NULL,conversation_id TEXT NOT NULL,entity_id TEXT NOT NULL,role TEXT NOT NULL,text TEXT NOT NULL,occurred_at TEXT NOT NULL,sender_id TEXT NOT NULL,content_kinds_json TEXT NOT NULL,metadata_json TEXT NOT NULL"),
            "conversation_inbox": ("scope_id,conversation_id,entity_id,message_id", "scope_id TEXT NOT NULL,conversation_id TEXT NOT NULL,entity_id TEXT NOT NULL,message_id TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL"),
            "conversation_context_summaries": ("scope_id,conversation_id,entity_id", "scope_id TEXT NOT NULL,conversation_id TEXT NOT NULL,entity_id TEXT NOT NULL,through_seq INTEGER NOT NULL,summary TEXT NOT NULL"),
            "proactive_share_events": ("event_id", "event_id TEXT NOT NULL,scope_id TEXT NOT NULL,conversation_id TEXT NOT NULL,entity_id TEXT NOT NULL,title TEXT NOT NULL,details TEXT NOT NULL,source TEXT NOT NULL,url TEXT NOT NULL,occurred_at TEXT NOT NULL,expires_at TEXT,share_value REAL NOT NULL DEFAULT 0,tier_floor TEXT NOT NULL DEFAULT 'acquaintance',mood_delta REAL NOT NULL DEFAULT 0"),
        }
        conn.execute("SAVEPOINT history_role_migration")
        try:
            for table, (key, definition) in tables.items():
                info = conn.execute(f"PRAGMA table_info({table})").fetchall()
                primary_key = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
                has_role_id = any(row[1] == "role_id" for row in info)
                if primary_key == ["role_id", *key.split(",")]:
                    conn.execute(
                        f"UPDATE {table} SET role_id=? WHERE role_id IS NULL OR trim(role_id)=''",
                        (self.default_role_id,),
                    )
                    continue
                columns = ",".join(part.split()[0] for part in definition.split(","))
                role_expression = "COALESCE(NULLIF(trim(role_id),''),?)" if has_role_id else "?"
                conn.execute(f"CREATE TABLE {table}_role_scoped ({definition},role_id TEXT NOT NULL,PRIMARY KEY(role_id,{key}))")
                conn.execute(
                    f"INSERT INTO {table}_role_scoped(rowid,{columns},role_id) SELECT rowid,{columns},{role_expression} FROM {table}",
                    (self.default_role_id,),
                )
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"ALTER TABLE {table}_role_scoped RENAME TO {table}")
            conn.execute("DROP INDEX IF EXISTS idx_conversation_messages_scope")
            conn.execute("CREATE INDEX idx_conversation_messages_scope ON conversation_messages(role_id,scope_id,conversation_id,entity_id,occurred_at)")
            conn.execute("DROP INDEX IF EXISTS idx_proactive_share_events_target")
            conn.execute("CREATE INDEX idx_proactive_share_events_target ON proactive_share_events(role_id,scope_id,conversation_id,entity_id,occurred_at)")
        except BaseException:
            conn.execute("ROLLBACK TO history_role_migration")
            raise
        finally:
            conn.execute("RELEASE history_role_migration")

    @staticmethod
    def _normalize_role_id(role_id: str) -> str:
        if not isinstance(role_id, str) or not role_id.strip():
            raise ValueError("role_id must be non-empty")
        return role_id.strip()

    def _role_id(self, role_id: str | None) -> str:
        return self._normalize_role_id(self.default_role_id if role_id is None else role_id)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.commit()
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "ConversationHistoryStore":
        return self.open()

    def __exit__(self, *_: object) -> None:
        self.close()

    def append(self, message: ConversationMessage, *, role_id: str | None = None) -> ConversationMessage:
        if not isinstance(message, ConversationMessage):
            raise TypeError("message must be ConversationMessage")
        role_id = self._role_id(message.role_id if role_id is None else role_id)
        if message.role_id != role_id:
            message = replace(message, role_id=role_id)
        conn = self._ensure_open()
        with self._lock:
            existing = conn.execute(
                "SELECT * FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?",
                (role_id, message.scope_id, message.conversation_id, message.entity_id, message.message_id),
            ).fetchone()
            if existing is not None:
                prior = self._row_to_message(existing)
                if prior != message:
                    raise ValueError("history message id was reused with different content")
                return prior
            conn.execute(
                "INSERT INTO conversation_messages(message_id,role_id,scope_id,conversation_id,entity_id,role,text,occurred_at,sender_id,content_kinds_json,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    message.message_id,
                    role_id,
                    message.scope_id,
                    message.conversation_id,
                    message.entity_id,
                    message.role,
                    message.text,
                    message.occurred_at,
                    message.sender_id,
                    json.dumps(list(message.content_kinds), ensure_ascii=False),
                    json.dumps(dict(message.metadata), ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.commit()
        return message

    def stage_inbound(self, inbound, *, prepared: bool = False, role_id: str | None = None) -> bool:
        """Persist a safe replay value before the transport callback returns."""
        from .media import MediaKind
        from .media.links import LINK_METADATA_KEYS

        media = []
        for item in inbound.attachments:
            descriptor = {"kind": item.kind.value, "filename": item.filename,
                          "mime_type": item.mime_type, "caption": item.caption, "size": item.size,
                          "metadata": {key: value for key, value in item.metadata.items()
                                       if key in {"document_text", "document_format", "document_truncated", "document_extraction_error", "media_preparation_error",
                                                  # Desktop K32: the D17 status decides the prompt label; a recovered
                                                  # message must read exactly as it did the first time.
                                                  "media_available", "media_status", "media_status_reason"}
                                       # Desktop K48: the link card and what reading it found.
                                       or key in LINK_METADATA_KEYS}}
            if item.kind in {MediaKind.IMAGE, MediaKind.STICKER} and prepared and item.url.startswith("data:image/"):
                header, encoded = item.url.split(",", 1)
                raw = base64.b64decode(encoded, validate=True)
                if len(raw) > 10 * 1024 * 1024:
                    raise ValueError("history_media_too_large")
                digest = hashlib.sha256(raw).hexdigest()
                folder = self.path.parent / "conversation_media"
                folder.mkdir(parents=True, exist_ok=True)
                target = folder / digest
                if not target.exists():
                    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as cache:
                        temporary = Path(cache.name)
                        try:
                            cache.write(raw)
                        except BaseException:
                            cache.close()
                            temporary.unlink(missing_ok=True)
                            raise
                    try:
                        os.replace(temporary, target)
                    finally:
                        temporary.unlink(missing_ok=True)
                descriptor["cache_key"] = digest
                descriptor["mime_type"] = header[5:].split(";", 1)[0]
            media.append(descriptor)
        role_id = self._inbound_role(inbound, role_id)
        payload = {"message_id": inbound.message_id, "scope_id": inbound.scope_id,
                   "entity_id": inbound.entity_id, "text": inbound.text,
                   "received_at": inbound.received_at, "sender_id": inbound.sender_id,
                   "conversation_kind": inbound.conversation_kind,
                   "metadata": {"conversation_id": str(inbound.metadata.get("conversation_id") or inbound.scope_id), "role_id": role_id},
                   "media": media}
        key = (role_id, inbound.scope_id, payload["metadata"]["conversation_id"], inbound.entity_id, inbound.message_id)
        with self._lock:
            conn = self._ensure_open()
            existing = conn.execute("SELECT state FROM conversation_inbox WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?", key).fetchone()
            if existing and (not prepared or existing["state"] in {"done", "prepared"}):
                return False
            conn.execute("INSERT INTO conversation_inbox(role_id,scope_id,conversation_id,entity_id,message_id,payload,state) VALUES(?,?,?,?,?,?,?) ON CONFLICT(role_id,scope_id,conversation_id,entity_id,message_id) DO UPDATE SET payload=excluded.payload,state=excluded.state",
                         (*key, json.dumps(payload, ensure_ascii=False), "prepared" if prepared else "observed"))
            if not existing:
                message = ConversationMessage(
                    message_id=inbound.message_id, scope_id=inbound.scope_id, conversation_id=key[2],
                    entity_id=inbound.entity_id, role="user", text=inbound.prompt_text() or "[empty inbound message]",
                    occurred_at=inbound.received_at, sender_id=inbound.sender_id or inbound.entity_id,
                    content_kinds=inbound.content_kinds,
                    metadata={"media": media, "conversation_kind": inbound.conversation_kind},
                    role_id=role_id,
                )
                conn.execute("INSERT OR IGNORE INTO conversation_messages(message_id,role_id,scope_id,conversation_id,entity_id,role,text,occurred_at,sender_id,content_kinds_json,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (message.message_id, role_id, message.scope_id, message.conversation_id, message.entity_id, message.role,
                     message.text, message.occurred_at, message.sender_id, json.dumps(list(message.content_kinds)),
                     json.dumps(dict(message.metadata), ensure_ascii=False)))
            conn.commit()
        return True

    def persist_prepared_inbound(self, inbound, *, role_id: str | None = None) -> None:
        role_id = self._inbound_role(inbound, role_id)
        self.stage_inbound(inbound, prepared=True, role_id=role_id)
        key = (role_id, inbound.scope_id, str(inbound.metadata.get("conversation_id") or inbound.scope_id), inbound.entity_id, inbound.message_id)
        row = self._query("SELECT payload FROM conversation_inbox WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?", key)[0]
        payload = json.loads(row["payload"])
        with self._lock:
            conn = self._ensure_open()
            old = conn.execute("SELECT metadata_json FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?", key).fetchone()
            metadata = {**(json.loads(old[0]) if old else {}), "media": payload["media"], "conversation_kind": inbound.conversation_kind}
            conn.execute("UPDATE conversation_messages SET text=?, metadata_json=? WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?",
                         (inbound.prompt_text() or "[empty inbound message]", json.dumps(metadata, ensure_ascii=False), *key))
            conn.commit()

    def recover_inbound(self, *, role_id: str | None = None):
        from .media import MediaAttachment, NormalizedInbound
        from .media.unavailable import mark_media_status

        recovered = []
        role_id = self._role_id(role_id)
        for row in self._query("SELECT payload,state FROM conversation_inbox WHERE role_id=? AND state != 'done' ORDER BY rowid", (role_id,)):
            payload = json.loads(row["payload"])
            payload["metadata"]["role_id"] = role_id
            key = (role_id, payload["scope_id"], payload["metadata"]["conversation_id"], payload["entity_id"])
            original = self._query("SELECT metadata_json FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?",
                (*key, payload["message_id"]))
            assigned_turn = json.loads(original[0][0]).get("turn_id") if original else None
            already_delivered = assigned_turn and any(
                json.loads(value[0]).get("turn_id") == assigned_turn
                for value in self._query("SELECT metadata_json FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND role='assistant'", key)
            )
            if row["state"] == "failed" and original:
                already_delivered = already_delivered or bool(self._query(
                    "SELECT 1 FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND role='assistant' "
                    "AND rowid > (SELECT rowid FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?) LIMIT 1",
                    (*key, *key, payload["message_id"])))
            attachments = []
            for value in payload.pop("media"):
                value = dict(value)
                digest = value.pop("cache_key", "")
                value["url"] = self.media_url(digest, value["mime_type"]) if digest else ""
                if row["state"] == "observed":
                    value["metadata"] = {**value["metadata"], "document_extraction_error": "media_interrupted_before_preparation"}
                attachments.append(MediaAttachment(**value))
            # Desktop K32: rows staged before the status was persisted get it recomputed.
            inbound = mark_media_status(NormalizedInbound(**payload, attachments=tuple(attachments)))
            if already_delivered:
                self.finish_inbound((inbound,))
            else:
                recovered.append(inbound)
        return tuple(recovered)

    def inbound_state(self, inbound, *, role_id: str | None = None) -> str | None:
        owner = self._inbound_role(inbound, role_id)
        row = self._query(
            "SELECT state FROM conversation_inbox WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?",
            (owner, inbound.scope_id, str(inbound.metadata.get("conversation_id") or inbound.scope_id),
             inbound.entity_id, inbound.message_id),
        )
        return str(row[0][0]) if row else None

    def finish_inbound(self, messages, *, role_id: str | None = None) -> None:
        self._set_inbound_state(messages, "done", role_id=role_id)

    def fail_inbound(self, messages, *, role_id: str | None = None) -> None:
        # Retain for restart recovery, but expose it as past unanswered speech
        # rather than hiding it indefinitely as currently buffered input.
        self._set_inbound_state(messages, "failed", role_id=role_id)

    def _set_inbound_state(self, messages, state: str, *, role_id: str | None = None) -> None:
        with self._lock:
            conn = self._ensure_open()
            for item in messages:
                conn.execute("UPDATE conversation_inbox SET state=? WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?",
                             (state, self._inbound_role(item, role_id), item.scope_id, str(item.metadata.get("conversation_id") or item.scope_id), item.entity_id, item.message_id))
            conn.commit()

    def pending_message_ids(self, *, scope_id: str, conversation_id: str, entity_id: str, role_id: str | None = None) -> set[str]:
        return {row[0] for row in self._query("SELECT message_id FROM conversation_inbox WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND state IN ('observed','prepared')",
                                           (self._role_id(role_id), scope_id, conversation_id, entity_id))}

    def assign_turn(self, messages, turn_id: str, *, role_id: str | None = None) -> None:
        with self._lock:
            conn = self._ensure_open()
            for item in messages:
                conversation = str(item.metadata.get("conversation_id") or item.scope_id)
                key = (self._inbound_role(item, role_id), item.scope_id, conversation, item.entity_id, item.message_id)
                row = conn.execute("SELECT metadata_json FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?", key).fetchone()
                if row:
                    metadata = {**json.loads(row[0]), "turn_id": turn_id}
                    conn.execute("UPDATE conversation_messages SET metadata_json=? WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND message_id=?",
                                 (json.dumps(metadata, ensure_ascii=False), *key))
            conn.commit()

    def _inbound_role(self, inbound, role_id: str | None) -> str:
        return self._role_id(inbound.metadata.get("role_id") if role_id is None else role_id)

    def media_url(self, digest: str, mime_type: str) -> str:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            return ""
        try:
            raw = (self.path.parent / "conversation_media" / digest).read_bytes()
        except OSError:
            return ""
        if len(raw) > 10 * 1024 * 1024:
            return ""
        return f"data:{mime_type};base64," + base64.b64encode(raw).decode("ascii")

    def transcript(self, *, scope_id: str, conversation_id: str, entity_id: str,
                   after: int = 0, before: int | None = None, limit: int = 512,
                   newest: bool = True, role_id: str | None = None) -> tuple[tuple[int, ConversationMessage], ...]:
        clauses, args = self._scope_clause(scope_id, conversation_id, entity_id, role_id=role_id)
        clauses.append("rowid > ?")
        args.append(after)
        if before is not None:
            clauses.append("rowid < ?")
            args.append(before)
        order = "DESC" if newest else "ASC"
        rows = self._query("SELECT rowid AS seq,* FROM conversation_messages WHERE " + " AND ".join(clauses)
                           + f" ORDER BY rowid {order} LIMIT ?", (*args, limit))
        values = tuple((int(row["seq"]), self._row_to_message(row)) for row in rows)
        return tuple(reversed(values)) if newest else values

    # ---- Desktop D26 (K39): natural closure of a private chat ------------------------------
    def _closures_ready(self) -> bool:
        return self._query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_closures'", ()) != []

    def closure(self, *, scope_id: str, conversation_id: str, entity_id: str,
                role_id: str | None = None) -> dict[str, Any] | None:
        """This conversation's closure record, or None (also before the K39 migration ran)."""
        if not self._closures_ready():
            return None
        rows = self._query("SELECT state,reason,summary,decided_at,proactive_hold_until FROM conversation_closures "
                           "WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=?",
                           (self._role_id(role_id), scope_id, conversation_id, entity_id))
        return dict(rows[0]) if rows else None

    def save_closure(self, *, scope_id: str, conversation_id: str, entity_id: str, state: str, reason: str,
                     summary: str, decided_at: str, proactive_hold_until: str | None,
                     role_id: str | None = None) -> None:
        if not self._closures_ready():
            raise RuntimeError("closure_schema_missing")
        with self._lock:
            conn = self._ensure_open()
            conn.execute(
                "INSERT INTO conversation_closures(role_id,scope_id,conversation_id,entity_id,state,reason,summary,"
                "decided_at,proactive_hold_until) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(role_id,scope_id,conversation_id,entity_id) DO UPDATE SET state=excluded.state,"
                "reason=excluded.reason,summary=excluded.summary,decided_at=excluded.decided_at,"
                "proactive_hold_until=excluded.proactive_hold_until",
                (self._role_id(role_id), scope_id, conversation_id, entity_id, state, reason, summary, decided_at,
                 proactive_hold_until))
            conn.commit()

    def clear_closure(self, *, scope_id: str, conversation_id: str, entity_id: str, role_id: str | None = None) -> bool:
        if not self._closures_ready():
            return False
        with self._lock:
            conn = self._ensure_open()
            cursor = conn.execute("DELETE FROM conversation_closures WHERE role_id=? AND scope_id=? AND conversation_id=? "
                                  "AND entity_id=?", (self._role_id(role_id), scope_id, conversation_id, entity_id))
            conn.commit()
            return cursor.rowcount > 0

    def closures_for_entity(self, entity_id: str, *, role_id: str | None = None) -> tuple[dict[str, Any], ...]:
        """Every closure record of this contact for one role (the relationship view, §8)."""
        if not self._closures_ready():
            return ()
        rows = self._query("SELECT state,reason,summary,decided_at,proactive_hold_until FROM conversation_closures "
                           "WHERE role_id=? AND entity_id=? ORDER BY decided_at DESC", (self._role_id(role_id), entity_id))
        return tuple(dict(row) for row in rows)

    def last_assistant_at(self, *, scope_id: str, conversation_id: str, entity_id: str,
                          role_id: str | None = None) -> str | None:
        """When she last got a message through here (G5): assistant rows exist only after a receipt."""
        clauses, args = self._scope_clause(scope_id, conversation_id, entity_id, role_id=role_id)
        rows = self._query("SELECT occurred_at FROM conversation_messages WHERE " + " AND ".join(clauses)
                           + " AND role='assistant' ORDER BY occurred_at DESC LIMIT 1", args)
        return rows[0]["occurred_at"] if rows else None

    def context_summary(self, *, scope_id: str, conversation_id: str, entity_id: str, role_id: str | None = None) -> tuple[int, str]:
        rows = self._query("SELECT through_seq,summary FROM conversation_context_summaries WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=?",
                           (self._role_id(role_id), scope_id, conversation_id, entity_id))
        return (int(rows[0]["through_seq"]), rows[0]["summary"]) if rows else (0, "")

    def save_context_summary(self, *, scope_id: str, conversation_id: str, entity_id: str,
                             expected_seq: int, through_seq: int, summary: str, role_id: str | None = None) -> bool:
        with self._lock:
            role_id = self._role_id(role_id)
            if self.context_summary(scope_id=scope_id, conversation_id=conversation_id, entity_id=entity_id, role_id=role_id)[0] != expected_seq:
                return False
            conn = self._ensure_open()
            conn.execute("INSERT INTO conversation_context_summaries(role_id,scope_id,conversation_id,entity_id,through_seq,summary) VALUES(?,?,?,?,?,?) ON CONFLICT(role_id,scope_id,conversation_id,entity_id) DO UPDATE SET through_seq=excluded.through_seq,summary=excluded.summary",
                         (role_id, scope_id, conversation_id, entity_id, through_seq, summary))
            conn.commit()
            return True

    def recent(
        self,
        *,
        scope_id: str,
        conversation_id: str,
        entity_id: str | None = None,
        limit: int = 8,
        exclude_message_id: str | None = None,
        role_id: str | None = None,
    ) -> tuple[ConversationMessage, ...]:
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        clauses, args = self._scope_clause(scope_id, conversation_id, entity_id, role_id=role_id)
        if exclude_message_id:
            clauses.append("message_id != ?")
            args.append(exclude_message_id)
        rows = self._query(
            "SELECT * FROM conversation_messages WHERE " + " AND ".join(clauses)
            + " ORDER BY occurred_at DESC, rowid DESC LIMIT ?",
            (*args, limit),
        )
        return tuple(self._row_to_message(row) for row in reversed(rows))

    def group_remarks(self, *, scope_id: str, sender_id: str, since: str, limit: int = 20,
                      role_id: str | None = None) -> tuple[ConversationMessage, ...]:
        """Desktop D24 §4.1: what this person said in groups since ``since``, oldest first."""
        if limit <= 0 or limit > 100 or not sender_id:
            return ()
        rows = self._query(
            "SELECT * FROM conversation_messages WHERE role_id=? AND scope_id=? AND sender_id=? AND role='user' "
            "AND json_extract(metadata_json,'$.conversation_kind')='group' "
            "ORDER BY rowid DESC LIMIT ?",
            (self._role_id(role_id), scope_id, sender_id, limit * 5),
        )
        cutoff = _comparable_time(since)
        picked = [self._row_to_message(row) for row in rows]
        picked = [item for item in picked if cutoff is None or (_comparable_time(item.occurred_at) or cutoff) >= cutoff]
        return tuple(reversed(picked[:limit]))

    def search(
        self,
        query: str,
        *,
        scope_id: str,
        conversation_id: str,
        entity_id: str | None = None,
        limit: int = 6,
        exclude_message_id: str | None = None,
        role_id: str | None = None,
    ) -> HistorySearchResult:
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if not isinstance(query, str) or not query.strip():
            return HistorySearchResult("empty", "history_lexical", query, diagnostic="empty_query")
        clauses, args = self._scope_clause(scope_id, conversation_id, entity_id, role_id=role_id)
        if exclude_message_id:
            clauses.append("message_id != ?")
            args.append(exclude_message_id)
        rows = self._query("SELECT * FROM conversation_messages WHERE " + " AND ".join(clauses), args)
        query_tokens = set(_tokens(query))
        scored: list[HistoryItem] = []
        now = datetime.now(timezone.utc)
        for row in rows:
            message = self._row_to_message(row)
            lexical = _lexical_score(query, message.text, query_tokens)
            if lexical <= 0 and query.strip() not in message.text:
                continue
            try:
                occurred = datetime.fromisoformat(message.occurred_at.replace("Z", "+00:00"))
                age_days = max(0.0, (now - occurred).total_seconds() / 86_400)
                recency = max(0.0, min(1.0, 1.0 / (1.0 + age_days / 30.0)))
            except ValueError:
                recency = 0.0
            exact = 1.0 if query.strip() in message.text else 0.0
            score = min(1.0, 0.72 * lexical + 0.18 * recency + 0.10 * exact)
            scored.append(HistoryItem(message, score, lexical, recency))
        scored.sort(key=lambda item: (item.score, item.message.occurred_at, item.message.message_id), reverse=True)
        return HistorySearchResult(
            "ready" if scored else "empty",
            "history_lexical",
            query,
            tuple(scored[:limit]),
            len(rows),
            None if scored else "HISTORY_NO_MATCH",
        )

    def conversation_summaries(self, *, scope_id: str | None = None, role_id: str | None = None) -> tuple[ConversationSummary, ...]:
        """Return one latest inbound summary per conversation target.

        The query is intentionally derived from Stella's own history table so
        the proactive loop does not need a second provider-specific state
        store.  Conversation kind is carried in message metadata because the
        history schema remains compatible with existing databases.
        """
        clauses = ["role_id=?", "role=?"]
        args: list[Any] = [self._role_id(role_id), "user"]
        if scope_id is not None:
            clauses.append("scope_id=?")
            args.append(scope_id)
        rows = self._query(
            "SELECT * FROM conversation_messages WHERE " + " AND ".join(clauses)
            + " ORDER BY occurred_at DESC, rowid DESC",
            args,
        )
        latest: dict[tuple[str, str, str], ConversationSummary] = {}
        for row in rows:
            message = self._row_to_message(row)
            key = (message.scope_id, message.conversation_id, message.entity_id)
            if key in latest:
                continue
            kind = str(message.metadata.get("conversation_kind") or "private")
            if kind not in {"private", "group"}:
                kind = "private"
            latest[key] = ConversationSummary(
                scope_id=message.scope_id,
                conversation_id=message.conversation_id,
                entity_id=message.entity_id,
                conversation_kind=kind,
                last_inbound_at=message.occurred_at,
                last_inbound_text=message.text,
            )
        return tuple(latest.values())

    def conversation_summary(self, *, scope_id: str, conversation_id: str, entity_id: str, role_id: str | None = None) -> ConversationSummary | None:
        """Fetch only one target's latest inbound without scanning chat history."""
        rows = self._query(
            "SELECT * FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND role='user' "
            "ORDER BY occurred_at DESC, rowid DESC LIMIT 1",
            (self._role_id(role_id), scope_id, conversation_id, entity_id),
        )
        if not rows:
            return None
        message = self._row_to_message(rows[0])
        kind = str(message.metadata.get("conversation_kind") or "private")
        if kind not in {"private", "group"}:
            kind = "private"
        return ConversationSummary(
            scope_id=message.scope_id,
            conversation_id=message.conversation_id,
            entity_id=message.entity_id,
            conversation_kind=kind,
            last_inbound_at=message.occurred_at,
            last_inbound_text=message.text,
        )

    def latest_inbound_turn(self, *, scope_id: str, conversation_id: str, entity_id: str, role_id: str | None = None) -> tuple[tuple[ConversationMessage, ...], bool]:
        """Return the latest grouped user turn and whether Stella answered it."""
        role_id = self._role_id(role_id)
        rows = self._query(
            "SELECT * FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? AND role='user' "
            "ORDER BY occurred_at DESC, rowid DESC LIMIT 1",
            (role_id, scope_id, conversation_id, entity_id),
        )
        if not rows:
            return (), False
        latest = self._row_to_message(rows[0])
        turn_id = latest.metadata.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id.strip():
            latest_row = self._query(
                "SELECT rowid FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? "
                "AND message_id=? LIMIT 1",
                (role_id, scope_id, conversation_id, entity_id, latest.message_id),
            )
            if not latest_row:
                return (latest,), False
            start_rowid = int(latest_row[0]["rowid"])
            next_user = self._query(
                "SELECT rowid FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? "
                "AND role='user' AND rowid>? ORDER BY rowid LIMIT 1",
                (role_id, scope_id, conversation_id, entity_id, start_rowid),
            )
            end_rowid = int(next_user[0]["rowid"]) if next_user else None
            assistant_sql = (
                "SELECT 1 FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? "
                "AND role='assistant' AND rowid>? "
                + ("AND rowid<? " if end_rowid is not None else "")
                + "LIMIT 1"
            )
            assistant_args = [role_id, scope_id, conversation_id, entity_id, start_rowid]
            if end_rowid is not None:
                assistant_args.append(end_rowid)
            answered = bool(self._query(assistant_sql, assistant_args))
            return (latest,), answered
        turn_rows = self._query(
            "SELECT * FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? "
            "AND json_extract(metadata_json, '$.turn_id')=? ORDER BY rowid",
            (role_id, scope_id, conversation_id, entity_id, turn_id),
        )
        messages = tuple(self._row_to_message(row) for row in turn_rows)
        inbound = tuple(message for message in messages if message.role == "user")
        answered = any(message.role == "assistant" for message in messages)
        return inbound or (latest,), answered

    def record_share_event(
        self,
        *,
        event_id: str,
        scope_id: str,
        conversation_id: str,
        entity_id: str,
        title: str,
        details: str,
        source: str = "stella",
        url: str = "",
        occurred_at: str | None = None,
        expires_at: str | None = None,
        share_value: float = 0.0,
        tier_floor: str = "acquaintance",
        mood_delta: float = 0.0,
        role_id: str | None = None,
    ) -> bool:
        if not all(isinstance(value, str) and value.strip() for value in (event_id, scope_id, conversation_id, entity_id, title, details, source)):
            raise ValueError("share event identity and content must be non-empty")
        role_id = self._role_id(role_id)
        timestamp = _normalize_timestamp(occurred_at)
        expiry = _normalize_timestamp(expires_at) if expires_at else None
        conn = self._ensure_open()
        with self._lock:
            existing = conn.execute(
                "SELECT scope_id, conversation_id, entity_id FROM proactive_share_events WHERE role_id=? AND event_id=?",
                (role_id, event_id),
            ).fetchone()
            if existing is not None and tuple(existing) != (scope_id, conversation_id, entity_id):
                target_key = f"{scope_id}\0{conversation_id}\0{entity_id}"
                event_id = f"{event_id}:{hashlib.sha256(target_key.encode('utf-8')).hexdigest()[:12]}"
            values = (
                role_id, event_id, scope_id, conversation_id, entity_id, title.strip(), details.strip(), source.strip(), str(url or "").strip(), timestamp, expiry, float(share_value), str(tier_floor), float(mood_delta)
            )
            existing = conn.execute(
                "SELECT scope_id, conversation_id, entity_id, title, details, source, url, occurred_at, expires_at, share_value, tier_floor, mood_delta FROM proactive_share_events WHERE role_id=? AND event_id=?",
                (role_id, event_id),
            ).fetchone()
            if existing is not None and tuple(existing) == values[2:]:
                return False
            conn.execute(
                "INSERT INTO proactive_share_events(role_id,event_id,scope_id,conversation_id,entity_id,title,details,source,url,occurred_at,expires_at,share_value,tier_floor,mood_delta) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(role_id,event_id) DO UPDATE SET title=excluded.title, details=excluded.details, source=excluded.source, url=excluded.url, occurred_at=excluded.occurred_at, expires_at=excluded.expires_at, share_value=excluded.share_value, tier_floor=excluded.tier_floor, mood_delta=excluded.mood_delta",
                values,
            )
            conn.commit()
            return True

    def prune_share_events(self, *, day_start: str, now: str, role_id: str | None = None) -> int:
        """Clear expired candidates without deleting chat or world history."""
        conn = self._ensure_open()
        with self._lock:
            count = conn.execute("DELETE FROM proactive_share_events WHERE role_id=? AND (occurred_at < ? OR (expires_at IS NOT NULL AND expires_at <= ?))",
                                 (self._role_id(role_id), _normalize_timestamp(day_start), _normalize_timestamp(now))).rowcount
            conn.commit()
            return count

    def ignored_proactive_days(self, *, scope_id: str, conversation_id: str, entity_id: str, now: datetime, day_key_of, role_id: str | None = None) -> int:
        rows = self._query("SELECT role, occurred_at, metadata_json FROM conversation_messages WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? ORDER BY occurred_at DESC, rowid DESC",
                           (self._role_id(role_id), scope_id, conversation_id, entity_id))
        unanswered_days = set()
        for row in rows:
            if datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00")) > now:
                continue
            if row["role"] == "user":
                break
            if row["role"] != "assistant" or json.loads(row["metadata_json"]).get("source") != "proactive":
                continue
            day = day_key_of(datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00")))
            if day < day_key_of(now):
                unanswered_days.add(day)
        return min(3, len(unanswered_days))

    def share_events(self, *, scope_id: str, conversation_id: str, entity_id: str, limit: int = 8, day_start: str | None = None, now: str | None = None, role_id: str | None = None) -> tuple[dict[str, str], ...]:
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        filters = ""
        args = [self._role_id(role_id), scope_id, conversation_id, entity_id]
        if day_start and now:
            filters = " AND occurred_at >= ? AND occurred_at <= ? AND (expires_at IS NULL OR expires_at > ?)"
            args.extend((_normalize_timestamp(day_start), _normalize_timestamp(now), _normalize_timestamp(now)))
        rows = self._query(
            "SELECT * FROM proactive_share_events WHERE role_id=? AND scope_id=? AND conversation_id=? AND entity_id=? "
            + filters + " ORDER BY occurred_at DESC LIMIT ?",
            (*args, limit),
        )
        return tuple(
            {
                "event_id": str(row["event_id"]),
                "title": str(row["title"]),
                "details": str(row["details"]),
                "source": str(row["source"]),
                "url": str(row["url"]),
                "occurred_at": str(row["occurred_at"]),
                "expires_at": str(row["expires_at"]) if row["expires_at"] is not None else "",
                "share_value": float(row["share_value"] or 0.0),
                "tier_floor": str(row["tier_floor"] or "acquaintance"),
                "mood_delta": float(row["mood_delta"] or 0.0),
            }
            for row in rows
        )

    def _scope_clause(self, scope_id: str, conversation_id: str, entity_id: str | None, *, role_id: str | None = None) -> tuple[list[str], list[Any]]:
        if not scope_id.strip() or not conversation_id.strip():
            raise ValueError("scope_id and conversation_id must be non-empty")
        clauses = ["role_id=?", "scope_id=?", "conversation_id=?"]
        args: list[Any] = [self._role_id(role_id), scope_id, conversation_id]
        if entity_id is not None:
            if not entity_id.strip():
                raise ValueError("entity_id must be non-empty when provided")
            clauses.append("entity_id=?")
            args.append(entity_id)
        return clauses, args

    def _query(self, sql: str, args: tuple[Any, ...] | list[Any]) -> list[sqlite3.Row]:
        conn = self._ensure_open()
        with self._lock:
            return conn.execute(sql, args).fetchall()

    def _ensure_open(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("ConversationHistoryStore is not open")
        return self._conn

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> ConversationMessage:
        return ConversationMessage(
            message_id=row["message_id"],
            scope_id=row["scope_id"],
            conversation_id=row["conversation_id"],
            entity_id=row["entity_id"],
            role=row["role"],
            text=row["text"],
            occurred_at=row["occurred_at"],
            sender_id=row["sender_id"],
            content_kinds=tuple(json.loads(row["content_kinds_json"] or "[]")),
            metadata=json.loads(row["metadata_json"] or "{}"),
            role_id=row["role_id"],
        )


def _tokens(text: str) -> tuple[str, ...]:
    lowered = text.lower()
    tokens: list[str] = []
    for part in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", lowered):
        if re.fullmatch(r"[\u4e00-\u9fff]+", part):
            if len(part) == 1:
                tokens.append(part)
            else:
                tokens.extend(part[index : index + 2] for index in range(len(part) - 1))
        else:
            tokens.append(part)
    return tuple(tokens)


def _lexical_score(query: str, text: str, query_tokens: set[str] | None = None) -> float:
    wanted = query_tokens if query_tokens is not None else set(_tokens(query))
    if not wanted:
        return 0.0
    available = set(_tokens(text))
    return len(wanted.intersection(available)) / len(wanted)


def _comparable_time(value):
    """An aware UTC datetime for ordering stored timestamps of mixed offsets, or None."""
    from datetime import datetime, timezone
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
