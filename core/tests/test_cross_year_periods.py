"""D12 (v1.1.3): a special period whose start is after its end runs over New Year."""
from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import yaml

from stella.proactive.world import RoleWorld
from stella.roles.world_validation import validate_world_directory

WINTER_BREAK = {"id": "winter_break", "name": "寒假", "day_kind": "holiday",
                "calendar": {"start": {"month": 12, "day": 20}, "end": {"month": 2, "day": 15}}}


def test_cross_year_period_matches_both_sides_of_new_year():
    world = RoleWorld.load("shiroha")
    world.culture = {**world.culture, "periods": [WINTER_BREAK]}
    for day in (date(2026, 12, 25), date(2027, 1, 5), date(2026, 12, 20), date(2027, 2, 15)):
        assert world._culture_period(day)["id"] == "winter_break", day
    for day in (date(2027, 3, 1), date(2026, 12, 19), date(2027, 2, 16), date(2026, 7, 1)):
        assert world._culture_period(day) is None, day


def test_same_year_period_is_unchanged():
    world = RoleWorld.load("shiroha")
    summer = {**WINTER_BREAK, "id": "summer", "calendar": {"start": {"month": 7, "day": 20}, "end": {"month": 8, "day": 31}}}
    world.culture = {**world.culture, "periods": [summer]}
    assert world._culture_period(date(2026, 8, 1))["id"] == "summer"
    assert world._culture_period(date(2026, 9, 1)) is None


def test_strict_validation_accepts_a_cross_year_period(tmp_path):
    source = Path(__import__("stella").__file__).resolve().parent / "roles" / "shiroha" / "world"
    target = tmp_path / "world"
    shutil.copytree(source, target)
    culture_file = target / "culture_festival.yaml"
    culture = yaml.safe_load(culture_file.read_text(encoding="utf-8"))
    period = dict(culture["periods"][0])
    period.pop("offset", None)
    period["calendar"] = WINTER_BREAK["calendar"]
    culture["periods"][0] = period
    culture_file.write_text(yaml.safe_dump(culture, allow_unicode=True, sort_keys=False), encoding="utf-8")
    result = validate_world_directory(target, strict=True)
    assert result["valid"] is True, result
