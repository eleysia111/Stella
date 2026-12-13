"""Verify the vendored wechatauto bridge source against its manifest (N8 §3.1).

The repository keeps the reviewed upstream package at one fixed revision in
``backend/vendor/wechatauto/``. Local changes exist only as patches listed in
``wechatauto-source.json``. Verification reverse-applies every listed patch and
recomputes the deterministic archive digest of the pristine upstream files, so
any unlisted edit, missing file or extra file fails the check.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

VENDOR_ROOT = Path(__file__).resolve().parents[1] / "vendor" / "wechatauto"
MANIFEST_NAME = "wechatauto-source.json"
EXPECTED_REVISION = "eb502a43d9b2362d30434220b188274619ce7880"
EXPECTED_VERSION = "1.2.7.0"
ARCHIVE_FORMAT = "stella-sorted-path-bytes-v1"
LICENSE_FILES = ("Apache-2.0.txt", "NOTICE.wechatauto")
# Packaging boundary (N8 §3.3, K4 spec): only the package source enters.
EXCLUDED_PATTERNS = (re.compile(r"^wechatauto/demo(?:_[^/]*)?\.py$"), re.compile(r"^wechatauto/cli\.py$"),
                     re.compile(r"^wechatauto/__main__\.py$"), re.compile(r"^wechatauto/diagnose_keys\.py$"))
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class BridgeSourceError(RuntimeError):
    """Carries a fixed code only; never a path or file content."""


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def archive_digest(files: dict[str, bytes]) -> str:
    """Deterministic archive identity: sorted POSIX path, NUL, bytes, NUL."""
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8") + b"\0" + files[name] + b"\0")
    return digest.hexdigest()


def is_packaged(name: str) -> bool:
    return name.startswith("wechatauto/") and not any(p.match(name) for p in EXCLUDED_PATTERNS)


def _lines(value: bytes) -> list[str]:
    return value.decode("utf-8").splitlines(keepends=True)


def apply_patch(original: bytes, patch_text: str, *, reverse: bool = False) -> bytes:
    """Apply one single-file unified diff exactly (context must match)."""
    source = _lines(original)
    result: list[str] = []
    position = 0
    lines = patch_text.splitlines(keepends=True)
    index = 0
    while index < len(lines) and not lines[index].startswith("@@"):
        index += 1
    if index == len(lines):
        raise BridgeSourceError("BRIDGE_PATCH_INVALID")
    while index < len(lines):
        match = _HUNK.match(lines[index])
        if match is None:
            raise BridgeSourceError("BRIDGE_PATCH_INVALID")
        old_start = int(match.group(3) if reverse else match.group(1))
        index += 1
        old_block, new_block = [], []
        while index < len(lines) and not lines[index].startswith("@@"):
            line = lines[index]
            tag, text = line[:1], line[1:]
            if tag == " ":
                old_block.append(text)
                new_block.append(text)
            elif tag == "-":
                (new_block if reverse else old_block).append(text)
            elif tag == "+":
                (old_block if reverse else new_block).append(text)
            elif line.startswith("\\"):
                pass
            else:
                raise BridgeSourceError("BRIDGE_PATCH_INVALID")
            index += 1
        start = max(old_start - 1, 0) if old_block else old_start
        if start < position or source[start:start + len(old_block)] != old_block:
            raise BridgeSourceError("BRIDGE_PATCH_MISMATCH")
        result.extend(source[position:start])
        result.extend(new_block)
        position = start + len(old_block)
    result.extend(source[position:])
    return "".join(result).encode("utf-8")


def load_manifest(root: Path = VENDOR_ROOT) -> dict:
    try:
        return json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BridgeSourceError("BRIDGE_MANIFEST_INVALID") from None


def verify(root: Path = VENDOR_ROOT, *, expected_revision: str = EXPECTED_REVISION) -> dict:
    """Return the verified manifest or raise a fixed-code BridgeSourceError."""
    root = Path(root)
    manifest = load_manifest(root)
    required = {"upstream_url", "revision", "version", "archive_format", "archive_sha256", "license",
                "packaged_at", "reviewer", "files", "patches", "license_files"}
    if not required.issubset(manifest):
        raise BridgeSourceError("BRIDGE_MANIFEST_INVALID")
    if manifest["revision"] != expected_revision or manifest["version"] != EXPECTED_VERSION:
        raise BridgeSourceError("BRIDGE_REVISION_MISMATCH")
    if manifest["archive_format"] != ARCHIVE_FORMAT or manifest["license"] != "Apache-2.0":
        raise BridgeSourceError("BRIDGE_MANIFEST_INVALID")
    if tuple(manifest["license_files"]) != LICENSE_FILES:
        raise BridgeSourceError("BRIDGE_LICENSE_MISSING")
    for name in LICENSE_FILES:
        if not (root / name).is_file():
            raise BridgeSourceError("BRIDGE_LICENSE_MISSING")
    package = root / "wechatauto"
    present = {}
    for path in sorted(package.rglob("*")):
        if path.is_symlink():
            raise BridgeSourceError("BRIDGE_SOURCE_UNSAFE")
        if path.is_dir():
            continue
        name = path.relative_to(root).as_posix()
        if "__pycache__" in name.split("/"):
            continue
        present[name] = path.read_bytes()
    listed = manifest["files"]
    if set(present) != set(listed) or not all(is_packaged(name) for name in listed):
        raise BridgeSourceError("BRIDGE_SOURCE_MISMATCH")
    pristine = dict(present)
    patched_files = set()
    for patch in manifest["patches"]:
        target, patch_file = patch.get("file"), root / "patches" / str(patch.get("patch", ""))
        if target not in pristine or target in patched_files or not patch_file.is_file():
            raise BridgeSourceError("BRIDGE_PATCH_INVALID")
        patch_bytes = patch_file.read_bytes()
        if sha256_bytes(patch_bytes) != patch.get("patch_sha256"):
            raise BridgeSourceError("BRIDGE_PATCH_MISMATCH")
        if sha256_bytes(pristine[target]) != patch.get("result_sha256"):
            raise BridgeSourceError("BRIDGE_PATCH_MISMATCH")
        pristine[target] = apply_patch(pristine[target], patch_bytes.decode("utf-8"), reverse=True)
        patched_files.add(target)
    listed_patches = {item.name for item in (root / "patches").glob("*.diff")} if (root / "patches").is_dir() else set()
    if listed_patches != {str(item["patch"]) for item in manifest["patches"]}:
        raise BridgeSourceError("BRIDGE_PATCH_INVALID")
    for name, data in pristine.items():
        if sha256_bytes(data) != listed[name]:
            raise BridgeSourceError("BRIDGE_SOURCE_MISMATCH")
    if archive_digest(pristine) != manifest["archive_sha256"]:
        raise BridgeSourceError("BRIDGE_ARCHIVE_MISMATCH")
    return manifest


__all__ = ["BridgeSourceError", "VENDOR_ROOT", "EXPECTED_REVISION", "archive_digest",
           "apply_patch", "verify", "load_manifest", "is_packaged"]
