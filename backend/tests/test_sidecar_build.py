from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

PATH = Path(__file__).resolve().parents[1] / "packaging" / "build_sidecar.py"
spec = importlib.util.spec_from_file_location("sidecar_build", PATH)
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def test_build_requires_windows_x64(monkeypatch):
    monkeypatch.setattr(build.sys, "platform", "linux")
    with pytest.raises(build.BuildError, match="PLATFORM_UNSUPPORTED"):
        build.validate_platform()


def test_build_rejects_wrong_revision_before_resources(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "git", lambda *args: "0" * 40)
    with pytest.raises(build.BuildError, match="CORE_REVISION_MISMATCH"):
        build.validate_core(tmp_path)


def test_build_rejects_dirty_core_and_missing_resources(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "git", lambda root, *args: build.EXPECTED_CORE_REVISION if args[0] == "rev-parse" else " M stella/runtime.py")
    with pytest.raises(build.BuildError, match="CORE_SOURCE_DIRTY"):
        build.validate_core(tmp_path)
    monkeypatch.setattr(build, "git", lambda root, *args: build.EXPECTED_CORE_REVISION if args[0] == "rev-parse" else "")
    with pytest.raises(build.BuildError, match="RESOURCE_MISSING"):
        build.validate_core(tmp_path)


def test_build_plan_has_console_target_triple_and_whitelisted_resources(tmp_path, monkeypatch):
    for name in build.REQUIRED_RESOURCES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(build, "git", lambda root, *args: "\n".join((*build.REQUIRED_RESOURCES, "stella/roles/secret.env")))
    command = build.build_command(tmp_path, tmp_path / "out", tmp_path / "work")
    assert "--console" in command and "--onefile" in command
    assert "--windowed" not in command
    assert "stella-backend-x86_64-pc-windows-msvc" in command
    # Core resources plus the two bridge license files; no moments assets.
    assert command.count("--add-data") == len(build.REQUIRED_RESOURCES) + 2
    assert not any("wechatauto/assets" in part for part in command)
    assert command[command.index(str(build.BRIDGE_ROOT)) - 1] == "--paths"
    assert {command[i + 1] for i, part in enumerate(command) if part == "--exclude-module"} == set(
        build.BRIDGE_EXCLUDED_MODULES)
    assert not any("secret.env" in part for part in command)
    assert build.BUILD_PINS["pyinstaller"] == "6.16.0"
    assert build.BUILD_PINS["pypdf"] == "5.9.0"


def test_failed_pyinstaller_cannot_report_success(tmp_path, monkeypatch, capsys):
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "requirements.txt").write_text("", encoding="utf-8")
    core = tmp_path / "core"
    core.mkdir()
    monkeypatch.setattr(build, "BACKEND", backend)
    monkeypatch.setattr(build, "validate_platform", lambda: None)
    monkeypatch.setattr(build, "validate_core", lambda path, flavor="personal": (core, build.EXPECTED_CORE_REVISION))
    bridge_calls = {"validate": 0, "smoke": 0, "frozen": 0}

    def validate_bridge():
        bridge_calls["validate"] += 1
        return {"channel_bridge": "wechatauto", "wechatauto_dependencies": [],
                "wechatauto_source_sha256": "changed" if bridge_calls.get("change") and bridge_calls["validate"] > 1 else "a"}
    monkeypatch.setattr(build, "validate_bridge", validate_bridge)
    monkeypatch.setattr(build, "verify_wheelhouse", lambda wheelhouse, deps: [])
    monkeypatch.setattr(build, "bridge_import_smoke", lambda environment: bridge_calls.update(smoke=bridge_calls["smoke"] + 1))
    monkeypatch.setattr(build, "frozen_bridge_contents", lambda binary: bridge_calls.update(frozen=bridge_calls["frozen"] + 1))
    monkeypatch.setattr(build, "validate_dependencies", lambda: build.BUILD_PINS)
    monkeypatch.setattr(build, "api_snapshot", lambda: {"api_revision": "1" * 40})
    monkeypatch.setattr(build, "resource_files", lambda path, flavor="personal": [])
    responses = iter([SimpleNamespace(stdout=str(core / "stella/__init__.py"), returncode=0),
                      SimpleNamespace(returncode=2)])
    monkeypatch.setattr(build.subprocess, "run", lambda *args, **kwargs: next(responses))
    with pytest.raises(build.BuildError, match="BUILD_FAILED"):
        build.build(core, tmp_path / "dist")
    assert not (tmp_path / "dist/manifest.json").exists()
    assert '"status": "built"' not in capsys.readouterr().out


def test_complete_build_constraints_cover_exact_installed_versions(monkeypatch):
    pins = build.read_pins(PATH.parent / "constraints-win-x64.txt")
    assert len(pins) == 48  # K58: + imageio-ffmpeg (D28 §7, Q32 = A)
    assert all(pins[name] == version for name, version in build.BUILD_PINS.items())
    direct = build.read_pins(PATH.parents[1] / "requirements.txt")
    assert all(pins[name] == version for name, version in direct.items())
    monkeypatch.setattr(build, "installed_versions", lambda: pins.copy())
    assert build.validate_dependencies() == pins
    monkeypatch.setattr(build, "installed_versions", lambda: {**pins, "anyio": "different"})
    with pytest.raises(build.BuildError, match="BUILD_DEPENDENCY_MISMATCH"):
        build.validate_dependencies()
    monkeypatch.setattr(build, "installed_versions", lambda: {**pins, "unexpected-package": "1.0"})
    with pytest.raises(build.BuildError, match="BUILD_DEPENDENCY_MISMATCH"):
        build.validate_dependencies()


@pytest.mark.parametrize("mutation", ["source", "revision", None])
def test_build_snapshots_api_inputs_before_pyinstaller(tmp_path, monkeypatch, mutation):
    backend, core = tmp_path / "backend", tmp_path / "core"
    (backend / "app").mkdir(parents=True)
    (backend / "packaging").mkdir()
    core.mkdir()
    module = backend / "app/main.py"
    module.write_text("original = True\n", encoding="utf-8")
    (backend / "requirements.txt").write_text("", encoding="utf-8")
    for root in (backend, core):
        (root / "pyproject.toml").write_text('[project]\nversion="0.1.0"\n', encoding="utf-8")
    revision = ["1" * 40]
    actual_dependencies = {"anyio": "4.16.0"}
    monkeypatch.setattr(build, "BACKEND", backend)
    monkeypatch.setattr(build, "validate_platform", lambda: None)
    monkeypatch.setattr(build, "validate_core", lambda path, flavor="personal": (core, build.EXPECTED_CORE_REVISION))
    bridge_calls = {"validate": 0, "smoke": 0, "frozen": 0}

    def validate_bridge():
        bridge_calls["validate"] += 1
        return {"channel_bridge": "wechatauto", "wechatauto_dependencies": [],
                "wechatauto_source_sha256": "changed" if bridge_calls.get("change") and bridge_calls["validate"] > 1 else "a"}
    monkeypatch.setattr(build, "validate_bridge", validate_bridge)
    monkeypatch.setattr(build, "verify_wheelhouse", lambda wheelhouse, deps: [])
    monkeypatch.setattr(build, "bridge_import_smoke", lambda environment: bridge_calls.update(smoke=bridge_calls["smoke"] + 1))
    monkeypatch.setattr(build, "frozen_bridge_contents", lambda binary: bridge_calls.update(frozen=bridge_calls["frozen"] + 1))
    monkeypatch.setattr(build, "validate_dependencies", lambda: actual_dependencies.copy())
    monkeypatch.setattr(build, "resource_files", lambda path, flavor="personal": [])
    monkeypatch.setattr(build.ffmpeg_bin, "extract", lambda wheelhouse, output: {"binary": "ffmpeg-fake.exe"})
    monkeypatch.setattr(build, "git", lambda root, *args: revision[0] if args[0] == "rev-parse" else " M backend/app/main.py")
    before = build.api_snapshot()
    def subprocess_run(command, **kwargs):
        if "-c" in command:
            return SimpleNamespace(stdout=str(core / "stella/__init__.py"), returncode=0)
        output = Path(command[command.index("--distpath") + 1])
        output.mkdir(parents=True)
        (output / (build.BINARY_NAME + ".exe")).write_bytes(b"x" * 1_000_001)
        if mutation == "source":
            module.write_text("original = False\n", encoding="utf-8")
        elif mutation == "revision":
            revision[0] = "2" * 40
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(build.subprocess, "run", subprocess_run)
    if mutation:
        with pytest.raises(build.BuildError, match="API_SOURCE_CHANGED"):
            build.build(core, tmp_path / "dist")
        assert not (tmp_path / "dist/manifest.json").exists()
    else:
        metadata = build.build(core, tmp_path / "dist")
        assert {key: metadata[key] for key in before} == before
        assert metadata["dependencies"] == actual_dependencies
        assert metadata["channel_bridge"] == "wechatauto" and metadata["wechatauto_wheels_verified"] == []
        assert metadata["ffmpeg"] == {"binary": "ffmpeg-fake.exe"}       # K58: beside the sidecar, not inside
        assert bridge_calls == {"validate": 2, "smoke": 1, "frozen": 1}
        bridge_calls.update(change=True, validate=0)
        with pytest.raises(build.BuildError, match="BRIDGE_SOURCE_CHANGED"):
            build.build(core, tmp_path / "dist2")


def test_bridge_lock_and_manifest_fields(monkeypatch):
    monkeypatch.setattr(build, "git", lambda root, *args: "")
    fields = build.validate_bridge()
    assert fields["channel_bridge"] == "wechatauto"
    assert fields["wechatauto_source_revision"] == "eb502a43d9b2362d30434220b188274619ce7880"
    assert fields["wechatauto_version"] == "1.2.7.0"
    assert len(fields["wechatauto_source_sha256"]) == 64
    assert fields["license_files"] == ["Apache-2.0.txt", "NOTICE.wechatauto"]
    names = {item["name"] for item in fields["wechatauto_dependencies"]}
    assert names == set(build.BRIDGE_DEPENDENCIES) and {"pywin32", "uiautomation", "cryptography"} <= names
    assert all(len(item["sha256"]) == 64 for item in fields["wechatauto_dependencies"])
    assert not names & {"opencv-python", "pyautogui", "imageio-ffmpeg", "pypinyin"}


def test_bridge_build_fails_on_dirty_vendor_or_unhashed_dependency(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "git", lambda root, *args: "?? backend/vendor/wechatauto/extra.py")
    with pytest.raises(build.BuildError, match="BRIDGE_SOURCE_DIRTY"):
        build.validate_bridge()
    monkeypatch.setattr(build, "git", lambda root, *args: "")
    monkeypatch.setattr(build, "read_hashes", lambda path: {})
    with pytest.raises(build.BuildError, match="BRIDGE_DEPENDENCY_UNLOCKED"):
        build.validate_bridge()
    malformed = tmp_path / "pins.txt"
    malformed.write_text("numpy==2.5.4 --hash=sha256:nothex\n", encoding="utf-8")
    with pytest.raises(build.BuildError, match="BUILD_DEPENDENCY_MISMATCH"):
        build.read_pins(malformed)


def test_wheelhouse_hashes_are_checked_before_building(tmp_path):
    payload = tmp_path / "numpy-2.5.4-cp312-cp312-win_amd64.whl"
    payload.write_bytes(b"wheel")
    good = {"name": "numpy", "version": "2.5.4", "sha256": build.sha256(payload)}
    assert build.verify_wheelhouse(tmp_path, [good]) == [
        {"name": "numpy", "file": payload.name, "sha256": good["sha256"]}]
    with pytest.raises(build.BuildError, match="BRIDGE_WHEEL_HASH_MISMATCH"):
        build.verify_wheelhouse(tmp_path, [{**good, "sha256": "0" * 64}])
    with pytest.raises(build.BuildError, match="BRIDGE_WHEEL_MISSING"):
        build.verify_wheelhouse(tmp_path, [{**good, "name": "psutil"}])
    with pytest.raises(build.BuildError, match="BRIDGE_WHEEL_MISSING"):
        build.verify_wheelhouse(None, [good])
