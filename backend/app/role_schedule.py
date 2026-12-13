"""Validate the schedule data consumed by Core's data-only RoleWorld loader."""
from __future__ import annotations

import math
import re


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _identifier(value):
    return isinstance(value, str) and bool(value.strip())


def valid_schedule(value: dict) -> bool:
    if (value.get("timezone_name", "Asia/Shanghai") != "Asia/Shanghai"
            or not _integer(value.get("day_boundary_minute", 0), 0, 1439)):
        return False
    slots = value.get("slot_definition")
    if not isinstance(slots, list) or not slots:
        return False
    ids, intervals = set(), []
    for slot in slots:
        if (not isinstance(slot, dict) or not _identifier(slot.get("id")) or slot["id"] in ids
                or any(not isinstance(slot.get(key), str)
                       or re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", slot[key]) is None
                       for key in ("start", "end"))):
            return False
        ids.add(slot["id"])
        start, end = (int(slot[key][:2]) * 60 + int(slot[key][3:]) for key in ("start", "end"))
        if start == end:
            intervals.append((0, 1440))
        elif start < end:
            intervals.append((start, end))
        else:
            intervals.append((start, 1440))
            if end:
                intervals.append((0, end))
    covered = 0
    for start, end in sorted(intervals):
        if start != covered:  # Reject both gaps and ambiguous overlapping slots.
            return False
        covered = end
    if covered != 1440:
        return False

    school = value.get("school", {})
    if not isinstance(school, dict) or not isinstance(school.get("calendar", []), list):
        return False
    for row in school.get("calendar", []):
        if not isinstance(row, dict) or ("id" in row and not _identifier(row["id"])):
            return False
        if "months" in row and (not isinstance(row["months"], list)
                                or any(not _integer(month, 1, 12) for month in row["months"])):
            return False
        for key, upper in (("month", 12), ("day", 31), ("day_from", 31), ("day_to", 31)):
            if key in row and not _integer(row[key], 1, upper):
                return False
        if row.get("day_from", 1) > row.get("day_to", 31):
            return False

    seasons = value.get("seasons", {"list": [{"id": "all_year", "months": list(range(1, 13))}]})
    if not isinstance(seasons, dict) or not isinstance(seasons.get("list"), list) or not seasons["list"]:
        return False
    season_ids, months = set(), set()
    for row in seasons["list"]:
        if (not isinstance(row, dict) or not _identifier(row.get("id")) or row["id"] in season_ids
                or not isinstance(row.get("months"), list) or not row["months"]):
            return False
        season_ids.add(row["id"])
        for month in row["months"]:
            if not _integer(month, 1, 12) or month in months:
                return False
            months.add(month)
    if months != set(range(1, 13)):
        return False
    weather = value.get("weather", {"seasonal_weights": {"all_year": {"clear": 1}}})
    if not isinstance(weather, dict) or not isinstance(weather.get("seasonal_weights"), dict):
        return False
    for season in season_ids:
        weights = weather["seasonal_weights"].get(season)
        if not isinstance(weights, dict) or not weights:
            return False
        total = 0.0
        for name, weight in weights.items():
            if (not _identifier(name) or type(weight) not in (int, float)
                    or weight < 0):
                return False
            try:
                total += float(weight)
            except OverflowError:
                return False
        if not math.isfinite(total) or total <= 0:
            return False
    return True
