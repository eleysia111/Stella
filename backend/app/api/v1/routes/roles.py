from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field
from pathlib import Path
from datetime import datetime, timezone, timedelta
from email.utils import formatdate, parsedate_to_datetime
import ast
import base64
import binascii
import hashlib
import importlib
import importlib.util
from email import policy
from email.parser import BytesParser
import os
import re
import tempfile
import zipfile
import io
import json
import logging
import stat
import zlib
import yaml
from starlette.concurrency import run_in_threadpool

from app.desktop import desktop_for, envelope, page_items, runtime_for
from app.schemas import RoleAIComplete, RoleCreate, RolePatch
# C-accelerated SafeLoader with a nesting guard, shared with the Core reader.
from stella.roles.yaml_support import safe_load as load_yaml
from app.role_registry import (
    LOCAL_ASSET_FILES, LOCAL_DRAFT_FILES, PACKAGE_FILE_LOCK, RoleRegistryStore, _link_by_lstat, asset_override_directory, checked_role_id, find_asset, issue, role_error,
)

router = APIRouter(prefix="/roles", tags=["roles"])
logger = logging.getLogger("stella_desktop_api.roles")

def _core_root() -> Path:
    try:
        spec = importlib.util.find_spec("stella")
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.origin:
        return Path(spec.origin).resolve().parents[1]
    return Path(__file__).resolve().parents[6] / "stella"


CORE_ROOT = _core_root()
ROLE_ROOT = CORE_ROOT / "stella" / "roles"
WORLD_FILES = {
    "world": "world.yaml", "activities": "activities.yaml", "festivals": "festivals.yaml",
    "culture_festival": "culture_festival.yaml", "mates": "mates.yaml",
    "schedule": "schedule.yaml", "places": "places.yaml",
}
LEGACY_WORLD_FILES = tuple(f"world/{name}" for name in (
    "world.yaml", "activities.yaml", "festivals.yaml", "culture_festival.yaml", "mates.yaml",
))
ROLE_FILES = ("__init__.py", "wechat_persona_prompt.py", *LEGACY_WORLD_FILES)
MAX_ROLE_ZIP_BYTES = 10 * 1024 * 1024
MAX_ROLE_FILES = 32
MAX_ROLE_EXPANDED_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
STELLA_SPEC_VERSION = "1.0.0"
STELLA_REQUIRED_FILES = frozenset({
    "manifest.json", "persona/prompt.txt", "persona/rules.yaml", "world/schedule.yaml",
    "world/places.yaml", "assets/avatar.png",
})
# persona/voice.yaml (B5 §5.5) travels with the package; the generation chain's
# draft files (role_registry.LOCAL_DRAFT_FILES) stay on this machine only.
STELLA_OPTIONAL_FILES = frozenset({"notebook.json", "persona/voice.yaml", "assets/illustration.png", *LEGACY_WORLD_FILES})
STELLA_DIRECTORIES = frozenset({"persona", "world", "assets"})
# N12 §3: the sticker style card travels with export/import but is stored outside the
# package directory (sticker_style.py), so it is not part of STELLA_OPTIONAL_FILES.
STICKER_STYLE_DIRECTORY = "sticker_style"
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
ASSET_LIMITS = {"avatar": 2 * 1024 * 1024, "illustration": 5 * 1024 * 1024}
MAX_MULTIPART_OVERHEAD = 64 * 1024


class TextContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=1_000_000)


class PersonaUpdate(TextContent):
    version: str = Field(min_length=1, max_length=72)

def _persona_text(content: str) -> str:
    tree = ast.parse(content)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "SHIROHA_VOICE_FINAL" for target in node.targets):
            value = _safe_persona_literal(node.value)
            if isinstance(value, str) and value.strip():
                return value.strip()
    raise HTTPException(422, "SHIROHA_VOICE_FINAL must be a literal string")


def _persona_source_with_text(source: str, text: str) -> str:
    tree = ast.parse(source)
    assignment = next((node for node in tree.body
                       if isinstance(node, ast.Assign) and any(
                           isinstance(target, ast.Name) and target.id == "SHIROHA_VOICE_FINAL"
                           for target in node.targets)), None)
    if assignment is None:
        raise HTTPException(500, "Bundled persona assignment is unavailable")
    start = (assignment.value.lineno - 1, assignment.value.col_offset)
    end = (assignment.value.end_lineno - 1, assignment.value.end_col_offset)
    lines = source.splitlines(keepends=True)
    start_offset = sum(len(line) for line in lines[:start[0]]) + start[1]
    end_offset = sum(len(line) for line in lines[:end[0]]) + end[1]
    return source[:start_offset] + repr(text) + source[end_offset:]


def _safe_persona_literal(node: ast.expr):
    """Read the source's literal prompt without evaluating uploaded Python."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "strip" and not node.args and not node.keywords):
        value = _safe_persona_literal(node.func.value)
        return value.strip() if isinstance(value, str) else None
    return None


def _role_dir(role_id: str, runtime=None) -> Path:
    role_id = _safe_role_id(role_id)
    if runtime is None:
        if role_id != "shiroha":
            raise HTTPException(404, "Role package not found")
        return ROLE_ROOT / role_id
    return RoleRegistryStore(runtime, bundled_root=ROLE_ROOT).package_path(role_id)


def _safe_role_id(role_id: str) -> str:
    if not isinstance(role_id, str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", role_id):
        raise HTTPException(422, "Role id must be a lowercase slug")
    return role_id


def _is_link(path: Path) -> bool:
    return _link_by_lstat(path)


def _asset_directory(runtime, role_id: str) -> Path:
    role_id = _safe_role_id(role_id)
    registry = RoleRegistryStore(runtime, bundled_root=ROLE_ROOT)
    record = registry.require_role(role_id)
    if record.get("recovery_required"):
        raise role_error(409, "ROLE_RECOVERY_REQUIRED")
    if record["status"] == "retained":
        raise role_error(404, "ROLE_NOT_FOUND")
    try:
        return asset_override_directory(runtime, role_id, create=True)
    except OSError:
        raise role_error(503, "SERVICE_UNAVAILABLE") from None


def _asset_path(runtime, role_id: str, asset_type: str) -> tuple[Path, str]:
    registry = RoleRegistryStore(runtime, bundled_root=ROLE_ROOT)
    record = registry.get_role(role_id)
    if record is None or record["status"] == "retained":
        raise role_error(404, "ROLE_NOT_FOUND")
    for directory in registry.asset_directories(record):
        found = find_asset(directory, asset_type)
        if found is not None:
            return found
    raise role_error(404, "NOT_FOUND")


def _asset_input_error(field: str, code: str = "ASSET_INPUT_INVALID", message: str = "素材上传字段无效") -> HTTPException:
    return role_error(422, "ROLE_ASSET_INVALID", issues=[{"code": code, "field": field, "message": message}])


def _image_format(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _verify_image(data: bytes, mime_type: str) -> None:
    if _image_format(data) != mime_type:
        raise HTTPException(415, "Image MIME type does not match its file signature")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            expected = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}[mime_type]
            if image.format != expected:
                raise HTTPException(415, "Unsupported image format")
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise HTTPException(413, "Image dimensions exceed the pixel limit")
            image.verify()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "Image file is invalid") from None


def _store_asset(directory: Path, asset_type: str, data: bytes, extension: str) -> None:
    destination = directory / f"{asset_type}.{extension}"
    fd, temp_name = tempfile.mkstemp(prefix=f"{asset_type}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, destination)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    for old_extension in IMAGE_TYPES.values():
        old = directory / f"{asset_type}.{old_extension}"
        if old != destination and old.exists():
            old.unlink()


def _multipart_fields(raw: bytes, content_type: str) -> dict[str, tuple[bytes, str | None, bool]]:
    try:
        headers = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii")
        message = BytesParser(policy=policy.default).parsebytes(headers + raw)
        fields = {}
        for part in message.iter_parts():
            params = part.get_params(header="content-disposition", failobj=[])
            name = next((value for key, value in params if key == "name"), None)
            filename = next((value for key, value in params if key == "filename"), None)
            if part.get_content_disposition() != "form-data" or not name:
                continue
            if name in fields:
                raise HTTPException(422, "Multipart field is repeated")
            payload = part.get_payload(decode=True)
            if not isinstance(payload, bytes):
                payload = b""
            fields[name] = (payload, part.get_content_type().casefold() if filename is not None else None,
                            filename is not None)
        return fields
    except HTTPException:
        raise
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Multipart request is invalid") from None


def _asset_png(runtime, role_id: str, asset_type: str) -> bytes | None:
    try:
        path, mime_type = _asset_path(runtime, role_id, asset_type)
        source = path.read_bytes()
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise
    try:
        _verify_image(source, mime_type)
        from PIL import Image
        with Image.open(io.BytesIO(source)) as image:
            image.load()
            output = io.BytesIO()
            image.convert("RGBA").save(output, format="PNG", optimize=True)
            return output.getvalue()
    except Exception:
        raise HTTPException(503, "Role asset cannot be exported") from None


def _default_avatar_png() -> bytes:
    path = CORE_ROOT / "stella" / "roles" / "shiroha" / "assets" / "avatar.png"
    if not path.is_file():
        # N13: the release build has no built-in role; legacy packages get a plain neutral avatar.
        from PIL import Image
        output = io.BytesIO()
        Image.new("RGB", (256, 256), (225, 235, 246)).save(output, format="PNG")
        return output.getvalue()
    try:
        content = path.read_bytes()
    except OSError:
        raise HTTPException(503, "Default role avatar is unavailable") from None
    if _image_format(content) != "image/png":
        raise HTTPException(503, "Default role avatar is invalid")
    return content


def _read_stella_archive(raw: bytes) -> tuple[dict, dict[str, bytes]]:
    if len(raw) > MAX_ROLE_ZIP_BYTES:
        raise HTTPException(413, "Role package exceeds upload size limit")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except (zipfile.BadZipFile, OSError):
        raise HTTPException(422, "Invalid .stella package") from None
    with archive:
        infos = archive.infolist()
        file_infos = [item for item in infos if not item.is_dir()]
        if len(infos) > MAX_ROLE_FILES or sum(item.file_size for item in file_infos) > MAX_ROLE_EXPANDED_BYTES:
            raise HTTPException(413, "Role package exceeds archive limits")
        files: dict[str, bytes] = {}
        directories = set()
        for item in infos:
            name = item.filename.replace(chr(92), "/")
            if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name) or ".." in Path(name).parts:
                raise HTTPException(422, "Role package contains an unsafe path")
            if item.flag_bits & 1:
                raise HTTPException(422, "Encrypted role package entries are not supported")
            mode = (item.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise HTTPException(422, "Role package links are not supported")
            normalized = name.rstrip("/")
            if item.is_dir():
                if normalized not in STELLA_DIRECTORIES | {STICKER_STYLE_DIRECTORY}:
                    raise HTTPException(422, "Role package contains an unsupported directory")
                if normalized in directories:
                    raise HTTPException(422, "Role package contains duplicate paths")
                directories.add(normalized)
                continue
            if normalized not in STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES | _sticker_style_files():
                raise HTTPException(422, "Role package contains unsupported files")
            if normalized in files:
                raise HTTPException(422, "Role package contains duplicate paths")
            try:
                files[normalized] = archive.read(item)
            except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error):
                raise HTTPException(422, "Role package contains invalid data") from None
    missing = STELLA_REQUIRED_FILES - files.keys()
    if missing:
        raise HTTPException(422, "Role package is missing required files")
    try:
        manifest = json.loads(files["manifest.json"])
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(422, "Role package manifest is invalid") from None
    except RecursionError:
        raise HTTPException(422, "Role package manifest contains excessive nesting") from None
    from stella.roles import validate_manifest
    try:
        validate_manifest(manifest)
    except ValueError as exc:
        if str(exc) == "role_package_version_unsupported":
            raise role_error(422, "ROLE_PACKAGE_VERSION_UNSUPPORTED") from None
        raise role_error(422, "ROLE_PACKAGE_INVALID") from None
    if "notebook.json" in files:
        if manifest["stella_spec_version"] != "1.1.0":
            raise role_error(422, "ROLE_PACKAGE_VERSION_UNSUPPORTED")
        from app.role_notebook import read_notebook
        read_notebook(files["notebook.json"], manifest["role_id"])
    for field in ("name", "version", "author", "description", "created_at"):
        value = manifest.get(field)
        if not isinstance(value, str) or (field not in {"author", "description"} and not value.strip()) or len(value) > (10000 if field == "description" else 4000):
            raise HTTPException(422, "Role package manifest contains invalid fields")
    manifest["role_id"] = _safe_role_id(manifest.get("role_id"))
    try:
        created_at = datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, "Role package manifest timestamp is invalid") from None
    if created_at.tzinfo is None:
        raise HTTPException(422, "Role package manifest timestamp must include a timezone")
    try:
        files["persona/prompt.txt"].decode("utf-8")
        if not files["persona/prompt.txt"].strip():
            raise ValueError("Persona prompt must not be empty")
        for path in ("persona/rules.yaml", "world/schedule.yaml", "world/places.yaml"):
            value = load_yaml(files[path].decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("YAML document root must be a mapping")
    except (UnicodeDecodeError, yaml.YAMLError, ValueError):
        raise HTTPException(422, "Role package contains invalid text or YAML") from None
    except RecursionError:
        raise HTTPException(422, "Role package contains excessive nesting") from None
    for path in ("assets/avatar.png", "assets/illustration.png"):
        if path in files:
            _verify_image(files[path], "image/png")
    return manifest, files


def _validate_registry_directory(root: Path) -> tuple[dict, list[dict]]:
    """Validate a registered package directory without importing package Python."""
    root = Path(root)
    problems: list[dict] = []
    if _is_link(root) or not root.is_dir():
        return {"role_id": root.name, "name": root.name, "version": "0.0.0", "author": "未知作者", "description": ""}, [
            issue("PACKAGE_PATH_INVALID", "manifest.json", "角色包路径无效")
        ]
    manifest_path = root / "manifest.json"
    allowed_files = STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES | frozenset(ROLE_FILES) | LOCAL_ASSET_FILES | LOCAL_DRAFT_FILES | {"wechat_persona_prompt.override.txt"}
    # Within this one call, resolve the root once and check each shared prefix
    # (e.g. world/) once; nothing is cached across calls, files may change.
    resolved_root = root.resolve()
    prefix_ok: dict[Path, bool] = {}
    for name in allowed_files:
        current = root
        for part in Path(name).parts:
            current = current / part
            if current not in prefix_ok:
                prefix_ok[current] = not (_is_link(current) or (
                    current.exists() and not current.resolve().is_relative_to(resolved_root)))
            if not prefix_ok[current]:
                problems.append(issue("PACKAGE_PATH_INVALID", name, "角色包路径无效"))
                break
    if problems:
        return {"role_id": root.name, "name": root.name, "version": "0.0.0", "author": "未知作者", "description": ""}, problems
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            manifest = None
            problems.append(issue("PACKAGE_MANIFEST_INVALID", "manifest.json", "角色清单格式无效"))
        if not isinstance(manifest, dict):
            manifest = {"role_id": root.name, "name": root.name, "version": "0.0.0", "author": "未知作者", "description": ""}
        elif manifest.get("role_id") != root.name:
            problems.append(issue("PACKAGE_ROLE_ID_MISMATCH", "manifest.json", "角色 ID 与目录不一致", field="role_id"))
        if not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
            manifest["name"] = root.name
        for relpath in STELLA_REQUIRED_FILES - {"manifest.json"}:
            path = root / relpath
            if path.is_symlink() or not path.is_file():
                problems.append(issue("PACKAGE_REQUIRED_FILE_MISSING", relpath, "角色包缺少必要文件"))
        for relpath in ("persona/rules.yaml", "world/schedule.yaml", "world/places.yaml"):
            path = root / relpath
            if path.is_file() and not path.is_symlink():
                try:
                    if not isinstance(load_yaml(path.read_text(encoding="utf-8")), dict):
                        raise ValueError
                except (OSError, UnicodeError, yaml.YAMLError, ValueError):
                    problems.append(issue("PACKAGE_YAML_INVALID", relpath, "角色包 YAML 文件无效"))
        prompt = root / "persona/prompt.txt"
        if prompt.is_file() and not prompt.is_symlink():
            try:
                if not prompt.read_text(encoding="utf-8").strip():
                    problems.append(issue("PACKAGE_PERSONA_EMPTY", "persona/prompt.txt", "角色人设内容不能为空"))
            except (OSError, UnicodeError):
                problems.append(issue("PACKAGE_MANIFEST_INVALID", "persona/prompt.txt", "角色清单格式无效"))
        if not problems:
            file_names = STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES
            content = {name: (root / name).read_bytes() for name in file_names if (root / name).is_file()}
            try:
                _read_stella_archive(_archive_bytes(content))
                _validate_stella_semantics(manifest, content)
            except HTTPException as exc:
                if exc.status_code == 503:
                    raise
                problems.extend(exc.detail.get("issues", []) if isinstance(exc.detail, dict) else [])
                if not problems:
                    problems.append(issue("PACKAGE_ARCHIVE_INVALID", "manifest.json", "角色包格式无效"))
            if (root / "world/world.yaml").is_file():
                result = _strict_world_directory(root / "world")
                if not result.get("valid"):
                    problems.append(issue("PACKAGE_WORLD_STRICT_FAILED", "world/world.yaml", "角色世界严格校验失败"))
        return manifest, problems

    init_path = root / "__init__.py"
    if not init_path.is_file() or init_path.is_symlink():
        return {"role_id": root.name, "name": root.name, "version": "0.0.0", "author": "未知作者", "description": ""}, [
            issue("PACKAGE_MANIFEST_MISSING", "manifest.json", "角色清单文件缺失")
        ]
    manifest = {"role_id": root.name, "name": root.name, "version": "0.0.0", "author": "未知作者", "description": ""}
    try:
        tree = ast.parse(init_path.read_text(encoding="utf-8"))
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in {"ROLE_ID", "ROLE_VERSION", "ROLE_NAME", "ROLE_AUTHOR", "ROLE_DESCRIPTION"}:
                        values[target.id] = ast.literal_eval(node.value)
        if values.get("ROLE_ID") != root.name:
            problems.append(issue("PACKAGE_ROLE_ID_MISMATCH", "__init__.py", "角色 ID 与目录不一致", field="role_id"))
        manifest.update(name=values.get("ROLE_NAME") or root.name, version=str(values.get("ROLE_VERSION", "0.0.0")),
                        author=values.get("ROLE_AUTHOR", "Stella Core Team"), description=values.get("ROLE_DESCRIPTION", ""))
    except (OSError, UnicodeError, SyntaxError, ValueError):
        problems.append(issue("PACKAGE_MANIFEST_INVALID", "__init__.py", "角色清单格式无效"))
    for relpath in ROLE_FILES:
        path = root / relpath
        if path.is_symlink() or not path.is_file():
            problems.append(issue("PACKAGE_REQUIRED_FILE_MISSING", relpath, "角色包缺少必要文件"))
    try:
        persona = (root / "wechat_persona_prompt.py").read_text(encoding="utf-8")
        if not _validate_persona(persona, manifest["version"])["valid"]:
            problems.append(issue("PACKAGE_PERSONA_INVALID", "wechat_persona_prompt.py", "角色人设文件校验失败"))
    except (OSError, UnicodeError):
        pass
    try:
        world = load_yaml((root / "world/world.yaml").read_text(encoding="utf-8"))
        if not isinstance(world, dict) or world.get("role_id") != root.name:
            problems.append(issue("PACKAGE_ROLE_ID_MISMATCH", "world/world.yaml", "角色 ID 与目录不一致", field="role_id"))
    except (OSError, UnicodeError, yaml.YAMLError, ValueError):
        problems.append(issue("PACKAGE_YAML_INVALID", "world/world.yaml", "角色包 YAML 文件无效"))
    if not problems:
        strict = _strict_world_directory(root / "world")
        if not strict.get("valid", False):
            problems.append(issue("PACKAGE_WORLD_STRICT_FAILED", "world/world.yaml", "角色世界严格校验失败"))
    return manifest, problems


def _sticker_style_files() -> frozenset:
    from app.sticker_style import ARCHIVE_FILES
    return ARCHIVE_FILES


def _split_sticker_style(files: dict[str, bytes]) -> dict[str, bytes]:
    """Remove ``sticker_style/…`` from package files; validated separately (N12 §3)."""
    from app.sticker_style import validate_archive
    style = {name: files.pop(name) for name in list(files) if name.startswith("sticker_style/")}
    validate_archive(style)
    return style


def _decode_registry_archive(raw: bytes, sticker_style: dict | None = None) -> tuple[dict, dict[str, bytes], list[dict]]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            is_stella = "manifest.json" in archive.namelist()
    except (zipfile.BadZipFile, OSError):
        is_stella = False
    if is_stella:
        try:
            manifest, files = _read_stella_archive(raw)
        except HTTPException as exc:
            if exc.status_code != 422 or (isinstance(exc.detail, dict) and exc.detail.get("code") in {"ROLE_PACKAGE_VERSION_UNSUPPORTED", "NOTEBOOK_VERSION_UNSUPPORTED", "NOTEBOOK_INVALID"}):
                raise
            problems = _stella_archive_issues(raw)
            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems) from None
        style = _split_sticker_style(files)
        if sticker_style is not None:
            sticker_style.update(style)
        _validate_stella_semantics(manifest, files)
        return manifest, files, []
    role_id, version, text_files = _read_role_archive(raw)
    files = {name: value.encode("utf-8") for name, value in text_files.items()}
    problems = _validate_imported_role_files(files)
    if problems:
        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems)
    manifest = {"stella_spec_version": STELLA_SPEC_VERSION, "role_id": role_id, "name": role_id,
                "version": version, "author": "未知作者", "description": f"{role_id} {version}",
                "created_at": datetime.now(timezone(timedelta(hours=8))).isoformat()}
    files.update(_legacy_data_files(files, manifest, _default_avatar_png()))
    _validate_stella_semantics(manifest, files)
    return (
        manifest, files,
        [{"code": "LEGACY_METADATA_DEFAULTED", "message": "旧 ZIP 缺少展示字段，已使用角色 ID 和版本号填充"}],
    )


def _archive_file_count(raw: bytes) -> int:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return sum(1 for entry in archive.infolist() if not entry.is_dir())


def _archive_bytes(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()


def _legacy_data_files(source_files, manifest, avatar):
    """Legacy code is only parsed for literals; the runnable persona is data-only."""
    prompt_source = source_files["wechat_persona_prompt.py"].decode("utf-8")
    override = source_files.get("wechat_persona_prompt.override.txt")
    prompt_text = override.decode("utf-8").strip() if override else _persona_text(prompt_source)
    world_data = load_yaml(source_files["world/world.yaml"])
    if not isinstance(world_data, dict) or not isinstance(world_data.get("slot_definition"), list):
        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_YAML_INVALID", "world/world.yaml", "角色包 YAML 文件无效")])
    voice_rules = ""
    for node in ast.parse(prompt_source).body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "WECHAT_VOICE_RULES" for target in node.targets):
            voice_rules = _safe_persona_literal(node.value)
            if voice_rules is None:
                try:
                    voice_rules = ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_PERSONA_INVALID", "wechat_persona_prompt.py", "角色人设文件校验失败")]) from None
    schedule = {key: world_data[key] for key in ("timezone_name", "day_boundary_minute", "slot_definition", "school", "seasons", "weather") if key in world_data}
    result = {"manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2).encode(),
              "persona/prompt.txt": prompt_text.encode("utf-8"),
              "persona/rules.yaml": yaml.safe_dump({"rules": voice_rules}, allow_unicode=True).encode("utf-8"),
              "world/schedule.yaml": yaml.safe_dump(schedule, allow_unicode=True, sort_keys=False).encode("utf-8"),
              "world/places.yaml": yaml.safe_dump({"places": world_data.get("places", [])}, allow_unicode=True, sort_keys=False).encode("utf-8"),
              "assets/avatar.png": avatar}
    result.update({name: source_files[name] for name in LEGACY_WORLD_FILES if name in source_files})
    return result


def _validate_stella_semantics(manifest: dict, files: dict[str, bytes]) -> None:
    """Validate data-only packages using the same loader used by activation."""
    from stella.roles import load_role_package
    from stella.proactive.world import RoleWorld
    try:
        import inspect
        if "root" not in inspect.signature(RoleWorld.load).parameters:
            raise role_error(503, "SERVICE_UNAVAILABLE")
        with tempfile.TemporaryDirectory(prefix="stella-role-validate-") as temp_dir:
            root = Path(temp_dir) / manifest["role_id"]
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            load_role_package(manifest["role_id"], override_path=root)
            RoleWorld.load(manifest["role_id"], root=root, allow_proposed=False)
    except HTTPException:
        raise
    except (ValueError, KeyError, OSError, TypeError, RecursionError, yaml.YAMLError):
        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[
            issue("PACKAGE_WORLD_STRICT_FAILED", "world/schedule.yaml", "角色世界严格校验失败")]) from None


def _stella_archive_issues(raw: bytes) -> list[dict]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = {item.filename.rstrip("/") for item in archive.infolist() if not item.is_dir()}
            files = {name: archive.read(name) for name in names if name in STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES}
    except (zipfile.BadZipFile, OSError, KeyError, RuntimeError, EOFError, zlib.error):
        return [issue("PACKAGE_ARCHIVE_INVALID", "manifest.json", "角色包格式无效")]
    problems = [issue("PACKAGE_REQUIRED_FILE_MISSING", name, "角色包缺少必要文件")
                for name in sorted(STELLA_REQUIRED_FILES - names)]
    if problems:
        return problems
    try:
        manifest = json.loads(files["manifest.json"])
        if not isinstance(manifest, dict) or manifest.get("stella_spec_version") not in {"1.0.0", "1.1.0"}:
            return [issue("PACKAGE_MANIFEST_INVALID", "manifest.json", "角色清单格式无效")]
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        return [issue("PACKAGE_MANIFEST_INVALID", "manifest.json", "角色清单格式无效")]
    for path in ("persona/rules.yaml", "world/schedule.yaml", "world/places.yaml"):
        try:
            if not isinstance(load_yaml(files[path].decode("utf-8")), dict):
                raise ValueError
        except (UnicodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
            mark = getattr(exc, "problem_mark", None)
            problems.append(issue("PACKAGE_YAML_INVALID", path, "角色包 YAML 文件无效",
                                  line=mark.line + 1 if mark else None, column=mark.column + 1 if mark else None))
    if not files.get("persona/prompt.txt", b"").strip():
        problems.append(issue("PACKAGE_PERSONA_EMPTY", "persona/prompt.txt", "角色人设内容不能为空"))
    return problems or [issue("PACKAGE_ARCHIVE_INVALID", "manifest.json", "角色包格式无效")]


def _validate_imported_role_files(files: dict[str, bytes]) -> list[dict]:
    """Run Core's strict checker over legacy ZIP worlds in an isolated directory."""
    if "__init__.py" not in files:
        return []
    try:
        with tempfile.TemporaryDirectory(prefix="stella-role-package-check-") as temp_dir:
            root = Path(temp_dir) / "role"
            for name, content in files.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            result = _strict_world_directory(root / "world")
        if result.get("valid"):
            return []
    except HTTPException:
        raise
    except (OSError, ValueError):
        pass
    return [issue("PACKAGE_WORLD_STRICT_FAILED", "world/world.yaml", "角色世界严格校验失败")]


def _modified(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _atomic_save(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".bak")
    if path.exists():
        backup_tmp = backup.with_name(backup.name + ".tmp")
        backup_tmp.write_bytes(path.read_bytes())
        os.replace(backup_tmp, backup)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return backup


def _validate_persona(content: str, expected_version: str = "2.4.0") -> dict:
    errors = []
    try:
        tree = ast.parse(content)
        compile(tree, "wechat_persona_prompt.py", "exec")
    except SyntaxError as exc:
        return {"valid": False, "errors": [{"line": exc.lineno or 1, "column": max(0, (exc.offset or 1) - 1),
                                             "message": exc.msg, "severity": "error"}], "warnings": []}
    classes = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    functions = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assignments = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = _safe_persona_literal(node.value)
                    if assignments[target.id] is None:
                        try:
                            assignments[target.id] = ast.literal_eval(node.value)
                        except (ValueError, TypeError):
                            pass
    if "WeChatVoiceState" not in classes:
        errors.append({"line": 1, "column": 0, "message": "WeChatVoiceState class is required", "severity": "error"})
    composers = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == "WeChatVoicePromptComposer"]
    has_builder = any(isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name in {"build", "build_prompt"}
                      for composer in composers for child in composer.body)
    if "build_prompt" not in functions and not has_builder:
        errors.append({"line": 1, "column": 0, "message": "WeChatVoicePromptComposer.build method is required", "severity": "error"})
    if assignments.get("SHIROHA_VOICE_VERSION") != expected_version:
        errors.append({"line": 1, "column": 0, "message": "SHIROHA_VOICE_VERSION must match bundled ROLE_VERSION", "severity": "error"})
    elif not isinstance(assignments.get("SHIROHA_VOICE_FINAL"), str) or not assignments.get("SHIROHA_VOICE_FINAL", "").strip():
        errors.append({"line": 1, "column": 0, "message": "SHIROHA_VOICE_FINAL must be a non-empty literal string", "severity": "error"})
    return {"valid": not errors, "errors": errors, "warnings": []}


def _world_validation(content: str, file_name: str, role_id: str) -> dict:
    issue_files = {
        "world": "world/world.yaml",
        "activities": "world/activities.yaml",
        "festivals": "world/festivals.yaml",
        "culture_festival": "world/culture_festival.yaml",
        "mates": "world/mates.yaml",
        "schedule": "world/schedule.yaml",
        "places": "world/places.yaml",
    }
    file = issue_files[file_name]
    try:
        value = yaml.safe_load(content)
        node = yaml.compose(content, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        return {"valid": False, "errors": [{
            "file": file, "line": mark.line + 1 if mark else None,
            "column": mark.column + 1 if mark else None, "severity": "error",
            "code": "WORLD_YAML_INVALID", "message": "世界 YAML 语法无效",
        }], "warnings": []}
    errors = []
    if not isinstance(value, dict):
        mark = node.start_mark if node is not None else None
        errors.append({
            "file": file, "line": mark.line + 1 if mark else None,
            "column": mark.column + 1 if mark else None, "severity": "error",
            "code": "WORLD_MAPPING_REQUIRED", "message": "世界 YAML 内容必须是映射",
        })
        return {"valid": False, "errors": errors, "warnings": []}
    required_roots = {"activities": "activities", "festivals": "festivals", "culture_festival": "activities", "mates": "mates",
                      "schedule": "slot_definition", "places": "places"}
    if file_name == "world":
        locations = {key.value: key.start_mark for key, _item in node.value
                     if isinstance(key, yaml.ScalarNode)} if node is not None else {}
        if value.get("role_id") != role_id:
            mark = locations.get("role_id")
            errors.append({
                "file": file, "line": mark.line + 1 if mark else None,
                "column": mark.column + 1 if mark else None, "severity": "error",
                "code": "WORLD_ROLE_ID_MISMATCH", "message": "世界角色 ID 与当前角色不一致",
            })
        if "world_version" not in value:
            mark = node.start_mark if node is not None else None
            errors.append({
                "file": file, "line": mark.line + 1 if mark else None,
                "column": mark.column + 1 if mark else None, "severity": "error",
                "code": "WORLD_VERSION_REQUIRED", "message": "世界版本字段缺失",
            })
    else:
        required = required_roots[file_name]
        if required not in value:
            mark = node.start_mark if node is not None else None
            errors.append({
                "file": file, "line": mark.line + 1 if mark else None,
                "column": mark.column + 1 if mark else None, "severity": "error",
                "code": "WORLD_FIELD_REQUIRED", "message": "世界文件缺少必要字段",
            })
        elif file_name in {"schedule", "places"} and not isinstance(value[required], list):
            errors.append({
                "file": file, "line": None, "column": None, "severity": "error",
                "code": "WORLD_FIELD_REQUIRED", "message": "世界文件缺少必要字段",
            })
    if file_name == "schedule" and not errors:
        from app.role_schedule import valid_schedule
        if not valid_schedule(value):
            errors.append({"file": file, "line": None, "column": None, "severity": "error",
                           "code": "WORLD_SCHEDULE_INVALID", "message": "作息字段类型、时区或时段无效"})
    return {"valid": not errors, "errors": errors, "warnings": []}


def _world_strict(role_id: str, runtime=None) -> dict:
    package_root = _role_dir(role_id, runtime)
    if (package_root / "manifest.json").is_file():
        return _strict_world_validation(_strict_world_package(package_root, role_id))
    root = package_root / "world"
    tool_path = CORE_ROOT / "tools" / "check_role_world.py"
    spec = importlib.util.spec_from_file_location("stella_check_role_world", tool_path)
    if spec is None or spec.loader is None:
        raise HTTPException(503, "Strict world validator is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.validate_world_directory(root, strict=True)
    return _strict_world_validation(result)


def _strict_world_package(root: Path, role_id: str) -> dict:
    try:
        legacy_world = root / "world" / "world.yaml"
        if legacy_world.is_file():
            return _strict_world_directory(legacy_world.parent)
        from stella.roles import load_role_package
        from stella.proactive.world import RoleWorld
        load_role_package(role_id, override_path=root)
        world = RoleWorld.load(role_id, root=root, allow_proposed=False)
        return {"valid": True, "errors": [], "pending": [],
                "statistics": {"activities": 0, "festivals": 0, "entities": 0,
                               "places": len(world.data.get("places", []))}}
    except (ValueError, KeyError, OSError, TypeError, yaml.YAMLError):
        return {"valid": False, "errors": ["schedule.yaml:角色世界严格校验失败"], "pending": [],
                "statistics": {}}


def _read_world_document(role_id: str, file_name: str, runtime):
    with PACKAGE_FILE_LOCK:
        root = _role_dir(role_id, runtime)
        path = root / "world" / WORLD_FILES[file_name]
        if not path.is_file():
            raise role_error(404, "ROLE_NOT_FOUND")
        return path.read_text(encoding="utf-8"), _modified(path)


def _write_world_document(registry, role_id: str, file_name: str, content: str, desktop):
    with PACKAGE_FILE_LOCK:
        record = registry.require_role(role_id)
        root = registry.package_path(role_id)
        relative = "world/" + WORLD_FILES[file_name]
        if not (root / relative).is_file():
            raise role_error(404, "ROLE_NOT_FOUND")
        files = registry.package_files(role_id)
        files[relative] = content.encode("utf-8")
        # A wizard draft is validated one document at a time; finalize checks the whole package.
        if record["status"] != "draft":
            with tempfile.TemporaryDirectory(prefix="stella-world-validate-") as temp_dir:
                candidate_root = Path(temp_dir) / "package"
                import shutil
                shutil.copytree(root, candidate_root)
                (candidate_root / relative).write_text(content, encoding="utf-8")
                result = (_strict_world_package(candidate_root, role_id)
                          if (candidate_root / "manifest.json").is_file()
                          else _strict_world_directory(candidate_root / "world"))
            if not result["valid"]:
                strict_validation = _strict_world_validation(result)
                raise role_error(422, "INVALID_INPUT", issues=strict_validation["errors"] + strict_validation["warnings"])
        pending = registry.save_documents(role_id, files, desktop, "world", "世界设定已修改")
        registry.refresh_validation(role_id)
        return {"pending_revision": pending["revision"],
                "requires_restart": registry.require_role(role_id)["status"] == "active"}


def _strict_world_validation(result: dict) -> dict:
    stats = result.get("statistics", {})
    files = [f"world/{name}" for name in WORLD_FILES.values()]
    issue_file = lambda item: next((relative for relative in files
                                    if item.startswith(Path(relative).name + ":")), "world/world.yaml")
    errors = [{"file": issue_file(item),
               "line": None, "column": None, "severity": "error", "code": "WORLD_STRICT_VALIDATION_FAILED",
               "message": "世界内容未通过严格校验"} for item in result["errors"]]
    warnings = [{"file": issue_file(item),
                 "line": None, "column": None, "severity": "warning", "code": "WORLD_STRICT_VALIDATION_PENDING",
                 "message": "世界内容仍有待确认项"} for item in result["pending"]]
    return {"valid": result["valid"], "errors": errors, "warnings": warnings,
            "statistics": {"activities_count": stats.get("activities", 0), "festivals_count": stats.get("festivals", 0),
                           "entities_count": stats.get("entities", 0), "locations_count": stats.get("places", 0)}}


@router.get("/list")
async def list_role_packages(request: Request):
    runtime_for(request)
    return envelope(request, await run_in_threadpool(_list_role_packages))


@router.get("/contexts")
async def list_role_contexts(request: Request):
    runtime = runtime_for(request)
    registry = await run_in_threadpool(registry_for, runtime)
    items = await run_in_threadpool(registry.list_contexts)
    active_role_id = await run_in_threadpool(registry.active_role_id)
    return envelope(request, {"items": items, "active_role_id": active_role_id})


@router.get("/imports")
async def list_imported_role_packages(request: Request, page: int = Query(1, ge=1, le=10000),
                                     pageSize: int = Query(20, ge=1, le=100)):
    items = await run_in_threadpool(desktop_for(request).list, "role_import", "desktop")
    public_items = [{key: value for key, value in item.items() if key != "archive_base64"} for item in items]
    return envelope(request, page_items(public_items, page, pageSize))


@router.get("/imports/{import_id}/export")
async def export_imported_role_package(import_id: str, request: Request):
    item = await run_in_threadpool(desktop_for(request).get, "role_import", "desktop", import_id)
    try:
        raw = base64.b64decode(item["archive_base64"], validate=True)
    except (KeyError, ValueError, binascii.Error):
        raise HTTPException(500, "Stored role archive is invalid") from None
    if hashlib.sha256(raw).hexdigest() != item.get("sha256"):
        raise HTTPException(500, "Stored role archive integrity check failed")
    extension = ".sor"
    return Response(raw, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="role-import-{import_id}{extension}"'})


def runtime_for(request: Request):
    from app.desktop import runtime_for as require_runtime
    return require_runtime(request)


def registry_for(runtime) -> RoleRegistryStore:
    bundled_root = Path(ROLE_ROOT).resolve()
    registry = getattr(runtime, "_api_role_registry", None)
    if registry is None or registry.bundled_root != bundled_root:
        registry = RoleRegistryStore(runtime, bundled_root=bundled_root)
        # The runtime owns the SQLite connection and survives API requests;
        # keeping one registry avoids rebuilding the migration/catalog guard on
        # every route while connection identity still invalidates its caches.
        setattr(runtime, "_api_role_registry", registry)
    registry.ensure_migrated()
    return registry


async def registry_async(runtime) -> RoleRegistryStore:
    """async 路由用这个：registry_for 会跑迁移（取注册表锁与 store 锁、执行 SQL），
    在事件循环上直接调用时，锁一被别的请求占着，整个 API 都会卡死（F13 B1）。"""
    return await run_in_threadpool(registry_for, runtime)


def _list_role_packages():
    root = ROLE_ROOT / "shiroha"
    if not (root / "__init__.py").is_file():
        return []  # N13: the release build bundles no role package
    metadata = ast.parse((root / "__init__.py").read_text(encoding="utf-8"))
    values = {}
    for node in metadata.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"ROLE_ID", "ROLE_VERSION"}:
                    values[target.id] = ast.literal_eval(node.value)
    prompt_path = root / "wechat_persona_prompt.py"
    content = prompt_path.read_text(encoding="utf-8")
    override = prompt_path.with_name("wechat_persona_prompt.override.txt")
    if override.is_file():
        content = _persona_source_with_text(content, override.read_text(encoding="utf-8").strip())
        prompt_modified = _modified(override)
    else:
        prompt_modified = _modified(prompt_path)
    files = [{"name": name, "modified_at": _modified(root / "world" / name)}
             for name in WORLD_FILES.values() if (root / "world" / name).is_file()]
    return [{"role_id": values["ROLE_ID"], "role_version": values["ROLE_VERSION"],
             "voice_version": values["ROLE_VERSION"], "created_at": _modified(root / "__init__.py"),
             "last_modified": prompt_modified, "persona_preview": _persona_text(content)[:100],
             "world_files": [item["name"] for item in files], "catalog_only": True,
             "activation_supported": False, "applied": False}]


@router.get("/{role_id}/persona-prompt")
async def get_persona_prompt(role_id: str, request: Request):
    from app.role_studio import _read_locked
    runtime = runtime_for(request)
    data = await run_in_threadpool(_read_locked, await registry_async(runtime), role_id, "persona")
    return envelope(request, {"role_id": role_id, **data})


@router.post("/{role_id}/persona-prompt/validate")
async def validate_persona_prompt(role_id: str, payload: PersonaUpdate, request: Request):
    from app.role_studio import _read_locked, _validate_document
    runtime = runtime_for(request)
    current = await run_in_threadpool(_read_locked, await registry_async(runtime), role_id, "persona")
    if payload.version != current["version"]:
        raise role_error(409, "CONFLICT")
    return envelope(request, await run_in_threadpool(_validate_document, "persona", payload.content))


@router.post("/{role_id}/persona-prompt/update")
async def update_persona_prompt(role_id: str, payload: PersonaUpdate, request: Request):
    from app.role_studio import _update_document
    runtime = runtime_for(request)
    registry = await registry_async(runtime)
    data = await run_in_threadpool(_update_document, registry, desktop_for(request), role_id,
                                   "persona", payload.content, payload.version)
    return envelope(request, {"role_id": role_id, **data})


@router.get("/{role_id}/world/{file_name}")
async def get_world_file(role_id: str, file_name: str, request: Request):
    runtime = runtime_for(request)
    if file_name not in WORLD_FILES:
        raise HTTPException(404, "World file not found")
    content, modified = await run_in_threadpool(_read_world_document, role_id, file_name, runtime)
    return envelope(request, {"role_id": role_id, "file_name": file_name, "content": content, "last_modified": modified})


@router.post("/{role_id}/world/{file_name}/validate")
async def validate_world_file(role_id: str, file_name: str, payload: TextContent, request: Request):
    runtime = runtime_for(request)
    if file_name not in WORLD_FILES:
        raise HTTPException(404, "World file not found")
    # _role_dir 会查注册表（取锁 + SQL），只能在线程池里做（F13 B1）
    await run_in_threadpool(_role_dir, role_id, runtime)
    return envelope(request, await run_in_threadpool(_world_validation, payload.content, file_name, role_id))


@router.post("/{role_id}/world/validate-strict")
async def validate_world_strict(role_id: str, request: Request):
    runtime = runtime_for(request)
    await run_in_threadpool(_role_dir, role_id, runtime)
    return envelope(request, await run_in_threadpool(_world_strict, role_id, runtime))


@router.post("/{role_id}/world/{file_name}/update")
async def update_world_file(role_id: str, file_name: str, payload: TextContent, request: Request):
    runtime = runtime_for(request)
    if file_name not in WORLD_FILES:
        raise HTTPException(404, "World file not found")
    registry = await registry_async(runtime)
    validation = await run_in_threadpool(_world_validation, payload.content, file_name, role_id)
    if not validation["valid"]:
        raise role_error(422, "INVALID_INPUT", issues=validation["errors"])
    saved = await run_in_threadpool(_write_world_document, registry, role_id, file_name, payload.content, desktop_for(request))
    message = "世界文件已保存，重新加载当前伴侣后生效" if saved["requires_restart"] else "世界文件已保存，下次启用该角色时生效"
    return envelope(request, {"success": True, "message": message,
                              "validation_status": "valid", "applied": False, **saved})


def _strict_world_directory(directory: Path) -> dict:
    tool_path = CORE_ROOT / "tools" / "check_role_world.py"
    spec = importlib.util.spec_from_file_location("stella_check_role_world_candidate", tool_path)
    if spec is None or spec.loader is None:
        raise HTTPException(503, "Strict world validator is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest_path = directory.parent / "manifest.json"
    profile = "shiroha-v1"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        profile = manifest.get("world_validation_profile", profile)
    return module.validate_world_directory(directory, strict=True, profile=profile)


async def _bounded_request_body(request: Request, limit: int) -> bytes:
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, "Role upload exceeds size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _multipart_file(raw: bytes, content_type: str) -> bytes:
    try:
        headers = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii")
        message = BytesParser(policy=policy.default).parsebytes(headers + raw)
        for part in message.iter_parts():
            params = part.get_params(header="content-disposition", failobj=[])
            name = next((value for key, value in params if key == "name"), None)
            filename = next((value for key, value in params if key == "filename"), None)
            if part.get_content_disposition() == "form-data" and name in {"file", "package"} and filename:
                value = part.get_payload(decode=True)
                if isinstance(value, bytes):
                    return value
    except (ValueError, UnicodeError):
        pass
    raise HTTPException(422, "Multipart request must include a ZIP file field named file")


@router.post("/import", status_code=201)
async def import_role_package(request: Request, on_conflict: str | None = Query(None, pattern="^(new_version|new_role)$")):
    runtime = runtime_for(request)
    from app import role_package_stickers as package_stickers
    # D30 §4.1: the upload goes to a temporary file, never whole into memory.
    package_path, fields = await package_stickers.receive_upload(
        request, runtime, package_stickers.MAX_PACKAGE_BYTES, MAX_MULTIPART_OVERHEAD)
    try:
        return await _import_role_package_file(request, runtime, package_path, fields, on_conflict)
    finally:
        await run_in_threadpool(package_stickers.remove, package_path)


async def _import_role_package_file(request: Request, runtime, package_path: Path, fields: dict[str, bytes],
                                    on_conflict: str | None):
    from app import role_package_stickers as package_stickers
    try:
        restore_text = fields.get("restore_retained_data", b"false").decode("utf-8")
        if restore_text not in {"true", "false"}:
            raise ValueError
        restore = restore_text == "true"
        confirmation = fields.get("confirm_role_id")
        confirm_role_id = confirmation.decode("utf-8") if confirmation else None
    except (UnicodeError, ValueError):
        raise role_error(422, "INVALID_INPUT") from None
    try:
        raw, sticker_entries, sticker_file_count = await run_in_threadpool(
            package_stickers.split_package, package_path, MAX_ROLE_ZIP_BYTES, MAX_ROLE_FILES, MAX_ROLE_EXPANDED_BYTES)
        style_files: dict[str, bytes] = {}
        manifest, files, warnings = await run_in_threadpool(_decode_registry_archive, raw, style_files)
        file_count = sticker_file_count if sticker_entries is not None else await run_in_threadpool(_archive_file_count, raw)
    except HTTPException as exc:
        if exc.status_code != 422:
            raise
        if isinstance(exc.detail, dict) and exc.detail.get("code") in {"ROLE_PACKAGE_INVALID", "ROLE_PACKAGE_VERSION_UNSUPPORTED", "NOTEBOOK_VERSION_UNSUPPORTED", "NOTEBOOK_INVALID"}:
            raise
        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_ARCHIVE_INVALID", "manifest.json", "角色包格式无效")]) from None
    if sticker_entries:
        await run_in_threadpool(package_stickers.ensure_space, runtime, package_stickers.expanded_bytes(sticker_entries))
    registry = await run_in_threadpool(registry_for, runtime)
    value = await run_in_threadpool(registry.upsert_import, manifest, files, on_conflict=on_conflict,
                                   restore_retained_data=restore, confirm_role_id=confirm_role_id)
    if style_files:
        from app.sticker_style import import_files
        await run_in_threadpool(import_files, runtime, value["role_id"], style_files)
    warnings = list(warnings)
    sticker_result = None
    if sticker_entries is not None:
        # D30 §4.3 item 4: the role is the main thing; a failed sticker write keeps it.
        try:
            counts = await run_in_threadpool(package_stickers.write_into_role, request.app, runtime,
                                             value["role_id"], package_path, sticker_entries)
        except (HTTPException, OSError) as exc:
            code = exc.detail.get("code") if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else None
            logger.warning("role_package_stickers_not_imported", extra={"role_id": value["role_id"], "error_type": type(exc).__name__, "reason": code})
            warnings.append({"code": "STICKERS_NOT_IMPORTED", "reason": code or type(exc).__name__,
                             "message": "角色已导入，表情包没导进来，可以再导一次"})
        else:
            sticker_result = {key: counts[key] for key in ("imported", "duplicate", "skipped")}
            if counts["skipped"]:
                warnings.append({"code": "STICKER_SKIPPED", "count": counts["skipped"], "reasons": counts["skipped_reasons"],
                                 "message": f"有 {counts['skipped']} 张表情图片损坏，已跳过"})
            if counts["imported"]:
                from app.stickers import reload_if_active
                await reload_if_active(request.app, value["role_id"])
    result = {**value, "role": value, "file_count": file_count,
              "role_version": value["version"], "applied": False, "stickers": sticker_result}
    if warnings:
        result["details"] = {"warnings": warnings}
    return envelope(request, result)


def _export_registry_files(runtime, role_id: str) -> dict[str, bytes]:
    registry = registry_for(runtime)
    record = registry.require_role(role_id)
    if record["status"] == "draft":
        raise role_error(409, "ROLE_DRAFT_CANNOT_EXPORT")
    root = registry.package_path(role_id)
    source_files = registry.package_files(role_id)
    if "persona/prompt.txt" in source_files and "world/schedule.yaml" in source_files:
        files = {name: content for name, content in source_files.items() if name in STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES}
    else:
        prompt_source = source_files.get("wechat_persona_prompt.py", b"").decode("utf-8")
        prompt_override = source_files.get("wechat_persona_prompt.override.txt")
        prompt_text = prompt_override.decode("utf-8").strip() if prompt_override else _persona_text(prompt_source)
        world_data = load_yaml(source_files.get("world/world.yaml", b""))
        if not isinstance(world_data, dict) or not isinstance(world_data.get("slot_definition"), list):
            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_YAML_INVALID", "world/world.yaml", "角色包 YAML 文件无效")])
        voice_rules = []
        for node in ast.parse(prompt_source).body:
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "WECHAT_VOICE_RULES" for target in node.targets):
                voice_rules = _safe_persona_literal(node.value)
                if voice_rules is None:
                    try:
                        voice_rules = ast.literal_eval(node.value)
                    except (ValueError, TypeError):
                        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_PERSONA_INVALID", "wechat_persona_prompt.py", "角色人设文件校验失败")]) from None
        schedule = {"timezone_name": world_data.get("timezone_name", "Asia/Shanghai"),
                    "day_boundary_minute": world_data.get("day_boundary_minute", 0),
                    "slot_definition": world_data["slot_definition"], "school": world_data.get("school", {})}
        files = {"persona/prompt.txt": prompt_text.encode("utf-8"),
                 "persona/rules.yaml": yaml.safe_dump({"rules": voice_rules}, allow_unicode=True).encode("utf-8"),
                 "world/schedule.yaml": yaml.safe_dump(schedule, allow_unicode=True, sort_keys=False).encode("utf-8"),
                 "world/places.yaml": yaml.safe_dump({"places": world_data.get("places", [])}, allow_unicode=True, sort_keys=False).encode("utf-8")}
        avatar = root / "assets/avatar.png"
        if not avatar.is_file():
            raise role_error(503, "SERVICE_UNAVAILABLE")
        files["assets/avatar.png"] = avatar.read_bytes()
    files.update({k:v for k,v in source_files.items() if k in LEGACY_WORLD_FILES or k == "notebook.json"})
    from app.sticker_style import export_files
    files.update(export_files(runtime, role_id))
    if "persona/rules.yaml" in source_files:
        files["persona/rules.yaml"] = source_files["persona/rules.yaml"]
    manifest = json.loads(source_files["manifest.json"]) if "manifest.json" in source_files else {"stella_spec_version": STELLA_SPEC_VERSION, "role_id": role_id, "name": record["name"], "version": record["version"], "author": record["author"], "description": record["description"], "created_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")}
    if "notebook.json" in files:
        from app.role_notebook import read_notebook, source_revision, encode
        notebook = read_notebook(files["notebook.json"],role_id)
        matched = notebook["base_source_revision"] == source_revision(source_files,record)
        manifest.update(stella_spec_version="1.1.0",minimum_reader_version="1.1.0",world_validation_profile=manifest.get("world_validation_profile","shiroha-v1"))
        if matched:
            notebook["base_source_revision"] = source_revision(files,record)
        files["notebook.json"] = encode(notebook)
    files["manifest.json"] = json.dumps(manifest,ensure_ascii=False,indent=2).encode("utf-8")
    for asset_type in ("avatar", "illustration"):
        asset = _asset_png(runtime, role_id, asset_type)
        if asset is not None:
            files[f"assets/{asset_type}.png"] = asset
    return files


@router.get("/{role_id}/export")
async def export_role_package(role_id: str, request: Request, include_stickers: bool = Query(False)):
    runtime = runtime_for(request)
    files = await run_in_threadpool(_export_registry_files, runtime, role_id)
    if include_stickers:
        from app import role_package_stickers as package_stickers
        entries = await run_in_threadpool(package_stickers.export_entries, request.app, runtime, role_id)
        if entries:
            if len(files) > MAX_ROLE_FILES or sum(map(len, files.values())) > MAX_ROLE_EXPANDED_BYTES:
                raise HTTPException(413, "Exported role package exceeds archive limits")
            # D30 §2: written to a temporary file and streamed, removed after the response.
            path = await run_in_threadpool(package_stickers.new_temp_path, runtime, "export")
            try:
                skipped = await run_in_threadpool(package_stickers.write_package, path, files, entries)
            except BaseException:
                await run_in_threadpool(package_stickers.remove, path)
                raise
            return FileResponse(path, media_type="application/zip", headers={
                "Content-Disposition": f'attachment; filename="role-{role_id}.sor"',
                "X-Stella-Stickers-Skipped": str(skipped)},
                background=BackgroundTask(package_stickers.remove, path))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    raw = buffer.getvalue()
    if len(raw) > MAX_ROLE_ZIP_BYTES or sum(map(len, files.values())) > MAX_ROLE_EXPANDED_BYTES:
        raise HTTPException(413, "Exported role package exceeds archive limits")
    return Response(raw, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="role-{role_id}.sor"'})


@router.post("/studio/ai-complete")
async def ai_complete_role_field(payload: RoleAIComplete, request: Request):
    from app.role_ai import complete_role_field
    return await complete_role_field(request, payload)


@router.post("/{role_id}/assets/upload", status_code=201)
async def upload_role_asset(role_id: str, request: Request):
    runtime = runtime_for(request)
    role_id = _safe_role_id(role_id)
    registry = await registry_async(runtime)
    record = await run_in_threadpool(registry.require_role, role_id)
    if record["status"] == "retained":
        raise role_error(404, "ROLE_NOT_FOUND")
    content_type = request.headers.get("content-type", "")
    if content_type.split(";", 1)[0].strip().casefold() != "multipart/form-data":
        raise HTTPException(415, "Role asset upload must use multipart/form-data")
    raw = await _bounded_request_body(request, max(ASSET_LIMITS.values()) + MAX_MULTIPART_OVERHEAD)
    try:
        fields = await run_in_threadpool(_multipart_fields, raw, content_type)
    except HTTPException as exc:
        if exc.status_code == 422:
            raise _asset_input_error("file") from None
        raise
    asset_field = fields.get("type")
    file_field = fields.get("file")
    if asset_field is None or file_field is None or asset_field[1] is not None or file_field[1] is None:
        raise _asset_input_error("file")
    try:
        asset_type = asset_field[0].decode("utf-8").strip()
    except UnicodeDecodeError:
        raise _asset_input_error("type", "ASSET_TYPE_INVALID", "素材类型无效") from None
    if asset_type not in ASSET_LIMITS:
        raise _asset_input_error("type", "ASSET_TYPE_INVALID", "素材类型无效")
    image_data, mime_type, _ = file_field
    if len(image_data) > ASSET_LIMITS[asset_type]:
        raise HTTPException(413, "Role image exceeds the size limit")
    if mime_type not in IMAGE_TYPES:
        raise HTTPException(415, "Supported images are PNG, JPEG and WebP")
    try:
        await run_in_threadpool(_verify_image, image_data, mime_type)
    except HTTPException as exc:
        if exc.status_code == 422:
            raise _asset_input_error("file", "ASSET_FILE_INVALID", "素材图片文件无效") from None
        raise
    directory = await run_in_threadpool(_asset_directory, runtime, role_id)
    extension = IMAGE_TYPES[mime_type]
    await run_in_threadpool(_store_asset, directory, asset_type, image_data, extension)
    path = directory / f"{asset_type}.{extension}"
    updated_at = datetime.fromtimestamp(path.stat().st_mtime, timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")
    return envelope(request, {"role_id": role_id, "type": asset_type,
                              "url": f"/api/v1/roles/{role_id}/assets/{asset_type}",
                              "content_type": mime_type, "updated_at": updated_at})


@router.get("/{role_id}/assets/{asset_type}")
async def get_role_asset(role_id: str, asset_type: str, request: Request):
    runtime = runtime_for(request)
    role_id = _safe_role_id(role_id)
    if asset_type not in ASSET_LIMITS:
        raise role_error(404, "NOT_FOUND")
    registry = await registry_async(runtime)
    record = await run_in_threadpool(registry.get_role, role_id)
    if record is None or record["status"] == "retained":
        raise role_error(404, "ROLE_NOT_FOUND")
    found = None
    for directory in await run_in_threadpool(registry.asset_directories, record):
        found = find_asset(directory, asset_type)
        if found is not None:
            break
    if found is None:
        raise role_error(404, "NOT_FOUND")
    path, mime_type = found
    stat_result = path.stat()
    content = await run_in_threadpool(path.read_bytes)
    etag = f'"{hashlib.sha256(content).hexdigest()}"'
    headers = {
        "Cache-Control": "no-cache",
        "ETag": etag,
        "Last-Modified": formatdate(stat_result.st_mtime, usegmt=True),
    }
    if_none_match = request.headers.get("if-none-match")
    not_modified = False
    if if_none_match is not None:
        not_modified = any(tag.strip() == "*" or tag.strip().removeprefix("W/") == etag
                           for tag in if_none_match.split(","))
    else:
        if_modified_since = request.headers.get("if-modified-since")
        if if_modified_since:
            try:
                since = parsedate_to_datetime(if_modified_since).timestamp()
                not_modified = int(stat_result.st_mtime) <= int(since)
            except (TypeError, ValueError, OverflowError):
                pass
    if not_modified:
        return Response(status_code=304, headers=headers)
    return Response(content, media_type=mime_type, headers=headers)


@router.delete("/{role_id}/assets/{asset_type}")
async def delete_role_asset(role_id: str, asset_type: str, request: Request):
    runtime = runtime_for(request)
    role_id = _safe_role_id(role_id)
    if asset_type not in ASSET_LIMITS:
        raise role_error(404, "NOT_FOUND")
    registry = await registry_async(runtime)
    record = await run_in_threadpool(registry.get_role, role_id)
    if record and record.get("recovery_required"):
        raise role_error(409, "ROLE_RECOVERY_REQUIRED")
    if record is None or record["status"] == "retained":
        raise role_error(404, "ROLE_NOT_FOUND")

    directories = [asset_override_directory(runtime, role_id)]
    if record["source"] == "bundled":
        try:
            package = await run_in_threadpool(registry.package_path, role_id)
        except HTTPException:
            package = None
        legacy_override = Path(runtime.data_dir).expanduser().resolve() / "roles" / role_id
        if package is not None and package.resolve() == legacy_override.resolve():
            directories.append(legacy_override / "assets")

    for directory in directories:
        for extension in IMAGE_TYPES.values():
            path = directory / f"{asset_type}.{extension}"
            if _is_link(path) or (path.exists() and not path.resolve().is_relative_to(directory.resolve())):
                raise role_error(422, "INVALID_INPUT")
            if path.is_file():
                await run_in_threadpool(path.unlink)

    restored = False
    try:
        await run_in_threadpool(_asset_path, runtime, role_id, asset_type)
        restored = True
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    return envelope(request, {
        "role_id": role_id,
        "type": asset_type,
        "url": f"/api/v1/roles/{role_id}/assets/{asset_type}",
        "restored_default": True,
        "default_available": restored,
    })


def _read_role_archive(raw: bytes) -> tuple[str, str, dict[str, str]]:
    if len(raw) > MAX_ROLE_ZIP_BYTES:
        raise HTTPException(413, "Role ZIP exceeds upload size limit")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except (zipfile.BadZipFile, OSError):
        raise HTTPException(422, "Invalid role ZIP archive") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ROLE_FILES or sum(item.file_size for item in infos) > MAX_ROLE_EXPANDED_BYTES:
            raise HTTPException(413, "Role ZIP exceeds archive limits")
        files = {}
        seen = set()
        for item in infos:
            name = item.filename.replace(chr(92), "/")
            if item.is_dir():
                continue
            path = Path(name)
            mode = (item.external_attr >> 16) & 0o170000
            if path.is_absolute() or ".." in path.parts or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise HTTPException(422, "Role ZIP contains an unsafe path")
            if mode == stat.S_IFLNK or item.flag_bits & 1 or name in seen:
                raise HTTPException(422, "Role ZIP contains an unsafe or duplicate file")
            seen.add(name)
            if name not in ROLE_FILES:
                raise HTTPException(422, "Role ZIP contains unsupported files")
            if item.flag_bits & 1:
                raise HTTPException(422, "Encrypted role ZIP entries are not supported")
            try:
                files[name] = archive.read(item).decode("utf-8")
            except (UnicodeDecodeError, zipfile.BadZipFile):
                raise HTTPException(422, "Role ZIP contains invalid UTF-8 data") from None
    missing = set(ROLE_FILES) - files.keys()
    if missing:
        raise HTTPException(422, "Role ZIP is missing required files")
    try:
        package = ast.parse(files["__init__.py"])
        role_id = next(ast.literal_eval(node.value) for node in package.body
                       if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ROLE_ID" for t in node.targets))
        version = next(ast.literal_eval(node.value) for node in package.body
                       if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ROLE_VERSION" for t in node.targets))
    except (SyntaxError, ValueError, TypeError, StopIteration):
        raise HTTPException(422, "Role package metadata is invalid") from None
    role_id = _safe_role_id(role_id)
    if _validate_persona(files["wechat_persona_prompt.py"], version)["valid"] is False:
        raise HTTPException(422, "Role persona contract is invalid")
    try:
        world_data = load_yaml(files["world/world.yaml"])
    except (yaml.YAMLError, ValueError):
        raise HTTPException(422, "Role world YAML is invalid") from None
    if not isinstance(world_data, dict) or world_data.get("role_id") != role_id:
        raise HTTPException(422, "Role world metadata does not match package")
    return role_id, version, files


def role_view(value):
    return {**value, "catalog_only": True, "activation_supported": False, "applied": False}


class RegistryMetadataPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    author: str | None = Field(default=None, max_length=200)


@router.get("")
async def get_roles(request: Request, page: int = Query(1, ge=1, le=10000),
                    pageSize: int = Query(20, ge=1, le=100), search: str = Query("", max_length=2000)):
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    items, total = await run_in_threadpool(registry.list_roles, page, pageSize, search)
    return envelope(request, {"items": items, "total": total, "page": page, "pageSize": pageSize,
                              "active_role_id": await run_in_threadpool(registry.active_role_id)})


@router.post("", status_code=201)
async def create_role(payload: RoleCreate, request: Request):
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    value = await run_in_threadpool(registry.create_draft, payload.model_dump(exclude_none=True))
    return envelope(request, {**value, "applied": False, "requires_restart": False})


@router.get("/validate-id")
async def validate_role_id(request: Request, role_id: str = Query(..., max_length=256)):
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    return envelope(request, await run_in_threadpool(registry.validate_id, role_id))


@router.post("/{role_id}/finalize")
async def finalize_role(role_id: str, request: Request):
    if await request.body():
        raise role_error(422, "INVALID_INPUT")
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    value = await run_in_threadpool(registry.finalize_draft, role_id)
    return envelope(request, {**value, "applied": False, "requires_restart": False})


@router.post("/{role_id}/recover")
async def recover_role(role_id: str, request: Request):
    if await request.body():
        raise role_error(422, "INVALID_INPUT")
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    value = await run_in_threadpool(registry.recover_orphan, role_id)
    return envelope(request, {**value, "applied": False, "requires_restart": False})


@router.get("/{role_id}")
async def get_role(role_id: str, request: Request):
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    return envelope(request, await run_in_threadpool(registry.role_detail, role_id))


@router.patch("/{role_id}")
async def patch_role(role_id: str, payload: RegistryMetadataPatch, request: Request):
    patch = payload.model_dump(exclude_unset=True)
    if not patch or any(value is None for value in patch.values()) or ("name" in patch and not patch["name"].strip()):
        raise role_error(422, "INVALID_INPUT")
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    value = await run_in_threadpool(registry.patch_metadata, role_id, patch)
    return envelope(request, {"role": value, "applied": True, "requires_restart": False})


@router.put("/{role_id}")
async def update_role(role_id: str, payload: RegistryMetadataPatch, request: Request):
    return await patch_role(role_id, payload, request)


@router.delete("/{role_id}")
async def delete_role(role_id: str, request: Request, data_policy: str = Query("preserve"), confirm_role_id: str | None = Query(None)):
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    value = await run_in_threadpool(registry.delete_role, role_id, data_policy, confirm_role_id)
    return envelope(request, value)


@router.post("/{role_id}/activate", status_code=202)
async def activate_role(role_id: str, request: Request):
    import inspect
    from app.person_scope import require_data_ready
    require_data_ready(request.app)  # D24 §6.1
    registry = await run_in_threadpool(registry_for, runtime_for(request))
    value = await run_in_threadpool(registry.refresh_validation, role_id)
    if await request.body():
        raise role_error(422, "INVALID_INPUT")
    if value["status"] == "draft":
        raise role_error(409, "ROLE_DRAFT_CANNOT_ACTIVATE")
    if value["status"] == "retained":
        raise role_error(409, "ROLE_RETAINED_CANNOT_ACTIVATE")
    if value["status"] == "blocked":
        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=value["validation_issues"])
    root = await run_in_threadpool(registry.package_path, role_id)
    _manifest, problems = await run_in_threadpool(_validate_registry_directory, root)
    if problems:
        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems)
    coordinator = getattr(request.app.state, "role_switch_coordinator", None)
    method = getattr(coordinator, "create_job", None)
    if not callable(method):
        raise role_error(503, "SERVICE_UNAVAILABLE")
    result = method(role_id)
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, dict) or not result.get("job_id") or type(result.get("estimated_seconds")) not in {int, float}:
        raise role_error(503, "SERVICE_UNAVAILABLE")
    return envelope(request, {"job_id": result["job_id"], "estimated_seconds": result["estimated_seconds"]})
