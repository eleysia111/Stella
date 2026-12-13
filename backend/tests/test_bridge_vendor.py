"""K4 / N8 §3: vendored wechatauto source, patches and import boundary."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "packaging"))
import bridge_source  # noqa: E402


def test_vendored_source_matches_the_fixed_revision_and_listed_patches():
    manifest = bridge_source.verify()
    assert manifest["revision"] == "eb502a43d9b2362d30434220b188274619ce7880"
    assert manifest["license"] == "Apache-2.0"
    assert manifest["upstream_url"].startswith("https://")
    assert {item["patch"] for item in manifest["patches"]} == {
        path.name for path in (bridge_source.VENDOR_ROOT / "patches").glob("*.diff")}
    names = set(manifest["files"])
    assert "wechatauto/stella_bridge.py" in names and "wechatauto/db.py" in names
    assert not any(name.rsplit("/", 1)[-1].startswith("demo_") for name in names)
    assert not names & {"wechatauto/cli.py", "wechatauto/__main__.py", "wechatauto/diagnose_keys.py", "wechatauto/demo.py"}


@pytest.mark.parametrize("tamper", ["edit", "extra", "patch", "revision"])
def test_any_unlisted_change_fails_verification(tmp_path, tamper):
    root = tmp_path / "wechatauto"
    shutil.copytree(bridge_source.VENDOR_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    if tamper == "edit":
        target = root / "wechatauto" / "param.py"
        target.write_bytes(target.read_bytes() + b"\n# local edit\n")
        expected = "BRIDGE_SOURCE_MISMATCH"
    elif tamper == "extra":
        (root / "wechatauto" / "demo_extra.py").write_text("x = 1\n", encoding="utf-8")
        expected = "BRIDGE_SOURCE_MISMATCH"
    elif tamper == "patch":
        target = root / "wechatauto" / "rhythm.py"
        target.write_bytes(target.read_bytes().replace(b"'.wechatauto'", b"'.elsewhere'", 1))
        expected = "BRIDGE_PATCH_MISMATCH"
    else:
        manifest = json.loads((root / "wechatauto-source.json").read_text(encoding="utf-8"))
        manifest["revision"] = "0" * 40
        (root / "wechatauto-source.json").write_text(json.dumps(manifest), encoding="utf-8")
        expected = "BRIDGE_REVISION_MISMATCH"
    with pytest.raises(bridge_source.BridgeSourceError, match=expected):
        bridge_source.verify(root)


def test_bridge_imports_without_excluded_dependencies_and_keeps_state_in_data_dir(tmp_path):
    state = tmp_path / "data" / "wechatauto"
    script = f"""
import importlib.abc, os, sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name.split('.')[0] in {{'cv2', 'pyautogui', 'imageio_ffmpeg', 'pypinyin'}}:
            raise ImportError(name)
sys.meta_path.insert(0, Block())
os.environ['WECHATAUTO_STATE_DIR'] = {str(state)!r}
sys.path.insert(0, {str(bridge_source.VENDOR_ROOT)!r})
import wechatauto.db, wechatauto.guia, wechatauto.stella_bridge, wechatauto.rhythm, wechatauto.accessibility
paths = [wechatauto.rhythm.STATE_FILE, wechatauto.accessibility.GATE_CACHE_FILE,
         wechatauto.guia.LAYOUT_CONFIG_DIR, wechatauto.db._wechatauto_db_root(),
         wechatauto.db.WeChatDB._stable_key_dirs(None)[0]]
root = os.path.abspath({str(state)!r})
assert all(os.path.abspath(p).startswith(root + os.sep) for p in paths), paths
print('ok')
"""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("STELLA_", "WECHATAUTO_"))}
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                            cwd=tmp_path, env=env, timeout=60, check=False)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("ok")
    assert not (tmp_path / "wechatauto_logs").exists()
