"""N2 角色库测试只使用临时目录、SQLite 与模拟生命周期能力。"""
from __future__ import annotations

import base64
import io
import hashlib
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as _TestClient
from PIL import Image

from app.api.v1.routes import roles
from app.main import create_app
from app.role_registry import RoleRegistryStore
from stella.memory.store import MemoryStore


API_KEY = "registry-tests-" + "x" * 40


def package_files(role_id="star", version="1.0.0"):
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(image, format="PNG")
    return {"manifest.json": json.dumps({"stella_spec_version": "1.0.0", "role_id": role_id,
            "name": "星见", "description": "独立角色", "version": version, "author": "测试作者",
            "created_at": "2026-11-09T12:00:00+08:00"}, ensure_ascii=False).encode(),
            "persona/prompt.txt": "我是星见。".encode(), "persona/rules.yaml": b"rules: []\n",
            "world/schedule.yaml": b"schedule: []\n", "world/places.yaml": b"places: []\n",
            "assets/avatar.png": image.getvalue()}


def archive(role_id="star", version="1.0.0", files=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as value:
        for name, content in (files or package_files(role_id, version)).items():
            value.writestr(name, content)
    return output.getvalue()


def legacy_zip(role_id="legacy", version="1.0.0"):
    package = {
        "__init__.py": (f"ROLE_ID = {role_id!r}\nROLE_VERSION = {version!r}\nROLE_LOCALE = 'zh-CN'\n"
                         "open('must-not-run.txt', 'w').write('executed')\n"),
        "wechat_persona_prompt.py": ("class WeChatVoiceState: pass\n"
                                     "class WeChatVoicePromptComposer:\n    def build(self): return 'safe'\n"
                                     f"SHIROHA_VOICE_VERSION = {version!r}\n"
                                     "SHIROHA_VOICE_FINAL = 'Legacy persona.'\n"
                                     "WECHAT_VOICE_RULES = ['Use plain wording']\n"),
        "world/world.yaml": yaml_dump({"role_id": role_id, "world_version": "1.0.0",
                                        "timezone_name": "Asia/Shanghai", "day_boundary_minute": 0,
                                        "slot_definition": [], "places": []}),
        "world/activities.yaml": "activities: []\n", "world/festivals.yaml": "festivals: []\n",
        "world/culture_festival.yaml": "activities: []\n", "world/mates.yaml": "mates: []\n",
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as value:
        for name, content in package.items():
            value.writestr(name, content)
    return output.getvalue()


def yaml_dump(value):
    import yaml
    return yaml.safe_dump(value, allow_unicode=True, sort_keys=False)


@pytest.fixture
def setup(tmp_path, monkeypatch, empty_memory_database):
    bundled_root = tmp_path / "bundled"
    root = bundled_root / "original"
    for name, content in package_files("original").items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    monkeypatch.setattr(roles, "ROLE_ROOT", bundled_root)
    runtime = SimpleNamespace(data_dir=tmp_path / "data", config=SimpleNamespace(role_id="original"))
    runtime.data_dir.mkdir()
    # Fresh schema only; the bundled-registry migration still runs per test.
    database = empty_memory_database(runtime.data_dir / "registry.sqlite3", "original")
    runtime.store = MemoryStore(database, default_role_id="original").open()
    runtime.store.register_role_scope(role_id="original", scope_id="shared")
    app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY,
                     desktop_encryption_key=base64.urlsafe_b64encode(b"R" * 32))
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        yield runtime, app, client
    runtime.store.close()


def import_role(client, role_id="star", version="1.0.0", **params):
    return client.post("/api/v1/roles/import", content=archive(role_id, version),
                       headers={"Content-Type": "application/zip"}, params=params)


def test_single_lstat_link_check_matches_pathlib(tmp_path):
    import os
    import subprocess
    import app.role_registry as module

    def pathlib_answer(path):
        return path.is_symlink() or path.is_junction()

    (tmp_path / "file").write_bytes(b"x")
    (tmp_path / "directory").mkdir()
    cases = [tmp_path / "file", tmp_path / "directory", tmp_path / "missing", tmp_path / "file" / "child"]
    if os.name == "nt":
        junction = tmp_path / "junction"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(tmp_path / "directory")],
                                capture_output=True, timeout=5)
        assert result.returncode == 0
        cases.append(junction)
    for path in cases:
        assert module._link_by_lstat(path) is pathlib_answer(path), path
    if os.name == "nt":
        assert module._link_by_lstat(junction) is True
        os.rmdir(junction)  # removes only the junction, never its target


def test_present_entries_match_exists_or_symlink_probes(tmp_path, monkeypatch):
    import os
    import app.role_registry as module

    root = tmp_path / "package"
    (root / "persona").mkdir(parents=True)
    (root / "manifest.json").write_bytes(b"{}")
    (root / "persona" / "prompt.txt").write_bytes(b"x")
    (root / "assets").write_bytes(b"a file, not a directory")
    names = {"manifest.json", "persona/prompt.txt", "persona/rules.yaml", "world/world.yaml", "assets/avatar.png"}
    present = module._present_entries(root, names)
    assert present == {name for name in names if (root / name).exists() or (root / name).is_symlink()}
    assert present == {"manifest.json", "persona/prompt.txt"}
    # Matching follows the platform's case rules, like exists() does.
    (root / "persona" / "prompt.txt").rename(root / "persona" / "PROMPT.TXT")
    expected = os.path.normcase("PROMPT.TXT") == os.path.normcase("prompt.txt")
    assert ("persona/prompt.txt" in module._present_entries(root, names)) is expected
    # Unexpected listing errors make callers fall back to per-name probes.
    def denied(_path):
        raise PermissionError("denied")
    monkeypatch.setattr(module.os, "scandir", denied)
    assert module._present_entries(root, names) is None


def test_package_paths_recheck_links_per_call_without_repeating_shared_prefixes(setup, monkeypatch):
    import app.role_registry as module
    from fastapi import HTTPException

    runtime, app, client = setup
    registry = RoleRegistryStore(runtime)
    root = registry.bundled_root / "original"
    record = {"role_id": "original", "source": "bundled"}
    original = module._is_link
    visited = []

    def inspect(path):
        if path.is_relative_to(root):
            visited.append(path)
        return original(path)

    monkeypatch.setattr(module, "_is_link", inspect)
    assert registry._package_path(record) == root
    assert len(visited) == len(set(visited))
    assert {root / name for name in ("persona", "world", "assets")} <= set(visited)
    resolve_package = registry._package_path
    lookups = []

    def counted(value):
        lookups.append(value["role_id"])
        return resolve_package(value)

    monkeypatch.setattr(registry, "_package_path", counted)
    value = registry.require_role("original")
    assert lookups == ["original"]
    assert value["assets"]["avatar"] and value["assets"]["illustration"] is None
    def no_public_enrichment(*args):
        raise AssertionError("internal path lookup must not resolve public assets")
    monkeypatch.setattr(registry, "_public", no_public_enrichment)
    assert registry.package_path("original") == root
    with pytest.raises(HTTPException) as missing:
        registry.package_path("missing")
    assert missing.value.status_code == 404
    # Simulate a directory changed into a link/junction between calls: no
    # persistent validation cache may let the newly unsafe prefix through.
    for prefix in ("persona", "world", "assets"):
        monkeypatch.setattr(module, "_is_link", lambda path, prefix=prefix:
                            path == root / prefix or original(path))
        with pytest.raises(HTTPException) as error:
            registry._package_path(record)
        assert error.value.status_code == 422
        assert error.value.detail["issues"][0]["code"] == "PACKAGE_PATH_INVALID"
        with pytest.raises(HTTPException) as internal_error:
            registry.package_path("original")
        assert internal_error.value.status_code == 422


def test_registry_import_list_metadata_export_and_restart_persistence(setup):
    runtime, app, client = setup
    imported = import_role(client)
    assert imported.status_code == 201, imported.text
    assert imported.json()["data"]["status"] == "inactive"
    assert imported.json()["data"]["source"] == "imported"
    data = client.get("/api/v1/roles").json()["data"]
    assert data["active_role_id"] == "original"
    assert data["total"] == 2
    assert RoleRegistryStore(runtime).count() == 2
    assert client.patch("/api/v1/roles/star", json={"status": "active"}).status_code == 422
    patched = client.patch("/api/v1/roles/star", json={"name": "新名字", "author": "新作者"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["applied"] is True
    assert patched.json()["data"]["requires_restart"] is False
    exported = client.get("/api/v1/roles/star/export")
    assert exported.status_code == 200, exported.text
    with zipfile.ZipFile(io.BytesIO(exported.content)) as zipped:
        assert json.loads(zipped.read("manifest.json"))["name"] == "新名字"
    again = RoleRegistryStore(runtime)
    again.ensure_migrated()
    assert again.count() == 2
    assert again.get_role("star")["author"] == "新作者"
    assert client.get("/api/v1/roles/missing").json()["error"]["code"] == "ROLE_NOT_FOUND"


def test_import_conflicts_support_new_version_and_new_identity(setup):
    _runtime, _app, client = setup
    assert import_role(client).status_code == 201
    conflict = import_role(client)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "ROLE_ID_CONFLICT"
    assert conflict.json()["error"]["details"]["existing_version"] == "1.0.0"
    updated = import_role(client, version="2.0.0", on_conflict="new_version")
    assert updated.status_code == 201, updated.text
    assert updated.json()["data"]["role_id"] == "star"
    copied = import_role(client, on_conflict="new_role")
    assert copied.status_code == 201, copied.text
    copied_id = copied.json()["data"]["role_id"]
    assert copied_id != "star"
    assert copied.json()["data"]["status"] == "inactive"


@pytest.mark.parametrize(("existing_id", "active_imported"), [("original", False), ("star", True)])
def test_new_version_never_overwrites_bundled_or_active_package(setup, existing_id, active_imported):
    runtime, _app, client = setup
    registry = RoleRegistryStore(runtime)
    if active_imported:
        assert import_role(client).status_code == 201
        registry.set_active_role(existing_id)

    original = registry.get_role(existing_id)
    response = import_role(client, role_id=existing_id, version="2.0.0", on_conflict="new_version")

    assert response.status_code == 201, response.text
    new_role = response.json()["data"]
    assert new_role["role_id"] != existing_id
    assert new_role["status"] == "inactive"
    assert registry.get_role(existing_id)["version"] == original["version"]
    assert registry.get_role(existing_id)["source"] == original["source"]
    assert registry.active_role_id() == existing_id


def test_preserve_tombstone_restore_and_purge_confirmation(setup):
    runtime, _app, client = setup
    assert import_role(client).status_code == 201
    replacement = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(replacement, format="PNG")
    uploaded = client.post("/api/v1/roles/star/assets/upload", data={"type": "avatar"},
                           files={"file": ("avatar.png", replacement.getvalue(), "image/png")})
    assert uploaded.status_code == 201, uploaded.text
    asset_override = runtime.data_dir / "role_assets" / "star" / "avatar.png"
    assert asset_override.is_file()
    runtime.store.register_role_scope(role_id="star", scope_id="shared")
    deleted = client.delete("/api/v1/roles/star")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["data_retained"] is True
    assert not (runtime.data_dir / "roles/star").exists()
    assert client.get("/api/v1/roles/star").json()["data"]["status"] == "retained"
    assert "star" not in [x["role_id"] for x in client.get("/api/v1/roles/contexts").json()["data"]["items"]]
    locked_read = client.get("/api/v1/memory", params={"role_id": "star", "scope_id": "shared"})
    assert locked_read.status_code == 409
    assert locked_read.json()["error"]["code"] == "ROLE_SCOPE_UNBOUND"
    assert import_role(client).json()["error"]["code"] == "ROLE_ID_RESERVED"
    bad_restore = client.post("/api/v1/roles/import", data={"restore_retained_data": "true"},
                              files={"file": ("role.stella", archive(), "application/zip")})
    assert bad_restore.json()["error"]["code"] == "ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED"
    restored = client.post("/api/v1/roles/import", data={"restore_retained_data": "true", "confirm_role_id": "star"},
                           files={"file": ("role.stella", archive(), "application/zip")})
    assert restored.status_code == 201, restored.text
    assert restored.json()["data"]["status"] == "inactive"
    assert client.get("/api/v1/roles/star/assets/avatar").content == replacement.getvalue()
    assert "star" in [x["role_id"] for x in client.get("/api/v1/roles/contexts").json()["data"]["items"]]
    assert client.get("/api/v1/memory", params={"role_id": "star", "scope_id": "shared"}).status_code == 200
    assert client.delete("/api/v1/roles/star?data_policy=purge").json()["error"]["code"] == "ROLE_DATA_PURGE_CONFIRMATION_REQUIRED"
    unavailable = client.delete("/api/v1/roles/star?data_policy=purge&confirm_role_id=star")
    assert unavailable.status_code == 200, unavailable.text
    assert unavailable.json()["data"]["data_purged"] is True
    assert not asset_override.exists()
    assert "star" not in [x["role_id"] for x in client.get("/api/v1/roles/contexts").json()["data"]["items"]]
    assert client.get("/api/v1/roles/star").status_code == 404


def test_active_bundled_draft_delete_rules_and_unknown_asset(setup):
    runtime, app, client = setup
    original_default = (roles.ROLE_ROOT / "original" / "assets" / "avatar.png").read_bytes()
    replacement = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(replacement, format="PNG")
    uploaded = client.post("/api/v1/roles/original/assets/upload", data={"type": "avatar"},
                           files={"file": ("avatar.png", replacement.getvalue(), "image/png")})
    assert uploaded.status_code == 201, uploaded.text
    assert client.get("/api/v1/roles/original/assets/avatar").content == replacement.getvalue()
    assert (roles.ROLE_ROOT / "original" / "assets" / "avatar.png").read_bytes() == original_default
    restored = client.delete("/api/v1/roles/original/assets/avatar")
    assert restored.status_code == 200 and restored.json()["data"]["default_available"] is True
    assert client.get("/api/v1/roles/original/assets/avatar").content == original_default
    assert client.delete("/api/v1/roles/original").json()["error"]["code"] == "ROLE_ACTIVE"
    assert import_role(client).status_code == 201
    registry = RoleRegistryStore(runtime)
    registry.set_active_role("star")
    contexts = {item["role_id"]: item["scope_ids"] for item in registry.list_contexts()}
    assert contexts["star"] == ["shared", "wechatauto"]  # D24: every role is bound to the person scope
    assert client.delete("/api/v1/roles/original").json()["error"]["code"] == "ROLE_BUNDLED_CANNOT_DELETE"
    draft = client.post("/api/v1/roles", json={"id": "draft", "name": "草稿"})
    assert draft.status_code == 201, draft.text
    assert client.post("/api/v1/roles/draft/activate").json()["error"]["code"] == "ROLE_DRAFT_CANNOT_ACTIVATE"
    assert client.delete("/api/v1/roles/draft?data_policy=purge").json()["data"]["role_id_reserved"] is False
    result = client.get("/api/v1/roles/unknown/assets/avatar")
    assert result.status_code == 404 and result.json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert client.post("/api/v1/roles/unknown/assets/upload", data={"type": "avatar"},
                       files={"file": ("avatar.png", b"not an image", "image/png")}).json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert client.delete("/api/v1/roles/unknown/assets/avatar").json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert not (runtime.data_dir / "roles/unknown").exists()
    assert not (runtime.data_dir / "role_assets/unknown").exists()


def test_activate_requires_real_coordinator_and_does_not_claim_success(setup):
    runtime, app, client = setup
    assert import_role(client).status_code == 201
    assert client.post("/api/v1/roles/star/activate").status_code == 503
    calls = []
    async def create_job(role_id):
        calls.append(role_id)
        return {"job_id": "job_one", "estimated_seconds": 5}
    app.state.role_switch_coordinator = SimpleNamespace(create_job=create_job)
    response = client.post("/api/v1/roles/star/activate")
    assert response.status_code == 202, response.text
    assert response.json()["data"] == {"job_id": "job_one", "estimated_seconds": 5}
    assert calls == ["star"]
    assert RoleRegistryStore(runtime).active_role_id() == "original"


def test_failed_package_and_failed_file_commit_preserve_existing_role(setup, monkeypatch):
    runtime, app, client = setup
    assert import_role(client).status_code == 201
    invalid = package_files("bad")
    invalid["world/schedule.yaml"] = b"broken: ["
    response = client.post("/api/v1/roles/import", content=archive(files=invalid), headers={"Content-Type": "application/zip"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"
    assert response.json()["error"]["details"]["issues"][0]["path"] == "world/schedule.yaml"
    registry = RoleRegistryStore(runtime)
    old = (runtime.data_dir / "roles/star/manifest.json").read_bytes()
    def fail_save(*_args):
        raise RuntimeError("simulated registry write failure")
    monkeypatch.setattr(registry, "_save", fail_save)
    manifest = json.loads(package_files("star", "2.0.0")["manifest.json"])
    with pytest.raises(RuntimeError, match="simulated"):
        registry.upsert_import(manifest, package_files("star", "2.0.0"), on_conflict="new_version")
    assert (runtime.data_dir / "roles/star/manifest.json").read_bytes() == old
    assert RoleRegistryStore(runtime).get_role("star")["version"] == "1.0.0"


def test_legacy_role_migration_is_idempotent_and_preserves_contexts(setup):
    runtime, app, client = setup
    app.state.desktop.write("role", "desktop", {"id": "old-draft", "name": "旧草稿"}, create=True)
    runtime.store.register_role_scope(role_id="original", scope_id="existing-scope")
    registry = RoleRegistryStore(runtime)
    assert registry.get_role("old-draft")["status"] == "draft"
    assert registry.count() == 2
    registry.ensure_migrated()
    assert registry.count() == 2
    assert "existing-scope" in registry.list_contexts()[0]["scope_ids"]


def test_legacy_import_records_migrate_archive_and_metadata_idempotently(setup):
    runtime, app, client = setup
    raw = archive("migrated", "3.0.0")
    app.state.desktop.write("role_import", "desktop", {
        "name": "Migrated role v3.0.0", "role_id": "migrated", "role_version": "3.0.0",
        "package_format": "stella", "manifest": json.loads(package_files("migrated", "3.0.0")["manifest.json"]),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "archive_base64": base64.b64encode(raw).decode("ascii"), "activation_supported": False, "applied": False,
    }, item_id="migrated-import", create=True)
    registry = RoleRegistryStore(runtime, bundled_root=roles.ROLE_ROOT)
    value = registry.get_role("migrated")
    assert value["status"] == "inactive"
    assert value["source"] == "imported"
    assert value["package_available"] is True
    assert (runtime.data_dir / "roles/migrated/manifest.json").is_file()
    registry.ensure_migrated()
    assert registry.count() == 2
    assert client.get("/api/v1/roles/migrated").status_code == 200


def test_legacy_zip_is_converted_to_data_only_package_without_execution(setup, monkeypatch):
    runtime, _app, client = setup
    marker = runtime.data_dir / "roles/legacy/must-not-run.txt"
    monkeypatch.setattr(roles, "_strict_world_directory", lambda _path: {"valid": True, "errors": [], "pending": []})
    monkeypatch.setattr(roles, "_default_avatar_png", lambda: package_files()["assets/avatar.png"])
    response = client.post("/api/v1/roles/import", content=legacy_zip(), headers={"Content-Type": "application/zip"})
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["role_id"] == "legacy" and data["source"] == "imported"
    assert data["details"]["warnings"][0]["code"] == "LEGACY_METADATA_DEFAULTED"
    assert not marker.exists()
    root = runtime.data_dir / "roles/legacy"
    assert (root / "manifest.json").is_file()
    assert (root / "persona/prompt.txt").read_text(encoding="utf-8") == "Legacy persona."
    assert (root / "__init__.py").is_file()
    assert client.get("/api/v1/roles/legacy/export").status_code == 200
