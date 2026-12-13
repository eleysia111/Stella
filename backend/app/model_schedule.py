"""N9 model schedule: generation, the 04:00 scheduler and "regenerate from now".

The model only proposes a candidate; Core (``stella.proactive.schedule``)
validates it and commits it atomically as the day's plan. Background runs
(04:00, startup catch-up, commitment reschedule) degrade to the seed draw;
the user's explicit regenerate never does (§7, §8).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import anyio
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from stella.memory.store import WorldScheduleConflict
from stella.proactive import schedule as core_schedule
from stella.timezone import get_timezone

from app import role_ai, schedule_prompts
from app.companion_context import runtime_lease, stable_runtime_request
from app.desktop import envelope
from app.errors import normalize_error_details
from app.role_registry import role_error
from app.schemas import RoleId

router = APIRouter(prefix="/roles", tags=["companion"])
logger = logging.getLogger("stella_desktop_api")

SHANGHAI = get_timezone("Asia/Shanghai")
GENERATION_HOUR = 4
REGENERATE_LIMIT = 3
RESCHEDULE_LIMIT = 1
MAX_REQUEST_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
TASK_PREFIX = "stella-schedule-"
_UPSTREAM_REASONS = {
    "NO_ACTIVE_PROVIDER": "NO_ACTIVE_PROVIDER",
    "UPSTREAM_TIMEOUT": "PROVIDER_TIMEOUT",
    "UPSTREAM_UNREACHABLE": "PROVIDER_UNREACHABLE",
    "UPSTREAM_UNAUTHORIZED": "PROVIDER_REJECTED",
    "UPSTREAM_RATE_LIMITED": "PROVIDER_REJECTED",
    "UPSTREAM_NOT_FOUND": "PROVIDER_REJECTED",
    "UPSTREAM_SERVER_ERROR": "PROVIDER_REJECTED",
}
_UPSTREAM_PASSTHROUGH = frozenset({"UPSTREAM_INVALID_RESPONSE", "UPSTREAM_OUTPUT_TRUNCATED"})
# Validation reason -> user-facing 422 code (§12).
_USER_CODES = {
    "MODEL_OUTPUT_INVALID": "SCHEDULE_OUTPUT_INVALID",
    "WORLD_VALIDATION_FAILED": "SCHEDULE_OUTPUT_INVALID",
    "ACTIVITY_TEXT_SLOT_MISMATCH": "ACTIVITY_TEXT_SLOT_MISMATCH",
    "COMMITMENT_CONFLICT": "SCHEDULE_COMMITMENT_CONFLICT",
}


class ScheduleRegenerate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    day_key: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    expected_plan_revision: int = Field(ge=0)


class _Degrade(Exception):
    """A generation failed with an N9 §8 reason; ``http`` is the user-path error."""

    def __init__(self, reason_code: str, http: HTTPException | None = None) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.http = http


def now_for(app) -> datetime:
    """Server time in Asia/Shanghai; tests inject ``app.state.schedule_clock``."""
    clock = getattr(app.state, "schedule_clock", None)
    value = clock() if callable(clock) else datetime.now(timezone.utc)
    return value.astimezone(SHANGHAI)


def primary_user_ids(app) -> tuple[str, ...]:
    """D6: 「这就是我」 from the *saved* channel settings, whether or not the channel runs.

    A stopped channel only means no new chats arrive; saved primaries and their
    commitments still shape the schedule. Worker thread: decrypts channel settings.
    Falls back to the running Core config when no settings store is available.
    """
    manager = getattr(app.state, "channel_manager", None)
    if manager is not None:
        try:
            saved = manager.saved_primary_user_ids()
        except Exception as exc:  # unreadable settings must not block the schedule
            logger.warning("schedule_primary_users_unavailable", extra={"error_type": type(exc).__name__})
        else:
            if saved:
                return saved
    config = getattr(getattr(app.state, "stella_service", None), "config", None)
    return tuple(dict.fromkeys(getattr(config, "primary_user_ids", ()) or ()))


def _lock(app, role_id: str) -> asyncio.Lock:
    locks = getattr(app.state, "schedule_locks", None)
    if locks is None:
        locks = app.state.schedule_locks = {}
    return locks.setdefault(role_id, asyncio.Lock())


def _log(event: str, *, role_id: str, day_key: str, kind: str, source: str | None = None,
         reason_code: str | None = None, level=logging.INFO) -> None:
    # Codes and identifiers only: never prompts, upstream bodies, memories or keys.
    extra = {"role_id": role_id, "day_key": day_key, "kind": kind}
    if source:
        extra["source"] = source
    if reason_code:
        extra["reason_code"] = reason_code
    logger.log(level, event, extra=extra)


def _http_code(exc: HTTPException) -> str:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    return str(detail.get("code") or "")


def _is_world_ready(runtime, role_id: str | None = None) -> bool:
    world = getattr(runtime, "world", None)
    return (world is not None and getattr(world, "store", None) is not None
            and bool(getattr(world, "data", {}).get("slot_definition"))
            and (role_id is None or str(getattr(world, "role_id", "")) == role_id)
            and getattr(getattr(runtime, "config", None), "world_role_id", None) == world.role_id)


# ---- input snapshot (§4.1) -------------------------------------------------------

def _prepare(runtime, primary_ids, day_key: str, cutoff: datetime, reason, *, truncate: bool = False):
    """Blocking: the base plan, the versioned model input and its revision.

    ``truncate`` (user regenerate, D9 Q1): a started multi-slot entry is cut at the
    cutoff, so the current slot and every later one can be rearranged.
    """
    world = runtime.world
    base = core_schedule.schedule_base(world, day_key, cutoff, truncate=truncate)
    commitments = runtime.schedule_primary_commitments(day_key=day_key, primary_user_ids=primary_ids)
    memories = runtime.schedule_primary_memories(now=cutoff, primary_user_ids=primary_ids)
    role_id = runtime.config.role_id
    recent = []
    day = datetime.fromisoformat(day_key).date()
    for offset in (3, 2, 1):
        previous = (day - timedelta(days=offset)).isoformat()
        # Only committed rows: building the input never generates or seeds a day.
        row = runtime.store.get_world_day_plan(world_id=world.world_id, day_key=previous, role_id=role_id)
        if row is not None:
            recent.append({"day_key": previous, "entries": [
                {"slot": item.get("slot"), "activity_id": item.get("activity_id"), "place": item.get("place")}
                for item in row["entries"]]})
    plan = base.plan
    snapshot = {
        "prompt_version": schedule_prompts.PROMPT_VERSION,
        "world": core_schedule.world_snapshot(world, plan),
        "day": {
            "day_key": day_key, "season": plan.season, "weather": plan.weather, "day_kind": plan.day_kind,
            "festivals": [list(item) for item in plan.festivals], "cutoff_at": cutoff.isoformat(),
            "preserved_entries": [{"slot": entry.slot, "activity_id": entry.activity_id,
                                   "place": entry.place, "material": entry.material}
                                  for entry in base.preserved],
            # Slots a started entry still covers: the candidate must leave them alone.
            "occupied_slots": sorted(core_schedule.occupied_slots(world, day_key, base.preserved)),
            # D9: the only slots the candidate may use, in day order.
            "available_slots": core_schedule.available_slots(world, plan, cutoff, base.preserved),
        },
        "commitments": [{"commitment_id": item.get("commitment_id"),
                         "slot": (item.get("detail") or {}).get("slot", "afternoon"),
                         "place": item.get("place"),
                         "material": (item.get("detail") or {}).get("material", "")}
                        for item in commitments],
        "recent_days": recent,
        "memories": [item["summary"] for item in memories],
        "reason": reason,
    }
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    return SimpleNamespace(
        base=base, snapshot=snapshot, commitments=commitments,
        input_revision=hashlib.sha256(encoded.encode()).hexdigest(),
        commitments_digest=core_schedule.commitments_digest(commitments, day_key),
        commitment_ids=[str(item.get("commitment_id")) for item in commitments],
    )


def _current_versions(runtime, primary_ids, day_key: str):
    commitments = runtime.schedule_primary_commitments(day_key=day_key, primary_user_ids=primary_ids)
    return runtime.world.config_revision, core_schedule.commitments_digest(commitments, day_key)


def _plan_view(runtime, role_id: str, day_key: str, *, preserved, replayed=False):
    world = runtime.world
    plan = world.plan_day(day_key, persist=False)
    entries = sorted(plan.entries, key=lambda item: (world.slot_order(item.slot), item.entry_id))
    used = runtime.store.count_world_day_generations(role_id=role_id, day_key=day_key, kind="user_regenerate")
    return {
        "role_id": role_id, "day_key": day_key, "plan_source": plan.source,
        "plan_revision": plan.plan_revision,
        "preserved_entry_ids": list(preserved), "regenerate_remaining": max(0, REGENERATE_LIMIT - used),
        "replayed": replayed,
        "entries": [{"entry_id": item.entry_id, "activity_id": item.activity_id, "place": item.place,
                     "place_name": world.place_name(item.place), "slot": item.slot, "at_minute": item.at_minute,
                     "material": item.material, "share_value": item.share_value, "mood_delta": item.mood_delta,
                     "source": item.source, "participants": list(item.participants)} for item in entries],
    }


def _request_hash(day_key: str, expected_plan_revision: int) -> str:
    return hashlib.sha256(json.dumps({"day_key": day_key, "expected_plan_revision": expected_plan_revision},
                                     sort_keys=True).encode()).hexdigest()


def _replay(runtime, role_id: str, row, request_hash: str | None):
    if request_hash is not None and row["request_hash"] != request_hash:
        raise role_error(409, "SCHEDULE_OPERATION_CONFLICT", operation_id=row["operation_id"])
    if row["status"] == "running":
        raise role_error(409, "SCHEDULE_GENERATION_IN_PROGRESS")
    if row["status"] == "failed":
        error = row.get("error")
        if error:  # the first response, verbatim
            raise HTTPException(int(error["status"]), detail={"code": error.get("code"), **(error.get("details") or {})})
        raise _user_error(row.get("reason_code") or "SCHEDULE_WRITE_FAILED")
    # Current entries with the current revision; preserved IDs are those of that operation.
    return _plan_view(runtime, role_id, row["day_key"], preserved=row.get("preserved_entry_ids", ()), replayed=True)


def _user_error(reason: str, details: dict | None = None) -> HTTPException:
    details = details or {}
    if reason in _USER_CODES:
        return role_error(422, _USER_CODES[reason], **details)
    if reason == "WORLD_REVISION_CONFLICT":
        return role_error(409, "SCHEDULE_VERSION_CONFLICT")
    if reason == "NO_ACTIVE_PROVIDER":
        return role_error(503, "NO_ACTIVE_PROVIDER")
    if reason == "PROVIDER_TIMEOUT":
        return role_error(504, "UPSTREAM_TIMEOUT")
    if reason in {"PROVIDER_UNREACHABLE", "PROVIDER_REJECTED"}:
        if reason == "PROVIDER_UNREACHABLE":
            return role_error(502, "UPSTREAM_UNREACHABLE")
        return role_error(502, "UPSTREAM_INVALID_RESPONSE", reason="upstream_error")
    return role_error(503, "SCHEDULE_WRITE_FAILED")


# ---- one generation ----------------------------------------------------------------

def _slot_repair_hint(world, base, candidate, cutoff, commitments, available):
    """D9: a candidate rejected only for its time slots gets one concrete repair hint."""
    try:
        core_schedule.validate_candidate(world, base.plan, candidate, cutoff=cutoff,
                                         commitments=commitments, preserved=base.preserved)
    except core_schedule.ScheduleCandidateError as error:
        if not (error.field or "").endswith(".slot"):
            return None
        usable = "、".join(available) if available else "（没有）"
        wrong = f"{error.slot} 已被占用或已经开始" if error.slot else f"{error.field} 不是可用的时段"
        return (f"上次的日程没通过校验：{wrong}，只能用 {usable}。每个时段最多一条。"
                "请只用这些时段重新给出完整的 JSON 对象。")
    return None


async def _call_model(app, provider, snapshot, repair: str | None = None):
    from app.notebook_ai import structured_for_app
    messages = schedule_prompts.messages(snapshot)
    if repair:
        messages = [*messages, {"role": "user", "content": repair}]
    try:
        result, _provider = await structured_for_app(
            app, messages, provider,
            max_request_bytes=MAX_REQUEST_BYTES, max_response_bytes=MAX_RESPONSE_BYTES)
        return result
    except HTTPException as exc:
        code = _http_code(exc)
        reason = _UPSTREAM_REASONS.get(code, "MODEL_OUTPUT_INVALID")
        # User path: upstream errors keep their existing codes (§12); bad output is 422.
        # K6: a reply the compat layer could not read keeps its specific code and reason.
        http = exc if code in _UPSTREAM_REASONS or code in _UPSTREAM_PASSTHROUGH else role_error(422, "SCHEDULE_OUTPUT_INVALID")
        raise _Degrade(reason, http) from None


async def _shielded(function, *args, **kwargs):
    with anyio.CancelScope(shield=True):
        return await run_in_threadpool(function, *args, **kwargs)


@asynccontextmanager
async def _no_lease():
    yield


def _error_record(exc: HTTPException) -> dict:
    """The user-facing error exactly as first returned: status, code and safe details."""
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    details = normalize_error_details({key: value for key, value in detail.items() if key not in {"code", "message"}})
    return {"status": int(exc.status_code), "code": _http_code(exc) or None,
            "details": details if isinstance(details, dict) else {}}


async def _mark_failed(app, runtime, *, role_id, day_key, kind, operation_id, reason_code, error=None):
    """Shielded; after a role switch the old runtime may be closed, so use the current store."""
    current = getattr(app.state, "stella_runtime", None) or runtime
    for store in dict.fromkeys((current.store, runtime.store)):
        try:
            await _shielded(store.fail_world_day_generation, role_id=role_id, day_key=day_key, kind=kind,
                            operation_id=operation_id, reason_code=reason_code, error=error)
            return
        except Exception as exc:  # try the other store; startup recovery is the last resort
            logger.warning("schedule_generation_failed error_type=%s", type(exc).__name__)


async def generate(app, *, kind: str, day_key: str, cutoff: datetime, operation_id: str | None = None,
                   request_hash: str = "background", user: bool = False,
                   expected_plan_revision: int | None = None, reason=None, lease=None):
    """Run one generation for the active role. Background runs return a short outcome dict.

    ``lease`` (background only) pins the runtime for the prepare phase and again
    for validate+commit, never across the upstream call: a role switch, reload
    or restore does not wait behind a 90 s model call (§10).
    """
    lease = lease or _no_lease
    async with lease():
        runtime = app.state.stella_runtime
        role_id = runtime.config.role_id
        world = runtime.world
        primary = await run_in_threadpool(primary_user_ids, app)
        operation_id = operation_id or uuid4().hex
        prepared = await run_in_threadpool(_prepare, runtime, primary, day_key, cutoff, reason,
                                           truncate=kind == "user_regenerate")
        base = prepared.base
        if user and not prepared.snapshot["day"]["available_slots"]:
            # D9: nothing left to arrange today; checked before any attempt is used.
            raise role_error(409, "SCHEDULE_NOTHING_TO_REGENERATE")
        provider = None
        if user:
            if (base.expected_plan_revision or 0) != expected_plan_revision:
                raise role_error(409, "SCHEDULE_VERSION_CONFLICT")
            desktop = getattr(app.state, "desktop", None)
            if desktop is None:
                raise role_error(503, "NO_ACTIVE_PROVIDER")
            provider = await run_in_threadpool(role_ai._provider_snapshot, desktop)  # 503 before any reservation
        limit = REGENERATE_LIMIT if kind == "user_regenerate" else RESCHEDULE_LIMIT if kind == "commitment_reschedule" else None
        try:
            status, row = await run_in_threadpool(
                runtime.store.begin_world_day_generation, role_id=role_id, day_key=day_key, kind=kind,
                operation_id=operation_id, request_hash=request_hash, cutoff_at=cutoff.isoformat(),
                input_revision=prepared.input_revision, world_config_revision=base.config_revision,
                prompt_version=schedule_prompts.PROMPT_VERSION, started_at=now_for(app).isoformat(), limit=limit)
        except WorldScheduleConflict as conflict:
            if user:
                raise role_error(409, conflict.code) from None
            if conflict.code == "SCHEDULE_REGENERATE_LIMIT_REACHED":
                _log("schedule_reschedule_skipped", role_id=role_id, day_key=day_key, kind=kind)
            return {"outcome": "skipped", "reason_code": conflict.code}
        if status == "existing":
            if user:
                return await run_in_threadpool(_replay, runtime, role_id, row, request_hash)
            return {"outcome": "existing", "status": row["status"]}
    generation = {"kind": kind, "operation_id": operation_id, "commitment_ids": prepared.commitment_ids}
    failed = {"role_id": role_id, "day_key": day_key, "kind": kind, "operation_id": operation_id}
    try:
        try:
            if provider is None:
                desktop = getattr(app.state, "desktop", None)
                if desktop is None:
                    raise _Degrade("NO_ACTIVE_PROVIDER", role_error(503, "NO_ACTIVE_PROVIDER"))
                try:
                    provider = await run_in_threadpool(role_ai._provider_snapshot, desktop)
                except HTTPException as exc:
                    raise _Degrade("NO_ACTIVE_PROVIDER", exc) from None
            candidate = await _call_model(app, provider, prepared.snapshot)
            # D9: one repair retry for wrong or occupied slots, inside the same operation.
            hint = await run_in_threadpool(_slot_repair_hint, world, base, candidate, cutoff,
                                           prepared.commitments, prepared.snapshot["day"]["available_slots"])
            if hint:
                candidate = await _call_model(app, provider, prepared.snapshot, repair=hint)
        except _Degrade as failure:
            candidate, early_failure = None, failure
        else:
            early_failure = None
        try:
            async with lease():
                if app.state.stella_runtime is not runtime:
                    raise _Stale()
                try:
                    if early_failure is not None:
                        raise early_failure
                    try:
                        new_entries = await run_in_threadpool(
                            core_schedule.validate_candidate, world, base.plan, candidate, cutoff=cutoff,
                            commitments=prepared.commitments, preserved=base.preserved)
                    except core_schedule.ScheduleCandidateError as error:
                        raise _Degrade(error.reason_code, _user_error(error.reason_code, error.details())) from None
                    # Step 7: the world and the commitments must not have changed meanwhile.
                    config_revision, digest = await run_in_threadpool(_current_versions, runtime, primary, day_key)
                    if config_revision != base.config_revision or digest != prepared.commitments_digest:
                        raise _Degrade("WORLD_REVISION_CONFLICT", role_error(409, "SCHEDULE_VERSION_CONFLICT"))
                    try:
                        revision = await _shielded(core_schedule.commit_schedule, world, base, new_entries,
                                                   source="model", generation=generation,
                                                   finished_at=now_for(app).isoformat())
                    except WorldScheduleConflict as conflict:
                        raise _Degrade("SCHEDULE_WRITE_FAILED", role_error(
                            409 if conflict.code == "SCHEDULE_VERSION_CONFLICT" else 503, conflict.code)) from None
                except _Degrade as failure:
                    if user:
                        http = failure.http or _user_error(failure.reason_code)
                        await _mark_failed(app, runtime, **failed, reason_code=failure.reason_code,
                                           error=_error_record(http))
                        _log("schedule_regenerate_failed", role_id=role_id, day_key=day_key, kind=kind,
                             reason_code=failure.reason_code, level=logging.WARNING)
                        raise http from None
                    return await _degrade(app, runtime, base, generation, day_key, failure.reason_code)
        except (_Stale, HTTPException):
            if user:
                raise
            # Background: the runtime was replaced or the lease is busy; drop the result.
            await _mark_failed(app, runtime, **failed, reason_code="SCHEDULE_WRITE_FAILED")
            _log("schedule_generation_degraded", role_id=role_id, day_key=day_key, kind=kind,
                 reason_code="SCHEDULE_WRITE_FAILED", level=logging.WARNING)
            return {"outcome": "failed", "reason_code": "SCHEDULE_WRITE_FAILED"}
    except asyncio.CancelledError:
        await _mark_failed(app, runtime, **failed, reason_code="SCHEDULE_WRITE_FAILED")
        raise
    except HTTPException:
        raise  # user-path errors already recorded above
    except Exception as exc:
        # Never leave the record running: it would block every later generation of the role.
        await _mark_failed(app, runtime, **failed, reason_code="SCHEDULE_WRITE_FAILED",
                           error={"status": 500, "code": "INTERNAL_ERROR", "details": {}} if user else None)
        logger.warning("schedule_generation_failed error_type=%s", type(exc).__name__,
                       extra={"role_id": role_id, "day_key": day_key, "kind": kind})
        if user:
            raise
        return {"outcome": "failed", "reason_code": "SCHEDULE_WRITE_FAILED"}
    _log("schedule_generated", role_id=role_id, day_key=day_key, kind=kind, source="model")
    if user:
        return await run_in_threadpool(_plan_view, runtime, role_id, day_key,
                                       preserved=[entry.entry_id for entry in base.preserved])
    return {"outcome": "model", "plan_revision": revision}


class _Stale(Exception):
    """The runtime was replaced (role switch) while the model call ran."""


async def _degrade(app, runtime, base, generation, day_key: str, reason_code: str):
    """§8: future entries fall back to the seed draw; the past stays as it was."""
    role_id = runtime.config.role_id
    try:
        revision = await _shielded(core_schedule.commit_seed_fallback, runtime.world, base, reason_code,
                                   generation=generation, finished_at=now_for(app).isoformat())
    except (WorldScheduleConflict, sqlite3.Error, OSError, ValueError):
        await _mark_failed(app, runtime, role_id=role_id, day_key=day_key, kind=generation["kind"],
                           operation_id=generation["operation_id"], reason_code="SCHEDULE_WRITE_FAILED")
        _log("schedule_generation_degraded", role_id=role_id, day_key=day_key, kind=generation["kind"],
             reason_code="SCHEDULE_WRITE_FAILED", level=logging.WARNING)
        return {"outcome": "failed", "reason_code": "SCHEDULE_WRITE_FAILED"}
    _log("schedule_generation_degraded", role_id=role_id, day_key=day_key, kind=generation["kind"],
         source="seed_fallback", reason_code=reason_code, level=logging.WARNING)
    return {"outcome": "seed_fallback", "reason_code": reason_code, "plan_revision": revision}


# ---- background (§2.2, §2.3, §3.3, §6) -----------------------------------------------

def target_day(now: datetime) -> str | None:
    """The calendar-keyed logical day generated at 04:00; None before 04:00."""
    local = now.astimezone(SHANGHAI)
    return local.date().isoformat() if local.hour >= GENERATION_HOUR else None


def _day_pending(runtime, day_key: str) -> bool:
    rows = runtime.store.list_world_day_generations(role_id=runtime.config.role_id, day_key=day_key)
    # kind=day is attempted once per day; an interrupted attempt is failed and not re-run.
    return not any(row["kind"] == "day" for row in rows)


def _revalidate(runtime, days, now):
    return [(day, outcome) for day in days
            if (outcome := core_schedule.revalidate_committed_day(runtime.world, day, now)) == "seed_fallback"]


def _reschedule_need(runtime, primary, day_key: str, now: datetime):
    rows = runtime.store.list_world_day_generations(role_id=runtime.config.role_id, day_key=day_key)
    committed = [row for row in rows if row["status"] in {"model", "seed_fallback"}]
    if not committed:
        return None
    covered = {item for row in committed for item in row.get("commitment_ids", ())}
    commitments = runtime.schedule_primary_commitments(day_key=day_key, primary_user_ids=primary)
    fresh = [item for item in core_schedule.commitment_requirements(runtime.world, day_key, commitments, now)
             if item.commitment_id not in covered]
    if not fresh:
        return None
    used = any(row["kind"] == "commitment_reschedule" for row in rows)
    return {"commitment_ids": sorted(item.commitment_id for item in fresh), "exhausted": used}


async def schedule_tick(app) -> list[dict]:
    """One scheduler pass for the active role. Never called from read paths.

    The runtime lease is held only for the checks, the prepare phase and
    validate+commit; never while waiting for the upstream model.
    """
    runtime = getattr(app.state, "stella_runtime", None)
    from app.setup_state import is_setup_runtime
    # N13 K70b: the placeholder has no world; the first real role is picked up by the next tick.
    if runtime is None or is_setup_runtime(runtime) or not _is_world_ready(runtime):
        return []
    role_id = runtime.config.role_id
    lock = _lock(app, role_id)
    if lock.locked():
        return []
    service = getattr(app.state, "stella_service", None)

    def lease():
        return runtime_lease(service)

    outcomes: list[dict] = []
    try:
        async with lock:
            async with lease():
                runtime = app.state.stella_runtime
                if not _is_world_ready(runtime, role_id):
                    return []
                now = now_for(app)
                current = runtime.world.day_key_of(now)
                target = target_day(now)
                days = tuple(dict.fromkeys(day for day in (current, target) if day))
                for day, _ in await run_in_threadpool(_revalidate, runtime, days, now):
                    _log("schedule_generation_degraded", role_id=role_id, day_key=day, kind="day",
                         source="seed_fallback", reason_code="WORLD_REVISION_CONFLICT", level=logging.WARNING)
                    outcomes.append({"day_key": day, "outcome": "seed_fallback",
                                     "reason_code": "WORLD_REVISION_CONFLICT"})
                pending = bool(target) and await run_in_threadpool(_day_pending, runtime, target)
            if pending:
                outcomes.append({"day_key": target, "kind": "day",
                                 **await generate(app, kind="day", day_key=target, cutoff=now, lease=lease)})
            primary = await run_in_threadpool(primary_user_ids, app)
            if not primary:
                return outcomes
            async with lease():
                if app.state.stella_runtime is not runtime:
                    return outcomes
                need = await run_in_threadpool(_reschedule_need, runtime, primary, current, now)
            if need is None:
                return outcomes
            if need["exhausted"]:
                skipped = getattr(app.state, "schedule_skip_logged", None)
                if skipped is None:
                    skipped = app.state.schedule_skip_logged = set()
                key = (role_id, current, tuple(need["commitment_ids"]))
                if key not in skipped:
                    skipped.add(key)
                    _log("schedule_reschedule_skipped", role_id=role_id, day_key=current,
                         kind="commitment_reschedule")
                outcomes.append({"day_key": current, "kind": "commitment_reschedule", "outcome": "skipped"})
            else:
                outcomes.append({"day_key": current, "kind": "commitment_reschedule",
                                 **await generate(app, kind="commitment_reschedule", day_key=current, cutoff=now,
                                                  reason={"new_commitment_ids": need["commitment_ids"]},
                                                  lease=lease)})
    except HTTPException:
        return outcomes  # lifecycle busy: the next tick retries
    return outcomes


async def recover(app) -> int:
    """Startup: interrupted ``running`` records become ``failed`` and are not re-run."""
    runtime = getattr(app.state, "stella_runtime", None)
    store = getattr(runtime, "store", None)
    if store is None or not callable(getattr(store, "recover_world_day_generations", None)):
        return 0
    return await run_in_threadpool(store.recover_world_day_generations)


async def scheduler_loop(app) -> None:
    """Startup catch-up immediately, then a pass every ``schedule_tick_seconds``."""
    interval = float(getattr(app.state, "schedule_tick_seconds", 60.0))
    while True:
        try:
            await schedule_tick(app)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # one failed pass must not stop the daily schedule
            logger.warning("schedule_tick_failed error_type=%s", type(exc).__name__)
        await asyncio.sleep(interval)


def start_scheduler(app) -> asyncio.Task:
    return asyncio.create_task(scheduler_loop(app), name=f"{TASK_PREFIX}scheduler")


# ---- user regenerate (§7) ---------------------------------------------------------

def regenerate_cutoff(world, day_key: str, now: datetime) -> datetime:
    """N9 third draft D2: start of the slot ``now`` falls in, so the current slot is rewritten too.

    Entries that started earlier (finished slots, and multi-slot entries that
    began before this slot) keep the §2.2 rule and stay byte for byte. Outside
    every slot nothing is in progress, so the cutoff is ``now`` itself.
    """
    try:
        slot = world._slot(now)  # Core's own slot lookup (same rule as plan_day / state_at)
    except ValueError:
        return now
    start = core_schedule.slot_start(world, day_key, slot)
    return start if start is not None and start <= now else now


@router.post("/{role_id}/schedule/regenerate")
@stable_runtime_request
async def regenerate_schedule(role_id: RoleId, payload: ScheduleRegenerate, request: Request):
    from app.role_context import require_role_context
    runtime = await require_role_context(request, role_id=role_id, scope_ids=())
    if not _is_world_ready(runtime, role_id) or runtime.config.role_id != role_id:
        raise role_error(404, "WORLD_NOT_CONFIGURED")
    app = request.app
    now = now_for(app)
    current = runtime.world.day_key_of(now)
    if payload.day_key != current:
        raise role_error(409, "SCHEDULE_DAY_NOT_CURRENT", current_day_key=current)
    request_hash = _request_hash(payload.day_key, payload.expected_plan_revision)
    existing = await run_in_threadpool(runtime.store.get_world_day_generation, role_id=role_id,
                                       kind="user_regenerate", operation_id=payload.operation_id)
    if existing is not None:
        return envelope(request, await run_in_threadpool(_replay, runtime, role_id, existing, request_hash))
    lock = _lock(app, role_id)
    if lock.locked():
        raise role_error(409, "SCHEDULE_GENERATION_IN_PROGRESS")
    async with lock:
        cutoff = regenerate_cutoff(runtime.world, current, now)
        result = await generate(app, kind="user_regenerate", day_key=current, cutoff=cutoff,
                                operation_id=payload.operation_id, request_hash=request_hash, user=True,
                                expected_plan_revision=payload.expected_plan_revision)
    return envelope(request, result)


def world_state_fields(runtime, plan, current_day_key: str) -> dict:
    """§9 read-only fields for world-state; reading never generates or rewrites."""
    count = getattr(getattr(runtime, "store", None), "count_world_day_generations", None)
    used = count(role_id=runtime.config.role_id, day_key=plan.day_key, kind="user_regenerate") if callable(count) else 0
    source = getattr(plan, "source", "seed")
    return {
        "plan_source": source,
        "plan_revision": int(getattr(plan, "plan_revision", 0)),
        "fallback_reason_code": getattr(plan, "fallback_reason_code", None) if source == "seed_fallback" else None,
        # Only the current logical day can be regenerated (§7).
        "regenerate_remaining": max(0, REGENERATE_LIMIT - used) if plan.day_key == current_day_key else 0,
    }
