"""Explicit, preview-first upgrade for an existing data role's voice files."""
from __future__ import annotations

import json
import os
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import yaml
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app import generation_assembly, generation_prompts, generation_schema
from app.desktop import desktop_for, envelope
from app.notebook_ai import structured
from app.notebook_conversion import LEGACY_TEMPLATE, TEMPLATE
from app.role_notebook import accessible_record, registry_for_request, source_revision
from app.role_registry import PACKAGE_FILE_LOCK, runtime_data_dir, role_error
from app.role_registry import RoleRegistryStore
from stella.roles import load_role_package
from stella.roles.voice import validate_voice
from stella.roles.yaml_support import safe_load

router = APIRouter(prefix="/roles", tags=["role-voice-upgrade"])
PREVIEW_TTL = 600
VOICE_FILES = ("persona/rules.yaml", "persona/voice.yaml")
BANDS = ("stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance")


class VoiceUpgradePreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_revision: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class VoiceUpgradeConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_revision: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    preview_token: str = Field(min_length=32, max_length=128)


def _role_files(registry, role_id):
    record = accessible_record(registry, role_id)
    if record.get("source") == "bundled":
        raise role_error(409, "ROLE_VOICE_UPGRADE_NOT_ELIGIBLE")
    files = registry.package_files(role_id)
    try:
        manifest = json.loads(files["manifest.json"])
        voice = validate_voice(safe_load(files["persona/voice.yaml"].decode("utf-8")))
        rules = safe_load(files["persona/rules.yaml"].decode("utf-8"))
    except (KeyError, ValueError, TypeError, UnicodeError, yaml.YAMLError):
        raise role_error(409, "ROLE_VOICE_UPGRADE_NOT_ELIGIBLE") from None
    if (manifest.get("stella_spec_version") not in {"1.0.0", "1.1.0"} or voice["voice_schema"] != 1
            or not isinstance(rules, dict) or set(rules) != {"rules"}
            or not isinstance(rules["rules"], str) or not rules["rules"].strip()):
        raise role_error(409, "ROLE_VOICE_UPGRADE_NOT_ELIGIBLE")
    if "persona/prompt.txt" not in files:
        raise role_error(409, "ROLE_VOICE_UPGRADE_NOT_ELIGIBLE")
    return record, files, voice, rules["rules"]


def _messages(record, files, rules, voice, *, style=None):
    step = "tone" if style is not None else "speaking_style"
    schema_text, instructions, example = generation_prompts.SCHEMAS[step]
    system = (
        f"{generation_prompts.PROMPT_VERSION}。这是用户手动发起的旧角色说话方式升级，只生成 {step} 候选。\n"
        "只返回符合目标 JSON 的对象，不要代码块或解释。只改说话方式，不改角色身份、外貌、性格、过去、世界或关系事实。\n"
        f"目标 JSON：{schema_text}\n字段要求：{instructions}\n反例：{example}\n"
        + generation_prompts.QUALITY
    )
    context = {
        "role_name": record["name"],
        "persona_prompt": files["persona/prompt.txt"].decode("utf-8"),
        "current_speaking_style": rules,
        "current_voice_v1": voice,
    }
    if style is not None:
        context["accepted_v2_speaking_style"] = style
    return [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)}]


def _validate_candidate(style, tone):
    checked_style = generation_schema.validate("speaking_style", style, {})
    checked_tone = generation_schema.validate("tone", tone, {})
    if set(checked_style["limits"]) != set(BANDS):
        raise role_error(422, "AI_OUTPUT_INVALID")
    files = {"speaking_style": checked_style, "tone": checked_tone}
    voice = generation_assembly.voice_document(files, [], voice_schema=2)
    return checked_style, checked_tone, voice, generation_assembly.rules_text(checked_style, [])


def _sample_state(package, band, *, tension="none"):
    return package.voice_module.WeChatVoiceState(
        relationship_band=band, affect="neutral", memory_status="ready", tension=tension,
    )


def upgraded_prompt(record, prompt: bytes) -> bytes:
    """D29 §10.2: swap the legacy third-person opener for the v6 one; the sections stay verbatim.

    A prompt that does not start with the legacy opener (hand-written, imported) is returned as is.
    """
    text = prompt.decode("utf-8").replace("\r\n", "\n")
    legacy = LEGACY_TEMPLATE.split("{identity}")[0]
    if not text.startswith(legacy):
        return prompt
    current = TEMPLATE.split("{identity}")[0].format(name=record.get("name") or record["role_id"])
    return (current + text[len(legacy):]).encode("utf-8")


def _preview_view(record, files, updated, voice_v1, rules_v1, style, voice_v2, rules_v2):
    old_package = load_role_package(record["role_id"], override_path=Path(record["package_path"]))
    with tempfile.TemporaryDirectory(prefix="stella-voice-v2-preview-") as temporary:
        root = Path(temporary)
        for name, content in updated.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        new_package = load_role_package(record["role_id"], override_path=root)
        old_sample = old_package.build_prompt(state=_sample_state(old_package, "close"))
        new_sample = new_package.build_prompt(state=_sample_state(new_package, "confirmed_romance", tension="tense"))
    return {
        "old": {"rules": rules_v1, "voice": voice_v1,
                "assembled_prompt_sample": old_sample},
        "new": {"rules": rules_v2, "speaking_style": style, "voice": voice_v2,
                "assembled_prompt_sample": new_sample,
                "prompt_opener_replaced": updated["persona/prompt.txt"] != files["persona/prompt.txt"]},
    }


async def preview(request: Request, role_id: str, payload: VoiceUpgradePreview):
    registry = await run_in_threadpool(registry_for_request, request)
    def snapshot():
        with PACKAGE_FILE_LOCK:
            record, files, voice_v1, rules_v1 = _role_files(registry, role_id)
            revision = source_revision(files, record)
            if revision != payload.source_revision:
                raise role_error(409, "NOTEBOOK_SOURCE_CHANGED")
            return record, files, voice_v1, rules_v1, revision
    record, files, voice_v1, rules_v1, revision = await run_in_threadpool(snapshot)

    style_messages = _messages(record, files, rules_v1, voice_v1)
    try:
        style_raw, provider = await structured(request, style_messages, max_output_tokens=4096)
        style = generation_schema.validate("speaking_style", style_raw, {})
        tone_messages = _messages(record, files, rules_v1, voice_v1, style=style)
        tone_raw, provider = await structured(
            request, tone_messages, provider, max_output_tokens=4096, retry_truncated=True)
        style, tone, voice_v2, rules_v2 = _validate_candidate(style, tone_raw)
        checked_voice = validate_voice(voice_v2)
    except Exception as exc:
        from app.role_ai import log_ai_failure
        log_ai_failure("generation_failed", exc, step="role_voice_upgrade",
                       provider_id=await run_in_threadpool(lambda: getattr(provider, "provider_id", None))
                       if "provider" in locals() else None)
        raise

    updated = dict(files)
    updated["persona/rules.yaml"] = yaml.safe_dump(
        {"rules": rules_v2}, allow_unicode=True, sort_keys=False).encode("utf-8")
    updated["persona/voice.yaml"] = yaml.safe_dump(
        checked_voice, allow_unicode=True, sort_keys=False).encode("utf-8")
    updated["persona/prompt.txt"] = upgraded_prompt(record, files["persona/prompt.txt"])
    view = await run_in_threadpool(_preview_view, record, files, updated, voice_v1, rules_v1,
                                   style, checked_voice, rules_v2)
    token = os.urandom(32).hex()
    candidates = getattr(request.app.state, "role_voice_upgrade_candidates", {})
    now = time.time()
    candidates = {key: value for key, value in candidates.items() if value["expires"] > now}
    candidates[token] = {"role_id": role_id, "source_revision": revision,
                         "files": updated, "expires": now + PREVIEW_TTL}
    request.app.state.role_voice_upgrade_candidates = candidates
    return envelope(request, {"preview_token": token, "source_revision": revision,
                              "expires_in_seconds": PREVIEW_TTL, "saved": False,
                              "provider_id": provider.provider_id, "model": provider.model,
                              "preview": view})


def _backup_package(registry, role_id, files):
    backup_root = runtime_data_dir(registry.runtime) / "backups" / "role-voice-v2"
    if backup_root.is_symlink() or (backup_root.exists() and not backup_root.is_dir()):
        raise OSError("role_voice_backup_path_invalid")
    backup_root.mkdir(parents=True, exist_ok=True)
    backup_id = f"{role_id}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{os.urandom(6).hex()}"
    destination = backup_root / f"{backup_id}.zip"
    descriptor, temporary = tempfile.mkstemp(prefix=".role-voice-backup-", dir=backup_root)
    try:
        with os.fdopen(descriptor, "w+b") as stream:
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name, content in sorted(files.items()):
                    archive.writestr(name, content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return backup_id, str(destination)


def _confirm(request, role_id, payload):
    registry = registry_for_request(request)
    with PACKAGE_FILE_LOCK:
        candidate = getattr(request.app.state, "role_voice_upgrade_candidates", {}).get(payload.preview_token)
        if (candidate is None or candidate["expires"] <= time.time() or candidate["role_id"] != role_id
                or candidate["source_revision"] != payload.source_revision):
            raise role_error(409, "ROLE_VOICE_UPGRADE_PREVIEW_EXPIRED")
        record, current, _voice, _rules = _role_files(registry, role_id)
        if source_revision(current, record) != payload.source_revision:
            raise role_error(409, "NOTEBOOK_SOURCE_CHANGED")
        backup_id, backup_path = _backup_package(registry, role_id, current)
        updated = candidate["files"]
        desktop = desktop_for(request)
        with registry._transaction() as tx:
            stored = registry._read(tx, role_id)
            registry._commit_files(tx, stored, updated)
            pending = desktop.mark_pending_restart("role_voice_upgrade", role_id, "角色说话方式升级", tx=tx)
        request.app.state.role_voice_upgrade_candidates.pop(payload.preview_token, None)
        return {"upgraded": True, "backup_id": backup_id, "backup_path": backup_path,
                "source_revision": source_revision(updated, record),
                "pending_revision": pending["revision"] if pending else None,
                "requires_restart": bool(pending and record["status"] == "active"), "saved": True}


@router.post("/{role_id}/voice-upgrade/preview")
async def preview_voice_upgrade(role_id: str, payload: VoiceUpgradePreview, request: Request):
    return await preview(request, role_id, payload)


@router.post("/{role_id}/voice-upgrade/confirm")
async def confirm_voice_upgrade(role_id: str, payload: VoiceUpgradeConfirm, request: Request):
    result = await run_in_threadpool(_confirm, request, role_id, payload)
    return envelope(request, result)
