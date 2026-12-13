"""K70c（N13 §3）：内置角色导出成角色卡，只含角色文件，能在发布版里导入并激活。"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import zipfile

import pytest

import stella

PATH = Path(__file__).resolve().parents[1] / "packaging" / "export_role_card.py"
spec = importlib.util.spec_from_file_location("export_role_card_k70c", PATH)
card = importlib.util.module_from_spec(spec)
spec.loader.exec_module(card)
CORE = Path(stella.__file__).resolve().parents[1]


def test_exports_checks_and_writes_the_shiroha_card(tmp_path, capsys):
    assert card.main(["--role", "shiroha", "--core-root", str(CORE), "--out", str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    target = Path(result["file"])
    assert target.parent == tmp_path and target.name.startswith("shiroha-")
    digest = (tmp_path / (target.name + ".sha256")).read_text(encoding="utf-8").split()[0]
    assert digest == result["sha256"]
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
        assert json.loads(archive.read("manifest.json"))["role_id"] == "shiroha"
    assert {"manifest.json", "persona/prompt.txt", "assets/avatar.png"} <= names
    assert not [name for name in names if name.startswith(("stickers/", "memory", "contacts"))]


def _zip(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()


def test_contents_check_rejects_anything_but_role_files():
    manifest = json.dumps({"role_id": "shiroha"})
    assert card.check_contents(_zip({"manifest.json": manifest, "persona/prompt.txt": "x"}), "shiroha")
    with pytest.raises(card.ExportError, match="UNEXPECTED_FILE:stickers/manifest.json"):
        card.check_contents(_zip({"manifest.json": manifest, "stickers/manifest.json": "{}"}), "shiroha")
    with pytest.raises(card.ExportError, match="ROLE_ID_MISMATCH"):
        card.check_contents(_zip({"manifest.json": json.dumps({"role_id": "other"})}), "shiroha")


def test_invalid_role_id_and_wrong_core_root_fail(tmp_path, capsys):
    assert card.main(["--role", "../x", "--core-root", str(CORE), "--out", str(tmp_path)]) == 1
    assert "ROLE_ID_INVALID" in capsys.readouterr().err
    assert card.main(["--role", "shiroha", "--core-root", str(tmp_path), "--out", str(tmp_path / "o")]) == 1
    assert "CORE_IMPORT_MISMATCH" in capsys.readouterr().err


def test_export_from_data_dir_copies_only_role_inputs(tmp_path):
    exporter = card
    source = tmp_path / "data"
    for name in ("roles/x", "role_assets/x", "sticker_style/x", "wechatauto", "conversation_media", "backups"):
        (source / name).mkdir(parents=True)
        (source / name / "f.txt").write_text("v", encoding="utf-8")
    (source / "stella.sqlite3").write_bytes(b"db")
    target = tmp_path / "copy"
    target.mkdir()
    exporter._copy_data(source, target)
    assert sorted(p.name for p in target.iterdir()) == ["role_assets", "roles", "stella.sqlite3", "sticker_style"]


def test_export_from_data_dir_requires_a_database(tmp_path):
    exporter = card
    target = tmp_path / "copy"
    target.mkdir()
    with pytest.raises(exporter.ExportError, match="DATA_DIR_INVALID"):
        exporter._copy_data(tmp_path, target)


def test_export_blocks_non_loopback_connections():
    import socket
    exporter = card
    with exporter._LoopbackOnly():
        sock = socket.socket()
        try:
            with pytest.raises(exporter.ExportError, match="NETWORK_BLOCKED"):
                sock.connect(("203.0.113.1", 443))
        finally:
            sock.close()


def test_card_allowlist_takes_the_sticker_style_card_but_not_stickers():
    ALLOWED = card.ALLOWED
    assert ALLOWED.fullmatch("sticker_style/style.json") and ALLOWED.fullmatch("sticker_style/ref-1.png")
    assert not ALLOWED.fullmatch("stickers/deepseek/s-00ddbe3309ed.png")
    assert not ALLOWED.fullmatch("sticker_style/../roles/x.png")


def test_with_stickers_copies_only_this_roles_library(tmp_path):
    source = tmp_path / "data"
    for name in ("stickers/deepseek", "stickers/other"):
        (source / name).mkdir(parents=True)
        (source / name / "library.json").write_text("{}", encoding="utf-8")
    (source / "stella.sqlite3").write_bytes(b"db")
    target = tmp_path / "copy"
    target.mkdir()
    card._copy_data(source, target, "deepseek")
    assert [p.name for p in (target / "stickers").iterdir()] == ["deepseek"]
    plain = tmp_path / "plain"
    plain.mkdir()
    card._copy_data(source, plain)
    assert not (plain / "stickers").exists()


def test_with_stickers_allowlist_and_needs_a_data_dir(tmp_path, capsys):
    manifest = json.dumps({"role_id": "deepseek"})
    package = _zip({"manifest.json": manifest, "stickers/library.json": "{}", "stickers/s-00ddbe3309ed.png": "x"})
    with pytest.raises(card.ExportError, match="UNEXPECTED_FILE:stickers/library.json"):
        card.check_contents(package, "deepseek")
    assert card.check_contents(package, "deepseek", with_stickers=True)
    with pytest.raises(card.ExportError, match="UNEXPECTED_FILE:stickers/manifest.json"):
        card.check_contents(_zip({"manifest.json": manifest, "stickers/manifest.json": "{}"}), "deepseek", True)
    assert card.main(["--role", "deepseek", "--core-root", str(CORE), "--out", str(tmp_path), "--with-stickers"]) == 1
    assert "STICKERS_NEED_DATA_DIR" in capsys.readouterr().err
