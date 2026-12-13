"""N3 wizard persistence, finalization and filesystem/SQLite compensation."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import io
import json
from pathlib import Path

import pytest
import yaml
from PIL import Image

from app.role_registry import RoleRegistryStore
from app.api.v1.routes import roles
from test_role_registry_api import setup


def create(client, role_id="wizard"):
    response = client.post("/api/v1/roles", json={"role_id": role_id, "name": "星见", "author": "作者", "description": "简介"})
    assert response.status_code == 201, response.text
    return response.json()["data"]


def persona(client, role_id="wizard"):
    url = f"/api/v1/roles/{role_id}/persona"
    current = client.get(url).json()["data"]
    return client.post(url + "/update", json={"text": "我是星见。", "version": current["version"]})


def avatar(client, role_id="wizard"):
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(image, format="JPEG")
    return client.post(f"/api/v1/roles/{role_id}/assets/upload", data={"type": "avatar"},
                       files={"file": ("avatar.jpg", image.getvalue(), "image/jpeg")})


def test_draft_steps_resume_finalize_core_load_and_export(setup):
    runtime, app, client = setup
    value = create(client)
    assert value["status"] == "draft" and value["package_available"]
    root = runtime.data_dir / "roles" / "wizard"
    assert (root / "persona/prompt.txt").read_text(encoding="utf-8") == ""
    assert not (root / "assets/avatar.png").exists()
    assert client.post("/api/v1/roles/wizard/activate").json()["error"]["code"] == "ROLE_DRAFT_CANNOT_ACTIVATE"
    assert client.get("/api/v1/roles/wizard/export").json()["error"]["code"] == "ROLE_DRAFT_CANNOT_EXPORT"
    assert persona(client).status_code == 200
    schedule = client.get("/api/v1/roles/wizard/world/schedule").json()["data"]["content"]
    assert client.post("/api/v1/roles/wizard/world/schedule/update", json={"content": schedule}).status_code == 200
    # A fresh registry instance sees the persisted draft and edited document.
    restarted = RoleRegistryStore(runtime)
    assert restarted.require_role("wizard")["status"] == "draft"
    assert restarted.package_files("wizard")["persona/prompt.txt"].decode() == "我是星见。"
    assert avatar(client).status_code == 201
    response = client.post("/api/v1/roles/wizard/finalize")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "inactive"
    assert restarted.active_role_id() == "original"
    from stella.roles import load_role_package
    from stella.proactive.world import RoleWorld
    package = load_role_package("wizard", override_path=root)
    assert package.role_id == "wizard"
    world = RoleWorld.load("wizard", root=root)
    assert world._slot(datetime(2026, 11, 10, 12, tzinfo=timezone(timedelta(hours=8)))) == "all_day"
    exported = client.get("/api/v1/roles/wizard/export")
    assert exported.status_code == 200
    manifest, files = roles._read_stella_archive(exported.content)
    assert manifest["author"] == "作者" and files["assets/avatar.png"].startswith(b"\x89PNG")
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 409


def test_finalize_failures_are_standard_issues_and_have_no_side_effects(setup):
    runtime, app, client = setup
    create(client)
    before = RoleRegistryStore(runtime).package_files("wizard")
    response = client.post("/api/v1/roles/wizard/finalize")
    assert response.status_code == 422
    issues = response.json()["error"]["details"]["issues"]
    assert {item["file"] for item in issues} == {"assets/avatar.png", "persona/prompt.txt"}
    assert all(set(item) == {"file", "line", "column", "severity", "code", "message"} for item in issues)
    assert RoleRegistryStore(runtime).package_files("wizard") == before
    assert app.state.desktop.pending_restarts() == []
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    root = runtime.data_dir / "roles" / "wizard"
    rules = root / "persona/rules.yaml"
    rules.write_text("rules: [\n", encoding="utf-8")
    invalid = client.post("/api/v1/roles/wizard/finalize")
    assert invalid.json()["error"]["details"]["issues"][0]["code"] == "SPEAKING_STYLE_YAML_INVALID"
    document = client.get("/api/v1/roles/wizard/speaking-style").json()["data"]
    assert client.post("/api/v1/roles/wizard/speaking-style/update", json={
        "content": "rules: 自然表达", "version": document["version"],
    }).status_code == 200
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200


def test_draft_delete_removes_assets_pending_registry_and_releases_id(setup):
    runtime, app, client = setup
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    deleted = client.delete("/api/v1/roles/wizard", params={"data_policy": "purge"})
    assert deleted.status_code == 200
    assert deleted.json()["data"] == {"role_id": "wizard", "package_deleted": True,
                                       "data_retained": False, "role_id_reserved": False}
    assert not (runtime.data_dir / "roles/wizard").exists()
    assert not (runtime.data_dir / "role_assets/wizard").exists()
    assert app.state.desktop.pending_restarts() == []
    assert client.get("/api/v1/roles/validate-id", params={"role_id": "wizard"}).json()["data"] == {"valid": True}
    assert create(client)["status"] == "draft"


def test_id_preflight_and_create_share_format_and_reserved_rules(setup):
    _runtime, _app, client = setup
    for role_id in ["../unsafe", "Mixed", "x" * 65, "con", "nul", "com1", "lpt9", "list", "contexts", "imports", "validate-id"]:
        response = client.get("/api/v1/roles/validate-id", params={"role_id": role_id})
        assert response.status_code == 200
        result = response.json()["data"]
        assert result["valid"] is False and result["reason"] and result["suggestion"]
        assert client.get("/api/v1/roles/validate-id", params={"role_id": result["suggestion"]}).json()["data"]["valid"]
        assert client.post("/api/v1/roles", json={"role_id": role_id, "name": "测试"}).status_code == 422


def test_duplicate_and_retained_ids_and_legacy_alias(setup):
    runtime, app, client = setup
    assert client.post("/api/v1/roles", json={"id": "wizard", "name": "旧字段"}).status_code == 201
    assert client.post("/api/v1/roles", json={"id": "other", "role_id": "different", "name": "冲突"}).status_code == 422
    assert client.get("/api/v1/roles/validate-id", params={"role_id": "wizard"}).json()["data"]["valid"] is False
    assert client.post("/api/v1/roles", json={"role_id": "wizard", "name": "重复"}).json()["error"]["code"] == "ROLE_ID_CONFLICT"
    registry = RoleRegistryStore(runtime)
    with runtime.store.transaction() as tx:
        record = registry._read(tx, "wizard")
        record.update(status="retained", package_available=False)
        registry._save(tx, record)
    assert client.post("/api/v1/roles", json={"role_id": "wizard", "name": "保留"}).json()["error"]["code"] == "ROLE_ID_RESERVED"
    assert "预留" in client.get("/api/v1/roles/validate-id", params={"role_id": "wizard"}).json()["data"]["reason"]


def test_legacy_metadata_only_draft_materializes_for_studio(setup):
    runtime, app, client = setup
    registry = RoleRegistryStore(runtime)
    registry.ensure_migrated()
    with runtime.store.transaction() as tx:
        registry._save(tx, registry._value({"role_id": "wizard", "name": "遗留"}, "created", "draft", None, package_available=False))
    assert persona(client).status_code == 200
    assert registry.require_role("wizard")["package_available"]
    assert registry.package_files("wizard")["world/schedule.yaml"]
    assert avatar(client).status_code == 201
    finalized = client.post("/api/v1/roles/wizard/finalize")
    assert finalized.status_code == 200
    from stella.roles import load_role_package
    package = load_role_package("wizard", override_path=runtime.data_dir / "roles/wizard")
    assert package.version == finalized.json()["data"]["version"]


@pytest.mark.parametrize("operation", ["create", "finalize", "delete", "persona", "world"])
def test_database_failure_rolls_back_package_assets_and_pending(setup, monkeypatch, operation):
    runtime, app, client = setup
    registry = RoleRegistryStore(runtime)
    registry.ensure_migrated()
    if operation != "create":
        create(client)
        assert persona(client).status_code == 200
        assert avatar(client).status_code == 201
    before = registry.package_files("wizard") if operation != "create" else None
    pending_before = app.state.desktop.pending_restarts()
    original_transaction = runtime.store.transaction
    armed = False

    @contextmanager
    def fail_commit():
        nonlocal armed
        with original_transaction() as tx:
            yield tx
            if armed:
                armed = False
                raise RuntimeError("synthetic database commit failure")

    original_write_journal = RoleRegistryStore._write_file_operation
    def arm(*args, **kwargs):
        nonlocal armed
        original_write_journal(*args, **kwargs)
        armed = True

    monkeypatch.setattr(RoleRegistryStore, "_write_file_operation", arm)
    monkeypatch.setattr(runtime.store, "transaction", fail_commit)
    with pytest.raises(RuntimeError, match="synthetic database commit failure"):
        if operation == "create":
            create(client)
        elif operation == "delete":
            client.delete("/api/v1/roles/wizard")
        elif operation == "finalize":
            client.post("/api/v1/roles/wizard/finalize")
        elif operation == "world":
            client.post("/api/v1/roles/wizard/world/schedule/update", json={"content":
                "slot_definition: [{id: all_day, start: '00:00', end: '00:00'}]\n"})
        else:
            document = client.get("/api/v1/roles/wizard/persona").json()["data"]
            client.post("/api/v1/roles/wizard/persona/update", json={"text": "新的文本", "version": document["version"]})
    assert app.state.desktop.pending_restarts() == pending_before
    if operation == "create":
        assert registry.get_role("wizard") is None
        assert not (runtime.data_dir / "roles/wizard").exists()
    else:
        assert registry.require_role("wizard")["status"] == "draft"
        assert registry.package_files("wizard") == before
        assert (runtime.data_dir / "role_assets/wizard/avatar.jpg").is_file()
    assert not (runtime.data_dir / ".role-file-operation.json").exists()


def test_filesystem_replace_failure_keeps_draft_retryable(setup, monkeypatch):
    runtime, app, client = setup
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    registry = RoleRegistryStore(runtime)
    before = registry.package_files("wizard")
    import app.role_registry as module
    replace = module.os.replace
    def fail_stage(source, destination):
        if Path(source).name.startswith(".role-stage-"):
            raise OSError("synthetic file replace failure")
        return replace(source, destination)
    monkeypatch.setattr(module.os, "replace", fail_stage)
    with pytest.raises(OSError, match="synthetic file replace failure"):
        client.post("/api/v1/roles/wizard/finalize")
    assert registry.require_role("wizard")["status"] == "draft" and registry.package_files("wizard") == before
    monkeypatch.setattr(module.os, "replace", replace)
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200


def test_schedule_runtime_constraints_reject_without_changing_draft(setup):
    runtime, app, client = setup
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    registry = RoleRegistryStore(runtime)
    root = runtime.data_dir / "roles/wizard"
    before = registry.package_files("wizard")
    pending = app.state.desktop.pending_restarts()
    base = {"slot_definition": [{"id": "all_day", "start": "00:00", "end": "00:00"}]}
    cases = [
        {"slot_definition": []},
        {"slot_definition": [{"id": "day", "start": "08:00", "end": "18:00"}]},
        {"slot_definition": base["slot_definition"] * 2},
        {"slot_definition": [{"id": "day", "start": "00:00", "end": "12:00"},
                             {"id": "night", "start": "11:00", "end": "00:00"}]},
        {"slot_definition": [{"id": "day", "start": "25:00", "end": "00:00"}]},
        {"slot_definition": [{"id": "day", "start": 0, "end": "00:00"}]},
        {**base, "day_boundary_minute": True}, {**base, "day_boundary_minute": 1440},
        {**base, "weather": {}}, {**base, "school": {"calendar": [1]}},
        {**base, "school": {"calendar": [{"months": ["bad"]}]}},
        {**base, "seasons": {"list": [{"id": "winter", "months": [12]}]}},
        {**base, "weather": {"seasonal_weights": {"all_year": {"clear": 0}}}},
        {**base, "weather": {"seasonal_weights": {"all_year": {"clear": float("inf")}}}},
    ]
    for value in cases:
        content = yaml.safe_dump(value)
        url = "/api/v1/roles/wizard/world/schedule"
        validation = client.post(url + "/validate", json={"content": content}).json()["data"]
        assert validation["valid"] is False
        assert validation["errors"][0]["code"] == "WORLD_SCHEDULE_INVALID"
        response = client.post(url + "/update", json={"content": content})
        assert response.status_code == 422, response.text
        assert response.json()["error"]["details"]["issues"][0]["code"] == "WORLD_SCHEDULE_INVALID"
        assert registry.package_files("wizard") == before
        # Finalize must also guard externally edited files, without persisting a new state.
        schedule = root / "world/schedule.yaml"
        schedule.write_text(content, encoding="utf-8")
        response = client.post("/api/v1/roles/wizard/finalize")
        assert response.status_code == 422, response.text
        assert response.json()["error"]["details"]["issues"][0]["code"] == "WORLD_SCHEDULE_INVALID"
        assert registry.require_role("wizard")["status"] == "draft"
        assert schedule.read_text(encoding="utf-8") == content
        assert app.state.desktop.pending_restarts() == pending
        schedule.write_bytes(before["world/schedule.yaml"])
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200


def test_valid_custom_schedule_runs_core_across_midnight_and_all_months(setup):
    runtime, app, client = setup
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    schedule = {"timezone_name": "Asia/Shanghai", "day_boundary_minute": 420,
        "slot_definition": [{"id": "day", "start": "07:00", "end": "22:00"},
                            {"id": "night", "start": "22:00", "end": "07:00"}],
        "school": {"calendar": [{"id": "summer_break", "months": [8]}]},
        "seasons": {"list": [{"id": "warm", "months": list(range(4, 10))},
                             {"id": "cold", "months": [1, 2, 3, 10, 11, 12]}]},
        "weather": {"seasonal_weights": {"warm": {"clear": 1}, "cold": {"cloudy": 1}}}}
    response = client.post("/api/v1/roles/wizard/world/schedule/update", json={"content": yaml.safe_dump(schedule)})
    assert response.status_code == 200, response.text
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200
    from stella.proactive.world import RoleWorld
    world = RoleWorld.load("wizard", root=runtime.data_dir / "roles/wizard")
    for month in range(1, 13):
        for hour in (0, 6, 7, 12, 21, 22, 23):
            state = world.state_at(datetime(2026, month, 15, hour, tzinfo=timezone(timedelta(hours=8))))
            assert state.slot == ("day" if 7 <= hour < 22 else "night")
            assert state.weather == ("clear" if 4 <= month <= 9 else "cloudy")


def test_finalize_entire_package_failure_preserves_state_and_can_retry(setup):
    runtime, app, client = setup
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    path = runtime.data_dir / "roles/wizard/manifest.json"
    original = path.read_bytes()
    invalid = json.loads(original)
    invalid["stella_spec_version"] = "unsupported"
    path.write_text(json.dumps(invalid), encoding="utf-8")
    registry = RoleRegistryStore(runtime)
    before = registry.package_files("wizard")
    pending = app.state.desktop.pending_restarts()
    response = client.post("/api/v1/roles/wizard/finalize")
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "ROLE_PACKAGE_INVALID"
    assert any(item["code"] == "PACKAGE_ARCHIVE_INVALID" and item["file"] == "manifest.json"
               for item in error["details"]["issues"])
    assert all(set(item) == {"file", "line", "column", "severity", "code", "message"}
               for item in error["details"]["issues"])
    assert registry.require_role("wizard")["status"] == "draft"
    assert registry.package_files("wizard") == before
    assert app.state.desktop.pending_restarts() == pending
    path.write_bytes(original)
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200


def test_legacy_draft_failed_finalize_does_not_materialize(setup):
    runtime, app, client = setup
    registry = RoleRegistryStore(runtime)
    registry.ensure_migrated()
    with runtime.store.transaction() as tx:
        registry._save(tx, registry._value({"role_id": "wizard", "name": "遗留"}, "created", "draft", None,
                                           package_available=False))
    before = registry.require_role("wizard")
    response = client.post("/api/v1/roles/wizard/finalize")
    assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"
    assert registry.require_role("wizard") == before
    assert not (runtime.data_dir / "roles/wizard").exists()
    assert app.state.desktop.pending_restarts() == []
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    assert client.post("/api/v1/roles/wizard/finalize").status_code == 200


def test_draft_cannot_save_world_documents_ignored_by_its_loader(setup):
    runtime, app, client = setup
    create(client)
    before = RoleRegistryStore(runtime).package_files("wizard")
    response = client.post("/api/v1/roles/wizard/world/activities/update",
                           json={"content": "activities: [{id: studying, material: read}]"})
    assert response.status_code == 404 and response.json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert RoleRegistryStore(runtime).package_files("wizard") == before
    assert app.state.desktop.pending_restarts() == []


def test_staged_file_sync_failure_leaves_draft_unchanged(setup, monkeypatch):
    runtime, app, client = setup
    create(client)
    registry = RoleRegistryStore(runtime)
    before = registry.package_files("wizard")
    pending = app.state.desktop.pending_restarts()
    import app.role_registry as module
    sync = module.os.fsync
    count = 0

    def fail_staged_sync(descriptor):
        nonlocal count
        count += 1
        if count == 2:  # Journal was synced first; fail the first staged package file.
            raise OSError("synthetic staged file sync failure")
        return sync(descriptor)

    monkeypatch.setattr(module.os, "fsync", fail_staged_sync)
    with pytest.raises(OSError, match="synthetic staged file sync failure"):
        persona(client)
    assert registry.package_files("wizard") == before
    assert app.state.desktop.pending_restarts() == pending
    assert registry.require_role("wizard")["status"] == "draft"
