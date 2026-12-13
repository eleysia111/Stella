"""Desktop D25 (K38): WeChat display names and avatars for contacts.

- ``IdentityCache``: the local cache of what the WeChat databases say about a person or a
  group (nickname, remark, avatar). It lives in its own SQLite file in the data directory,
  not in the Core database, so backups, role exports and data imports never carry it.
  Avatars are files under ``channel_avatars/<sha256>.<ext>``; the same image is stored once.
- ``IdentityResolver``: one request's view of names and avatars for one role. Precedence
  (D25 §2.1): address book > WeChat remark > WeChat nickname / group name > masked ID.
  Names and avatars only appear for IDs this role has seen (D25 §2.3); anything else gets
  the masked ID and no avatar.

Nothing here logs a name, a remark or an ID.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlencode

CHANNEL = "wechatauto"
IDENTITY_FILE = "desktop-channel-identity.sqlite3"
AVATAR_DIR = "channel_avatars"
MAX_AVATAR_BYTES = 512 * 1024
REFRESH_AFTER = timedelta(hours=24)
BATCH_SIZE = 50
NAME_LIMIT = 64
SOURCES = ("address_book", "channel_remark", "channel_nickname", "channel_group_nickname", "masked_id")
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def is_group(entity_id: str) -> bool:
    return str(entity_id).casefold().endswith("@chatroom")


def kind_of(entity_id: str) -> str:
    return "group" if is_group(entity_id) else "person"


def _last4(value: str) -> str:
    return value[-4:] if len(value) >= 4 else value


def masked_name(entity_id: str) -> str:
    """D25 §2.1 level 4: ``微信用户 ··ab12`` / ``群聊 ··ab12`` (same style as ``会话 ··ab12``)."""
    base = entity_id[: -len("@chatroom")] if is_group(entity_id) else entity_id
    return ("群聊" if is_group(entity_id) else "微信用户") + " ··" + _last4(base)


def clean_name(value: Any) -> str:
    """Trimmed, without control or format characters, at most 64 characters; '' when nothing is left."""
    if not isinstance(value, str):
        return ""
    text = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cf"} or ch == " ")
    return text.strip()[:NAME_LIMIT].strip()


def sniff_image(data: bytes | None) -> str | None:
    """The MIME type from the file header (JPEG / PNG / WebP only), never from a name."""
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_AVATAR_BYTES:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class IdentityCache:
    """``desktop_channel_identity`` (D25 §2.2) plus the avatar files. Thread-safe."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / IDENTITY_FILE
        self.avatar_dir = self.data_dir / AVATAR_DIR
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("""CREATE TABLE IF NOT EXISTS desktop_channel_identity (
                channel TEXT NOT NULL, account_ref TEXT NOT NULL, entity_id TEXT NOT NULL,
                kind TEXT NOT NULL, nickname TEXT, remark TEXT, avatar_sha256 TEXT, avatar_mime TEXT,
                avatar_updated_at TEXT, fetched_at TEXT NOT NULL,
                PRIMARY KEY(channel, account_ref, entity_id))""")
            conn.commit()
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def rows(self, account_ref: str | None, entity_ids: Iterable[str]) -> dict[str, dict]:
        ids = sorted({str(item) for item in entity_ids if item})
        if not account_ref or not ids:
            return {}
        found: dict[str, dict] = {}
        with self._lock:
            db = self._db()
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for row in db.execute(
                        f"SELECT * FROM desktop_channel_identity WHERE channel=? AND account_ref=? AND entity_id IN ({marks})",
                        (CHANNEL, account_ref, *chunk)):
                    found[row["entity_id"]] = dict(row)
        return found

    def group_names(self, account_ref: str | None) -> dict[str, str]:
        """Group ID → cached group name for the current account (memory origins, D25 §3.4)."""
        if not account_ref:
            return {}
        with self._lock:
            rows = self._db().execute(
                "SELECT entity_id, nickname FROM desktop_channel_identity WHERE channel=? AND account_ref=? AND kind='group'",
                (CHANNEL, account_ref)).fetchall()
        return {row["entity_id"]: name for row in rows if (name := clean_name(row["nickname"]))}

    def due(self, account_ref: str, entity_ids: Iterable[str], now: datetime) -> list[str]:
        """IDs without a row, or read more than 24 hours ago (D25 §2.2 item 3)."""
        ids = sorted({str(item) for item in entity_ids if item})
        known = self.rows(account_ref, ids)
        result = []
        for entity_id in ids:
            fetched = _parse((known.get(entity_id) or {}).get("fetched_at"))
            if fetched is None or now - fetched >= REFRESH_AFTER:
                result.append(entity_id)
        return result

    def store(self, account_ref: str, entity_ids: Iterable[str], records: dict[str, dict], now: datetime) -> int:
        """Write what the WeChat databases said about ``entity_ids``; returns how many have an avatar.

        An ID the databases do not know still gets a row (no name), so it is not read again
        within 24 hours. An avatar that is not a JPEG / PNG / WebP of at most 512 KB is dropped."""
        fetched_at = _iso(now)
        avatars = 0
        values = []
        for entity_id in sorted({str(item) for item in entity_ids if item}):
            record = records.get(entity_id) or {}
            data = record.get("avatar")
            mime = sniff_image(data)
            digest = hashlib.sha256(data).hexdigest() if mime else None
            if mime:
                self._write_avatar(digest, mime, bytes(data))
                avatars += 1
            values.append((CHANNEL, account_ref, entity_id, kind_of(entity_id),
                           clean_name(record.get("nickname")) or None, clean_name(record.get("remark")) or None,
                           digest, mime, (record.get("avatar_updated_at") or fetched_at) if mime else None, fetched_at))
        with self._lock:
            db = self._db()
            with db:
                db.executemany("""INSERT INTO desktop_channel_identity VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(channel, account_ref, entity_id) DO UPDATE SET kind=excluded.kind,
                    nickname=excluded.nickname, remark=excluded.remark, avatar_sha256=excluded.avatar_sha256,
                    avatar_mime=excluded.avatar_mime, avatar_updated_at=excluded.avatar_updated_at,
                    fetched_at=excluded.fetched_at""", values)
            self._drop_unreferenced()
        return avatars

    def purge(self, account_ref: str | None) -> int:
        """Delete one account's rows (N10 Q4), then the avatar files nothing references any more."""
        with self._lock:
            if not self.path.exists():
                return 0
            db = self._db()
            with db:
                if account_ref:
                    count = db.execute("DELETE FROM desktop_channel_identity WHERE account_ref=?", (account_ref,)).rowcount
                else:
                    count = 0
            self._drop_unreferenced()
        return count

    def avatar_path(self, digest: str, mime: str) -> Path | None:
        ext = _EXTENSIONS.get(mime)
        if not ext or not all(ch in "0123456789abcdef" for ch in digest) or len(digest) != 64:
            return None
        return self.avatar_dir / f"{digest}.{ext}"

    def _write_avatar(self, digest: str, mime: str, data: bytes) -> None:
        target = self.avatar_path(digest, mime)
        if target is None or target.exists():
            return
        self.avatar_dir.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + f".{os.getpid()}.{threading.get_ident()}.tmp")
        temp.write_bytes(data)
        os.replace(temp, target)

    def _drop_unreferenced(self) -> None:
        if not self.avatar_dir.is_dir():
            return
        referenced = {f"{row[0]}.{_EXTENSIONS.get(row[1], '')}" for row in self._db().execute(
            "SELECT avatar_sha256, avatar_mime FROM desktop_channel_identity WHERE avatar_sha256 IS NOT NULL")}
        for path in self.avatar_dir.iterdir():
            if path.is_file() and path.name not in referenced and not path.name.endswith(".tmp"):
                try:
                    path.unlink()
                except OSError:
                    pass


# ---- per-role visibility ----------------------------------------------------------------------

def visible_ids(runtime, role_id: str, entity_ids: Iterable[str], book_ids: Iterable[str] = ()) -> set[str]:
    """The IDs this role has seen: relationship, memory, conversation record or address book (D25 §2.3)."""
    ids = sorted({str(item) for item in entity_ids if item})
    seen = {item for item in book_ids if item in set(ids)}
    rest = [item for item in ids if item not in seen]
    if not rest:
        return seen
    store = getattr(runtime, "store", None)
    if store is None:
        return seen
    with store.transaction() as tx:
        tables = {row[0] for row in tx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for start in range(0, len(rest), 400):
            chunk = rest[start:start + 400]
            marks = ",".join("?" * len(chunk))
            if "relationships" in tables:
                seen.update(row[0] for row in tx.execute(
                    f"SELECT subject_entity_id FROM relationships WHERE observer_role_id=? AND subject_entity_id IN ({marks})",
                    (role_id, *chunk)))
            if {"memories", "memory_entities"} <= tables:
                seen.update(row[0] for row in tx.execute(
                    f"""SELECT DISTINCT e.entity_id FROM memory_entities e JOIN memories m ON m.memory_id=e.memory_id
                        WHERE m.role_id=? AND e.entity_id IN ({marks})""", (role_id, *chunk)))
            if "conversation_messages" in tables:
                for column in ("entity_id", "sender_id", "conversation_id"):
                    seen.update(row[0] for row in tx.execute(
                        f"SELECT DISTINCT {column} FROM conversation_messages WHERE role_id=? AND {column} IN ({marks})",
                        (role_id, *chunk)))
    return seen


def groups_of(runtime, role_id: str, entity_id: str, limit: int = 20) -> list[tuple[str, str]]:
    """(group ID, last time this person spoke there), newest first (D25 §3.3)."""
    store = getattr(runtime, "store", None)
    if store is None:
        return []
    with store.transaction() as tx:
        tables = {row[0] for row in tx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "conversation_messages" not in tables:
            return []
        columns = {row[1] for row in tx.execute("PRAGMA table_info(conversation_messages)")}
        kind_clause = "AND conversation_kind='group'" if "conversation_kind" in columns else "AND conversation_id LIKE '%@chatroom'"
        rows = tx.execute(
            f"""SELECT conversation_id, MAX(occurred_at) AS last_seen FROM conversation_messages
                WHERE role_id=? AND sender_id=? {kind_clause} GROUP BY conversation_id
                ORDER BY last_seen DESC LIMIT ?""", (role_id, entity_id, limit)).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows if is_group(str(row[0]))]


# ---- resolver -------------------------------------------------------------------------------

def _app_parts(app) -> tuple[IdentityCache | None, str | None]:
    manager = getattr(getattr(app, "state", None), "channel_manager", None)
    if manager is None:
        return None, None
    cache = manager.identity_cache()
    return cache, manager.current_account_ref()


class IdentityResolver:
    """One request's names and avatars for one role; every ID is looked up once (D25 §3.4)."""

    def __init__(self, app, runtime, role_id: str, scope_id: str | None = None) -> None:
        self.app, self.runtime, self.role_id = app, runtime, role_id
        self.scope_id = scope_id
        self._parts: tuple[IdentityCache | None, str | None] | None = None
        self._book: dict[str, dict] | None = None
        self._blocks: dict[str, dict] = {}

    # Cache and saved account, read on first use (a worker thread; the settings read is not
    # allowed on the event loop).
    @property
    def cache(self) -> IdentityCache | None:
        if self._parts is None:
            self._parts = _app_parts(self.app)
        return self._parts[0]

    @property
    def account_ref(self) -> str | None:
        if self._parts is None:
            self._parts = _app_parts(self.app)
        return self._parts[1]

    # Address book entries of this role, by entity ID.
    def book(self) -> dict[str, dict]:
        if self._book is None:
            from app.person_scope import PERSON_SCOPE  # noqa: PLC0415
            desktop = getattr(self.app.state, "desktop", None)
            scope = self.scope_id or PERSON_SCOPE
            entries = desktop.list("contact", scope, role_id=self.role_id) if desktop is not None else []
            self._book = {}
            for entry in entries:
                self._book.setdefault(str(entry.get("entity_id") or entry["id"]), entry)
        return self._book

    def resolve(self, entity_ids: Iterable[str]) -> dict[str, dict]:
        wanted = [str(item) for item in dict.fromkeys(entity_ids) if item and str(item) not in self._blocks]
        if wanted:
            book = self.book()
            visible = visible_ids(self.runtime, self.role_id, wanted, book.keys())
            rows = self.cache.rows(self.account_ref, visible) if self.cache is not None else {}
            from app.person_scope import ORIGIN_LABELS  # noqa: PLC0415
            for entity_id in wanted:
                self._blocks[entity_id] = self._block(entity_id, entity_id in visible, book.get(entity_id),
                                                      rows.get(entity_id) or {}, ORIGIN_LABELS.get(entity_id))
        return {str(item): self._blocks[str(item)] for item in entity_ids if item}

    def block(self, entity_id: str) -> dict:
        return dict(self.resolve([entity_id])[entity_id])

    def _block(self, entity_id: str, visible: bool, entry: dict | None, row: dict, allowlist_label: str | None) -> dict:
        name, source = "", "masked_id"
        candidates = []
        if visible:
            candidates.append((clean_name((entry or {}).get("name")), "address_book"))
            if not is_group(entity_id):
                candidates.append((clean_name(row.get("remark")), "channel_remark"))
            candidates.append((clean_name(row.get("nickname")), "channel_nickname"))
            if is_group(entity_id):
                candidates.append((clean_name(allowlist_label), "channel_nickname"))
        for value, origin in candidates:
            if value:
                name, source = value, origin
                break
        avatar = None
        if visible and row.get("avatar_sha256"):
            query = urlencode({"role_id": self.role_id})
            avatar = {"url": f"/api/v1/contacts/{quote(entity_id, safe='')}/avatar?{query}",
                      "updated_at": row.get("avatar_updated_at")}
        return {"entity_id": entity_id, "display_name": name or masked_name(entity_id),
                "display_name_source": source, "kind": kind_of(entity_id), "avatar": avatar,
                # Not part of the block: used by keyword matching and the avatar route only.
                "_search": " ".join(filter(None, (name, clean_name(row.get("remark")) if visible else "",
                                                 clean_name(row.get("nickname")) if visible else "", entity_id))),
                "_avatar": (row.get("avatar_sha256"), row.get("avatar_mime")) if avatar else None}

    def public(self, entity_id: str) -> dict:
        return {key: value for key, value in self.block(entity_id).items() if not key.startswith("_")}

    def attach(self, payload: Any) -> Any:
        """Add ``entities`` next to every ``entity_ids`` list in ``payload`` (memory routes, D25 §3.4)."""
        ids: list[str] = []

        def collect(value):
            if isinstance(value, dict):
                if isinstance(value.get("entity_ids"), list):
                    ids.extend(str(item) for item in value["entity_ids"] if isinstance(item, str))
                for item in value.values():
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(payload)
        self.resolve(ids)

        def apply(value):
            if isinstance(value, dict):
                for item in value.values():
                    apply(item)
                if isinstance(value.get("entity_ids"), list):
                    value["entities"] = [self.public(str(item)) for item in value["entity_ids"] if isinstance(item, str)]
            elif isinstance(value, list):
                for item in value:
                    apply(item)
        apply(payload)
        return payload

