"""Regenerate ``backend/vendor/wechatauto/`` from a clean upstream checkout.

Usage (developer only; the build never runs this and never touches the network):

    python backend/tools/vendor_wechatauto.py --upstream D:/bridge-lab/wechatauto-replica --reviewer NAME

Reads tracked files at the fixed revision with ``git show`` (never the working
tree), keeps only the package source, applies the listed local patches and
writes the deterministic manifest that ``packaging/bridge_source.verify`` checks.
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "packaging"))
from bridge_source import (  # noqa: E402
    ARCHIVE_FORMAT, EXPECTED_REVISION, EXPECTED_VERSION, LICENSE_FILES, MANIFEST_NAME,
    VENDOR_ROOT, apply_patch, archive_digest, is_packaged, sha256_bytes, verify,
)

UPSTREAM_URL = "https://github.com/fanyuantaier/wechatauto-replica"

_DB_ROOT_HELPER = '''

def _wechatauto_db_root() -> str:
    """Stella patch: keep decrypted databases and keys under the host data dir."""
    state = os.environ.get("WECHATAUTO_STATE_DIR")
    if state:
        return os.path.join(state, "database")
    return os.path.join(tempfile.gettempdir(), "wechatauto_db")
'''

_HOME_STATE = ("os.path.join(os.environ['WECHATAUTO_STATE_DIR'], 'home') "
               "if os.environ.get('WECHATAUTO_STATE_DIR') else ")

# (patch file, target, [(old, new, expected count)]). Each change only redirects
# where the bridge writes when the host sets WECHATAUTO_STATE_DIR.
PATCHES = (
    ("0001-db-state-dir.diff", "wechatauto/db.py", [
        ('tempfile.gettempdir(), "wechatauto_db"', '_wechatauto_db_root()', 5),
        ("from wechatauto.logger import wxlog\n", "from wechatauto.logger import wxlog\n" + _DB_ROOT_HELPER, 1),
        ('''        dirs = []
        env = os.environ.get("WECHATAUTO_KEYS_DIR")''', '''        state = os.environ.get("WECHATAUTO_STATE_DIR")
        if state:
            return [os.path.join(state, "keys")]
        dirs = []
        env = os.environ.get("WECHATAUTO_KEYS_DIR")''', 1),
    ]),
    ("0002-guia-state-dir.diff", "wechatauto/guia.py", [
        ("LAYOUT_CONFIG_DIR = os.path.join(os.path.expanduser('~'), '.wechatauto')",
         "LAYOUT_CONFIG_DIR = (" + _HOME_STATE + "os.path.join(os.path.expanduser('~'), '.wechatauto'))", 1),
        ("            tmp = os.path.join(tempfile.gettempdir(), 'wechatauto_ocr_tmp.png')",
         "            tmp = os.path.join(os.environ.get('WECHATAUTO_STATE_DIR') or tempfile.gettempdir(),\n"
         "                               'wechatauto_ocr_tmp.png')", 1),
    ]),
    ("0003-rhythm-state-dir.diff", "wechatauto/rhythm.py", [
        ("STATE_DIR = os.path.join(os.path.expanduser('~'), '.wechatauto')",
         "STATE_DIR = (" + _HOME_STATE + "os.path.join(os.path.expanduser('~'), '.wechatauto'))", 1),
    ]),
    ("0004-accessibility-state-dir.diff", "wechatauto/accessibility.py", [
        ("GATE_CACHE_FILE = os.path.join(os.path.expanduser('~'), '.wechatauto',\n",
         "GATE_CACHE_FILE = os.path.join(" + _HOME_STATE.replace(" else ", "\n                                else ")
         + "os.path.join(os.path.expanduser('~'), '.wechatauto'),\n", 1),
    ]),
    ("0005-logger-state-dir.diff", "wechatauto/logger.py", [
        ("import sys\n", "import os\nimport sys\n", 1),
        ('        log_dir = Path("wechatauto_logs")',
         '        state = os.environ.get("WECHATAUTO_STATE_DIR")\n'
         '        log_dir = Path(state) / "logs" if state else Path("wechatauto_logs")', 1),
    ]),
)


def git(root: Path, *args: str, text: bool = True):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True,
                          text=text, encoding="utf-8" if text else None).stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--reviewer", required=True)
    parser.add_argument("--packaged-at", default=datetime.date.today().isoformat(),
                        help="packaging date recorded in the manifest (YYYY-MM-DD, default today)")
    args = parser.parse_args()
    datetime.date.fromisoformat(args.packaged_at)
    upstream = args.upstream.resolve()
    if git(upstream, "rev-parse", "HEAD").strip() != EXPECTED_REVISION:
        raise SystemExit("upstream HEAD is not the fixed revision")
    if git(upstream, "status", "--porcelain", "--untracked-files=no", "--", "wechatauto", "LICENSE").strip():
        raise SystemExit("upstream package has tracked modifications")
    names = [name for name in git(upstream, "ls-files", "-z", "--", "wechatauto").split("\0") if name]
    files = {name: git(upstream, "show", f"{EXPECTED_REVISION}:{name}", text=False)
             for name in names if is_packaged(name)}
    # Generate next to the target; swap in only after the result verifies.
    staging = Path(tempfile.mkdtemp(prefix=".wechatauto-", dir=VENDOR_ROOT.parent))
    try:
        result = _generate(staging, upstream, files, args)
        verify(staging)
        if VENDOR_ROOT.exists():
            shutil.rmtree(VENDOR_ROOT)
        staging.rename(VENDOR_ROOT)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    print(json.dumps(result))
    return 0


def _generate(root: Path, upstream: Path, files: dict, args) -> dict:
    pristine = dict(files)
    patches = []
    (root / "patches").mkdir(parents=True)
    for patch_name, target, changes in PATCHES:
        text = files[target].decode("utf-8")
        for old, new, count in changes:
            if text.count(old) != count:
                raise SystemExit(f"patch {patch_name} no longer matches upstream")
            text = text.replace(old, new)
        patched = text.encode("utf-8")
        diff = "".join(difflib.unified_diff(files[target].decode("utf-8").splitlines(keepends=True),
                                            text.splitlines(keepends=True),
                                            fromfile=f"a/{target}", tofile=f"b/{target}", n=3))
        if apply_patch(files[target], diff) != patched or apply_patch(patched, diff, reverse=True) != files[target]:
            raise SystemExit(f"patch {patch_name} is not reversible")
        (root / "patches" / patch_name).write_bytes(diff.encode("utf-8"))
        files[target] = patched
        patches.append({"file": target, "patch": patch_name, "patch_sha256": sha256_bytes(diff.encode("utf-8")),
                        "result_sha256": sha256_bytes(patched),
                        "purpose": "落盘路径改到 WECHATAUTO_STATE_DIR（数据目录/wechatauto/）"})
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (root / "Apache-2.0.txt").write_bytes(git(upstream, "show", f"{EXPECTED_REVISION}:LICENSE", text=False))
    (root / "NOTICE.wechatauto").write_text(
        "wechatauto-replica\n"
        f"Copyright the wechatauto-replica authors. Source: {UPSTREAM_URL}\n"
        f"Revision {EXPECTED_REVISION}, licensed under the Apache License, Version 2.0 (Apache-2.0.txt).\n\n"
        "Stella vendors only the wechatauto/ package source (no demos, CLI, diagnostics, tools or docs).\n"
        "Modified files carry the patches listed in wechatauto-source.json; each patch only redirects\n"
        "local state (databases, keys, layout, rhythm, gate cache, OCR image, logs) to WECHATAUTO_STATE_DIR.\n",
        encoding="utf-8", newline="\n")
    manifest = {
        "upstream_url": UPSTREAM_URL, "revision": EXPECTED_REVISION, "version": EXPECTED_VERSION,
        "archive_format": ARCHIVE_FORMAT, "archive_sha256": archive_digest(pristine),
        "license": "Apache-2.0", "license_files": list(LICENSE_FILES),
        "packaged_at": args.packaged_at, "reviewer": args.reviewer,
        "excluded": ["wechatauto/demo.py", "wechatauto/demo_*", "wechatauto/cli.py", "wechatauto/__main__.py",
                     "wechatauto/diagnose_keys.py", "tools/", "docs/", ".venv/"],
        "files": {name: sha256_bytes(data) for name, data in sorted(pristine.items())},
        "patches": patches,
    }
    (root / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                             encoding="utf-8", newline="\n")
    return {"files": len(files), "patches": len(patches), "archive_sha256": manifest["archive_sha256"]}


if __name__ == "__main__":
    raise SystemExit(main())
