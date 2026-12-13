"""Read-only companion world and mood projections."""
from __future__ import annotations

from datetime import date, datetime, timezone
import logging
import math
from typing import Annotated, Literal
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from stella.timezone import get_timezone
from stella.proactive.mood import role_mood_band
from stella.proactive.mood_expression import finite_components, validate_role_mood_expression
from app.desktop import envelope
from app.role_context import role_error, require_role_context
from app.schemas import PathId, RoleId, Scope
from app.companion_context import stable_runtime_request, read_documents
from app.model_schedule import world_state_fields

router = APIRouter(prefix="/roles", tags=["companion"])
class _CompanionMoodDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class CompanionMoodDriver(_CompanionMoodDTO):
    entry_id: str
    material: str
    delta: float = Field(ge=-1, le=1)


class CompanionMoodExpression(_CompanionMoodDTO):
    text: str = Field(min_length=1, max_length=160)
    source: Literal["llm"]
    generated_at: str = Field(min_length=1)
    source_event_ids: list[str]


class CompanionMoodData(_CompanionMoodDTO):
    role_id: str
    day_key: str
    mood: float = Field(ge=-1, le=1)
    band: Literal["positive", "neutral", "low"]
    components: dict[str, float]
    source: Literal["persisted", "projected"]
    drivers: list[CompanionMoodDriver]
    expression_status: Literal["not_generated", "insufficient_evidence", "pending", "ready", "failed"]
    expression: CompanionMoodExpression | None


class CompanionMoodMeta(_CompanionMoodDTO):
    timestamp: str
    request_id: str


class CompanionMoodEnvelope(_CompanionMoodDTO):
    success: Literal[True]
    data: CompanionMoodData
    error: None
    meta: CompanionMoodMeta

def _world_state_payload(runtime, *, role_id: str, scope_id: str, now: datetime, plan,
                         commitments_applied: bool, commitment_subject):
    world = runtime.world
    state = world.state_at(now, plan=plan)
    day_kind_metadata = world.day_kind_metadata(plan)
    slot_rows = list(world.data.get("slot_definition", ()))
    entries = sorted(plan.entries, key=lambda item: (world.slot_order(item.slot), item.entry_id))

    def entry_dto(item):
        return {
            "entry_id": item.entry_id,
            "activity_id": item.activity_id,
            "place": item.place,
            "place_name": world.place_name(item.place),
            "slot": item.slot,
            "at_minute": item.at_minute,
            "material": item.material,
            "share_value": item.share_value,
            "mood_delta": item.mood_delta,
            "source": item.source,
            # D9: slots this entry covers (multi-slot activities, cut short by a regenerate).
            "span_slots": world.entry_span(item),
        }

    current = next((item for item in entries if state.current_entry and item.entry_id == state.current_entry.entry_id), None)
    # D9: slots with no entry of their own that an earlier multi-slot activity still covers.
    continuations = [{"slot": slot, "entry_id": covering.entry_id, "continues_from": covering.slot}
                     for slot in world.slot_ids()
                     if (covering := world.covering_entry(plan, slot)) is not None]
    return {
        "role_id": role_id,
        "scope_id": scope_id,
        "now": now.isoformat(),
        "day_key": state.day_key,
        "season": state.season,
        "weather": state.weather,
        "day_kind": state.day_kind,
        "restricted_slots": day_kind_metadata["restricted_slots"],
        "restricted_label": day_kind_metadata["restricted_label"],
        "slot": state.slot,
        "timezone_name": world.timezone_name,
        "festivals": [list(item) for item in plan.festivals],
        "physics_facts": list(state.physics_facts),
        "slot_definition": [dict(row) for row in slot_rows],
        "current_entry": {**entry_dto(current), "continues_from": state.continues_from} if current else None,
        "continuations": continuations,
        "entries": [entry_dto(item) for item in entries],
        "encounters": [{"mate_id": item.mate_id, "name": item.name,
                        "place": item.place, "relation": item.relation}
                       for item in state.encounters],
        "updated_at": now.isoformat(),
        "commitments_applied": commitments_applied,
        "commitment_subject": commitment_subject,
        # N9 §9: provenance of the day's plan; reading never generates it.
        **world_state_fields(runtime, plan, world.day_key_of(now)),
    }


@router.get("/{role_id}/scope/{scope_id}/world-state")
@router.get("/{role_id}/world-state")  # D24 §7.3: no scope in the path; scope_id is filled in
@stable_runtime_request
async def get_world_state(
    role_id: RoleId,
    scope_id: Scope,
    request: Request,
    day_key: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    subject_entity_id: Annotated[PathId | None, Query()] = None,
):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    world = getattr(runtime, "world", None)
    configured_world_role = getattr(getattr(runtime, "config", None), "world_role_id", None)
    if (world is None or not getattr(world, "data", {}).get("slot_definition")
            or role_id != str(getattr(world, "role_id", ""))
            or configured_world_role != role_id):
        raise role_error(404, "WORLD_NOT_CONFIGURED", "World model is not configured for this role")
    # The N9 schedule clock (tests inject a fixed one) keeps world-state and regenerate on one "now".
    clock = getattr(request.app.state, "schedule_clock", None)
    now = (clock() if callable(clock) else datetime.now(timezone.utc)).astimezone(get_timezone(world.timezone_name))
    current_day_key = world.day_key_of(now)
    if day_key is not None:
        try:
            date.fromisoformat(day_key)
        except ValueError:
            raise role_error(422, "INVALID_INPUT", "day_key must be a valid YYYY-MM-DD date") from None
        if day_key != current_day_key:
            raise HTTPException(409, detail={"code": "WORLD_DAY_KEY_MISMATCH",
                                             "message": "day_key must match the current logical day",
                                             "current_day_key": current_day_key})

    from app.model_schedule import primary_user_ids
    # D6: saved 「这就是我」, whether or not the channel is running.
    primary_ids = await run_in_threadpool(primary_user_ids, request.app)
    if subject_entity_id is not None:
        catalog = await run_in_threadpool(read_documents, runtime, "contact", scope_id, role_id=role_id)
        owns_entity = any(
            (item.get("entity_id") or item.get("id")) == subject_entity_id for item in catalog
        )
        has_facts = await run_in_threadpool(_entity_has_visible_facts, runtime, role_id, scope_id, subject_entity_id)
        if not (owns_entity or has_facts):
            raise role_error(404, "NOT_FOUND", "Entity is not visible in this role and scope")
        subject = subject_entity_id
    else:
        subject = primary_ids[0] if len(primary_ids) == 1 else None

    applied = len(primary_ids) == 1
    if subject_entity_id is not None:
        applied = True
    if applied:
        selected_subject = subject_entity_id or primary_ids[0]
        plan = await run_in_threadpool(runtime.plan_world_day,scope_id=scope_id, subject_entity_id=selected_subject,
                                      day_key=current_day_key, persist_conflicts=False,
                                      persist_plan=False)
    else:
        plan = await run_in_threadpool(runtime.plan_world_day,scope_id=scope_id, subject_entity_id=None,
                                      day_key=current_day_key, persist_conflicts=False,
                                      persist_plan=False)
    commitment_subject = subject if applied else (
        None if not primary_ids else {"status": "ambiguous", "configured_count": len(primary_ids)}
    )
    payload = await run_in_threadpool(_world_state_payload,
        runtime, role_id=role_id, scope_id=scope_id, now=now, plan=plan,
        commitments_applied=applied, commitment_subject=commitment_subject,
    )
    # D6: the same saved primary ids the schedule uses; false only when 「这就是我」 was never
    # set. channel_running only tells the card that no new chats are arriving.
    payload["primary_user_configured"] = bool(primary_ids)
    manager = getattr(request.app.state, "channel_manager", None)
    payload["channel_running"] = bool(manager is not None and manager.running())
    # D18: the home page's proactive-message line, from persisted state only.
    from app.proactive_status import proactive_status
    try:
        payload["proactive_status"] = await run_in_threadpool(proactive_status, request.app, runtime, now)
    except Exception as exc:  # the schedule card must not fail because of this one line
        logging.getLogger("stella_desktop_api.companion").warning(
            "proactive_status_unavailable", extra={"error_type": type(exc).__name__})
        payload["proactive_status"] = None
    return envelope(request, payload)


def _companion_mood_payload(runtime, *, role_id: str, scope_id: str) -> dict:
    mood = getattr(runtime, "mood", None)
    world = getattr(runtime, "world", None)
    if (world is None or not getattr(world, "data", {}).get("slot_definition")
            or role_id != str(getattr(world, "role_id", ""))
            or role_id != str(getattr(getattr(runtime, "config", None), "world_role_id", ""))):
        raise role_error(404, "WORLD_NOT_CONFIGURED", "World model is not configured for this role")
    if (mood is None or role_id != str(getattr(mood, "role_id", ""))
            or not callable(getattr(mood, "role_daily_projection", None))
            or not callable(getattr(runtime, "role_mood_inputs", None))):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Role mood service is unavailable")

    now = datetime.now(timezone.utc).astimezone(get_timezone(world.timezone_name))
    day_key = world.day_key_of(now)
    try:
        material, world_events = runtime.role_mood_inputs(now=now, day_key=day_key)
        projection = mood.role_daily_projection(
            day_key=day_key, material=material, world_events=world_events,
        )
        mood_value = float(projection.mood)
        if not math.isfinite(mood_value):
            raise ValueError("non_finite_role_mood")
        components = finite_components(projection.components)
        data = CompanionMoodData.model_validate({
            "role_id": role_id,
            "day_key": day_key,
            "mood": mood_value,
            "band": role_mood_band(mood_value),
            "components": components,
            "source": projection.source,
            "drivers": [
                {"entry_id": item.entry_id, "material": item.material, "delta": item.delta}
                for item in projection.drivers
            ],
            **_companion_mood_expression(
                runtime, role_id=role_id, day_key=day_key,
                projection=projection, world_events=world_events, now=now,
            ),
        })
    except (ValidationError, TypeError, ValueError, OverflowError):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Role mood data is unavailable") from None
    return data.model_dump(mode="json")


def _companion_mood_expression(runtime, *, role_id: str, day_key: str,
                               projection, world_events, now=None) -> dict:
    evidence = []
    for event in world_events:
        if isinstance(event, dict):
            event_id = event.get("event_id", "")
            material = event.get("material", "")
        else:
            values = tuple(event)
            event_id = values[0] if len(values) >= 1 else ""
            material = values[3] if len(values) >= 4 else ""
        if str(event_id).strip() and str(material).strip():
            evidence.append(event)
    if not evidence:
        return {"expression_status": "insufficient_evidence", "expression": None}
    build_input = getattr(runtime, "current_role_mood_expression_input", None)
    if not callable(build_input):
        return {"expression_status": "not_generated", "expression": None}
    expression_input = build_input(
        day_key=day_key, projection=projection, world_events=world_events,
    )
    if expression_input is None or expression_input.role_id != role_id:
        return {"expression_status": "not_generated", "expression": None}
    row = runtime.store.get_role_mood_expression(
        role_id=role_id, day_key=day_key,
        fingerprint=expression_input.fingerprint,
        prompt_version=expression_input.prompt_version,
    )
    if row is None:
        exhausted = runtime.store.role_mood_expression_started_calls(
            role_id=role_id, day_key=day_key,
        ) >= 2
        return {"expression_status": "failed" if exhausted else "not_generated", "expression": None}
    if row["status"] != "ready":
        status = row["status"]
        if status == "pending":
            try:
                started = datetime.fromisoformat(str(row.get("updated_at", "")).replace("Z", "+00:00"))
                profile = getattr(runtime, "_mood_expression_profile", None) or {}
                timeout = float(profile.get("timeout_seconds", 30.0))
                age = ((now or datetime.now(timezone.utc)) - started).total_seconds()
                if (started.tzinfo is None or not math.isfinite(timeout)
                        or not 0.1 <= timeout <= 30 or not 0 <= age <= timeout + 1.0):
                    status = "failed"
            except (TypeError, ValueError, OverflowError):
                status = "failed"
        return {"expression_status": status, "expression": None}
    text = validate_role_mood_expression(row.get("text"), max_chars=160)
    generated_at = row.get("generated_at")
    source_ids = list(row.get("source_event_ids") or ())
    if (text is None or not generated_at or not source_ids
            or tuple(source_ids) != expression_input.source_event_ids):
        return {"expression_status": "failed", "expression": None}
    try:
        parsed_generated_at = datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
    except ValueError:
        return {"expression_status": "failed", "expression": None}
    if (parsed_generated_at.tzinfo is None
            or parsed_generated_at.utcoffset() != timezone.utc.utcoffset(parsed_generated_at)):
        return {"expression_status": "failed", "expression": None}
    return {
        "expression_status": "ready",
        "expression": {
            "text": text, "source": "llm", "generated_at": parsed_generated_at.astimezone(get_timezone("Asia/Shanghai")).isoformat(),
            "source_event_ids": source_ids,
        },
    }


@router.get(
    "/{role_id}/companion-mood",  # D24 §7.3
    response_model=CompanionMoodEnvelope,
    responses={
        404: {"description": "No world is configured for this role"},
        503: {"description": "Role mood service or data is unavailable"},
    },
)
@router.get(
    "/{role_id}/scope/{scope_id}/companion-mood",
    response_model=CompanionMoodEnvelope,
    responses={
        404: {"description": "No world is configured for this role"},
        503: {"description": "Role mood service or data is unavailable"},
    },
)
@stable_runtime_request
async def get_companion_mood(role_id: RoleId, scope_id: Scope, request: Request):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    payload = await run_in_threadpool(
        _companion_mood_payload, runtime, role_id=role_id, scope_id=scope_id,
    )
    return envelope(request, payload)


def _entity_has_visible_facts(runtime, role_id: str, scope_id: str, entity_id: str) -> bool:
    method = getattr(runtime.store, "list_visible_facts", None)
    return bool(method(scope_id=scope_id, role_id=role_id, entity_id=entity_id)) if callable(method) else False


@router.get("/{role_id}/scope/{scope_id}/companion-bonding")
@router.get("/{role_id}/companion-bonding")  # D24 §7.3
@stable_runtime_request
async def get_companion_bonding(role_id: RoleId, scope_id: Scope, request: Request):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    raise role_error(404, "BONDING_NOT_AVAILABLE", "No trustworthy bonding source is configured")
