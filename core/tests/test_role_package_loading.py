from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pytest
import yaml

from stella.proactive.world import RoleWorld
from stella.roles import load_role_package
from stella.__main__ import _load_role_package


def _write_stella_role(root, role_id: str) -> None:
    (root / "persona").mkdir(parents=True)
    (root / "world").mkdir()
    (root / "manifest.json").write_text(json.dumps({
        "stella_spec_version": "1.0.0",
        "role_id": role_id,
        "name": "Temporary Role",
        "version": "1.0.0",
    }), encoding="utf-8")
    (root / "persona" / "prompt.txt").write_text("I speak in a quiet, direct voice.", encoding="utf-8")
    (root / "persona" / "rules.yaml").write_text(yaml.safe_dump({
        "rules": ["Never claim an event that is absent from context."],
    }, allow_unicode=True), encoding="utf-8")
    (root / "world" / "schedule.yaml").write_text(yaml.safe_dump({
        "timezone_name": "Asia/Shanghai",
        "day_boundary_minute": 360,
        "slot_definition": [{"id": "day", "start": "00:00", "end": "23:59"}],
    }), encoding="utf-8")
    (root / "world" / "places.yaml").write_text(yaml.safe_dump({
        "places": [{"id": "home", "name": "Home"}],
    }), encoding="utf-8")


def test_data_role_directory_loads_prompt_rules_and_world(tmp_path):
    role_id = "quiet-companion"
    role_root = tmp_path / role_id
    _write_stella_role(role_root, role_id)

    package = load_role_package(role_id, override_path=role_root)
    prompt = package.build_prompt(state=package.voice_module.WeChatVoiceState())
    assert package.role_id == role_id
    assert "I speak in a quiet, direct voice." in prompt
    assert "Never claim an event" in prompt
    assert "白羽" not in prompt

    world = RoleWorld.load(role_id, root=role_root)
    assert world.role_id == role_id
    assert world.timezone_name == "Asia/Shanghai"
    assert world.data["places"] == [{"id": "home", "name": "Home"}]
    state = world.state_at(datetime(2026, 11, 9, 12, tzinfo=timezone.utc))
    assert state.plan.entries == ()


@pytest.mark.parametrize("invalid", [None, "unknown_field", "overlap", "timezone", "bad_month", "nonfinite_weather"])
def test_v11_schedule_layout_uses_strict_world_validation(tmp_path, invalid):
    role_root = tmp_path / "schedule-role"
    _write_stella_role(role_root, "schedule-role")
    manifest = json.loads((role_root / "manifest.json").read_text())
    manifest.update(stella_spec_version="1.1.0", minimum_reader_version="1.1.0",
                    world_validation_profile="generic-v1", author="", description="",
                    created_at="2026-11-13T00:00:00+08:00")
    (role_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    schedule = {"timezone_name": "Asia/Shanghai", "day_boundary_minute": 0,
                "slot_definition": [{"id": "day", "start": "00:00", "end": "00:00"}],
                "seasons": {"list": [{"id": "all_year", "months": list(range(1, 13))}]},
                "weather": {"seasonal_weights": {"all_year": {"unknown": 1}}}}
    if invalid == "unknown_field": schedule["unknown"] = True
    if invalid == "overlap": schedule["slot_definition"].append({"id": "overlap", "start": "08:00", "end": "09:00"})
    if invalid == "timezone": schedule["timezone_name"] = "UTC"
    if invalid == "bad_month": schedule["seasons"]["list"][0]["months"][-1] = 13
    if invalid == "nonfinite_weather": schedule["weather"]["seasonal_weights"]["all_year"]["unknown"] = float("nan")
    (role_root / "world/schedule.yaml").write_text(yaml.safe_dump(schedule), encoding="utf-8")
    if invalid:
        with pytest.raises(ValueError): RoleWorld.load("schedule-role", root=role_root)
    else:
        world = RoleWorld.load("schedule-role", root=role_root)
        assert world.plan_day("2026-11-13").weather == "unknown"
        assert world.plan_day("2026-11-13").entries == ()


@pytest.mark.parametrize("legacy_schedule", [False, True])
def test_notebook_version_upgrade_preserves_legacy_runtime_bytes(tmp_path, legacy_schedule):
    root = tmp_path / "upgraded"
    _write_stella_role(root, "upgraded")
    if legacy_schedule:
        (root / "world/schedule.yaml").write_text("schedule: []\n", encoding="utf-8")
        (root / "persona/rules.yaml").write_text("rules: []\n", encoding="utf-8")
    before_prompt = load_role_package("upgraded", override_path=root).build_prompt()
    before_world = RoleWorld.load("upgraded", root=root)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest.update(stella_spec_version="1.1.0", minimum_reader_version="1.1.0",
                    world_validation_profile="generic-v1", author="", description="",
                    created_at="2026-11-13T00:00:00+08:00")
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert load_role_package("upgraded", override_path=root).build_prompt() == before_prompt
    after_world = RoleWorld.load("upgraded", root=root)
    assert after_world.data == before_world.data
    assert after_world.plan_day("2026-11-13") == before_world.plan_day("2026-11-13")


def test_legacy_python_role_is_read_as_literals_without_execution(tmp_path):
    role_id = "legacy-role"
    role_root = tmp_path / role_id
    role_root.mkdir()
    marker = tmp_path / "imported-code-ran"
    (role_root / "__init__.py").write_text(
        f"ROLE_ID = {role_id!r}\nROLE_VERSION = '1.2.3'\nROLE_LOCALE = 'zh-CN'\n"
        f"open({str(marker)!r}, 'w').write('executed')\n",
        encoding="utf-8",
    )
    (role_root / "wechat_persona_prompt.py").write_text(
        "SHIROHA_VOICE_VERSION = '1.2.3'\n"
        "SHIROHA_VOICE_FINAL = 'A generic imported voice.'\n"
        "WECHAT_VOICE_RULES = 'Use short sentences.'\n"
        f"open({str(marker)!r}, 'w').write('executed')\n",
        encoding="utf-8",
    )

    package = load_role_package(role_id, override_path=role_root)
    prompt = package.build_prompt()
    assert "A generic imported voice." in prompt
    assert "Use short sentences." in prompt
    assert not marker.exists()


def test_role_loaders_reject_path_traversal_and_unknown_ids(tmp_path):
    with pytest.raises(ValueError, match="invalid_role_id"):
        load_role_package("../outside", override_path=tmp_path)
    with pytest.raises(ValueError, match="invalid_role_id"):
        RoleWorld.load("../outside", root=tmp_path)
    with pytest.raises(ValueError, match="unknown_role_package"):
        load_role_package("not-installed")
    with pytest.raises(ValueError, match="unknown_role_world"):
        RoleWorld.load("not-installed")


def test_data_role_rejects_package_id_mismatch(tmp_path):
    role_root = tmp_path / "declared-role"
    _write_stella_role(role_root, "different-role")

    with pytest.raises(ValueError, match="role_package_role_id_mismatch"):
        load_role_package("declared-role", override_path=role_root)
    with pytest.raises(ValueError, match="role_world_role_id_mismatch"):
        RoleWorld.load("declared-role", root=role_root)


def _write_active_registry(data_dir, role_id: str, source: str) -> None:
    connection = sqlite3.connect(data_dir / "stella.sqlite3")
    try:
        connection.execute("CREATE TABLE role_registry (role_id TEXT, status TEXT, source TEXT, payload_json TEXT)")
        connection.execute("INSERT INTO role_registry VALUES(?,?,?,?)", (
            role_id, "active", source, json.dumps({
                "role_id": role_id, "source": source, "package_available": True,
            }),
        ))
        connection.commit()
    finally:
        connection.close()


def test_core_startup_loads_registered_bundled_override(tmp_path):
    data_dir = tmp_path / "data"
    override = data_dir / "roles" / "shiroha"
    _write_stella_role(override, "shiroha")
    (override / "persona" / "prompt.txt").write_text("Registered Shiroha override.", encoding="utf-8")
    _write_active_registry(data_dir, "shiroha", "bundled")

    package = _load_role_package(data_dir)

    assert package.role_id == "shiroha"
    assert "Registered Shiroha override." in package.build_prompt()
    assert "白羽" not in package.build_prompt()


@pytest.mark.parametrize("payload", [None, {
    "role_id": "star", "source": "imported", "package_available": True,
}])
def test_core_startup_fails_closed_when_registry_has_no_loadable_active_role(tmp_path, payload):
    data_dir = tmp_path / "data"
    database = data_dir / "stella.sqlite3"
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE role_registry (role_id TEXT, status TEXT, source TEXT, payload_json TEXT)")
        if payload is not None:
            connection.execute("INSERT INTO role_registry VALUES(?,?,?,?)", (
                "star", "active", "imported", json.dumps(payload),
            ))
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="active_role_registry_entry_missing|active_role_package_unavailable"):
        _load_role_package(data_dir)


def test_deep_yaml_raises_and_festival_when_is_rejected(tmp_path):
    import shutil
    from pathlib import Path
    from stella.roles.yaml_support import safe_load
    from stella.roles.world_validation import validate_world_directory
    # The C composer would overflow the native stack; callers need a catchable error.
    with pytest.raises(ValueError, match="yaml_nesting_too_deep"):
        safe_load("[" * 10000 + "]" * 10000)
    nested = safe_load("[" * 150 + "]" * 150)
    depth = 0
    while nested is not None and isinstance(nested, list):
        depth += 1
        nested = nested[0] if nested else None
    assert depth == 150
    source = Path(__file__).resolve().parents[1] / "stella/roles/shiroha/world"
    world = tmp_path / "world"
    shutil.copytree(source, world)
    festivals = yaml.safe_load((world / "festivals.yaml").read_text(encoding="utf-8"))
    festivals["festivals"][0]["when"] = {"weekdays": [6]}
    (world / "festivals.yaml").write_text(yaml.safe_dump(festivals, allow_unicode=True), encoding="utf-8")
    # Festival-level when is never consumed by plan_day, so it must not validate.
    assert validate_world_directory(world, strict=True, profile="shiroha-v1")["errors"] == ["ValueError: world_field_unknown"]
