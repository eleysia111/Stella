"""Desktop K55: one Chinese user fact per thing said.

Before K55 the extraction path wrote ``user / likes / 烤鸡腿`` (an English predicate, the
entity id as subject) next to the promotion path's ``用户 / 喜欢 / 烤鸡腿``. Facts are now
written with 「用户」 instead of ``user``, and a fact whose object an existing valid fact of the same
scope and person already has only adds its source to that fact instead of a second row.

Guard: two facts with the same object but opposite polarity (``喜欢`` / ``讨厌``) are different
facts and never merged.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

USER_ENTITY = "user"
USER_LABEL = "用户"
# Sources merged into one fact are kept, bounded.
MERGED_SOURCES_MAX = 20
_NEGATIVE = re.compile(r"不|没|别|讨厌|厌恶|反感|恨|怕|拒绝|dislike|hate|\bnot\b|n't|\bnever\b|\bno\b|avoid",
                       re.IGNORECASE)


def display_subject(subject: Any, entity_ids: Iterable[str] = ()) -> str:
    """The subject as stored: a missing subject or the user's entity id ``user`` becomes
    「用户」 (as the promotion path writes it). A contact's id is kept: the desktop shows it
    as the contact's name, which 「对方」 would lose."""
    text = str(subject or "").strip()
    if not text or text.casefold() == USER_ENTITY:
        return USER_LABEL
    return text


def is_entity_subject(subject: str, entity_ids: Iterable[str]) -> bool:
    """True when a stored subject is an entity id (``user`` or one of the memory's ids)."""
    folded = str(subject or "").strip().casefold()
    return bool(folded) and (folded == USER_ENTITY or folded in {str(item).casefold() for item in entity_ids})


def negative(predicate: str | None) -> bool:
    return bool(_NEGATIVE.search(str(predicate or "")))


def normalized_object(value: Any) -> str:
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def same_object_fact_tx(tx: sqlite3.Connection, *, scope_id: str, role_id: str | None, entity_ids: Sequence[str],
                        object_value: Any, predicate: str | None, exclude_memory_ids: Sequence[str] = (),
                        prefer_display_subject: bool = True) -> sqlite3.Row | None:
    """An existing valid fact of this scope, role and person with the same object, or None.

    Same polarity only. With ``prefer_display_subject`` a fact whose subject is not an
    entity id wins over one that is; then the oldest."""
    entities = sorted({str(item) for item in entity_ids if item})
    if not entities:
        return None
    marks = ",".join("?" for _ in entities)
    role_clause, args = ("m.role_id=?", [role_id]) if role_id else ("m.role_id IS NULL", [])
    rows = tx.execute(
        f"""SELECT f.fact_id, f.memory_id, f.subject, f.predicate, f.object_json, f.confidence,
                   f.provenance_json, m.created_at
              FROM facts f JOIN memories m ON m.memory_id=f.memory_id
             WHERE m.scope_id=? AND {role_clause} AND m.layer='semantic' AND m.lifecycle!='tombstoned'
               AND m.invalid_at IS NULL AND f.valid_to IS NULL
               AND EXISTS (SELECT 1 FROM memory_entities e WHERE e.memory_id=m.memory_id AND e.entity_id IN ({marks}))
             ORDER BY m.created_at, f.fact_id""",
        [scope_id, *args, *entities],
    ).fetchall()
    wanted = normalized_object(object_value)
    polarity = negative(predicate)
    skip = set(exclude_memory_ids)
    found: list[sqlite3.Row] = []
    for row in rows:
        if row["memory_id"] in skip:
            continue
        try:
            current = json.loads(row["object_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if normalized_object(current) == wanted and negative(row["predicate"]) == polarity:
            found.append(row)
    if not found:
        return None
    if prefer_display_subject:
        readable = [row for row in found if not is_entity_subject(row["subject"], entities)]
        if readable:
            return readable[0]
    return found[0]


def _merged_provenance(existing: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for key in ("source_event_ids", "source_episode_ids", "source_memory_ids"):
        values = list(existing.get(key) or [])
        for value in incoming.get(key) or []:
            if value not in values:
                values.append(value)
        if values:
            merged[key] = values
    sources = [item for item in existing.get("merged_sources") or [] if isinstance(item, dict)]
    entry = {key: value for key, value in incoming.items() if key != "memory_id"}
    if entry and entry not in sources and entry != {k: v for k, v in existing.items()
                                                    if k not in {"memory_id", "merged_sources"}}:
        sources.append(entry)
    if sources:
        merged["merged_sources"] = sources[-MERGED_SOURCES_MAX:]
    return merged


def merge_source_tx(tx: sqlite3.Connection, row: sqlite3.Row, *, provenance: Mapping[str, Any],
                    confidence: float, reason: str) -> None:
    """Add a source to an existing fact; its confidence becomes the higher of the two."""
    try:
        existing = json.loads(row["provenance_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        existing = {}
    if not isinstance(existing, dict):
        existing = {}
    merged = _merged_provenance(existing, dict(provenance or {}))
    best = max(float(row["confidence"]), float(confidence))
    tx.execute("UPDATE facts SET confidence=?, provenance_json=? WHERE fact_id=?",
               (best, json.dumps(merged, ensure_ascii=False, sort_keys=True), row["fact_id"]))
    tx.execute("UPDATE memories SET confidence=MAX(confidence, ?), updated_at=? WHERE memory_id=?",
               (best, _now(), row["memory_id"]))
    tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
               (_now(), "fact_source_merged", row["fact_id"], json.dumps({"reason": reason}, sort_keys=True)))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


__all__ = ["USER_LABEL", "display_subject", "is_entity_subject", "merge_source_tx", "negative",
           "normalized_object", "same_object_fact_tx"]
