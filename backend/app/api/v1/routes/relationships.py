from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from app.channel_identity import IdentityResolver, groups_of
from app.desktop import envelope
from app.role_context import cross_role_denied, require_role_context, role_error
from app.schemas import Scope, PathId, RoleId

router = APIRouter(prefix="/contacts", tags=["contact relationships"])


def _normalized_fact_part(value):
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


def _deduplicate_facts(rows):
    grouped = {}
    for fact in rows:
        key = (
            _normalized_fact_part(fact.subject),
            _normalized_fact_part(fact.predicate),
            _normalized_fact_part(fact.object_value),
        )
        item = grouped.get(key)
        if item is None:
            item = {
                "fact_id": fact.fact_id,
                "subject": fact.subject,
                "predicate": fact.predicate,
                "object": fact.object_value,
                "confidence": fact.confidence,
                "valid_from": fact.valid_from,
                "fact_ids": [],
                "memory_ids": [],
                "duplicate_count": 0,
            }
            grouped[key] = item
        if fact.fact_id not in item["fact_ids"]:
            item["fact_ids"].append(fact.fact_id)
        if fact.memory_id not in item["memory_ids"]:
            item["memory_ids"].append(fact.memory_id)
        item["duplicate_count"] = len(item["fact_ids"])
    return list(grouped.values())


def _contact(runtime, role_id: str, scope: str, entity_id: str):
    profile = getattr(runtime, "get_contact_profile", None)
    if not callable(profile):
        raise HTTPException(503, "Contact profile service is unavailable")
    return profile(scope_id=scope, entity_id=entity_id, role_id=role_id)


def _has_sibling_projection(runtime, projection: str, scope_id: str, role_id: str, entity_id: str) -> bool:
    table, role_column = {
        "relationship": ("relationships", "observer_role_id"),
        "evidence": ("relationship_evidence", "observer_role_id"),
        "emotion": ("emotion_states", "role_id"),
    }[projection]
    with runtime.store.transaction() as tx:
        return tx.execute(
            f"""SELECT 1 FROM {table}
                WHERE scope_id=? AND subject_entity_id=? AND {role_column}!=? LIMIT 1""",
            (scope_id, entity_id, role_id),
        ).fetchone() is not None


@router.get("/list")
async def list_contact_relationships(request: Request, scope_id: Annotated[Scope, Query()],
                                    role_id: Annotated[RoleId, Query()],
                                    tier: str | None = None, keyword: str = "",
                                    limit: int = Query(100, ge=1, le=500),
                                    offset: int = Query(0, ge=0, le=100000)):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))

    def read():
        # Merge the UI management catalog with real Core projections; neither
        # source is allowed to invent relationship evidence or affect state.
        catalog = request.app.state.desktop.list("contact", scope_id, role_id=role_id)
        names = {item.get("entity_id") or item["id"]: item["name"] for item in catalog}
        profiles = runtime.list_contact_profiles(scope_id=scope_id, display_names=names, role_id=role_id)
        # D25 §3.1: one name / avatar per ID, resolved for this role in one pass.
        resolver = IdentityResolver(request.app, runtime, role_id, scope_id)
        book = {item.get("entity_id") or item["id"]: item for item in catalog}
        resolver.resolve([*(profile.entity_id for profile in profiles), *book])

        def identity(entity_id):
            block = resolver.block(entity_id)
            entry = book.get(entity_id)
            return block.pop("_search"), {**{key: value for key, value in block.items() if not key.startswith("_")},
                                           "in_address_book": entry is not None,
                                           "address_book_contact_id": entry["id"] if entry is not None else None}
        items = []
        for profile in profiles:
            item = profile.to_dict()
            item["scope_id"] = scope_id
            # D24 §7.6: people and groups are listed apart; a group only carries group facts.
            item["kind"] = "group" if str(item.get("entity_id") or "").endswith("@chatroom") else "person"
            item["tier"] = item["relationship_tier"]
            search, fields = identity(item["entity_id"])
            item.update(fields)
            item["nickname"] = item["display_name"]  # old field, same value until G32 has moved over
            if tier and item["tier"] != tier:
                continue
            if keyword.casefold() not in search.casefold():
                continue
            affect = item.get("affect_state") or {}
            item["emotion_summary"] = ({name: affect.get(name, 0.0) for name in ("joy", "sadness", "anger", "fear")}
                                            if affect else None)
            state = item.get("relationship_state") or {}
            item["relationship_summary"] = ({name: state.get(name, 0.0) for name in ("trust", "affection")}
                                                 if state else None)
            items.append(item)
        known = {profile.entity_id for profile in profiles}
        for contact in catalog:
            entity_id = contact.get("entity_id") or contact["id"]
            if entity_id in known:
                continue
            search, fields = identity(entity_id)
            if keyword.casefold() not in search.casefold():
                continue
            items.append({**fields, "scope_id": scope_id, "nickname": fields["display_name"],
                          "tier": None, "relationship_tier": None, "last_interaction": None,
                          "emotion_summary": None, "relationship_summary": None,
                          "relationship_state": None, "affect_state": None, "profile_available": False})
        total = len(items)
        return {"total": total, "count": len(items[offset:offset + limit]), "offset": offset,
                "contacts": items[offset:offset + limit], "role_id": role_id}

    return envelope(request, await run_in_threadpool(read))


@router.get("/{entity_id}/facts")
async def get_contact_facts(
    entity_id: PathId,
    request: Request,
    scope_id: Annotated[Scope, Query()],
    role_id: Annotated[RoleId, Query()],
    page: int = Query(1, ge=1, le=10_000),
    pageSize: int = Query(20, ge=1, le=100),
):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    read_facts = getattr(runtime.store, "list_visible_facts", None)
    has_sibling_facts = getattr(runtime.store, "has_visible_facts_for_other_role", None)
    if not callable(read_facts) or not callable(has_sibling_facts):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Fact read service is unavailable")
    try:
        rows = await run_in_threadpool(
            read_facts,
            scope_id=scope_id,
            role_id=role_id,
            entity_id=entity_id,
        )
    except (TypeError, ValueError):
        raise role_error(503, "COGNITION_DATA_INVALID", "Persisted fact data is invalid") from None
    if not rows and await run_in_threadpool(
        has_sibling_facts,
        scope_id=scope_id,
        role_id=role_id,
        entity_id=entity_id,
    ):
        raise cross_role_denied()
    try:
        items = _deduplicate_facts(rows)
        json.dumps(items, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise role_error(503, "COGNITION_DATA_INVALID", "Persisted fact data is invalid") from None
    start = (page - 1) * pageSize
    return envelope(request, {
        "items": items[start:start + pageSize],
        "total": len(items),
        "page": page,
        "pageSize": pageSize,
        "role_id": role_id,
        "scope_id": scope_id,
        "entity_id": entity_id,
    })


def closure_view(runtime, role_id: str, entity_id: str) -> dict | None:
    """D26 §8: this person's private-chat closure (worker thread); None without a record."""
    reader = getattr(getattr(runtime, "history", None), "closures_for_entity", None)
    records = reader(entity_id, role_id=role_id) if callable(reader) else ()
    if not records:
        return None
    record = records[0]
    return {key: record.get(key) for key in ("state", "reason", "summary", "decided_at", "proactive_hold_until")}


@router.get("/{entity_id}/relationship")
async def get_relationship(entity_id: PathId, request: Request, scope_id: Annotated[Scope, Query()],
                           role_id: Annotated[RoleId, Query()]):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    profile = await run_in_threadpool(_contact, runtime, role_id, scope_id, entity_id)
    state = profile.relationship_state
    if state is None:
        if await run_in_threadpool(
            _has_sibling_projection, runtime, "relationship", scope_id, role_id, entity_id,
        ):
            raise cross_role_denied()
        raise HTTPException(404, "Relationship projection not found")
    def identity():
        resolver = IdentityResolver(request.app, runtime, role_id, scope_id)
        result = {**resolver.public(entity_id), "in_address_book": entity_id in resolver.book()}
        result["address_book_contact_id"] = (resolver.book().get(entity_id) or {}).get("id")
        if result["kind"] == "person":
            # D25 §3.3: the groups this person spoke in, newest first.
            seen = groups_of(runtime, role_id, entity_id)
            blocks = resolver.resolve([group for group, _last in seen])
            result["groups"] = [{"entity_id": group, "display_name": blocks[group]["display_name"],
                                 "display_name_source": blocks[group]["display_name_source"], "last_seen_at": last}
                                for group, last in seen]
            # D26 §8: the private chat's closure record, or null.
            result["closure"] = closure_view(runtime, role_id, entity_id)
        return result
    fields = await run_in_threadpool(identity)
    return envelope(request, {**fields, "entity_id": entity_id, "scope_id": scope_id, "tier": profile.relationship_tier,
                             "dimensions": {name: state.get(name, 0.0) for name in
                                            ("trust", "affection", "attachment", "romantic_attraction", "tension")},
                             "last_updated": state.get("updated_at"),
                             "hysteresis_window_until": None,
                             "evidence_count": state.get("evidence_count", 0),
                             "derived_tier": profile.derived_relationship_tier})


@router.get("/{entity_id}/relationship-evidence")
async def get_relationship_evidence(entity_id: PathId, request: Request, scope_id: Annotated[Scope, Query()],
                                   role_id: Annotated[RoleId, Query()],
                                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0, le=100000)):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    rows = await run_in_threadpool(runtime.store.list_relationship_evidence, scope_id=scope_id,
                                   observer_role_id=role_id, subject_entity_id=entity_id)
    evidence = [{"timestamp": item.occurred_at, "event_type": "relationship_signal",
                 "evidence_summary": "Persisted relationship evidence", "source_memory_id": item.source_memory_ids[0] if item.source_memory_ids else None,
                 "source_memory_ids": list(item.source_memory_ids), "source_event_ids": list(item.source_event_ids),
                 "impact": {"dimension": "relationship", "change": item.valence * item.importance},
                 "valence": item.valence, "importance": item.importance}
                for item in rows]
    if not evidence:
        if await run_in_threadpool(
            _has_sibling_projection, runtime, "evidence", scope_id, role_id, entity_id,
        ):
            raise cross_role_denied()
        raise HTTPException(404, "Relationship evidence not found")
    return envelope(request, {"entity_id": entity_id, "scope_id": scope_id, "evidence": evidence[offset:offset + limit],
                             "total": len(evidence), "offset": offset, "count": len(evidence[offset:offset + limit])})


@router.get("/{entity_id}/emotion")
async def get_contact_emotion(entity_id: PathId, request: Request, scope_id: Annotated[Scope, Query()],
                              role_id: Annotated[RoleId, Query()]):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    stored = await run_in_threadpool(runtime.store.get_emotion, scope_id=scope_id, role_id=role_id, subject_entity_id=entity_id)
    if stored is None:
        if await run_in_threadpool(
            _has_sibling_projection, runtime, "emotion", scope_id, role_id, entity_id,
        ):
            raise cross_role_denied()
        raise HTTPException(404, "Emotion state not found")
    values = stored
    events = await run_in_threadpool(runtime.store.list_emotion_events, scope_id=scope_id, role_id=role_id, subject_entity_id=entity_id)
    trend = "stable"
    if len(events) >= 2:
        old = events[-2]["current"]
        new = events[-1]["current"]
        old_score = float(old.get("joy", 0)) + float(old.get("trust", 0)) - float(old.get("sadness", 0)) - float(old.get("anger", 0))
        new_score = float(new.get("joy", 0)) + float(new.get("trust", 0)) - float(new.get("sadness", 0)) - float(new.get("anger", 0))
        trend = "improving" if new_score - old_score > 0.02 else "declining" if old_score - new_score > 0.02 else "stable"
    return envelope(request, {"entity_id": entity_id, "scope_id": scope_id,
                             "current_emotion": {name: values.get(name, 0.0) for name in
                                                 ("joy", "sadness", "fear", "anger", "trust", "anticipation", "arousal")},
                             "emotion_trend": trend, "last_updated": values.get("updated_at")})
