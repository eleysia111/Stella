"""Reproducible Windows x64 sidecar build with explicit, verified Core input."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import tomllib

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_source  # noqa: E402
import ffmpeg_bin  # noqa: E402

BRIDGE_ROOT = bridge_source.VENDOR_ROOT
# Only what the five bridge capabilities import (N8 §3.3); opencv, pyautogui,
# imageio-ffmpeg and pypinyin stay out and are excluded from analysis.
BRIDGE_DEPENDENCIES = ("cffi", "colorama", "comtypes", "cryptography", "numpy", "pillow", "psutil",
                       "pycparser", "pyperclip", "pywin32", "uiautomation", "winsdk", "zstandard")
BRIDGE_EXCLUDED_MODULES = ("cv2", "pyautogui", "imageio_ffmpeg", "pypinyin")
BRIDGE_SMOKE_MODULES = ("wechatauto.db", "wechatauto.guia", "wechatauto.stella_bridge", "wechatauto.param",
                        "wechatauto.logger")
EXPECTED_CORE_REVISION = "29bba1d7a3ab3f028a15edfcc9add25b23a6cca3"
TARGET_TRIPLE = "x86_64-pc-windows-msvc"
BINARY_NAME = f"stella-backend-{TARGET_TRIPLE}"
BUILD_PINS = {"pyinstaller": "6.16.0", "pyinstaller-hooks-contrib": "2026.10", "pypdf": "5.9.0"}
FLAVORS = ("personal", "release")
# N13 K70: the release flavor ships no role at all; every role comes from an imported card.
RELEASE_REQUIRED_RESOURCES = ("stella/roles/__init__.py", "tools/check_role_world.py")
ROLE_DIRECTORY = re.compile(r"stella/roles/([^/]+)/")
FLAVOR_MODULE = "stella_build_flavor"
REQUIRED_RESOURCES = (
    "stella/roles/__init__.py", "stella/roles/shiroha/__init__.py",
    "stella/roles/shiroha/wechat_persona_prompt.py", "stella/roles/shiroha/assets/avatar.png",
    "stella/roles/shiroha/assets/illustration.webp",
    "stella/roles/shiroha/world/world.yaml", "stella/roles/shiroha/world/activities.yaml",
    "stella/roles/shiroha/world/festivals.yaml", "stella/roles/shiroha/world/culture_festival.yaml",
    "stella/roles/shiroha/world/mates.yaml", "tools/check_role_world.py",
)


class BuildError(RuntimeError):
    pass


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                            timeout=30, check=False)
    if result.returncode:
        raise BuildError("SOURCE_UNAVAILABLE")
    return result.stdout.strip()


def validate_platform():
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"} or sys.maxsize <= 2**32:
        raise BuildError("PLATFORM_UNSUPPORTED")


def required_resources(flavor="personal"):
    return REQUIRED_RESOURCES if flavor == "personal" else RELEASE_REQUIRED_RESOURCES


def role_packages(root):
    """Role directories tracked in Core (``stella/roles/<id>/``), e.g. ``shiroha``."""
    names = git(root, "ls-files", "stella/roles").splitlines()
    return sorted({match.group(1) for name in names if (match := ROLE_DIRECTORY.match(name))})


def validate_core(root, flavor="personal"):
    root = Path(root).resolve(strict=True)
    revision = git(root, "rev-parse", "HEAD")
    if revision != EXPECTED_CORE_REVISION:
        raise BuildError("CORE_REVISION_MISMATCH")
    if git(root, "status", "--porcelain", "--untracked-files=all", "--", "stella", "tools/check_role_world.py"):
        raise BuildError("CORE_SOURCE_DIRTY")
    for name in required_resources(flavor):
        file = root / name
        if not file.is_file() or any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
                                     for p in (file, *file.parents)):
            raise BuildError("RESOURCE_MISSING")
    return root, revision


def resource_files(root, flavor="personal"):
    """Only tracked role source/data and the strict validator enter the bundle.

    The release flavor keeps the role-independent loaders but no ``stella/roles/<id>/`` file.
    """
    names = git(root, "ls-files", "stella/roles", "tools/check_role_world.py").splitlines()
    result = []
    for name in names:
        if Path(name).suffix not in {".py", ".yaml", ".png", ".webp"}:
            continue
        if flavor == "release" and ROLE_DIRECTORY.match(name):
            continue
        file = root / name
        if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(root):
            raise BuildError("RESOURCE_MISSING")
        result.append((file, str(Path(name).parent)))
    listed = {str(p.relative_to(root)).replace("\\", "/") for p, _ in result}
    if not set(required_resources(flavor)).issubset(listed):
        raise BuildError("RESOURCE_MISSING")
    if flavor == "release":
        check_release_resources(listed)
    return result


def check_release_resources(names):
    """N13 §1 self-check: a release resource list must not carry any role directory."""
    leaked = sorted(name for name in names if ROLE_DIRECTORY.match(name))
    if leaked:
        raise BuildError(f"RELEASE_ROLE_LEAKED:{leaked[0]}")


def write_flavor_module(work, flavor):
    """The flavor is frozen into the binary as a module, never read from the environment."""
    folder = Path(work) / "flavor"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{FLAVOR_MODULE}.py").write_text(f'FLAVOR = "{flavor}"\n', encoding="utf-8")
    return folder


def build_command(core_root, output, work, flavor="personal"):
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
        "--name", BINARY_NAME, "--distpath", str(output), "--workpath", str(work / "work"),
        "--specpath", str(work), "--paths", str(BACKEND), "--paths", str(core_root), "--paths", str(BRIDGE_ROOT),
        "--collect-submodules", "stella", "--collect-submodules", "app", "--collect-submodules", "wechatauto",
        "--hidden-import", "uvicorn.logging", "--hidden-import", "uvicorn.loops.asyncio",
        "--hidden-import", "uvicorn.protocols.http.h11_impl", "--hidden-import", "uvicorn.lifespan.on",
        "--hidden-import", "win32job"]
    for source, destination in resource_files(core_root, flavor):
        command.extend(["--add-data", f"{source}{os.pathsep}{destination}"])
    if flavor == "release":
        # --collect-submodules stella would otherwise freeze the role packages' Python modules.
        for role_id in role_packages(core_root):
            command.extend(["--exclude-module", f"stella.roles.{role_id}"])
        command.extend(["--paths", str(write_flavor_module(work, flavor)), "--hidden-import", FLAVOR_MODULE])
    for name in bridge_source.LICENSE_FILES:
        command.extend(["--add-data", f"{BRIDGE_ROOT / name}{os.pathsep}licenses/wechatauto"])
    for module in BRIDGE_EXCLUDED_MODULES:
        command.extend(["--exclude-module", module])
    command.append(str(BACKEND / "packaging" / "entrypoint.py"))
    return command


def sha256(file):
    digest = hashlib.sha256()
    with file.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def source_digest(root, names):
    digest = hashlib.sha256()
    for path in sorted(names):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def normalize_distribution(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _pin_lines(path):
    for line in path.read_text(encoding="utf-8").splitlines():
        if "==" in line and not line.lstrip().startswith("#"):
            requirement, *options = line.split()
            name, version = requirement.split("==")
            hashes = [item.removeprefix("--hash=sha256:") for item in options if item.startswith("--hash=sha256:")]
            if len(hashes) != len(options) or any(re.fullmatch(r"[0-9a-f]{64}", item) is None for item in hashes):
                raise BuildError("BUILD_DEPENDENCY_MISMATCH")
            yield normalize_distribution(name.split("[")[0]), version, hashes


def read_pins(path):
    return {name: version for name, version, _hashes in _pin_lines(path)}


def read_hashes(path):
    return {name: hashes for name, _version, hashes in _pin_lines(path) if hashes}


def installed_versions():
    return {normalize_distribution(item.metadata["Name"]): item.version
            for item in importlib.metadata.distributions()}


def validate_dependencies():
    pins = read_pins(BACKEND / "packaging" / "constraints-win-x64.txt")
    direct = {**read_pins(BACKEND / "requirements.txt"), **BUILD_PINS}
    if any(pins.get(name) != version for name, version in direct.items()):
        raise BuildError("BUILD_DEPENDENCY_MISMATCH")
    actual = installed_versions()
    if actual != pins:
        raise BuildError("BUILD_DEPENDENCY_MISMATCH")
    return actual


def validate_bridge():
    """Fixed bridge revision, clean vendored source, listed patches and hashed wheels (N8 §3)."""
    try:
        manifest = bridge_source.verify()
    except bridge_source.BridgeSourceError as error:
        raise BuildError(str(error)) from None
    if git(BACKEND.parent, "status", "--porcelain", "--untracked-files=all", "--", "backend/vendor"):
        raise BuildError("BRIDGE_SOURCE_DIRTY")
    constraints = BACKEND / "packaging" / "constraints-win-x64.txt"
    pins, hashes = read_pins(constraints), read_hashes(constraints)
    dependencies = []
    for name in BRIDGE_DEPENDENCIES:
        if name not in pins or len(hashes.get(name, ())) != 1:
            raise BuildError("BRIDGE_DEPENDENCY_UNLOCKED")
        dependencies.append({"name": name, "version": pins[name], "sha256": hashes[name][0]})
    return {
        "channel_bridge": "wechatauto",
        "wechatauto_source_revision": manifest["revision"],
        "wechatauto_source_sha256": manifest["archive_sha256"],
        "wechatauto_version": manifest["version"],
        "wechatauto_patches": [{"file": item["file"], "patch": item["patch"], "sha256": item["patch_sha256"]}
                               for item in manifest["patches"]],
        "wechatauto_dependencies": dependencies,
        "license_files": list(bridge_source.LICENSE_FILES),
    }


_SMOKE_SCRIPT = """
import importlib, sys
blocked = set(sys.argv[1].split(","))
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in blocked:
            raise ImportError(name)
sys.meta_path.insert(0, Block())
for name in sys.argv[2].split(","):
    importlib.import_module(name)
"""


def bridge_import_smoke(environment):
    """The build interpreter imports the bridge without opencv/pyautogui/imageio-ffmpeg/pypinyin."""
    with tempfile.TemporaryDirectory(prefix="bridge-smoke-") as state:
        env = {**environment, "WECHATAUTO_STATE_DIR": state,
               "PYTHONPATH": os.pathsep.join((environment["PYTHONPATH"], str(BRIDGE_ROOT)))}
        try:
            result = subprocess.run([sys.executable, "-c", _SMOKE_SCRIPT, ",".join(BRIDGE_EXCLUDED_MODULES),
                                     ",".join(BRIDGE_SMOKE_MODULES)], env=env, cwd=state, capture_output=True,
                                    timeout=120, check=False)
        except subprocess.TimeoutExpired:
            raise BuildError("BRIDGE_IMPORT_FAILED") from None
        if result.returncode or any(Path(state).iterdir()):
            raise BuildError("BRIDGE_IMPORT_FAILED")


def verify_wheelhouse(wheelhouse, dependencies):
    """Every locked bridge wheel in the provided wheelhouse matches its lock-file SHA-256."""
    root = Path(wheelhouse) if wheelhouse is not None else None
    if root is None or not root.is_dir():
        raise BuildError("BRIDGE_WHEEL_MISSING")
    files = {}
    for wheel in root.glob("*.whl"):
        name, version = wheel.name.split("-")[:2]
        files.setdefault((normalize_distribution(name), version), []).append(wheel)
    verified = []
    for item in dependencies:
        candidates = files.get((item["name"], item["version"]), [])
        if not candidates:
            raise BuildError("BRIDGE_WHEEL_MISSING")
        matching = [wheel for wheel in candidates if sha256(wheel) == item["sha256"]]
        if not matching:
            raise BuildError("BRIDGE_WHEEL_HASH_MISMATCH")
        verified.append({"name": item["name"], "file": matching[0].name, "sha256": item["sha256"]})
    return verified


def frozen_bridge_contents(binary):
    """The EXE carries the bridge modules and licenses, and none of the excluded modules."""
    from PyInstaller.archive.readers import CArchiveReader  # noqa: PLC0415

    archive = CArchiveReader(str(binary))
    names = {name.replace("\\", "/") for name in archive.toc}
    modules = set()
    for name in archive.toc:
        if name.endswith(".pyz") or name.startswith("PYZ"):
            modules.update(archive.open_embedded_archive(name).toc)
    missing = [module for module in BRIDGE_SMOKE_MODULES if module not in modules]
    if not any(name.replace("\\", "/").rsplit("/", 1)[-1] == "win32job.pyd" for name in names):
        missing.append("win32job")
    leaked = [module for module in modules if module.split(".")[0] in BRIDGE_EXCLUDED_MODULES]
    licenses = {f"licenses/wechatauto/{name}" for name in bridge_source.LICENSE_FILES}
    if missing or leaked or not licenses <= names:
        raise BuildError("BRIDGE_BUNDLE_INVALID")


def frozen_role_contents(binary, flavor, role_ids):
    """Release EXE: the flavor module is frozen in and no role module or role data file is."""
    if flavor != "release":
        return
    from PyInstaller.archive.readers import CArchiveReader  # noqa: PLC0415

    archive = CArchiveReader(str(binary))
    names = {name.replace("\\", "/") for name in archive.toc}
    modules = set()
    for name in archive.toc:
        if name.endswith(".pyz") or name.startswith("PYZ"):
            modules.update(archive.open_embedded_archive(name).toc)
    packages = {f"stella.roles.{role_id}" for role_id in role_ids}
    leaked = sorted([name for name in names if ROLE_DIRECTORY.match(name)]
                    + [module for module in modules if ".".join(module.split(".")[:3]) in packages])
    if leaked:
        raise BuildError(f"RELEASE_ROLE_LEAKED:{leaked[0]}")
    if FLAVOR_MODULE not in modules:
        raise BuildError("RELEASE_FLAVOR_MISSING")


def api_snapshot():
    files = [*BACKEND.glob("app/**/*.py"), *BACKEND.glob("packaging/*.py"),
             *(path for path in BACKEND.glob("vendor/**/*") if path.is_file() and "__pycache__" not in path.parts),
             *BACKEND.glob("packaging/*.txt"), BACKEND / "requirements.txt", BACKEND / "pyproject.toml"]
    return {
        "api_revision": git(BACKEND.parent, "rev-parse", "HEAD"),
        "api_worktree_dirty": bool(git(BACKEND.parent, "status", "--porcelain", "--", "backend")),
        "api_source_sha256": source_digest(BACKEND, files),
        "api_version": tomllib.loads((BACKEND / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"],
    }


def build(core_root, output, wheelhouse=None, flavor="personal"):
    if flavor not in FLAVORS:
        raise BuildError("FLAVOR_INVALID")
    validate_platform()
    core_root, core_revision = validate_core(core_root, flavor)
    bridge = validate_bridge()
    wheels = verify_wheelhouse(wheelhouse, bridge["wechatauto_dependencies"])
    dependencies = validate_dependencies()
    snapshot = api_snapshot()
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    build_root = BACKEND / "build" / "sidecar"
    build_root.mkdir(parents=True, exist_ok=True)
    environment = {k: v for k, v in os.environ.items() if not k.startswith("STELLA_")}
    environment["PYTHONPATH"] = os.pathsep.join((str(BACKEND), str(core_root)))
    # Both runtime and PyInstaller analysis must resolve this exact Core tree.
    check = subprocess.run([sys.executable, "-c", "import stella; print(stella.__file__)"],
        env=environment, cwd=BACKEND, capture_output=True, text=True, timeout=30, check=True)
    if Path(check.stdout.strip()).resolve() != core_root / "stella" / "__init__.py":
        raise BuildError("CORE_IMPORT_MISMATCH")
    bridge_import_smoke(environment)
    with tempfile.TemporaryDirectory(prefix="build-", dir=build_root) as temporary:
        work = Path(temporary)
        result = subprocess.run(build_command(core_root, work / "dist", work, flavor),
                                cwd=BACKEND, env=environment, timeout=600, check=False)
        if result.returncode:
            raise BuildError("BUILD_FAILED")
        # Detect a changed Core input during analysis/build, too.
        validate_core(core_root, flavor)
        if api_snapshot() != snapshot:
            raise BuildError("API_SOURCE_CHANGED")
        if validate_dependencies() != dependencies:
            raise BuildError("BUILD_DEPENDENCY_MISMATCH")
        if validate_bridge() != bridge:
            raise BuildError("BRIDGE_SOURCE_CHANGED")
        binary = work / "dist" / (BINARY_NAME + ".exe")
        if not binary.is_file() or binary.stat().st_size < 1_000_000:
            raise BuildError("BUILD_OUTPUT_MISSING")
        frozen_bridge_contents(binary)
        if flavor == "release":
            frozen_role_contents(binary, flavor, role_packages(core_root))
        metadata = {
            "schema_version": 1, "protocol": 1, "target_triple": TARGET_TRIPLE,
            "binary": binary.name, "sha256": sha256(binary),
            "core_version": tomllib.loads((core_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"],
            **snapshot, "core_revision": core_revision,
            "python_version": platform.python_version(), "dependencies": dependencies,
            "resources": [p.relative_to(core_root).as_posix() for p, _ in resource_files(core_root, flavor)],
            **bridge,
            "wechatauto_wheels_verified": wheels,
        }
        if flavor != "personal":
            # The personal manifest keeps exactly its pre-K70 keys.
            metadata["flavor"] = flavor
        # D28 §7 (K58): ffmpeg ships beside the sidecar (Tauri externalBin), never inside it.
        try:
            metadata["ffmpeg"] = ffmpeg_bin.extract(wheelhouse, output)
        except ffmpeg_bin.FfmpegBuildError as error:
            raise BuildError(str(error)) from None
        os.replace(binary, output / binary.name)
        (output / (binary.name + ".sha256")).write_text(metadata["sha256"] + "  " + binary.name + "\n", encoding="utf-8")
        (output / "manifest.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"status": "built", "binary": str(output / metadata["binary"]), "sha256": metadata["sha256"]}))
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=None,
                        help="default dist/sidecar (personal) or dist/sidecar-release (release)")
    parser.add_argument("--flavor", choices=FLAVORS, default="personal",
                        help="personal bundles the built-in role; release bundles none (N13)")
    parser.add_argument("--wheelhouse", type=Path, required=True,
                        help="directory with the locked bridge wheels; each is checked against its SHA-256")
    args = parser.parse_args()
    try:
        output = args.output_dir or BACKEND / "dist" / ("sidecar" if args.flavor == "personal" else "sidecar-release")
        build(args.core_root, output, args.wheelhouse, args.flavor)
        return 0
    except (BuildError, OSError, subprocess.SubprocessError, importlib.metadata.PackageNotFoundError) as exc:
        code = str(exc) if isinstance(exc, BuildError) else type(exc).__name__
        print(json.dumps({"status": "error", "code": code}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
