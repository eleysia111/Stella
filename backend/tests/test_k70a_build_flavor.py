"""K70a（N13 §1）：个人版 / 发布版两种构建；发布版不带任何角色目录。"""
from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path
import sys
import types

import pytest

import stella

PATH = Path(__file__).resolve().parents[1] / "packaging" / "build_sidecar.py"
spec = importlib.util.spec_from_file_location("sidecar_build_k70a", PATH)
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

CORE = Path(stella.__file__).resolve().parents[1]


def _pre_k70_resources(root):
    """K70 之前 resource_files 的结果：所有跟踪的角色源码与数据和严格校验器。"""
    names = build.git(root, "ls-files", "stella/roles", "tools/check_role_world.py").splitlines()
    return [name for name in names if Path(name).suffix in {".py", ".yaml", ".png", ".webp"}]


def _listed(root, flavor):
    return [p.relative_to(root).as_posix() for p, _ in build.resource_files(root, flavor)]


def test_personal_resources_are_unchanged():
    assert _listed(CORE, "personal") == _pre_k70_resources(CORE)
    assert _listed(CORE, "personal") == [p.relative_to(CORE).as_posix() for p, _ in build.resource_files(CORE)]


def test_release_resources_carry_no_role_directory():
    listed = _listed(CORE, "release")
    assert set(build.RELEASE_REQUIRED_RESOURCES) <= set(listed)
    assert not [name for name in listed if name.startswith("stella/roles/shiroha/")]
    assert not [name for name in listed if build.ROLE_DIRECTORY.match(name)]
    assert "shiroha" in build.role_packages(CORE)


def test_release_self_check_names_the_first_leaked_file():
    with pytest.raises(build.BuildError, match="RELEASE_ROLE_LEAKED:stella/roles/shiroha/world/world.yaml"):
        build.check_release_resources({"stella/roles/__init__.py", "stella/roles/shiroha/world/world.yaml"})


def test_release_validate_core_does_not_require_role_files(tmp_path, monkeypatch):
    for name in build.RELEASE_REQUIRED_RESOURCES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x", encoding="utf-8")
    monkeypatch.setattr(build, "git", lambda root, *args: build.EXPECTED_CORE_REVISION if args[0] == "rev-parse" else "")
    assert build.validate_core(tmp_path, "release")[1] == build.EXPECTED_CORE_REVISION
    with pytest.raises(build.BuildError, match="RESOURCE_MISSING"):
        build.validate_core(tmp_path, "personal")


def test_build_command_flavors(tmp_path):
    personal = build.build_command(CORE, tmp_path / "out", tmp_path / "work")
    assert personal == build.build_command(CORE, tmp_path / "out", tmp_path / "work", "personal")
    assert build.FLAVOR_MODULE not in " ".join(personal)
    assert not any(item.startswith("stella.roles.") for item in personal)

    release = build.build_command(CORE, tmp_path / "out", tmp_path / "work", "release")
    excluded = [release[i + 1] for i, item in enumerate(release) if item == "--exclude-module"]
    assert "stella.roles.shiroha" in excluded
    hidden = [release[i + 1] for i, item in enumerate(release) if item == "--hidden-import"]
    assert build.FLAVOR_MODULE in hidden
    assert str(tmp_path / "work" / "flavor") in release
    added = [release[i + 1] for i, item in enumerate(release) if item == "--add-data"]
    assert not [item for item in added if "shiroha" in item]
    module = tmp_path / "work" / "flavor" / f"{build.FLAVOR_MODULE}.py"
    assert module.read_text(encoding="utf-8") == 'FLAVOR = "release"\n'


def test_build_rejects_unknown_flavor(tmp_path):
    with pytest.raises(build.BuildError, match="FLAVOR_INVALID"):
        build.build(CORE, tmp_path, None, "demo")


def test_main_defaults_release_output_and_passes_flavor(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(build, "build", lambda core, out, wheelhouse, flavor: seen.update(out=out, flavor=flavor))
    monkeypatch.setattr(sys, "argv", ["build", "--core-root", str(CORE), "--wheelhouse", str(tmp_path), "--flavor", "release"])
    assert build.main() == 0
    assert seen == {"out": build.BACKEND / "dist" / "sidecar-release", "flavor": "release"}
    monkeypatch.setattr(sys, "argv", ["build", "--core-root", str(CORE), "--wheelhouse", str(tmp_path)])
    assert build.main() == 0
    assert seen == {"out": build.BACKEND / "dist" / "sidecar", "flavor": "personal"}


def test_runtime_flavor_comes_only_from_the_frozen_module(monkeypatch):
    import app.build_flavor as flavor

    monkeypatch.setenv("STELLA_BUILD_FLAVOR", "release")
    monkeypatch.delitem(sys.modules, "stella_build_flavor", raising=False)
    assert importlib.reload(flavor).FLAVOR == "personal"
    monkeypatch.setitem(sys.modules, "stella_build_flavor", types.SimpleNamespace(FLAVOR="release"))
    assert importlib.reload(flavor).is_release()
    monkeypatch.setitem(sys.modules, "stella_build_flavor", types.SimpleNamespace(FLAVOR="demo"))
    with pytest.raises(RuntimeError, match="invalid build flavor"):
        importlib.reload(flavor)
    monkeypatch.delitem(sys.modules, "stella_build_flavor")
    importlib.reload(flavor)
