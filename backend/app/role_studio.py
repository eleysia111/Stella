"""版本化的人设纯文本与说话方式文档；只在数据目录保存角色副本。"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
import yaml

from app.desktop import desktop_for, envelope, runtime_for
from app.role_registry import PACKAGE_FILE_LOCK, RoleRegistryStore


router = APIRouter(prefix="/roles", tags=["role-studio"])
_DOCUMENT_LOCK = PACKAGE_FILE_LOCK
_SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
_FILES = {"persona": "persona/prompt.txt", "speaking-style": "persona/rules.yaml"}


class PersonaDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(max_length=1_000_000)
    version: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class SpeakingStyleDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    content: str = Field(max_length=1_000_000)
    version: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


def _failure(status: int, code: str, **details) -> HTTPException:
    return HTTPException(status, detail={"code": code, **details})


def _issue(kind: str, code: str, message: str, *, line: int | None = None,
           column: int | None = None) -> dict:
    return {"file": _FILES[kind], "line": line, "column": column,
            "severity": "error", "code": code, "message": message}


def _registry(request: Request) -> RoleRegistryStore:
    root = getattr(request.app.state, "role_bundled_root", None)
    if root is None:
        from app.api.v1.routes.roles import ROLE_ROOT
        root = ROLE_ROOT
    return RoleRegistryStore(runtime_for(request), bundled_root=root)


def _flatten_nested_error(exc: HTTPException) -> HTTPException:
    if isinstance(exc.detail, dict) and isinstance(exc.detail.get("details"), dict):
        detail = {key: value for key, value in exc.detail.items() if key != "details"}
        detail.update(exc.detail["details"])
        return HTTPException(exc.status_code, detail=detail, headers=exc.headers)
    return exc


def _checked_file(root: Path, relative: str) -> Path:
    path = root
    for component in Path(relative).parts:
        path = path / component
        if path.is_symlink() or path.is_junction() or not path.resolve().is_relative_to(root.resolve()):
            raise _failure(422, "ROLE_PACKAGE_INVALID", issues=[{
                "code": "PACKAGE_PATH_INVALID", "path": relative, "message": "角色包路径无效",
            }])
    return path


def _literal(source: str, name: str) -> str:
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign) or not any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            continue
        value = node.value
        strip = (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                 and value.func.attr == "strip" and not value.args and not value.keywords)
        if strip:
            value = value.func.value
        result = ast.literal_eval(value)
        if isinstance(result, str):
            return result.strip() if strip else result
    raise ValueError("missing string literal")


def _version(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _read_document(registry: RoleRegistryStore, role_id: str, kind: str) -> dict:
    record = registry.get_role(role_id)
    if record is None:
        raise _failure(404, "ROLE_NOT_FOUND")
    root = registry.package_path(role_id)
    path = _checked_file(root, _FILES[kind])
    try:
        if path.is_file():
            content = path.read_text(encoding="utf-8")
        else:
            path = _checked_file(root, "wechat_persona_prompt.py")
            if not path.is_file():
                content = ""
                path = _checked_file(root, _FILES[kind])
                modified = None
            else:
                source = path.read_text(encoding="utf-8")
                if kind == "persona":
                    override = _checked_file(root, "wechat_persona_prompt.override.txt")
                    if override.is_file():
                        path, content = override, override.read_text(encoding="utf-8")
                    else:
                        content = _literal(source, "SHIROHA_VOICE_FINAL")
                else:
                    content = yaml.safe_dump({"rules": _literal(source, "WECHAT_VOICE_RULES")},
                                             allow_unicode=True, sort_keys=False)
                modified = datetime.fromtimestamp(path.stat().st_mtime, _SHANGHAI).isoformat(timespec="seconds")
        if path.is_file():
            modified = datetime.fromtimestamp(path.stat().st_mtime, _SHANGHAI).isoformat(timespec="seconds")
    except (OSError, UnicodeError, SyntaxError, ValueError, TypeError):
        raise _failure(422, "ROLE_PACKAGE_INVALID", issues=[{
            "code": "PACKAGE_PERSONA_INVALID", "path": _FILES[kind], "message": "角色人设文件校验失败",
        }]) from None
    return {"text" if kind == "persona" else "content": content,
            "version": _version(content), "last_modified": modified}


def _read_locked(registry: RoleRegistryStore, role_id: str, kind: str) -> dict:
    with _DOCUMENT_LOCK:
        return _read_document(registry, role_id, kind)


def _validate_document(kind: str, content: str) -> dict:
    issues = []
    if kind == "persona":
        if not content.strip():
            issues.append(_issue(kind, "PERSONA_EMPTY", "人设文本不能为空"))
    else:
        try:
            value = yaml.safe_load(content)
            node = yaml.compose(content, Loader=yaml.SafeLoader)
        except (yaml.YAMLError, RecursionError) as exc:
            mark = getattr(exc, "problem_mark", None)
            issues.append(_issue(kind, "SPEAKING_STYLE_YAML_INVALID", "说话方式 YAML 语法错误",
                                 line=mark.line + 1 if mark else 1, column=mark.column + 1 if mark else 1))
        else:
            if not isinstance(value, dict):
                mark = node.start_mark if node is not None else None
                issues.append(_issue(kind, "SPEAKING_STYLE_MAPPING_REQUIRED", "说话方式内容必须是 YAML 映射",
                                     line=mark.line + 1 if mark else None,
                                     column=mark.column + 1 if mark else None))
            else:
                locations = {key.value: key.start_mark for key, _value in node.value
                             if isinstance(key, yaml.ScalarNode)}
                if not isinstance(value.get("rules"), str) or not value["rules"].strip():
                    mark = locations.get("rules")
                    issues.append(_issue(kind, "SPEAKING_STYLE_RULES_REQUIRED", "rules 必须是非空字符串",
                                         line=mark.line + 1 if mark else None,
                                         column=mark.column + 1 if mark else None))
                unknown = set(value) - {"rules"}
                if unknown:
                    mark = next((key.start_mark for key, _value in node.value
                                 if isinstance(key, yaml.ScalarNode) and key.value in unknown), None)
                    issues.append(_issue(kind, "SPEAKING_STYLE_FIELD_UNKNOWN", "说话方式包含不支持的字段",
                                         line=mark.line + 1 if mark else None,
                                         column=mark.column + 1 if mark else None))
    return {"valid": not issues, "errors": issues, "warnings": []}


def _legacy_export_files(record: dict, source_files: dict[str, bytes], persona_text: str) -> dict[str, bytes]:
    try:
        source = source_files["wechat_persona_prompt.py"].decode("utf-8")
        rules = _literal(source, "WECHAT_VOICE_RULES")
        world = yaml.safe_load(source_files["world/world.yaml"].decode("utf-8"))
    except (KeyError, UnicodeError, yaml.YAMLError, ValueError, SyntaxError):
        raise _failure(422, "ROLE_PACKAGE_INVALID", issues=[{
            "code": "PACKAGE_PERSONA_INVALID", "path": "wechat_persona_prompt.py",
            "message": "角色人设文件校验失败",
        }]) from None
    if not isinstance(world, dict) or not isinstance(world.get("slot_definition"), list):
        raise _failure(422, "ROLE_PACKAGE_INVALID", issues=[{
            "code": "PACKAGE_YAML_INVALID", "path": "world/world.yaml", "message": "角色包 YAML 文件无效",
        }])
    from app.api.v1.routes.roles import LEGACY_WORLD_FILES, STELLA_SPEC_VERSION, _default_avatar_png
    schedule = {"timezone_name": world.get("timezone_name", "Asia/Shanghai"),
                "day_boundary_minute": world.get("day_boundary_minute", 0),
                "slot_definition": world["slot_definition"], "school": world.get("school", {})}
    files = {
        "manifest.json": json.dumps({
            "stella_spec_version": STELLA_SPEC_VERSION,
            "role_id": record["role_id"], "name": record["name"], "version": record["version"],
            "author": record["author"], "description": record["description"],
            "created_at": datetime.now(_SHANGHAI).isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=2).encode("utf-8"),
        "persona/prompt.txt": persona_text.encode("utf-8"),
        "persona/rules.yaml": yaml.safe_dump({"rules": rules}, allow_unicode=True, sort_keys=False).encode("utf-8"),
        "world/schedule.yaml": yaml.safe_dump(schedule, allow_unicode=True, sort_keys=False).encode("utf-8"),
        "world/places.yaml": yaml.safe_dump({"places": world.get("places", [])}, allow_unicode=True,
                                            sort_keys=False).encode("utf-8"),
        "assets/avatar.png": source_files.get("assets/avatar.png") or _default_avatar_png(),
    }
    if source_files.get("assets/illustration.png"):
        files["assets/illustration.png"] = source_files["assets/illustration.png"]
    files.update({name: source_files[name] for name in LEGACY_WORLD_FILES if name in source_files})
    return files


def _update_document(registry: RoleRegistryStore, desktop, role_id: str, kind: str,
                     content: str, expected_version: str) -> dict:
    with _DOCUMENT_LOCK:
        current = _read_document(registry, role_id, kind)
        if expected_version != current["version"]:
            raise _failure(409, "CONFLICT")
        validation = _validate_document(kind, content)
        if not validation["valid"]:
            raise _failure(422, "INVALID_INPUT", issues=validation["errors"])
        new_version = _version(content)
        if new_version == current["version"]:
            record = registry.require_role(role_id)
            return {**current, "applied": False, "requires_restart": record["pending_restart"],
                    "unchanged": True}

        source_files = registry.package_files(role_id)
        converted = "manifest.json" not in source_files
        if converted:
            persona_text = _read_document(registry, role_id, "persona")["text"]
            files = {**source_files,
                     **_legacy_export_files(registry.require_role(role_id), source_files, persona_text)}
            from app.api.v1.routes.roles import _asset_png
            for asset_type in ("avatar", "illustration"):
                image = _asset_png(registry.runtime, role_id, asset_type)
                if image is not None:
                    files[f"assets/{asset_type}.png"] = image
        else:
            files = source_files
        files[_FILES[kind]] = content.encode("utf-8")
        pending = registry.save_documents(
            role_id, files, desktop, kind, "人设已修改" if kind == "persona" else "说话方式已修改",
        )
        registry.refresh_validation(role_id)
        return {**_read_document(registry, role_id, kind), "applied": False,
                "requires_restart": True, "pending_revision": pending["revision"]}


async def _get(request: Request, role_id: str, kind: str):
    try:
        data = await run_in_threadpool(_read_locked, _registry(request), role_id, kind)
    except HTTPException as exc:
        raise _flatten_nested_error(exc) from exc
    return envelope(request, data)


async def _validate(request: Request, role_id: str, kind: str, content: str, version: str):
    try:
        current = await run_in_threadpool(_read_locked, _registry(request), role_id, kind)
    except HTTPException as exc:
        raise _flatten_nested_error(exc) from exc
    if version != current["version"]:
        raise _failure(409, "CONFLICT")
    return envelope(request, await run_in_threadpool(_validate_document, kind, content))


async def _update(request: Request, role_id: str, kind: str, content: str, version: str):
    try:
        result = await run_in_threadpool(_update_document, _registry(request), desktop_for(request),
                                         role_id, kind, content, version)
    except HTTPException as exc:
        raise _flatten_nested_error(exc) from exc
    return envelope(request, result)


@router.get("/{role_id}/persona")
async def get_persona(role_id: str, request: Request):
    return await _get(request, role_id, "persona")


@router.post("/{role_id}/persona/validate")
async def validate_persona(role_id: str, payload: PersonaDocument, request: Request):
    return await _validate(request, role_id, "persona", payload.text, payload.version)


@router.post("/{role_id}/persona/update")
async def update_persona(role_id: str, payload: PersonaDocument, request: Request):
    return await _update(request, role_id, "persona", payload.text, payload.version)


@router.get("/{role_id}/speaking-style")
async def get_speaking_style(role_id: str, request: Request):
    return await _get(request, role_id, "speaking-style")


@router.post("/{role_id}/speaking-style/validate")
async def validate_speaking_style(role_id: str, payload: SpeakingStyleDocument, request: Request):
    return await _validate(request, role_id, "speaking-style", payload.content, payload.version)


@router.post("/{role_id}/speaking-style/update")
async def update_speaking_style(role_id: str, payload: SpeakingStyleDocument, request: Request):
    return await _update(request, role_id, "speaking-style", payload.content, payload.version)
