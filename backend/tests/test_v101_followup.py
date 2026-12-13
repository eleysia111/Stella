"""v1.0.1 regressions: temporary SQLite/files and controlled HTTP only."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import importlib
import json
import logging
import os
import shutil
import subprocess
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient as _TestClient
from PIL import Image

from app.api.v1.routes import roles, settings
from app.main import create_app
from app.role_registry import RoleRegistryStore
from stella.memory.store import MemoryStore

KEY = "followup-api-" + "x" * 40
SECRET = "synthetic-unpersisted-key-DO-NOT-ECHO"
CIPHER = base64.urlsafe_b64encode(b"F" * 32)


@pytest.fixture
def setup(tmp_path, migrated_memory_database):
    shutil.copyfile(migrated_memory_database("shiroha"), tmp_path / "runtime.sqlite3")
    runtime = SimpleNamespace(data_dir=tmp_path, config=SimpleNamespace(role_id="shiroha"),
                              store=MemoryStore(tmp_path / "runtime.sqlite3", default_role_id="shiroha").open())
    app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=KEY,
                     desktop_encryption_key=CIPHER)
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}) as client:
        yield runtime, app, client
    runtime.store.close()


def snapshot(runtime):
    with runtime.store.transaction() as tx:
        return list(tx.iterdump())


def input_config(**overrides):
    return {"type": "openai", "endpoint": "https://models.invalid/v1", "apiKey": SECRET,
            "mode": "models", "selected_model": None, "provider_id": None, **overrides}


@pytest.mark.parametrize("mode", ["models", "generation"])
def test_unsaved_success_is_pure_and_transport_logs_cannot_echo_key(setup, caplog, mode):
    runtime, app, client = setup
    caplog.set_level(logging.DEBUG)
    before = snapshot(runtime)
    seen = []

    def respond(request):
        seen.append(request)
        assert request.headers["Authorization"] == "Bearer " + SECRET
        assert SECRET.encode() not in request.content
        logging.getLogger("httpcore.http11").debug("receive headers %r", [(b"x-echo", SECRET.encode())])
        body = {"data": [{"id": "model-b"}, {"id": "model-a"}]} if mode == "models" else {
            "choices": [{"message": {"content": '{"ok":true}'}}], "model": SECRET}
        return httpx.Response(200, json=body, headers={"x-echo": SECRET},
                              extensions={"reason_phrase": SECRET.encode()})

    app.state.provider_test_transport = httpx.MockTransport(respond)
    response = client.post("/api/v1/settings/providers/test", json=input_config(mode=mode, selected_model="chosen"))
    assert response.status_code == 200, response.text
    value = response.json()["data"]
    if mode == "models":
        assert value["models"] == [{"id": "model-a", "name": "model-a"}, {"id": "model-b", "name": "model-b"}]
        assert value["modelCount"] == 2 and value["tested"] == "models"
    else:
        assert value["model"] == "chosen" and value["generation_ok"] is True
        body = json.loads(seen[0].content)
        # K6: same request shape as real generation (streaming, structured prompt, no max_tokens).
        assert "max_tokens" not in body and body["stream"] is True
        assert '{"ok":true}' in body["messages"][0]["content"]
    assert len(seen) == 1 and value["reachable"] is True
    assert snapshot(runtime) == before
    assert SECRET not in response.text + caplog.text + repr(app.state.runtime_log_buffer.tail(1000))
    assert all(SECRET not in repr(record.__dict__) for record in caplog.records)
    logging.getLogger("httpx").info("ordinary unrelated request")
    assert "ordinary unrelated request" in caplog.text


@pytest.mark.parametrize("upstream,status,code", [
    (401, 502, "UPSTREAM_UNAUTHORIZED"), (403, 502, "UPSTREAM_UNAUTHORIZED"),
    (404, 502, "UPSTREAM_NOT_FOUND"), (429, 502, "UPSTREAM_RATE_LIMITED"),
    (503, 502, "UPSTREAM_SERVER_ERROR"), (302, 502, "UPSTREAM_INVALID_RESPONSE"),
    ("timeout", 504, "UPSTREAM_TIMEOUT"), ("network", 502, "UPSTREAM_UNREACHABLE"),
    ("oversize", 502, "UPSTREAM_INVALID_RESPONSE"), ("malicious", 502, "UPSTREAM_INVALID_RESPONSE"),
    ("long-model", 502, "UPSTREAM_INVALID_RESPONSE"), ("control", 502, "UPSTREAM_INVALID_RESPONSE"),
    ("invalid", 502, "UPSTREAM_INVALID_RESPONSE"), ("nested", 502, "UPSTREAM_INVALID_RESPONSE"),
    ("surrogate", 502, "UPSTREAM_INVALID_RESPONSE"),
])
def test_unsaved_failure_no_secret_or_storage_changes(setup, caplog, upstream, status, code):
    runtime, app, client = setup
    before = snapshot(runtime)
    requests = []

    def respond(request):
        requests.append(request)
        if upstream == "timeout":
            raise httpx.ReadTimeout(SECRET)
        if upstream == "network":
            raise httpx.ConnectError(SECRET)
        if isinstance(upstream, int):
            return httpx.Response(upstream, text=SECRET, headers={"Location": "https://other.invalid/"})
        if upstream == "oversize":
            return httpx.Response(200, content=b"x" * 1_048_577)
        if upstream == "nested":
            return httpx.Response(200, content=b"[" * 2000 + b"]" * 2000)
        if upstream == "invalid":
            return httpx.Response(200, content=SECRET)
        if upstream == "surrogate":
            return httpx.Response(200, content=b'{"data":[{"id":"\\ud800"}]}')
        return httpx.Response(200, json={"data": [{"id": {
            "malicious": "model-" + SECRET, "long-model": "a" * 257, "control": "model\ninvalid"}[upstream]}]})

    app.state.provider_test_transport = httpx.MockTransport(respond)
    response = client.post("/api/v1/settings/providers/test", json=input_config())
    assert response.status_code == status and response.json()["error"]["code"] == code
    assert len(requests) == 1 and snapshot(runtime) == before
    assert SECRET not in response.text + caplog.text + repr(app.state.runtime_log_buffer.tail(1000))


def test_unsaved_saved_key_reuse_requires_exact_endpoint_and_preserves_active_binding(setup):
    runtime, app, client = setup
    saved = {"id": "saved", "name": "saved", "type": "openai", "endpoint": "https://models.invalid/v1",
             "apiKey": SECRET, "selected_model": "chosen"}
    assert client.post("/api/v1/settings/providers", json=saved).status_code == 201
    app.state.desktop.update_settings({"active_provider_id": "saved"})
    before = snapshot(runtime)
    seen = []
    app.state.provider_test_transport = httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(200, json={"data": []}))
    payload = input_config(provider_id="saved")
    payload.pop("apiKey")
    assert client.post("/api/v1/settings/providers/test", json=payload).status_code == 200
    assert seen[0].headers["Authorization"] == "Bearer " + SECRET
    for endpoint in ("https://other.invalid/v1", "https://models.invalid/v1/"):
        response = client.post("/api/v1/settings/providers/test", json={**payload, "endpoint": endpoint})
        assert response.status_code == 422 and response.json()["error"]["code"] == "API_KEY_REQUIRED"
    for patch, code in (({"provider_id": "missing"}, "PROVIDER_NOT_FOUND"),
                        ({"provider_id": None}, "API_KEY_REQUIRED")):
        response = client.post("/api/v1/settings/providers/test", json={**payload, **patch})
        assert response.json()["error"]["code"] == code
    assert len(seen) == 1 and snapshot(runtime) == before


def test_unsaved_input_validation_is_safe_without_network(setup):
    runtime, app, client = setup
    before = snapshot(runtime)
    def fail(_request):
        raise AssertionError("invalid input reached network")
    app.state.provider_test_transport = httpx.MockTransport(fail)
    for patch in ({"apiKey": SECRET + "\ninvalid"}, {"apiKey": "非ASCII"}, {"apiKey": SECRET + "\x00"},
                  {"apiKey": None}, {"type": "invalid"}, {"mode": "invalid"}, {"extra": SECRET},
                  {"endpoint": "https://host.invalid/" + SECRET}, {"selected_model": SECRET},
                  {"mode": "generation", "selected_model": None}):
        response = client.post("/api/v1/settings/providers/test", json=input_config(**patch))
        assert response.status_code == 422, response.text
        assert SECRET not in response.text
    assert snapshot(runtime) == before


def test_unsaved_cancel_releases_logging_context_without_recording(setup):
    runtime, _app, _client = setup
    before = snapshot(runtime)
    async def scenario():
        entered = asyncio.Event()
        reset_in_probe_task = []
        async def respond(_request):
            entered.set()
            await asyncio.Event().wait()
        async def cancelled_probe():
            try:
                await settings.probe_configuration("https://models.invalid/v1", SECRET, None,
                                                   "models", httpx.MockTransport(respond), 20)
            except asyncio.CancelledError:
                reset_in_probe_task.append(settings._probe_http_logging.get())
                raise
        task = asyncio.create_task(cancelled_probe())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reset_in_probe_task == [False]
    asyncio.run(scenario())
    assert snapshot(runtime) == before


def write_orphan(runtime, role_id, *, files=None):
    root = runtime.data_dir / "roles" / role_id
    for name, content in (files or {"persona/prompt.txt": "留下的草稿".encode()}).items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root


def test_startup_discovers_orphan_explicit_recover_stays_draft(setup):
    runtime, app, client = setup
    root = write_orphan(runtime, "orphan")
    registry = app.state.role_registry
    assert registry.get_role("orphan") is None  # ordinary GET must not scan.
    result = client.get("/api/v1/roles/validate-id", params={"role_id": "orphan"}).json()["data"]
    assert not result["valid"] and result["reason_code"] == "ROLE_RECOVERY_REQUIRED"
    before_contexts = registry.list_contexts()
    # Exercise the actual lifespan hook, not a scan hidden inside registry reads.
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}) as restarted:
        value = restarted.get("/api/v1/roles/orphan").json()["data"]
        assert value["status"] == "blocked" and value["recovery_required"] is True
        assert value["assets"] == {"avatar": None, "illustration": None}
        assert restarted.post("/api/v1/roles/orphan/activate").status_code == 422
        response = restarted.post("/api/v1/roles/orphan/recover")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "draft"
        assert response.json()["data"]["recovery_required"] is False
        assert restarted.get("/api/v1/roles/orphan/persona").json()["data"]["text"] == "留下的草稿"
        assert restarted.post("/api/v1/roles/orphan/finalize").status_code == 422
        assert restarted.post("/api/v1/roles/orphan/activate").status_code == 409
        assert restarted.post("/api/v1/roles/orphan/recover").status_code == 409
    assert registry.list_contexts() == before_contexts
    response = client.delete("/api/v1/roles/orphan")
    assert response.status_code == 200 and response.json()["data"]["role_id_reserved"] is False
    assert not root.exists() and registry.get_role("orphan") is None


def test_orphan_delete_and_unknown_file_protection(setup):
    runtime, app, client = setup
    safe = write_orphan(runtime, "safe")
    unsafe = write_orphan(runtime, "unsafe", files={"keep-private.bin": b"keep"})
    app.state.role_registry.discover_orphans()
    assert client.delete("/api/v1/roles/safe").status_code == 200 and not safe.exists()
    for method, url in ((client.post, "/api/v1/roles/unsafe/recover"), (client.delete, "/api/v1/roles/unsafe")):
        response = method(url)
        assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_RECOVERY_UNSAFE"
        assert (unsafe / "keep-private.bin").read_bytes() == b"keep"


def test_orphan_links_and_junctions_never_follow_or_delete_external_data(setup):
    runtime, app, client = setup
    external = runtime.data_dir / "external"
    external.mkdir()
    sentinel = external / "sentinel.txt"
    sentinel.write_bytes(b"unchanged")
    roles_root = runtime.data_dir / "roles"
    roles_root.mkdir(exist_ok=True)
    direct = roles_root / "external-link"
    nested = write_orphan(runtime, "nested") / "assets"
    if os.name == "nt":
        for link in (direct, nested):
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(external)],
                                    capture_output=True, check=False)
            assert result.returncode == 0, result.stderr
    else:
        direct.symlink_to(external, target_is_directory=True)
        nested.symlink_to(external, target_is_directory=True)
    try:
        app.state.role_registry.discover_orphans()
        with runtime.store.transaction() as tx:
            assert app.state.role_registry._read(tx, "external-link") is None
        for method, url in ((client.post, "/api/v1/roles/nested/recover"), (client.delete, "/api/v1/roles/nested")):
            response = method(url)
            assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_RECOVERY_UNSAFE"
        assert sentinel.read_bytes() == b"unchanged"
    finally:
        for link in (direct, nested):
            if os.name == "nt":
                os.rmdir(link)
            else:
                link.unlink()


def test_failed_cleanup_preserves_journal_and_blocks_overwrite_until_retry(setup, monkeypatch):
    runtime, app, client = setup
    registry = app.state.role_registry
    registry.create_draft({"role_id": "cleanup", "name": "cleanup"})
    journal = runtime.data_dir / ".role-file-operation.json"
    original = shutil.rmtree
    def locked(path, *args, **kwargs):
        if Path(path).name.startswith(".role-delete-"):
            raise PermissionError("locked")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(shutil, "rmtree", locked)
    response = client.delete("/api/v1/roles/cleanup")
    assert response.status_code == 503 and response.json()["error"]["code"] == "ROLE_FILE_RECOVERY_REQUIRED"
    evidence = journal.read_bytes()
    with pytest.raises(HTTPException):
        registry.create_draft({"role_id": "later", "name": "later"})
    assert journal.read_bytes() == evidence
    monkeypatch.setattr(shutil, "rmtree", original)
    reopened = RoleRegistryStore(runtime)
    reopened.ensure_migrated()
    assert not journal.exists() and reopened.get_role("cleanup") is None
    assert not list((runtime.data_dir / "roles").glob(".role-delete-*"))


def test_failed_rollback_cleanup_is_retryable_with_original_file_evidence(setup, monkeypatch):
    runtime, app, _client = setup
    registry = app.state.role_registry
    registry.create_draft({"role_id": "rollback", "name": "before"})
    before = registry.package_files("rollback")
    save, remove = registry._save, shutil.rmtree
    def fail_save(*_args):
        raise OSError("database write failed")
    def locked(path, *args, **kwargs):
        if Path(path) == runtime.data_dir / "roles/rollback":
            raise PermissionError("replacement still locked")
        return remove(path, *args, **kwargs)
    monkeypatch.setattr(registry, "_save", fail_save)
    monkeypatch.setattr(shutil, "rmtree", locked)
    with pytest.raises(HTTPException) as error:
        registry.patch_metadata("rollback", {"name": "after"})
    assert error.value.detail["code"] == "ROLE_FILE_RECOVERY_REQUIRED"
    journal = runtime.data_dir / ".role-file-operation.json"
    assert journal.exists()
    backups = list((runtime.data_dir / "roles").glob(".role-backup-*"))
    assert len(backups) == 1 and (backups[0] / "manifest.json").read_bytes() == before["manifest.json"]
    monkeypatch.setattr(registry, "_save", save)
    monkeypatch.setattr(shutil, "rmtree", remove)
    reopened = RoleRegistryStore(runtime)
    reopened.ensure_migrated()
    assert reopened.require_role("rollback")["name"] == "before"
    assert reopened.package_files("rollback") == before and not journal.exists()


def test_editable_bundled_copy_rolls_back_files_when_database_commit_fails(setup, monkeypatch):
    runtime, app, _client = setup
    registry = app.state.role_registry
    before = registry.package_files("shiroha")
    record_before = registry._require_record("shiroha")
    source = registry.package_path("shiroha")
    transaction, write_journal = runtime.store.transaction, registry._write_file_operation
    armed = False

    def arm(*args, **kwargs):
        nonlocal armed
        write_journal(*args, **kwargs)
        armed = True

    @contextmanager
    def fail_commit():
        nonlocal armed
        with transaction() as tx:
            yield tx
            if armed:
                armed = False
                raise RuntimeError("synthetic editable-copy commit failure")

    monkeypatch.setattr(registry, "_write_file_operation", arm)
    monkeypatch.setattr(runtime.store, "transaction", fail_commit)
    with pytest.raises(RuntimeError, match="synthetic editable-copy commit failure"):
        registry.ensure_editable_package("shiroha")
    assert registry._require_record("shiroha") == record_before
    assert registry.package_path("shiroha") == source and registry.package_files("shiroha") == before
    assert not (runtime.data_dir / "roles/shiroha").exists()
    assert not (runtime.data_dir / ".role-file-operation.json").exists()
    assert not list((runtime.data_dir / "roles").glob(".role-*-*"))
    monkeypatch.setattr(runtime.store, "transaction", transaction)
    destination = registry.ensure_editable_package("shiroha")
    assert destination == runtime.data_dir / "roles/shiroha"
    assert registry._require_record("shiroha")["file_revision"] != record_before.get("file_revision")
    assert registry.package_files("shiroha") == before


def test_registered_damaged_yaml_deletes_but_unknown_files_remain_protected(setup):
    runtime, app, client = setup
    registry = app.state.role_registry
    registry.create_draft({"role_id": "damaged-yaml", "name": "damaged"})
    root = runtime.data_dir / "roles/damaged-yaml"
    (root / "world/places.yaml").write_bytes(b"places: [\n")
    unknown = root / "unknown-private.bin"
    unknown.write_bytes(b"preserve")
    rejected = client.delete("/api/v1/roles/damaged-yaml")
    assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "ROLE_RECOVERY_UNSAFE"
    assert unknown.read_bytes() == b"preserve"
    unknown.unlink()
    deleted = client.delete("/api/v1/roles/damaged-yaml")
    assert deleted.status_code == 200 and deleted.json()["data"]["package_deleted"] is True
    assert not root.exists()


def test_orphan_python_is_never_executed_and_invalid_ids_are_not_registered(setup):
    runtime, app, client = setup
    marker = runtime.data_dir / "must-not-exist.txt"
    source = f"open({str(marker)!r}, 'w').write('unsafe')\n".encode()
    write_orphan(runtime, "python-orphan", files={"__init__.py": source})
    write_orphan(runtime, "UPPERCASE")
    app.state.role_registry.discover_orphans()
    with runtime.store.transaction() as tx:
        assert app.state.role_registry._read(tx, "UPPERCASE") is None
    before = snapshot(runtime)
    response = client.post("/api/v1/roles/python-orphan/recover")
    assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"
    missing = response.json()["error"]["details"]["issues"]
    assert {item["path"] for item in missing} == set(roles.ROLE_FILES) - {"__init__.py"}
    assert all(item["code"] == "PACKAGE_REQUIRED_FILE_MISSING" for item in missing)
    assert snapshot(runtime) == before
    assert (runtime.data_dir / "roles/python-orphan/__init__.py").read_bytes() == source
    assert not marker.exists()
    assert client.post("/api/v1/roles/python-orphan/finalize").status_code == 409
    assert not marker.exists()


def test_multiple_legacy_migrations_restore_every_package_after_failure(setup, monkeypatch):
    from test_role_registry_api import archive, package_files
    runtime, app, _client = setup
    registry = app.state.role_registry
    for role_id in ("migration-a", "migration-b"):
        raw = archive(role_id)
        app.state.desktop.write("role_import", "desktop", {"role_id": role_id, "name": role_id,
            "archive_base64": base64.b64encode(raw).decode(), "sha256": hashlib.sha256(raw).hexdigest(),
            "manifest": json.loads(package_files(role_id)["manifest.json"])}, item_id=role_id, create=True)
    before = snapshot(runtime)
    original = registry._save
    def fail(tx, value):
        if value["role_id"] == "migration-b":
            raise OSError("migration interrupted")
        return original(tx, value)
    monkeypatch.setattr(registry, "_save", fail)
    with pytest.raises(OSError, match="migration interrupted"):
        registry.ensure_migrated()
    assert snapshot(runtime) == before
    assert not any((runtime.data_dir / "roles" / role_id).exists() for role_id in ("migration-a", "migration-b"))
    assert not (runtime.data_dir / ".role-file-operation.json").exists()
    monkeypatch.setattr(registry, "_save", original)
    registry.ensure_migrated()
    assert registry.require_role("migration-a")["status"] == registry.require_role("migration-b")["status"] == "inactive"


def test_real_illustration_survives_edit_export_and_both_import_suffixes(setup):
    runtime, app, client = setup
    original = roles.ROLE_ROOT / "shiroha/assets/illustration.webp"
    assert hashlib.sha256(original.read_bytes()).hexdigest() == "48bed813ea43b5ef7fadfcc110331c825dcb20fa3c33337404209fa6abc6ee7d"
    image = client.get("/api/v1/roles/shiroha/assets/illustration")
    assert image.status_code == 200 and image.content == original.read_bytes()
    document = client.get("/api/v1/roles/shiroha/persona").json()["data"]
    response = client.post("/api/v1/roles/shiroha/persona/update", json={"text": document["text"] + "\n补充设定。", "version": document["version"]})
    assert response.status_code == 200, response.text
    exported = client.get("/api/v1/roles/shiroha/export")
    assert exported.status_code == 200 and exported.headers["content-disposition"].endswith('.sor"')
    with zipfile.ZipFile(io.BytesIO(exported.content)) as zipped:
        png = zipped.read("assets/illustration.png")
    with Image.open(original) as before, Image.open(io.BytesIO(png)) as after:
        assert before.convert("RGBA").tobytes() == after.convert("RGBA").tobytes()
    override = io.BytesIO()
    Image.new("RGBA", (12, 12), "red").save(override, format="PNG")
    upload = client.post("/api/v1/roles/shiroha/assets/upload", data={"type": "illustration"},
                         files={"file": ("override.png", override.getvalue(), "image/png")})
    assert upload.status_code == 201, upload.text
    assert client.get("/api/v1/roles/shiroha/assets/illustration").content == override.getvalue()
    with zipfile.ZipFile(io.BytesIO(client.get("/api/v1/roles/shiroha/export").content)) as overridden:
        with Image.open(io.BytesIO(overridden.read("assets/illustration.png"))) as result:
            assert result.size == (12, 12) and result.convert("RGBA").tobytes() == bytes((255, 0, 0, 255)) * 144
    for extension in ("sor", "stella"):
        response = client.post("/api/v1/roles/import", files={"file": ("portrait." + extension, exported.content, "application/zip")}, params={"on_conflict": "new_role"})
        assert response.status_code == 201, response.text
        role_id = response.json()["data"]["role_id"]
        assert client.get(f"/api/v1/roles/{role_id}/assets/illustration").content == png
    app.state.desktop.write("role_import", "desktop", {"archive_base64": base64.b64encode(exported.content).decode(),
        "sha256": hashlib.sha256(exported.content).hexdigest(), "package_format": "stella"}, item_id="legacy-export", create=True)
    legacy = client.get("/api/v1/roles/imports/legacy-export/export")
    assert legacy.status_code == 200 and legacy.headers["content-disposition"].endswith('.sor"')
    assert legacy.content == exported.content


def test_desktop_disabled_capabilities_do_not_hide_real_failures_or_repeat_audit(monkeypatch):
    from app.sidecar_runtime import DesktopLocalService
    from stella.capabilities import CapabilityStatus
    from stella.service import StellaService
    unavailable = lambda name: CapabilityStatus(name, "unavailable", "broken")
    raw = {"persona": {"primary_user_mapping": unavailable("primary_user_mapping"), "role_package": unavailable("role_package")},
           "proactive": {"poller": unavailable("poller")}, "embedding_provider": {"embedding": unavailable("embedding")},
           "text_provider": {"text_generation": unavailable("text_generation")}}
    monkeypatch.setattr(StellaService, "_capabilities", lambda self: {key: value.copy() for key, value in raw.items()})
    recorded = []
    service = object.__new__(DesktopLocalService)
    service.runtime = SimpleNamespace(config=SimpleNamespace(role_id="test"),
        store=SimpleNamespace(recover_unqueued_extraction_jobs=lambda **_: {}),
        record_diagnostic=lambda *args: recorded.append(args))
    service.logger = logging.getLogger("followup.desktop")
    for _ in range(2):
        service._prepare_local_start()
    assert [item[1] for item in recorded] == ["persona:role_package", "text_provider:text_generation"] * 2
    for group, name in (("persona", "primary_user_mapping"), ("proactive", "poller"), ("embedding_provider", "embedding")):
        result = service._capabilities()[group][name]
        assert result.state == "disabled" and result.reason == "desktop_local_mode"
    assert raw["persona"]["primary_user_mapping"].state == "unavailable"


def test_logging_reload_and_concurrent_probes_keep_context_isolated(caplog):
    caplog.set_level(logging.DEBUG)
    original_factory = logging.getLogRecordFactory()
    original_context = settings._probe_http_logging
    importlib.reload(settings)
    importlib.reload(settings)
    assert logging.getLogRecordFactory() is original_factory
    assert settings._probe_http_logging is original_context
    logging.getLogger("httpx").info("ordinary log after reload")

    async def scenario():
        arrived = 0
        both_started = asyncio.Event()
        ordinary_finished = asyncio.Event()
        keys = (SECRET + "-one", SECRET + "-two")
        async def respond(request):
            nonlocal arrived
            key = request.headers["Authorization"].removeprefix("Bearer ")
            arrived += 1
            if arrived == 2:
                both_started.set()
            await ordinary_finished.wait()
            logging.getLogger("httpcore.http11").debug("headers %s", key)
            return httpx.Response(200, json={"data": [{"id": "safe"}]}, extensions={"reason_phrase": key.encode()})
        async def probe(key):
            result = await settings.probe_configuration("https://models.invalid/v1", key, None,
                                                        "models", httpx.MockTransport(respond), 10)
            assert settings._probe_http_logging.get() is False
            logging.getLogger("httpx").info("completed probe context reset")
            return result
        tasks = [asyncio.create_task(probe(key)) for key in keys]
        await both_started.wait()
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:
            httpx.Response(200, extensions={"reason_phrase": b"ORDINARY_HTTP_VISIBLE"}))) as client:
            await client.get("https://ordinary.invalid/")
        ordinary_finished.set()
        assert all(result["modelCount"] == 1 for result in await asyncio.gather(*tasks))
    asyncio.run(scenario())
    assert SECRET not in caplog.text
    assert "ordinary log after reload" in caplog.text and "ORDINARY_HTTP_VISIBLE" in caplog.text
    assert "completed probe context reset" in caplog.text
    assert all(SECRET not in repr(record.__dict__) for record in caplog.records)


def tree_bytes(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_real_startup_migrates_legacy_collision_to_one_recovery_entry(tmp_path):
    from app.desktop import DesktopStore
    from test_role_registry_api import archive
    runtime = SimpleNamespace(data_dir=tmp_path, config=SimpleNamespace(role_id="shiroha"),
                              store=MemoryStore(tmp_path / "cold.sqlite3", default_role_id="shiroha").open())
    raw = archive("collision")
    try:
        DesktopStore(runtime, encryption_key=CIPHER).write("role_import", "desktop", {
            "role_id": "collision", "archive_base64": base64.b64encode(raw).decode(),
            "sha256": hashlib.sha256(raw).hexdigest()}, item_id="old-import", create=True)
        root = write_orphan(runtime, "collision")
        original = tree_bytes(root)
        first_record = None
        for _ in range(2):
            app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=KEY, desktop_encryption_key=CIPHER)
            with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}) as client:
                record = client.get("/api/v1/roles/collision").json()["data"]
                assert record["status"] == "blocked" and record["recovery_required"] is True
                with runtime.store.transaction() as tx:
                    assert tx.execute("SELECT migration_key FROM role_registry_migrations WHERE migration_key=?",
                                      ("legacy:role_import:old-import",)).fetchone()
                    assert [row[0] for row in tx.execute("SELECT role_id FROM role_registry WHERE role_id LIKE 'collision%'")] == ["collision"]
                if first_record is None:
                    first_record = record
                assert record == first_record and tree_bytes(root) == original
    finally:
        runtime.store.close()


def test_orphan_existing_core_identity_preserves_data_and_requires_confirmed_purge(setup):
    from stella.memory.models import MemoryLayer, MemoryRecord
    runtime, app, client = setup
    for recovered in (False, True):
        role_id = "history-restored" if recovered else "history-pending"
        write_orphan(runtime, role_id)
        runtime.store.register_role_scope(role_id=role_id, scope_id="shared")
        memory_id = role_id + "-memory"
        runtime.store.put(MemoryRecord(memory_id=memory_id, role_id=role_id, scope_id="shared",
                                       content="原有内容保持不变", layer=MemoryLayer.EPISODIC))
        app.state.role_registry.discover_orphans()
        if recovered:
            assert client.post(f"/api/v1/roles/{role_id}/recover").status_code == 200
        denied = client.delete(f"/api/v1/roles/{role_id}", params={"data_policy": "purge"})
        assert denied.status_code == 422 and denied.json()["error"]["code"] == "ROLE_DATA_PURGE_CONFIRMATION_REQUIRED"
        preserved = client.delete(f"/api/v1/roles/{role_id}")
        assert preserved.status_code == 200, preserved.text
        assert preserved.json()["data"]["data_retained"] is True
        assert preserved.json()["data"]["role_id_reserved"] is True
        assert runtime.store.role_scope_is_bound(role_id=role_id, scope_id="shared")
        assert runtime.store.get(memory_id).content == "原有内容保持不变"
        record = app.state.role_registry.require_role(role_id)
        assert record["status"] == "retained" and record["recovery_required"] is False
        assert client.get("/api/v1/memory", params={"role_id": role_id, "scope_id": "shared"}).status_code == 409
        denied_create = client.post("/api/v1/roles", json={"role_id": role_id, "name": "不能复用"})
        assert denied_create.status_code == 409 and denied_create.json()["error"]["code"] == "ROLE_ID_RESERVED"
        purged = client.delete(f"/api/v1/roles/{role_id}", params={"data_policy": "purge", "confirm_role_id": role_id})
        assert purged.status_code == 200 and purged.json()["data"]["data_purged"] is True
        assert not runtime.store.role_exists(role_id) and not runtime.store.role_scope_is_bound(role_id=role_id, scope_id="shared")
        assert runtime.store.get(memory_id) is None and app.state.role_registry.get_role(role_id) is None


def test_failed_journal_write_cleans_only_unregistered_stages(setup, monkeypatch):
    runtime, app, _client = setup
    registry = app.state.role_registry
    write_journal, replace, remove = registry._write_file_operation, os.replace, shutil.rmtree
    before = snapshot(runtime)
    for point in ("before_write", "replace", "after_durable", "cleanup_failure"):
        role_id = "stage-" + point.replace("_", "-")
        with monkeypatch.context() as patch:
            def fail_write(*args, **kwargs):
                if point == "after_durable":
                    write_journal(*args, **kwargs)
                raise OSError("journal write failed")
            def fail_replace(source, destination):
                if Path(destination).name == ".role-file-operation.json":
                    raise OSError("journal replace failed")
                return replace(source, destination)
            def fail_cleanup(path, *args, **kwargs):
                if Path(path).name.startswith(".role-stage-"):
                    raise PermissionError("unregistered stage is locked")
                return remove(path, *args, **kwargs)
            if point == "replace":
                patch.setattr(os, "replace", fail_replace)
            else:
                patch.setattr(registry, "_write_file_operation", fail_write)
            if point == "cleanup_failure":
                patch.setattr(shutil, "rmtree", fail_cleanup)
            with pytest.raises(OSError, match="locked" if point == "cleanup_failure" else "journal"):
                registry.create_draft({"role_id": role_id, "name": role_id})
            assert not (runtime.data_dir / "roles" / role_id).exists()
            assert not (runtime.data_dir / ".role-file-operation.json").exists()
        stages = list((runtime.data_dir / "roles").glob(".role-stage-*"))
        if point == "cleanup_failure":
            assert len(stages) == 1  # Explicit error, never pretend cleanup succeeded.
            remove(stages[0])
        else:
            assert not stages
        assert snapshot(runtime) == before


def test_malformed_persistent_journal_is_retained_with_stable_error(setup):
    runtime, _app, _client = setup
    journal = runtime.data_dir / ".role-file-operation.json"
    samples = [[], None, {"version": 2, "operations": None}, {"version": 2, "operations": {}},
               {"version": 2, "operations": [None]}, {"version": 2, "operations": [{"role_id": "bad", "changes": "bad"}]},
               {"role_id": "missing-records", "changes": [{"destination": str(runtime.data_dir / "roles/missing-records"),
                    "backup": str(runtime.data_dir / ("roles/.role-backup-" + "b" * 32)), "had_original": False}]}]
    before = snapshot(runtime)
    for sample in samples:
        journal.write_text(json.dumps(sample), encoding="utf-8")
        evidence = journal.read_bytes()
        with pytest.raises(HTTPException) as error:
            RoleRegistryStore(runtime).ensure_migrated()
        assert error.value.status_code == 503 and error.value.detail["code"] == "ROLE_FILE_RECOVERY_REQUIRED"
        assert journal.read_bytes() == evidence and snapshot(runtime) == before
        journal.unlink()


def test_recovery_missing_directory_or_invalid_metadata_preserves_evidence(setup):
    from test_role_registry_api import package_files
    runtime, app, client = setup
    root = write_orphan(runtime, "moved")
    app.state.role_registry.discover_orphans()
    moved = runtime.data_dir / "moved-away"
    root.rename(moved)
    before = snapshot(runtime)
    evidence = tree_bytes(moved)
    response = client.post("/api/v1/roles/moved/recover")
    assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"
    assert snapshot(runtime) == before and tree_bytes(moved) == evidence
    for field, value in (("name", "sensitive-name" * 10000), ("author", "a" * 201),
                         ("description", "d" * 10001), ("name", None), ("version", "v" * 4001)):
        role_id = "metadata-" + field
        root = runtime.data_dir / "roles" / role_id
        files = package_files(role_id)
        manifest = json.loads(files["manifest.json"])
        manifest[field] = value
        files["manifest.json"] = json.dumps(manifest).encode()
        write_orphan(runtime, role_id, files=files)
        app.state.role_registry.discover_orphans()
        before, evidence = snapshot(runtime), tree_bytes(root)
        response = client.post(f"/api/v1/roles/{role_id}/recover")
        assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"
        assert "sensitive-name" not in response.text
        assert snapshot(runtime) == before and tree_bytes(root) == evidence


def test_same_metadata_rewrite_commit_failure_restores_original_serialization(setup, monkeypatch):
    runtime, app, _client = setup
    registry = app.state.role_registry
    registry.create_draft({"role_id": "same-meta", "name": "same"})
    root = runtime.data_dir / "roles/same-meta"
    manifest = root / "manifest.json"
    manifest.write_bytes(json.dumps(json.loads(manifest.read_bytes()), separators=(",", ":")).encode() + b"\n")
    before, record = tree_bytes(root), registry._require_record("same-meta")
    transaction, journal = runtime.store.transaction, registry._write_file_operation
    armed = False
    def arm(*args, **kwargs):
        nonlocal armed
        journal(*args, **kwargs)
        armed = True
    @contextmanager
    def fail_commit():
        nonlocal armed
        with transaction() as tx:
            yield tx
            if armed:
                armed = False
                assert manifest.read_bytes() != before["manifest.json"]
                raise RuntimeError("same metadata commit failed")
    monkeypatch.setattr(registry, "_write_file_operation", arm)
    monkeypatch.setattr(runtime.store, "transaction", fail_commit)
    with pytest.raises(RuntimeError, match="same metadata commit failed"):
        registry.patch_metadata("same-meta", {"name": "same"})
    assert tree_bytes(root) == before and registry._require_record("same-meta") == record
    assert not (runtime.data_dir / ".role-file-operation.json").exists()


def test_import_cannot_replace_pending_or_recovered_orphan_unknown_files(setup):
    from test_role_registry_api import archive
    runtime, app, client = setup
    for recovered in (False, True):
        role_id = "import-recovered" if recovered else "import-pending"
        root = write_orphan(runtime, role_id)
        app.state.role_registry.discover_orphans()
        if recovered:
            assert client.post(f"/api/v1/roles/{role_id}/recover").status_code == 200
            (root / "unknown-private.bin").write_bytes(b"private bytes")
        before, files = snapshot(runtime), tree_bytes(root)
        response = client.post("/api/v1/roles/import", content=archive(role_id, "2.0.0"),
                               headers={"Content-Type": "application/zip"}, params={"on_conflict": "new_version"})
        assert response.status_code == (422 if recovered else 409)
        assert response.json()["error"]["code"] == ("ROLE_RECOVERY_UNSAFE" if recovered else "ROLE_RECOVERY_REQUIRED")
        assert snapshot(runtime) == before and tree_bytes(root) == files


@pytest.mark.parametrize("committed", [False, True])
def test_persistent_v1_file_journal_reopens_with_original_commit_semantics(setup, committed):
    runtime, app, _client = setup
    registry = app.state.role_registry
    registry.create_draft({"role_id": "v1-role", "name": "before"})
    root = runtime.data_dir / "roles/v1-role"
    original = tree_bytes(root)
    before = registry._require_record("v1-role")
    expected = {**before, "name": "after", "file_revision": "v1-fixed-revision"}
    backup = root.parent / (".role-backup-" + "a" * 32)
    root.rename(backup)
    root.mkdir()
    (root / "manifest.json").write_bytes(b"replacement files")
    stage = root.parent / ".role-stage-v1-fixture"
    stage.mkdir()
    (stage / "manifest.json").write_bytes(b"staged")
    if committed:
        with runtime.store.transaction() as tx:
            registry._save(tx, expected)
    journal = runtime.data_dir / ".role-file-operation.json"
    # Literal v1 fixture: do not use the v2 writer to manufacture compatibility.
    journal.write_text(json.dumps({"role_id": "v1-role", "before_record": before, "expected_record": expected,
        "changes": [{"destination": str(root), "backup": str(backup), "had_original": True}],
        "cleanup": [str(stage)]}), encoding="utf-8")
    reopened = RoleRegistryStore(runtime)
    reopened.ensure_migrated()
    assert not journal.exists() and not backup.exists() and not stage.exists()
    assert reopened._require_record("v1-role") == (expected if committed else before)
    assert tree_bytes(root) == ({"manifest.json": b"replacement files"} if committed else original)


def test_unsaved_generation_test_uses_the_generation_timeout(setup):
    """The unsaved-form test shares the rule: generation 30 s budget, models 8 s (scaled here)."""
    import asyncio

    _runtime, app, client = setup
    app.state.provider_test_timeout_seconds = 0.05
    app.state.provider_generation_timeout_seconds = 0.6

    async def respond(request):
        await asyncio.sleep(0.2)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "chosen"}]})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "{\"ok\":true}"}}]})

    app.state.provider_test_transport = httpx.MockTransport(respond)
    generated = client.post("/api/v1/settings/providers/test", json=input_config(mode="generation", selected_model="chosen"))
    assert generated.status_code == 200, generated.text
    assert generated.json()["data"]["generation_ok"] is True
    listed = client.post("/api/v1/settings/providers/test", json=input_config(mode="models", selected_model="chosen"))
    assert (listed.status_code, listed.json()["error"]["code"]) == (504, "UPSTREAM_TIMEOUT")
