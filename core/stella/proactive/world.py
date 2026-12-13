"""Deterministic role world and daily plan generation."""

from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml
from ..roles.yaml_support import safe_load

from ..timezone import get_timezone
from ..roles import _normalize_role_id, _safe_data_file, _safe_data_root


@dataclass(frozen=True)
class DayPlanEntry:
    entry_id: str
    activity_id: str
    place: str
    slot: str
    material: str
    share_value: float
    tier_floor: str
    mood_delta: float
    provenance: str
    source: str
    at_minute: int | None = None
    # N9 §3.1: optional world mate IDs taking part (model plans only).
    participants: tuple[str, ...] = ()
    # D9 (v1.1.2): slots actually covered after a 「从现在开始重新生成」 cut a
    # multi-slot activity short. None means the library's duration_slots.
    span_slots: int | None = None


# B5 §5.3 / N9 §5 step 5: words that claim a whole day. An entry occupying
# fewer slots than the world defines must not use them.
FULL_DAY_WORDS = ("一整天", "整天", "一天", "全天", "整日", "一整日")
_ONE_DAY = re.compile(r"(?<![前第每有同某隔半])一天")


@dataclass(frozen=True)
class WorldEncounter:
    mate_id: str
    name: str
    place: str
    relation: str
    source: str = "mate_anchor"


@dataclass(frozen=True)
class DayPlan:
    day_key: str
    season: str
    weather: str
    day_kind: str
    festivals: tuple[tuple[str, str], ...]
    entries: tuple[DayPlanEntry, ...]
    unfinished: tuple[str, ...] = ()
    seed: int = 0
    encounters: tuple[WorldEncounter, ...] = ()
    # N9 §3.1 provenance: seed (provisional), seed_fallback or model.
    source: str = "seed"
    plan_revision: int = 0
    fallback_reason_code: str | None = None


@dataclass(frozen=True)
class WorldState:
    now: datetime
    day_key: str
    season: str
    weather: str
    day_kind: str
    slot: str
    plan: DayPlan
    current_entry: DayPlanEntry | None
    encounters: tuple[WorldEncounter, ...] = ()
    physics_facts: tuple[str, ...] = ()
    # D9: set when current_entry started in an earlier slot and is still going on.
    continues_from: str | None = None


class RoleWorld:
    def __init__(self, role_id: str, root: Path, data: Mapping[str, Any], activities: Mapping[str, Any], festivals: Mapping[str, Any], culture: Mapping[str, Any], mates: Mapping[str, Any] | None = None, *, allow_proposed: bool = False, store=None) -> None:
        self.role_id, self.root, self.data = role_id, root, data
        self.activities, self.festivals, self.culture = activities, festivals, culture
        self.mates = mates or {}
        self.config_revision = hashlib.sha256(json.dumps([data, activities, festivals, culture, self.mates, allow_proposed], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self._mates_by_id = {str(row.get("id")): row for row in self.mates.get("mates", ()) if isinstance(row, dict) and row.get("id")}
        self.allow_proposed = allow_proposed
        self.store = store
        self.world_id = str(data.get("world_id", role_id))
        self.timezone_name = str(data.get("timezone_name", "Asia/Shanghai"))
        self.day_boundary_minute = int(data.get("day_boundary_minute", 420))
        self._cache: dict[str, DayPlan] = {}
        self._unpersisted_days: set[str] = set()
        self._season_rows = tuple(data.get("seasons", {}).get("list", ()))
        self._weather = data.get("weather", {})
        self._day_kinds = {row["id"]: row for row in data.get("weekly_rhythm", {}).get("day_kind", ())}
        self._physics = data.get("physics", {})
        self._continuity = data.get("continuity", {})
        self._places_by_id = {
            str(row.get("id")): row
            for row in data.get("places", ())
            if isinstance(row, dict) and row.get("id")
        }
        self._place_ids_by_name = {
            str(row.get("name")): str(row.get("id"))
            for row in self._places_by_id.values()
            if str(row.get("name", "")).strip()
        }

    @classmethod
    def load(cls, role_id: str, *, allow_proposed: bool = False, root: str | Path | None = None, store=None) -> "RoleWorld":
        role_id = _normalize_role_id(role_id)
        if root is None and role_id != "shiroha":
            raise ValueError(f"unknown_role_world:{role_id}")
        role_root = _safe_data_root(root if root is not None else Path(__file__).resolve().parents[1] / "roles" / role_id / "world")
        package_root = _world_package_root(role_root)

        def load_yaml(name: str) -> Mapping[str, Any]:
            path = _safe_data_file(package_root, name)
            if not path.is_file():
                raise FileNotFoundError(path)
            value = safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError(f"world_template_invalid:{name}")
            return value

        if _safe_data_file(package_root, "world.yaml").is_file():
            data = load_yaml("world.yaml")
            activities = load_yaml("activities.yaml")
            festivals = load_yaml("festivals.yaml")
            culture = load_yaml("culture_festival.yaml") if _safe_data_file(package_root, "culture_festival.yaml").is_file() else {}
            mates = load_yaml("mates.yaml")
        else:
            schedule = _load_yaml_file(_safe_data_file(package_root, "schedule.yaml"))
            places = _load_yaml_file(_safe_data_file(package_root, "places.yaml"))
            manifest_path = _safe_data_file(role_root, "manifest.json") if package_root != role_root else None
            if manifest_path is not None and manifest_path.is_file():
                metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict) or metadata.get("role_id") != role_id:
                    raise ValueError("role_world_role_id_mismatch")
            data = {
                "world_id": role_id,
                "role_id": role_id,
                "timezone_name": schedule.get("timezone_name", "Asia/Shanghai"),
                "day_boundary_minute": schedule.get("day_boundary_minute", 420),
                "slot_definition": schedule.get("slot_definition", []),
                "school": schedule.get("school", {}),
                "places": places.get("places", []),
                "seasons": schedule.get("seasons", {"list": [{"id": "all_year", "months": list(range(1, 13))}]}),
                "weather": schedule.get("weather", {"seasonal_weights": {"all_year": {"clear": 1}}}),
            }
            activities, festivals, culture, mates = ({"activities": []}, {"festivals": []}, {}, {"mates": []})
        manifest_path = _safe_data_file(role_root, "manifest.json") if package_root != role_root else _safe_data_file(role_root.parent, "manifest.json")
        if manifest_path.is_file():
            from ..roles import validate_manifest
            metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
            validate_manifest(metadata, strict=False)
            if metadata["role_id"] != role_id:
                raise ValueError("role_world_role_id_mismatch")
            if metadata.get("stella_spec_version") == "1.1.0":
                from ..roles.world_validation import validate_schedule_world, validate_world_directory
                if _safe_data_file(package_root, "world.yaml").is_file():
                    if not validate_world_directory(package_root, strict=True, profile=metadata["world_validation_profile"])["valid"]:
                        raise ValueError("role_world_invalid")
                else:
                    validate_schedule_world(schedule, places, data)
        if data.get("role_id") != role_id:
            raise ValueError("role_world_role_id_mismatch")
        return cls(role_id, package_root, data, activities, festivals, culture, mates, allow_proposed=allow_proposed, store=store)

    def day_key_of(self, when: datetime) -> str:
        local = self._local(when)
        boundary = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=self.day_boundary_minute)
        if local < boundary:
            local -= timedelta(days=1)
        return local.date().isoformat()

    def plan_day(
        self,
        day_key: str,
        *,
        commitments: tuple[Mapping[str, Any], ...] = (),
        persist: bool = True,
    ) -> DayPlan:
        if commitments:
            base = self.plan_day(day_key, persist=persist)
            return self._apply_commitments(base, commitments)
        if day_key in self._cache:
            plan = self._cache[day_key]
            if persist and self.store is not None and day_key in self._unpersisted_days:
                self.store.save_world_day_plan(
                    world_id=self.world_id, day_key=day_key, season=plan.season,
                    weather=plan.weather, day_kind=plan.day_kind, festivals=plan.festivals,
                    entries=[self._serialize_entry(item) for item in plan.entries], seed=plan.seed,
                    role_id=getattr(self, "persistence_role_id", self.role_id), config_revision=self.config_revision,
                )
                self._unpersisted_days.discard(day_key)
            return plan
        superseded = None
        if self.store is not None:
            persisted = self.store.get_world_day_plan(world_id=self.world_id, day_key=day_key,
                                                      role_id=getattr(self, "persistence_role_id", self.role_id))
            # Model and fallback plans are the day's committed plan (N9 §3.1);
            # a world change is handled by explicit revalidation, not a replan.
            if persisted is not None and (persisted.get("config_revision") == self.config_revision
                                          or persisted.get("source") in {"model", "seed_fallback"}):
                plan = self._deserialize_plan(persisted)
                self._cache[day_key] = plan
                return plan
            # A plan stored under another world config (or a legacy NULL
            # revision) is history: replan in memory, never overwrite it.
            superseded = persisted
        plan = self._seed_plan(day_key, persist=persist, superseded=superseded)
        self._cache[day_key] = plan
        if superseded is not None:
            # Deterministic replans need no row; the stored history stays intact.
            return plan
        if persist and self.store is not None:
            self.store.save_world_day_plan(world_id=self.world_id, day_key=day_key, season=plan.season, weather=plan.weather, day_kind=plan.day_kind, festivals=plan.festivals, entries=[self._serialize_entry(item) for item in plan.entries], seed=plan.seed,
                                           role_id=getattr(self, "persistence_role_id", self.role_id), config_revision=self.config_revision)
        elif self.store is not None:
            self._unpersisted_days.add(day_key)
        return plan

    def seed_plan(self, day_key: str) -> DayPlan:
        """The deterministic seed draw for a day, without cache or store writes of that day."""
        return self._seed_plan(day_key, persist=False, superseded=None)

    def invalidate_day(self, day_key: str) -> None:
        """Forget the cached projection after the store row was replaced."""
        self._cache.pop(day_key, None)
        self._unpersisted_days.discard(day_key)

    def _seed_plan(self, day_key: str, *, persist: bool, superseded: Mapping[str, Any] | None) -> DayPlan:
        day = date.fromisoformat(day_key)
        seed_bytes = hashlib.sha256(f"{self.world_id}:{day_key}".encode()).digest()
        # Keep the deterministic seed inside SQLite's signed INTEGER range.
        seed = int.from_bytes(seed_bytes[:8], "big") & ((1 << 63) - 1)
        rng = random.Random(seed)
        season = self._season(day.month)
        weather = self._weighted_weather(season, rng)
        day_kind = self._day_kind(day)
        special = self._culture_period(day)
        source_rows = self._special_entries(special) if special else None
        candidates = source_rows if source_rows is not None else list(self.activities.get("activities", ()))
        festival_rows = self._festival_injections(day, season, weather, restricted=set(self._day_kinds.get(day_kind, {}).get("restricted_slots", ())), rng=rng)
        weather_rows = self._weather_event_injections(day, season, weather)
        candidates = festival_rows + weather_rows + candidates
        restricted = set(self._day_kinds.get(day_kind, {}).get("restricted_slots", ()))
        entries = self._select_entries(
            candidates, day, day_key, season, weather, day_kind, restricted, special,
            rng, persist=persist,
        )
        if not entries:
            fallback = next((
                row for row in candidates
                if isinstance(row, dict)
                and row.get("material")
                and self._eligible(row, season, weather, day_kind, restricted)
                and self._when_matches(row.get("when", {}), day, day_kind)
                and (row.get("provenance") != "proposed" or self.allow_proposed)
            ), None)
            if fallback:
                slots = tuple(fallback.get("slots") or ("night",))
                entries.append(self._entry(fallback, day_key, "activity_fallback", season, slots[0], self._material(fallback, season)))
        if superseded is not None:
            entries = self._keep_superseded_identities(entries, superseded)
        entries.sort(key=lambda item: (item.slot, item.entry_id))
        unfinished = tuple(item.activity_id for item in entries if next((row for row in candidates if row.get("id") == item.activity_id), {}).get("unfinished"))
        encounters = self._encounters_for_entries(entries, day, special)
        return DayPlan(day_key, season, weather, day_kind, tuple(self._festival_labels(day)), tuple(entries), unfinished, seed, encounters)

    def state_at(self, now: datetime, *, plan: DayPlan | None = None) -> WorldState:
        local = self._local(now)
        day_key = self.day_key_of(local)
        plan = plan or self.plan_day(day_key)
        if plan.day_key != day_key:
            raise ValueError("world_plan_logical_day_mismatch")
        slot = self._slot(local)
        current = max((entry for entry in plan.entries if entry.slot == slot and self.entry_occurred(entry, plan.day_key, local)),
                      key=lambda entry: max(start for start, _ in self.entry_intervals(entry, plan.day_key)), default=None)
        continues_from = None
        if current is None:
            # D9: the same rule as occupied_slots — a multi-slot activity is still going on.
            covering = self.covering_entry(plan, slot)
            if covering is not None:
                current, continues_from = covering, covering.slot
        # Encounters describe the whole world day.  They must remain available
        # when the current slot has no activity, otherwise a night-time query
        # would incorrectly erase people already encountered earlier that day.
        return WorldState(now, plan.day_key, plan.season, plan.weather, plan.day_kind, slot, plan, current, plan.encounters, self.physics_facts(season=plan.season), continues_from)

    def slot_ids(self) -> list[str]:
        """Slot IDs in the order a logical day runs through them (from the day boundary)."""
        rows = self.data.get("slot_definition", ())
        return [str(row["id"]) for row in sorted(
            rows, key=lambda row: (_minutes(row["start"]) - self.day_boundary_minute) % 1440)]

    def entry_span(self, entry: DayPlanEntry) -> int:
        """Slots an entry covers: a cut-short span, else the library duration (model temporaries: 1)."""
        if entry.span_slots is not None:
            return max(1, int(entry.span_slots))
        if entry.activity_id.startswith("model:"):
            return 1
        return max(1, int(self._row_by_id(entry.activity_id).get("duration_slots", 1) or 1))

    def covered_slots(self, entry: DayPlanEntry) -> list[str]:
        order = self.slot_ids()
        if entry.slot not in order:
            return []
        index = order.index(entry.slot)
        return order[index:index + self.entry_span(entry)]

    def covering_entry(self, plan: DayPlan, slot: str) -> DayPlanEntry | None:
        """D9: the earlier multi-slot entry still going on in ``slot``; a slot's own entry wins."""
        if any(entry.slot == slot for entry in plan.entries):
            return None
        order = self.slot_ids()
        covering = [entry for entry in plan.entries
                    if entry.slot != slot and slot in self.covered_slots(entry)]
        return max(covering, key=lambda entry: order.index(entry.slot), default=None)

    def place_name(self, place_id: str | None) -> str | None:
        place = self._places_by_id.get(str(place_id or ""))
        return str(place.get("name")) if place and place.get("name") else None

    def day_kind_metadata(self, plan: DayPlan) -> dict[str, Any]:
        """Return author-defined schedule metadata for the plan's selected day kind."""
        row = self._day_kinds.get(plan.day_kind, {})
        restricted = row.get("restricted_slots", ())
        if not isinstance(restricted, (list, tuple)):
            raise ValueError("invalid_world_restricted_slots")
        if any(not isinstance(slot, str) for slot in restricted):
            raise ValueError("invalid_world_restricted_slots")
        label = row.get("restricted_label")
        return {
            "restricted_slots": list(restricted),
            "restricted_label": label if isinstance(label, str) else None,
        }

    def slot_order(self, slot_id: str) -> int:
        return next((index for index, row in enumerate(self.data.get("slot_definition", ()))
                     if str(row.get("id")) == slot_id), len(self.data.get("slot_definition", ())))

    def _local(self, when: datetime) -> datetime:
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("world time must be timezone-aware")
        return when.astimezone(get_timezone(self.timezone_name))

    def _season(self, month: int) -> str:
        for row in self._season_rows:
            if month in row.get("months", ()):
                return str(row["id"])
        raise ValueError(f"world_season_missing:{month}")

    def _weighted_weather(self, season: str, rng: random.Random) -> str:
        weights = self._weather.get("seasonal_weights", {}).get(season, {})
        if not weights:
            raise ValueError(f"world_weather_weights_missing:{season}")
        choices = [(str(key), float(value)) for key, value in weights.items() if float(value) > 0]
        total = sum(weight for _, weight in choices)
        point = rng.random() * total
        for key, weight in choices:
            point -= weight
            if point <= 0:
                return key
        return choices[-1][0]

    def _day_kind(self, day: date) -> str:
        special = self._culture_period(day)
        if special:
            return str(special.get("day_kind", "weekday"))
        for row in self.data.get("school", {}).get("calendar", ()):
            if not self._calendar_matches_day(row, day):
                continue
            identifier = str(row.get("id", "")).casefold()
            if row.get("day_kind") == "holiday" or "break" in identifier:
                return "holiday"
            if "exam" in identifier:
                return "exam"
        if day.weekday() >= 5:
            return "weekend"
        return "weekday"

    @staticmethod
    def _calendar_matches_day(row: Mapping[str, Any], day: date) -> bool:
        """Use only calendar entries with enough precision to classify a day.

        A month-only term marker is descriptive metadata, not permission to
        turn the entire month into a holiday or exam period.  Explicit
        ``months`` remains useful for full-month breaks such as August.
        """
        if "year" in row and day.year != row["year"]:
            return False
        if day.month not in tuple(int(item) for item in row.get("months", ())):
            if "months" in row:
                return False
            if int(row.get("month", 0) or 0) != day.month:
                return False
        if "day" in row:
            return day.day == int(row["day"])
        if "day_from" in row or "day_to" in row:
            low = int(row.get("day_from", 1))
            high = int(row.get("day_to", 31))
            return low <= day.day <= high
        return "months" in row

    def _when_matches(self, when: Mapping[str, Any], day: date, day_kind: str) -> bool:
        # Date predicates name the event's civil date, including events before
        # the logical-day boundary that occur on the following morning.
        if when.get("at_minute", self.day_boundary_minute) < self.day_boundary_minute:
            day += timedelta(days=1)
            day_kind = self._day_kind(day)
        if "weekdays" in when and day.isoweekday() not in when["weekdays"]:
            return False
        if "day_kinds" in when and day_kind not in when["day_kinds"]:
            return False
        if day_kind in when.get("exclude_day_kinds", ()):
            return False
        if "date" in when and day.isoformat() != when["date"]:
            return False
        md = when.get("month_day")
        return not md or (day.month == md["month"] and day.day == md["day"])

    def entry_intervals(self, entry: DayPlanEntry, day_key: str):
        """Clip wall-clock slots to one logical day; exact events occur once."""
        zone = get_timezone(self.timezone_name)
        midnight = datetime.fromisoformat(day_key).replace(tzinfo=zone)
        day_start = midnight + timedelta(minutes=self.day_boundary_minute)
        day_end = day_start + timedelta(days=1)
        row = next((r for r in self.data["slot_definition"] if r["id"] == entry.slot), None)
        if row is None:  # a slot removed by a world edit occupies no time
            return
        start_minute, end_minute = _minutes(row["start"]), _minutes(row["end"])
        precise = None
        if entry.at_minute is not None:
            precise = midnight + timedelta(minutes=entry.at_minute)
            if precise < day_start:
                precise += timedelta(days=1)
        for offset in (-1, 0, 1):
            start = midnight + timedelta(days=offset, minutes=start_minute)
            end = midnight + timedelta(days=offset + (end_minute <= start_minute), minutes=end_minute)
            start, end = max(start, day_start), min(end, day_end)
            if precise is not None:
                if not start <= precise < end:
                    continue
                start = precise
            if start < end:
                yield start, end

    def entry_occurred(self, entry, day_key, now):
        return any(start <= self._local(now) < end for start, end in self.entry_intervals(entry, day_key))

    def _culture_period(self, day: date) -> Mapping[str, Any] | None:
        if not self.culture.get("periods"):
            return None
        # The content package specifies October as the annual culture-festival
        # anchor. Its day is deliberately centralized here until content adds
        # an explicit Gregorian day.
        anchor_data = self.culture.get("anchor", {"month": 10, "day": 15})
        try:
            anchor = date(day.year, int(anchor_data.get("month", 10)), int(anchor_data.get("day", 15)))
        except ValueError as exc:
            if anchor_data.get("month") == 2 and anchor_data.get("day") == 29:
                return None
            raise ValueError("culture_festival_anchor_invalid") from exc
        offset = (day - anchor).days
        for period in self.culture.get("periods", ()):
            calendar = period.get("calendar")
            if calendar:
                try:
                    start, end = (date(day.year, calendar[key]["month"], calendar[key]["day"]) for key in ("start", "end"))
                except ValueError:
                    continue
                # D12 (v1.1.3): start after end means the period runs over New Year,
                # e.g. 寒假 12/20–2/15: from start to year end, or from New Year to end.
                if (start <= day <= end) if start <= end else (day >= start or day <= end):
                    return period
                continue
            low, high = period.get("offset", (0, 0))
            if low <= offset <= high:
                return period
        return None

    def _special_entries(self, period: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
        if period is None:
            return []
        name = period.get("id")
        return [row for row in self.culture.get("activities", ()) if row.get("period") == name]

    def _eligible(self, row: Mapping[str, Any], season: str, weather: str, day_kind: str, restricted: set[str]) -> bool:
        tags = {str(tag) for tag in row.get("tags", ())}
        fishing_year_round = bool(self._physics.get("fishing", {}).get("year_round")) and "fish" in tags
        if season not in tuple(row.get("seasons", (season,))) and not fishing_year_round:
            return False
        blocked_tags = set(self._weather.get("blocks", {}).get(weather, ()))
        if weather in tuple(row.get("weather_block", ())) or tags.intersection(blocked_tags):
            return False
        slots = tuple(row.get("slots") or ())
        if not slots or not any(slot not in restricted for slot in slots):
            return False
        material = self._material(row, season)
        if not material or self.text_slot_mismatch(material, int(row.get("duration_slots", 1) or 1)):
            return False
        return self._physics_allows(material, season)

    def text_slot_mismatch(self, material: str, duration_slots: int = 1) -> bool:
        """True when text claims a whole day but the entry covers only part of it."""
        if duration_slots >= len(self.data.get("slot_definition", ())):
            return False
        text = str(material)
        # 「一天」 after 前/第/每/有/同/某/隔/半 names a day, not its duration (开学第一天).
        return any(_ONE_DAY.search(text) if word == "一天" else word in text for word in FULL_DAY_WORDS)

    def entry_start(self, entry: DayPlanEntry, day_key: str) -> datetime | None:
        """Earliest moment the entry occupies within its logical day."""
        return min((start for start, _ in self.entry_intervals(entry, day_key)), default=None)

    def _material(self, row: Mapping[str, Any], season: str) -> str:
        return str(row.get("material_by_season", {}).get(season, row.get("material", "")))

    def _physics_allows(self, material: str, season: str) -> bool:
        normalized = material.casefold()
        for rule in self._physics.get("rules", ()):
            seasons = tuple(str(item) for item in rule.get("seasons", ()))
            if seasons and season not in seasons:
                continue
            if any(str(term).casefold() in normalized for term in rule.get("forbid", ())):
                return False
        return True

    def physics_facts(self, *, season: str | None = None) -> tuple[str, ...]:
        facts: list[str] = []
        for rule in self._physics.get("rules", ()):
            seasons = tuple(str(item) for item in rule.get("seasons", ()))
            if season and seasons and season not in seasons:
                continue
            fact = str(rule.get("fact", "")).strip()
            if fact:
                facts.append(fact)
        return tuple(facts)

    def _effective_weight(self, row: Mapping[str, Any], day: date, season: str,
                          day_kind: str, *, persist: bool = True) -> float:
        weight = max(0.0, float(row.get("weight", 1.0)))
        for tag in row.get("tags", ()):
            weight *= max(0.0, float(self.data.get("season_weight_modifier", {}).get(season, {}).get(str(tag), 1.0)))
        for festival in self.festivals.get("festivals", ()):
            if festival.get("provenance") == "proposed" and not self.allow_proposed:
                continue
            phase = self._festival_phase(
                festival.get("calendar", {}),
                festival.get("window", {}),
                day,
                span_across_year=bool(festival.get("span_across_year", False)),
            )
            if phase is None:
                continue
            boost = festival.get("weight_boost", {})
            boosted_tags = {str(tag) for tag in boost.get("tags", ())}
            if boosted_tags.intersection(str(tag) for tag in row.get("tags", ())):
                weight *= max(0.0, float(boost.get("mul", 1.0)))
        weight *= max(0.0, float(self._day_kinds.get(day_kind, {}).get("weight_multiplier", 1.0)))
        lookback_days = max(0, int(self._continuity.get("lookback_days", 0)))
        for followup in row.get("followups", ()):
            after = str(followup.get("after", ""))
            within = min(lookback_days or int(followup.get("within_days", 0)), int(followup.get("within_days", 0)))
            if after and within and self._activity_seen_recently(day, after, within, persist=persist):
                weight += max(0.0, float(followup.get("add_weight", 0.0)))
        return weight

    def _activity_seen_recently(self, day: date, activity_id: str, within_days: int,
                                *, persist: bool) -> bool:
        for offset in range(1, within_days + 1):
            previous = self.plan_day((day - timedelta(days=offset)).isoformat(), persist=persist)
            if any(entry.activity_id == activity_id for entry in previous.entries):
                return True
        return False

    def _select_entries(self, candidates: list[Mapping[str, Any]], day: date, day_key: str,
                        season: str, weather: str, day_kind: str, restricted: set[str],
                        special: Mapping[str, Any] | None, rng: random.Random,
                        *, persist: bool) -> list[DayPlanEntry]:
        eligible = [
            row for row in candidates
            if isinstance(row, dict)
            and (row.get("provenance") != "proposed" or self.allow_proposed)
            and self._eligible(row, season, weather, day_kind, restricted)
            and self._when_matches(row.get("when", {}), day, day_kind)
        ]
        entries: list[DayPlanEntry] = []
        used_groups: set[str] = set()
        used_variants: set[str] = set()
        occupied: set[str] = set()
        selected_ids: set[str] = set()
        order = self.slot_ids()

        def add(row: Mapping[str, Any]) -> bool:
            group = str(row.get("exclusive_group", "")) or None
            variant = str(row.get("variant_group", "")) or None
            if group and group in used_groups or variant and variant in used_variants:
                return False
            # Q2 (v1.1.2): at most one entry per slot, the same rule as model plans; a
            # multi-slot activity also takes the following slots it runs into.
            span = max(1, int(row.get("duration_slots", 1) or 1))
            slots = tuple(str(slot) for slot in row.get("slots", ()) if str(slot) not in restricted)
            free = tuple(slot for slot in slots
                         if slot in order and not occupied & set(order[order.index(slot):order.index(slot) + span]))
            if not free:
                return False
            slot = free[rng.randrange(len(free))]
            entry = self._entry(row, day_key, self._source_for(row, special), season, slot, self._material(row, season))
            entries.append(entry)
            selected_ids.add(str(row.get("id", "")))
            if group:
                used_groups.add(group)
            if variant:
                used_variants.add(variant)
            occupied.update(order[order.index(slot):order.index(slot) + span])
            return True

        for row in eligible:
            pinned_once = bool(row.get("pinned_once")) and not self._pinned_once_seen(day, str(row.get("id", "")), special, persist=persist)
            if row.get("pinned") or pinned_once or "at_minute" in row.get("when", {}):
                add(row)

        while len(entries) < 3:
            remaining = [
                row for row in eligible
                if str(row.get("id", "")) not in selected_ids
                and not (row.get("exclusive_group") and row.get("exclusive_group") in used_groups)
                and not (row.get("variant_group") and row.get("variant_group") in used_variants)
            ]
            if not remaining:
                break
            weights = [self._effective_weight(row, day, season, day_kind, persist=persist)
                       for row in remaining]
            total = sum(weights)
            if total <= 0:
                break
            point = rng.random() * total
            chosen = remaining[-1]
            for row, weight in zip(remaining, weights):
                point -= weight
                if point <= 0:
                    chosen = row
                    break
            if not add(chosen):
                selected_ids.add(str(chosen.get("id", "")))
        return entries

    @staticmethod
    def _source_for(row: Mapping[str, Any], special: Mapping[str, Any] | None) -> str:
        activity_id = str(row.get("id", ""))
        if activity_id.startswith("festival:"):
            return "festival_inject"
        if activity_id.startswith("weather:"):
            return "weather_event"
        return "culture_festival" if special else "activity"

    def _entry(self, row: Mapping[str, Any], day_key: str, source: str, season: str, slot: str, material: str) -> DayPlanEntry:
        activity_id = str(row.get("id", "unknown"))
        return DayPlanEntry(f"{day_key}:{activity_id}:{slot}", activity_id, str(row.get("place", "")), slot, str(material), float(row.get("share_value", 0.0)), str(row.get("tier_floor", "acquaintance")), float(row.get("mood_delta", 0.0)), str(row.get("provenance", "inferred")), source, row.get("when", {}).get("at_minute"))

    def _slot(self, local: datetime) -> str:
        minute = local.hour * 60 + local.minute
        for row in self.data.get("slot_definition", ()):
            start = _minutes(row["start"]); end = _minutes(row["end"])
            if (start <= minute < end) if start < end else (minute >= start or minute < end):
                return str(row["id"])
        raise ValueError(f"world_slot_missing:{minute}")

    def _festival_labels(self, day: date) -> list[tuple[str, str]]:
        labels: list[tuple[str, str]] = []
        for row in self.festivals.get("festivals", ()):
            if row.get("provenance") == "proposed" and not self.allow_proposed:
                continue
            cal = row.get("calendar", {})
            phase = self._festival_phase(cal, row.get("window", {}), day, span_across_year=bool(row.get("span_across_year", False)))
            active = phase is not None
            if active:
                labels.append((str(row.get("id")), phase))
        return labels

    def _festival_injections(self, day: date, season: str, weather: str, *, restricted: set[str], rng: random.Random) -> list[Mapping[str, Any]]:
        rows: list[Mapping[str, Any]] = []
        for festival in self.festivals.get("festivals", ()):
            if festival.get("provenance") == "proposed" and not self.allow_proposed:
                continue
            phase = self._festival_phase(festival.get("calendar", {}), festival.get("window", {}), day, span_across_year=bool(festival.get("span_across_year", False)))
            if phase is None:
                continue
            if festival.get("optional", False) and rng.random() < 0.25:
                continue
            for injected in festival.get("inject", ()):
                row = dict(injected)
                row["id"] = f"festival:{festival.get('id')}:{phase}:{injected.get('id')}"
                row["provenance"] = festival.get("provenance", "inferred")
                row["seasons"] = tuple(row.get("seasons", (season,)))
                row["weight"] = 99.0
                row["pinned"] = True
                rows.append(row)
        return rows

    def _weather_event_injections(self, day: date, season: str, weather: str) -> list[Mapping[str, Any]]:
        rows: list[Mapping[str, Any]] = []
        if weather == "unknown":
            return rows
        for event in self.data.get("weather_events", ()):
            if str(event.get("weather", "")) != weather or str(event.get("season", season)) != season:
                continue
            minimum_gap = max(1, int(event.get("min_gap_days", 1)))
            digest = hashlib.sha256(f"weather:{event.get('id')}:{day.isoformat()}".encode("utf-8")).digest()
            if int.from_bytes(digest[:8], "big") % minimum_gap:
                continue
            rows.append({
                "id": f"weather:{event.get('id')}:{day.isoformat()}",
                "place": str(event.get("place", "home")),
                "slots": tuple(event.get("slots", ("forenoon", "afternoon", "evening"))),
                "seasons": (season,),
                "weight": 99.0,
                "tags": ("weather_event",),
                "material": str(event.get("material", "")),
                "share_value": float(event.get("share_value", 0.0)),
                "tier_floor": str(event.get("tier_floor", "stranger")),
                "mood_delta": float(event.get("mood_delta", 0.0)),
                "provenance": str(event.get("provenance", "inferred")),
                "pinned": True,
            })
        return rows

    def _encounters_for_entries(self, entries: tuple[DayPlanEntry, ...] | list[DayPlanEntry], day: date, special: Mapping[str, Any] | None) -> tuple[WorldEncounter, ...]:
        places = tuple(dict.fromkeys(entry.place for entry in entries if entry.place))
        if not places:
            return ()
        override_day = bool(special and special.get("id") == "day" and self.culture.get("anchor_override", {}).get("same_school_mates_anchor"))
        override_anchor = str(self.culture.get("anchor_override", {}).get("same_school_mates_anchor", "high_school"))
        result: list[WorldEncounter] = []
        seen: set[str] = set()
        for mate_id, mate in self._mates_by_id.items():
            if not bool(mate.get("encounterable", False)) or not self._mate_available(mate, day):
                continue
            anchors = tuple(str(anchor) for anchor in mate.get("anchors", ()))
            if "whole_island" in anchors and places:
                match = places[0]
            elif override_day and bool(mate.get("school", {}).get("same_school")) and override_anchor in places:
                match = override_anchor
            else:
                matched = next((place for place in places if place in anchors), None)
                if matched is None:
                    continue
                match = matched
            if mate_id in seen:
                continue
            seen.add(mate_id)
            result.append(WorldEncounter(mate_id, str(mate.get("name", mate_id)), match, str(mate.get("relation", ""))))
        return tuple(result)

    def encounter_candidates(self, places: tuple[str, ...] | list[str], *, when: datetime) -> tuple[WorldEncounter, ...]:
        """Return the bounded mate candidates implied by one or more places."""
        local = self._local(when)
        return self._encounters_for_entries(
            tuple(DayPlanEntry(f"place:{place}", "", place, "", "", 0.0, "stranger", 0.0, "declared", "query") for place in places),
            local.date(),
            self._culture_period(local.date()),
        )

    def resolve_place(self, value: str | None) -> str | None:
        """Resolve a user-facing place name to the world place id."""
        normalized = str(value or "").strip()
        if not normalized:
            return None
        if normalized in self._places_by_id:
            return normalized
        return self._place_ids_by_name.get(normalized)

    def followup_hints(self, day_key: str) -> tuple[str, ...]:
        hints = self._continuity.get("unfinished_hint", {})
        lookback = max(0, int(self._continuity.get("lookback_days", 0)))
        result: list[str] = []
        day = date.fromisoformat(day_key)
        for offset in range(0, lookback + 1):
            plan = self.plan_day((day - timedelta(days=offset)).isoformat())
            for activity_id in plan.unfinished:
                hint = str(hints.get(activity_id, "")).strip()
                if hint and hint not in result:
                    result.append(hint)
        return tuple(result)

    def _mate_available(self, mate: Mapping[str, Any], day: date) -> bool:
        # Lifecycle rules become active only when the content package supplies
        # an explicit world epoch.  Without one, the rule is descriptive and
        # cannot safely invent a progression start date.
        epoch_value = self.data.get("world_epoch")
        if not epoch_value:
            return True
        try:
            epoch = date.fromisoformat(str(epoch_value))
        except ValueError:
            return True
        months_since = (day.year - epoch.year) * 12 + day.month - epoch.month
        for lifecycle in mate.get("lifecycle", ()) or ():
            if str(lifecycle.get("action", "")) != "leave_island":
                continue
            if months_since < int(lifecycle.get("after_months", 0)):
                continue
            # A departed island resident returns during the explicitly marked
            # summer/winter break periods when the calendar provides them.
            if self._day_kind(day) != "holiday":
                return False
        return True

    def _festival_phase(self, calendar: Mapping[str, Any], window: Mapping[str, Any], day: date, *, span_across_year: bool = False) -> str | None:
        kind = calendar.get("type")
        if kind == "fixed_gregorian":
            try:
                event_day = date(day.year, int(calendar["month"]), int(calendar["day"]))
            except (KeyError, TypeError, ValueError):
                return None
        elif kind == "date_range":
            month = int(calendar.get("month", 0))
            start_day = int(calendar.get("day_from", 0))
            end_day = int(calendar.get("day_to", 0))
            span_year = span_across_year or bool(calendar.get("span_across_year", False))
            candidates: list[tuple[date, date]] = []
            for year in range(day.year - 1, day.year + 2):
                try:
                    start_date = date(year, month, start_day)
                    end_year = year + 1 if start_day > end_day and span_year else year
                    end_date = date(end_year, (month % 12) + 1 if start_day > end_day else month, end_day)
                except ValueError:
                    continue
                if start_date <= end_date:
                    candidates.append((start_date, end_date))
            phases = [self._window_phase(day, start, end, window) for start, end in candidates]
            return next((phase for phase in phases if phase is not None), None)
        elif kind == "explicit_dates":
            dates: list[date] = []
            for value in calendar.get("dates", ()):
                try:
                    dates.append(date.fromisoformat(str(value)))
                except ValueError:
                    continue
            return next((phase for phase in (self._window_phase(day, item, item, window) for item in sorted(dates, key=lambda item: abs((item - day).days))) if phase is not None), None)
        elif kind == "nth_weekday":
            weekday = _weekday(calendar.get("weekday")); nth = int(calendar.get("nth", 1)); month = int(calendar.get("month", 0))
            if not 1 <= nth <= 5 or not 1 <= month <= 12 or weekday < 0:
                return None
            first = date(day.year, month, 1)
            day_number = 1 + (weekday - first.weekday()) % 7 + (nth - 1) * 7
            try:
                event_day = date(day.year, month, day_number)
            except ValueError:
                return None
        else:
            return None
        return self._window_phase(day, event_day, event_day, window)

    @staticmethod
    def _window_phase(day: date, start: date, end: date, window: Mapping[str, Any]) -> str | None:
        if start <= day <= end:
            return "during"
        if day < start and (start - day).days <= max(0, int(window.get("pre", 0))):
            return "pre"
        if day > end and (day - end).days <= max(0, int(window.get("post", 0))):
            return "post"
        return None

    def _pinned_once_seen(self, day: date, activity_id: str, special: Mapping[str, Any] | None, *, persist: bool = True) -> bool:
        if not special or not activity_id:
            return False
        low = int(special.get("offset", (0, 0))[0])
        anchor_data = self.culture.get("anchor", {"month": 10, "day": 15})
        anchor = date(day.year, int(anchor_data.get("month", 10)), int(anchor_data.get("day", 15)))
        current_offset = (day - anchor).days
        for offset in range(low, current_offset):
            earlier_day = anchor + timedelta(days=offset)
            earlier_plan = self.plan_day(earlier_day.isoformat(), persist=persist)
            if any(entry.activity_id == activity_id for entry in earlier_plan.entries):
                return True
        return False

    @staticmethod
    def _keep_superseded_identities(entries: list[DayPlanEntry], superseded: Mapping[str, Any]) -> list[DayPlanEntry]:
        """An activity keeps its stored entry_id across a same-day replan.

        Life events and mood claims are keyed by entry_id; a slot change must
        not turn an already-claimed occurrence into a second claim.
        """
        old = [item for item in superseded.get("entries", ()) if isinstance(item, Mapping)]
        taken = {str(item.get("entry_id")) for item in old} & {entry.entry_id for entry in entries}
        pool: dict[str, list[str]] = {}
        for item in old:
            entry_id = str(item.get("entry_id"))
            if entry_id not in taken:
                pool.setdefault(str(item.get("activity_id")), []).append(entry_id)
        result = []
        for entry in entries:
            spare = pool.get(entry.activity_id)
            if entry.entry_id not in taken and spare:
                entry = replace(entry, entry_id=spare.pop(0))
            result.append(entry)
        return result

    def _serialize_entry(self, entry: DayPlanEntry) -> dict[str, Any]:
        value = {"entry_id": entry.entry_id, "activity_id": entry.activity_id, "place": entry.place, "slot": entry.slot, "material": entry.material, "share_value": entry.share_value, "tier_floor": entry.tier_floor, "mood_delta": entry.mood_delta, "provenance": entry.provenance, "source": entry.source, "at_minute": entry.at_minute}
        # Omitted when empty so seed rows keep their exact stored form.
        if entry.participants:
            value["participants"] = list(entry.participants)
        if entry.span_slots is not None:
            value["span_slots"] = entry.span_slots
        return value

    def serialize_entry(self, entry: DayPlanEntry) -> dict[str, Any]:
        return self._serialize_entry(entry)

    def _deserialize_plan(self, value: Mapping[str, Any]) -> DayPlan:
        day_key = str(value["day_key"])
        entries = tuple(DayPlanEntry(**{**item, "participants": tuple(item.get("participants") or ())}) for item in value.get("entries", ()))
        day = date.fromisoformat(day_key)
        special = self._culture_period(day)
        unfinished = tuple(item.activity_id for item in entries if self._row_by_id(item.activity_id).get("unfinished"))
        encounters = self._encounters_for_entries(entries, day, special)
        return DayPlan(day_key, str(value["season"]), str(value["weather"]), str(value["day_kind"]), tuple(tuple(item) for item in value.get("festivals", ())), entries, unfinished, int(value.get("seed", 0)), encounters,
                       str(value.get("source") or "seed"), int(value.get("plan_revision") or 0), value.get("fallback_reason_code"))

    def _row_by_id(self, activity_id: str) -> Mapping[str, Any]:
        for row in self.activities.get("activities", ()):
            if str(row.get("id", "")) == activity_id:
                return row
        for row in self.culture.get("activities", ()):
            if str(row.get("id", "")) == activity_id:
                return row
        return {}

    def _apply_commitments(self, plan: DayPlan, commitments: tuple[Mapping[str, Any], ...]) -> DayPlan:
        entries = list(plan.entries)
        seen: set[str] = set()
        for row in commitments:
            commitment = row.get("commitment", row)
            window = commitment.get("window")
            status = str(commitment.get("status", ""))
            if status not in {"accepted", "at_risk"} or not window or plan.day_key < window[0] or plan.day_key > window[1]:
                continue
            commitment_id = str(commitment.get("commitment_id", ""))
            if not commitment_id or commitment_id in seen:
                continue
            details = commitment.get("detail") or {}
            slot = str(details.get("slot", "afternoon"))
            conflict = self.commitment_conflicts(plan, commitment)
            if conflict and status == "accepted":
                # The runtime reconciles this to ``at_risk`` and records the
                # notification obligation. Keep the pure world projection
                # conservative if called without the runtime wrapper.
                continue
            if status == "accepted":
                entries = [
                    entry for entry in entries
                    if not (entry.slot == slot and entry.source in {"activity", "activity_fallback", "model"})
                ]
            material = str(details.get("material", "答应了和对方见面"))
            if status == "at_risk":
                material = f"约定有变：{material}"
            entries.append(DayPlanEntry(
                f"commitment:{commitment_id}", f"commitment:{commitment.get('kind', 'promise')}",
                str(commitment.get("place") or ""), slot, material, 1.0,
                "acquaintance", 0.0, "confirmed", "commitment_at_risk" if status == "at_risk" else "commitment",
            ))
            seen.add(commitment_id)
        sorted_entries = tuple(sorted(entries, key=lambda item: (item.slot, item.entry_id)))
        return replace(plan, entries=sorted_entries, encounters=self._encounters_for_entries(sorted_entries, date.fromisoformat(plan.day_key), self._culture_period(date.fromisoformat(plan.day_key))))

    def commitment_conflicts(self, plan: DayPlan, commitment: Mapping[str, Any]) -> tuple[DayPlanEntry, ...]:
        """Return hard world entries that make a commitment at risk."""
        details = commitment.get("detail") or {}
        slot = str(details.get("slot", "afternoon"))
        hard_sources = {"culture_festival", "festival_inject"}
        restricted = set(self._day_kinds.get(plan.day_kind, {}).get("restricted_slots", ()))
        matching = [
            entry for entry in plan.entries
            if entry.slot == slot and entry.source in hard_sources
        ]
        if slot in restricted or plan.day_kind == "event_day":
            matching.extend(entry for entry in plan.entries if entry not in matching)
        return tuple(matching)


def _minutes(value: str) -> int:
    hour, minute = (int(item) for item in str(value).split(":"))
    return hour * 60 + minute


def _world_package_root(root: Path) -> Path:
    bundled_world = _safe_data_file(root, "world.yaml")
    if bundled_world.is_file():
        return root
    nested_world = _safe_data_file(root, "world")
    if nested_world.is_dir():
        return nested_world.resolve()
    return root


def _load_yaml_file(path: Path) -> Mapping[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(path)
    value = safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"world_template_invalid:{path.name}")
    return value


def _weekday(value: Any) -> int:
    if isinstance(value, int):
        return value % 7
    names = {"mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2, "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5, "sun": 6, "sunday": 6}
    return names.get(str(value).casefold(), -1)


__all__ = ["DayPlan", "DayPlanEntry", "FULL_DAY_WORDS", "RoleWorld", "WorldEncounter", "WorldState"]
