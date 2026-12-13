"""N9 model schedule: validate a model candidate against the role world.

The model only proposes; everything here is the server-side final check
(N9 §5 steps 1–6) and the cutoff merge rule (§2.2): entries starting before
``cutoff`` stay exactly as stored, entries starting at or after it are
replaced. Seed draws and model candidates share the same eligibility,
physics and text-slot checks.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from .world import DayPlan, DayPlanEntry, RoleWorld

REASON_CODES = (
    "NO_ACTIVE_PROVIDER", "PROVIDER_TIMEOUT", "PROVIDER_UNREACHABLE", "PROVIDER_REJECTED",
    "MODEL_OUTPUT_INVALID", "WORLD_VALIDATION_FAILED", "ACTIVITY_TEXT_SLOT_MISMATCH",
    "COMMITMENT_CONFLICT", "WORLD_REVISION_CONFLICT", "SCHEDULE_WRITE_FAILED",
)
TIER_FLOORS = ("stranger", "acquaintance", "close")
MAX_MATERIAL_CHARS = 60
MAX_TAGS = 8
_ENTRY_KEYS = frozenset({"slot", "at_minute", "activity_id", "material", "place", "participants",
                         "share_value", "tier_floor", "mood_delta", "tags"})
_TEMPORARY_KEYS = frozenset({"place", "share_value", "tier_floor", "mood_delta", "tags"})


class ScheduleCandidateError(ValueError):
    """A rejected candidate; ``reason_code`` is one of ``REASON_CODES``."""

    def __init__(self, reason_code: str, *, slot: str | None = None, field: str | None = None,
                 commitment_id: str | None = None) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.slot = slot
        self.field = field
        self.commitment_id = commitment_id

    def details(self) -> dict[str, str]:
        return {key: value for key, value in (("slot", self.slot), ("field", self.field),
                                              ("commitment_id", self.commitment_id)) if value}


@dataclass(frozen=True)
class CommitmentRequirement:
    commitment_id: str
    slot: str
    place: str | None


def split_at_cutoff(world: RoleWorld, plan: DayPlan, cutoff: datetime) -> tuple[tuple[DayPlanEntry, ...], tuple[DayPlanEntry, ...]]:
    """(preserved, replaceable): an entry already started or ended is preserved."""
    preserved: list[DayPlanEntry] = []
    replaceable: list[DayPlanEntry] = []
    for entry in plan.entries:
        # No interval (e.g. a slot removed by a world edit): kept as stored.
        start = world.entry_start(entry, plan.day_key)
        (preserved if start is None or start < cutoff else replaceable).append(entry)
    return tuple(preserved), tuple(replaceable)


def occupied_slots(world: RoleWorld, day_key: str, preserved: Sequence[DayPlanEntry]) -> set[str]:
    """Slots a started entry still covers: its own slot plus the later ones it runs into
    (library ``duration_slots``, or the cut-short ``span_slots`` after a regenerate)."""
    result: set[str] = set()
    for entry in preserved:
        result.update(world.covered_slots(entry))
    return result


def truncate_preserved(world: RoleWorld, day_key: str, preserved: Sequence[DayPlanEntry],
                       cutoff: datetime) -> tuple[DayPlanEntry, ...]:
    """Q1 (v1.1.2): 「从现在开始」 frees the current slot and every later one. A started
    multi-slot entry keeps only the slots that begin before ``cutoff``."""
    result = []
    for entry in preserved:
        covered = world.covered_slots(entry)
        kept = [slot for slot in covered
                if (start := slot_start(world, day_key, slot)) is not None and start < cutoff]
        if covered and len(kept) < len(covered):
            entry = replace(entry, span_slots=max(1, len(kept)))
        result.append(entry)
    return tuple(result)


def available_slots(world: RoleWorld, plan: DayPlan, cutoff: datetime,
                    preserved: Sequence[DayPlanEntry]) -> list[str]:
    """D9: slots a candidate may use, in day order — starting at or after ``cutoff``, not
    covered by a started entry and not restricted by the day kind."""
    occupied = occupied_slots(world, plan.day_key, preserved)
    restricted = _restricted(world, plan)
    return [slot for slot in world.slot_ids()
            if slot not in occupied and slot not in restricted
            and (start := slot_start(world, plan.day_key, slot)) is not None and start >= cutoff]


def slot_start(world: RoleWorld, day_key: str, slot: str, at_minute: int | None = None) -> datetime | None:
    probe = DayPlanEntry("probe", "", "", slot, "", 0.0, "stranger", 0.0, "inferred", "probe", at_minute)
    return world.entry_start(probe, day_key)


def commitments_for_day(commitments: Sequence[Mapping[str, Any]], day_key: str) -> tuple[Mapping[str, Any], ...]:
    """Confirmed (accepted), not-cancelled commitments whose window covers the day."""
    result: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    for row in commitments:
        value = row.get("commitment", row)
        window = value.get("window") or ()
        commitment_id = str(value.get("commitment_id", ""))
        if (value.get("status") != "accepted" or not window or not commitment_id
                or commitment_id in seen or day_key < str(window[0]) or day_key > str(window[-1])):
            continue
        seen.add(commitment_id)
        result.append(value)
    return tuple(sorted(result, key=lambda item: str(item.get("commitment_id"))))


def commitment_requirements(world: RoleWorld, day_key: str, commitments: Sequence[Mapping[str, Any]],
                            cutoff: datetime) -> tuple[CommitmentRequirement, ...]:
    """Primary-user commitments the candidate must schedule (slots not yet started)."""
    result = []
    for value in commitments_for_day(commitments, day_key):
        detail = value.get("detail") or {}
        slot = str(detail.get("slot", "afternoon"))
        start = slot_start(world, day_key, slot)
        if start is None or start < cutoff:
            continue
        place = str(value.get("place") or "") or None
        result.append(CommitmentRequirement(str(value["commitment_id"]), slot, place))
    return tuple(result)


def commitments_digest(commitments: Sequence[Mapping[str, Any]], day_key: str) -> str:
    rows = [{"commitment_id": value.get("commitment_id"), "status": value.get("status"),
             "updated_at": value.get("updated_at"), "place": value.get("place"),
             "slot": (value.get("detail") or {}).get("slot")}
            for value in commitments_for_day(commitments, day_key)]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _number(value: Any, low: float, high: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _restricted(world: RoleWorld, plan: DayPlan) -> set[str]:
    return set(world.day_kind_metadata(plan)["restricted_slots"])


def _check_material(world: RoleWorld, material: Any, *, slot: str, field: str) -> str:
    if not isinstance(material, str) or not material.strip() or len(material) > MAX_MATERIAL_CHARS or any(ch in material for ch in "\r\n"):
        raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field)
    # Step 5: a single-slot entry cannot claim the whole day.
    if world.text_slot_mismatch(material, 1):
        raise ScheduleCandidateError("ACTIVITY_TEXT_SLOT_MISMATCH", slot=slot, field=field)
    return material.strip()


def _world_allows(world: RoleWorld, plan: DayPlan, row: Mapping[str, Any], *, slot: str, field: str,
                  library: Mapping[str, Any] | None) -> None:
    """Step 4 with the seed's own ``_eligible`` / ``_physics_allows``."""
    probe = dict(row)
    probe["slots"] = [slot]
    if library is not None:
        if library.get("provenance") == "proposed" and not world.allow_proposed:
            raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".activity_id")
        if slot not in tuple(str(item) for item in library.get("slots", ())):
            raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".slot")
        if not world._when_matches(library.get("when", {}), date.fromisoformat(plan.day_key), plan.day_kind):
            raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".activity_id")
    if slot in _restricted(world, plan):
        raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".slot")
    if not world._eligible(probe, plan.season, plan.weather, plan.day_kind, _restricted(world, plan)):
        raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field)


def temporary_activity_id(day_key: str, slot: str, place: str, material: str) -> str:
    digest = hashlib.sha256(json.dumps([day_key, slot, place, material], ensure_ascii=False).encode()).hexdigest()
    return f"model:{digest[:16]}"


def validate_candidate(world: RoleWorld, plan: DayPlan, candidate: Any, *, cutoff: datetime,
                       commitments: Sequence[Mapping[str, Any]] = (), max_entries: int = 24,
                       preserved: Sequence[DayPlanEntry] | None = None) -> tuple[DayPlanEntry, ...]:
    """Return the new entries (all starting at or after ``cutoff``) or raise."""
    # Step 1: exact shape and target day.
    if not isinstance(candidate, dict) or set(candidate) != {"day_key", "entries"}:
        raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", field="$")
    if candidate["day_key"] != plan.day_key:
        raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", field="day_key")
    rows = candidate["entries"]
    if not isinstance(rows, list) or len(rows) > max_entries:
        raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", field="entries")
    slot_ids = {str(row["id"]) for row in world.data.get("slot_definition", ())}
    # ``preserved`` is the base's (possibly cut-short, Q1) started entries.
    occupied = occupied_slots(world, plan.day_key,
                              split_at_cutoff(world, plan, cutoff)[0] if preserved is None else preserved)
    entries: list[DayPlanEntry] = []
    used_slots: set[str] = set()
    for index, row in enumerate(rows):
        field = f"entries[{index}]"
        if not isinstance(row, dict) or not {"slot", "activity_id", "material"} <= set(row) or set(row) - _ENTRY_KEYS:
            raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", field=field)
        slot = row["slot"]
        # Step 2: time.
        if not isinstance(slot, str) or slot not in slot_ids:
            raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", field=field + ".slot")
        if slot in used_slots:
            raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field + ".slot")
        at_minute = row.get("at_minute")
        if at_minute is not None and (type(at_minute) is not int or not 0 <= at_minute <= 1439):
            raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field + ".at_minute")
        start = slot_start(world, plan.day_key, slot, at_minute)
        if start is None:  # at_minute outside the slot, or the slot is outside the day
            raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field + ".at_minute")
        if start < cutoff or slot in occupied:
            raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field + ".slot")
        used_slots.add(slot)
        material = _check_material(world, row["material"], slot=slot, field=field + ".material")
        # Step 3: closed references.
        participants = row.get("participants", [])
        if (not isinstance(participants, list) or len(participants) > 8
                or any(not isinstance(item, str) or item not in world._mates_by_id for item in participants)
                or len(set(participants)) != len(participants)):
            raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".participants")
        activity_id = row["activity_id"]
        if activity_id is not None:
            if not isinstance(activity_id, str) or activity_id.startswith(("model:", "festival:", "weather:", "commitment:")):
                raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".activity_id")
            library = world._row_by_id(activity_id)
            if not library:
                raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".activity_id")
            # Library values are authoritative; the model may only rewrite material.
            if set(row) & (_TEMPORARY_KEYS - {"place"}):
                raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field)
            place = str(library.get("place", ""))
            if "place" in row and row["place"] != place:
                raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".place")
            share_value = float(library.get("share_value", 0.0))
            tier_floor = str(library.get("tier_floor", "acquaintance"))
            mood_delta = float(library.get("mood_delta", 0.0))
            if at_minute is None:
                at_minute = library.get("when", {}).get("at_minute")
            probe = {key: library[key] for key in ("seasons", "weather_block", "tags") if key in library}
            probe["material"] = material
            _world_allows(world, plan, probe, slot=slot, field=field, library=library)
        else:
            if not _TEMPORARY_KEYS <= set(row):
                raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field)
            place = row["place"]
            tags = row["tags"]
            if (not _number(row["share_value"], 0.0, 1.0) or row["tier_floor"] not in TIER_FLOORS
                    or not _number(row["mood_delta"], -0.3, 0.3)
                    or not isinstance(tags, list) or len(tags) > MAX_TAGS
                    or any(not isinstance(tag, str) or not tag.strip() or len(tag) > 32 for tag in tags)):
                raise ScheduleCandidateError("MODEL_OUTPUT_INVALID", slot=slot, field=field)
            share_value, tier_floor, mood_delta = float(row["share_value"]), str(row["tier_floor"]), float(row["mood_delta"])
            _world_allows(world, plan, {"tags": list(tags), "material": material}, slot=slot, field=field, library=None)
            activity_id = temporary_activity_id(plan.day_key, slot, str(place), material)
        if not isinstance(place, str) or place not in world._places_by_id:
            raise ScheduleCandidateError("WORLD_VALIDATION_FAILED", slot=slot, field=field + ".place")
        entries.append(DayPlanEntry(
            f"{plan.day_key}:{activity_id}:{slot}", activity_id, place, slot, material,
            share_value, tier_floor, mood_delta, "model", "model", at_minute, tuple(participants),
        ))
    # Step 6: every remaining primary-user commitment is scheduled.
    for requirement in commitment_requirements(world, plan.day_key, commitments, cutoff):
        if not any(entry.slot == requirement.slot and (requirement.place is None or entry.place == requirement.place)
                   for entry in entries):
            raise ScheduleCandidateError("COMMITMENT_CONFLICT", slot=requirement.slot,
                                         commitment_id=requirement.commitment_id)
    return tuple(entries)


def merge_entries(preserved: Sequence[DayPlanEntry], new: Sequence[DayPlanEntry]) -> tuple[DayPlanEntry, ...]:
    """Preserved entries keep their IDs; a new entry never reuses one."""
    taken = {entry.entry_id for entry in preserved}
    result = list(preserved)
    for entry in new:
        entry_id = entry.entry_id
        if entry_id in taken:
            entry_id = f"{entry_id}:{entry.at_minute if entry.at_minute is not None else 'next'}"
            suffix = 2
            while entry_id in taken:
                entry_id = f"{entry.entry_id}:{suffix}"
                suffix += 1
            entry = DayPlanEntry(entry_id, *(getattr(entry, name) for name in (
                "activity_id", "place", "slot", "material", "share_value", "tier_floor", "mood_delta",
                "provenance", "source", "at_minute", "participants")))
        taken.add(entry_id)
        result.append(entry)
    return tuple(sorted(result, key=lambda item: (item.slot, item.entry_id)))


def seed_future_entries(world: RoleWorld, day_key: str, cutoff: datetime,
                        preserved: Sequence[DayPlanEntry] = ()) -> tuple[DayPlanEntry, ...]:
    """The seed draw's entries that start at or after ``cutoff`` in slots no started entry covers (§8)."""
    occupied = occupied_slots(world, day_key, preserved)
    seed = world.seed_plan(day_key)
    return tuple(entry for entry in split_at_cutoff(world, seed, cutoff)[1] if entry.slot not in occupied)


def revalidate_plan(world: RoleWorld, plan: DayPlan) -> ScheduleCandidateError | None:
    """Re-check a committed model plan against the (possibly changed) world (§3.3)."""
    for index, entry in enumerate(plan.entries):
        field = f"entries[{index}]"
        if entry.slot not in {str(row["id"]) for row in world.data.get("slot_definition", ())}:
            return ScheduleCandidateError("WORLD_REVISION_CONFLICT", slot=entry.slot, field=field + ".slot")
        if entry.place and entry.place not in world._places_by_id:
            return ScheduleCandidateError("WORLD_REVISION_CONFLICT", slot=entry.slot, field=field + ".place")
        if any(item not in world._mates_by_id for item in entry.participants):
            return ScheduleCandidateError("WORLD_REVISION_CONFLICT", slot=entry.slot, field=field + ".participants")
        if entry.source != "model":
            if (not entry.activity_id.startswith(("festival:", "weather:", "commitment:", "model:"))
                    and not world._row_by_id(entry.activity_id)):
                return ScheduleCandidateError("WORLD_REVISION_CONFLICT", slot=entry.slot, field=field + ".activity_id")
            continue
        library = None if entry.activity_id.startswith("model:") else world._row_by_id(entry.activity_id)
        if library is not None and not library:
            return ScheduleCandidateError("WORLD_REVISION_CONFLICT", slot=entry.slot, field=field + ".activity_id")
        probe = {key: library[key] for key in ("seasons", "weather_block", "tags") if library and key in library}
        probe.update({"material": entry.material, "slots": [entry.slot]})
        try:
            if world.text_slot_mismatch(entry.material, 1):
                raise ScheduleCandidateError("ACTIVITY_TEXT_SLOT_MISMATCH")
            _world_allows(world, plan, probe, slot=entry.slot, field=field, library=library)
        except ScheduleCandidateError:
            return ScheduleCandidateError("WORLD_REVISION_CONFLICT", slot=entry.slot, field=field)
    return None


def world_snapshot(world: RoleWorld, plan: DayPlan) -> dict[str, Any]:
    """The world part of the versioned model input (§4.1); data only, no prose files."""
    activities = []
    for row in world.activities.get("activities", ()):
        if not isinstance(row, dict) or (row.get("provenance") == "proposed" and not world.allow_proposed):
            continue
        activities.append({key: row[key] for key in (
            "id", "place", "slots", "seasons", "tags", "weather_block", "material",
            "material_by_season", "share_value", "tier_floor", "mood_delta") if key in row})
    return {
        "slot_definition": [{key: row[key] for key in ("id", "start", "end") if key in row}
                            for row in world.data.get("slot_definition", ())],
        "day_boundary_minute": world.day_boundary_minute,
        "places": [{"id": key, "name": str(row.get("name", key))} for key, row in world._places_by_id.items()],
        "people": [{"id": key, "name": str(row.get("name", key)), "relation": str(row.get("relation", ""))}
                   for key, row in world._mates_by_id.items()],
        "seasons": [str(row.get("id")) for row in world.data.get("seasons", {}).get("list", ())],
        "weather_kinds": list(world.data.get("weather", {}).get("kinds", ())),
        "weather_blocks": {str(key): list(value) for key, value in world.data.get("weather", {}).get("blocks", {}).items()},
        "physics_facts": list(world.physics_facts(season=plan.season)),
        "restricted_slots": world.day_kind_metadata(plan)["restricted_slots"],
        "activities": activities,
    }


@dataclass(frozen=True)
class ScheduleBase:
    """The day's current plan split at ``cutoff``, plus its optimistic revision."""
    day_key: str
    cutoff: datetime
    plan: DayPlan
    expected_plan_revision: int | None
    preserved: tuple[DayPlanEntry, ...]
    replaceable: tuple[DayPlanEntry, ...]
    config_revision: str


def _persistence_role(world: RoleWorld) -> str:
    return str(getattr(world, "persistence_role_id", world.role_id))


def schedule_base(world: RoleWorld, day_key: str, cutoff: datetime, *, truncate: bool = False) -> ScheduleBase:
    """Read (or provisionally seed) the day and split it; never writes past days.

    ``truncate`` (user regenerate, Q1) cuts started multi-slot entries at ``cutoff``.
    """
    if world.store is None:
        raise ValueError("world_store_required")
    plan = world.plan_day(day_key)
    row = world.store.get_world_day_plan(world_id=world.world_id, day_key=day_key, role_id=_persistence_role(world))
    preserved, replaceable = split_at_cutoff(world, plan, cutoff)
    if truncate:
        preserved = truncate_preserved(world, day_key, preserved, cutoff)
    return ScheduleBase(day_key, cutoff, plan, int(row["plan_revision"]) if row else None,
                        preserved, replaceable, world.config_revision)


def commit_schedule(world: RoleWorld, base: ScheduleBase, new_entries: Sequence[DayPlanEntry], *,
                    source: str, reason_code: str | None = None,
                    generation: Mapping[str, Any] | None = None, finished_at: str | None = None) -> int:
    """Atomically replace the entries at or after the cutoff (plan + record + audit)."""
    entries = merge_entries(base.preserved, new_entries)
    generation_row = None
    if generation is not None:
        generation_row = {**generation, "preserved_entry_ids": [entry.entry_id for entry in base.preserved]}
    try:
        return world.store.commit_world_day_plan(
            role_id=_persistence_role(world), world_id=world.world_id, day_key=base.day_key, source=source,
            season=base.plan.season, weather=base.plan.weather, day_kind=base.plan.day_kind,
            festivals=base.plan.festivals, entries=[world.serialize_entry(entry) for entry in entries],
            seed=base.plan.seed, config_revision=world.config_revision,
            expected_plan_revision=base.expected_plan_revision, reason_code=reason_code,
            generation=generation_row, finished_at=finished_at,
        )
    finally:
        world.invalidate_day(base.day_key)


def commit_seed_fallback(world: RoleWorld, base: ScheduleBase, reason_code: str, *,
                         generation: Mapping[str, Any] | None = None, finished_at: str | None = None) -> int:
    """§8: only entries at or after the cutoff fall back to the seed draw."""
    return commit_schedule(world, base, seed_future_entries(world, base.day_key, base.cutoff, base.preserved),
                           source="seed_fallback", reason_code=reason_code,
                           generation=generation, finished_at=finished_at)


def revalidate_committed_day(world: RoleWorld, day_key: str, now: datetime) -> str | None:
    """§3.3 after a world reload. Returns None, "kept" or "seed_fallback".

    Only a model or fallback plan stored under another world config is checked; past days
    are history and are never rewritten (the caller passes the current day).
    """
    if world.store is None:
        return None
    row = world.store.get_world_day_plan(world_id=world.world_id, day_key=day_key, role_id=_persistence_role(world))
    if (row is None or row.get("source") not in {"model", "seed_fallback"}
            or row.get("world_config_revision") == world.config_revision):
        return None
    plan = world.plan_day(day_key)
    if revalidate_plan(world, plan) is None:
        world.store.update_world_day_plan_revalidated(
            role_id=_persistence_role(world), world_id=world.world_id, day_key=day_key,
            plan_revision=int(row["plan_revision"]), world_config_revision=world.config_revision)
        return "kept"
    commit_seed_fallback(world, schedule_base(world, day_key, now), "WORLD_REVISION_CONFLICT")
    return "seed_fallback"


__all__ = [
    "CommitmentRequirement", "ScheduleBase", "available_slots", "commit_schedule", "commit_seed_fallback",
    "revalidate_committed_day", "schedule_base", "REASON_CODES", "ScheduleCandidateError", "TIER_FLOORS",
    "commitment_requirements", "commitments_digest", "commitments_for_day", "merge_entries", "occupied_slots",
    "revalidate_plan", "seed_future_entries", "slot_start", "split_at_cutoff",
    "temporary_activity_id", "truncate_preserved", "validate_candidate", "world_snapshot",
]
