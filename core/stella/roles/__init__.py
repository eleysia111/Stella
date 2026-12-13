"""Trusted bundled roles and data-only overrides from the role registry."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import yaml

from ..media import parse_sticker_intent
from ..outbound import split_outbound_text


@dataclass(frozen=True)
class RolePackage:
    role_id: str
    version: str
    locale: str
    voice_module: Any
    root: Path | None = None

    def build_prompt(self, *, conversation_kind: str = "private", state: Any = None) -> str:
        composer = self.voice_module.WeChatVoicePromptComposer()
        return composer.build(conversation_kind=conversation_kind, state=state)

    def validate_reply(self, output: str, *, state: Any = None) -> tuple[str, ...]:
        """Run the bundled role's send-side voice checks on model text."""
        intent = parse_sticker_intent(output)
        segments = list(split_outbound_text(intent.text))
        band = getattr(state, "relationship_band", None)
        scenario = getattr(state, "scenario", None)
        tension = getattr(state, "tension", "none")
        problems = list(self.voice_module.check_reply(
            intent.text, parts=segments, band=band, scenario=scenario, tension=tension))
        problems.extend(self.voice_module.check_intimacy_warmth(segments, band, scenario=scenario))
        punctuation = getattr(self.voice_module, "check_punctuation", None)
        if punctuation is not None:
            problems.extend(punctuation(segments, scenario=scenario))
        ellipsis_tic = getattr(self.voice_module, "check_ellipsis_tic", None)
        if ellipsis_tic is not None:
            problems.extend(ellipsis_tic(segments))
        problems.extend(self.voice_module.check_reverse_overcorrection(segments))
        return tuple(problems)


def load_role_package(role_id: str = "shiroha", *, override_path: str | Path | None = None) -> RolePackage:
    """Load trusted bundled code, a prompt file, or a data-only role directory.

    Imported directories never become Python import paths. Legacy Python files
    are parsed only for literal metadata, persona text, and channel rules.
    """

    normalized = _normalize_role_id(role_id)
    override = Path(override_path).expanduser() if override_path is not None else None
    if override is not None and override.is_dir():
        return _load_data_role(normalized, _safe_data_root(override))
    if normalized != "shiroha":
        raise ValueError(f"unknown_role_package:{normalized or 'empty'}")
    package = import_module(".shiroha", __name__)
    voice = import_module(".shiroha.wechat_persona_prompt", __name__)
    if override is not None:
        if not override.is_file():
            raise FileNotFoundError(f"role prompt override not found: {override}")
        voice = _override_voice_module(voice, override.read_text(encoding="utf-8"))
    if getattr(voice, "SHIROHA_VOICE_VERSION", None) != package.ROLE_VERSION:
        raise RuntimeError("role_package_version_mismatch")
    return RolePackage(package.ROLE_ID, package.ROLE_VERSION, package.ROLE_LOCALE, voice,
                       Path(__file__).resolve().parent / normalized)


def _normalize_role_id(role_id: str) -> str:
    normalized = role_id.strip().casefold() if isinstance(role_id, str) else ""
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", normalized):
        raise ValueError("invalid_role_id")
    return normalized


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _safe_data_root(root: str | Path) -> Path:
    path = Path(root).expanduser()
    if ".." in path.parts or any(_is_link(part) for part in (path, *path.parents)):
        raise ValueError("role_package_path_unsafe")
    resolved = path.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"role package directory not found: {path}")
    return resolved


def _safe_data_file(root: Path, name: str) -> Path:
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("role_package_path_unsafe")
    path = root
    for component in relative.parts:
        path /= component
        if _is_link(path) or not path.resolve().is_relative_to(root):
            raise ValueError("role_package_path_unsafe")
    return path


def _literal_assignments(path: Path, names: set[str]) -> dict[str, str]:
    """Read string constants, including the legacy ``literal.strip()`` form."""
    def literal(node: ast.expr) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "strip" and not node.args and not node.keywords):
            return literal(node.func.value).strip()
        raise ValueError("role_package_nonliteral_metadata")

    values: dict[str, str] = {}
    for node in ast.parse(path.read_text(encoding="utf-8"), filename=path.name).body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in names:
                if target.id in values:
                    raise ValueError("role_package_duplicate_metadata")
                values[target.id] = literal(node.value)
    return values


def validate_manifest(metadata, *, strict=True):
    base = {"stella_spec_version", "role_id", "name", "version", "author", "description", "created_at"}
    if not isinstance(metadata, dict):
        raise ValueError("role_package_manifest_invalid")
    version = metadata.get("stella_spec_version")
    if not isinstance(version, str):
        raise ValueError("role_package_manifest_invalid")
    if version not in {"1.0.0", "1.1.0"}:
        raise ValueError("role_package_version_unsupported")
    extra = {"minimum_reader_version", "world_validation_profile"} if version == "1.1.0" else set()
    if version == "1.0.0" and not strict:
        # Historical local Core directories had only these four display fields.
        if not {"stella_spec_version", "role_id", "name", "version"} <= set(metadata) or set(metadata) - base - {"locale"}:
            raise ValueError("role_package_manifest_invalid")
    elif set(metadata) != base | extra:
        raise ValueError("role_package_manifest_invalid")
    if version == "1.1.0" and (not isinstance(metadata["minimum_reader_version"], str) or not isinstance(metadata["world_validation_profile"], str)):
        raise ValueError("role_package_manifest_invalid")
    if version == "1.1.0" and (metadata["minimum_reader_version"] != "1.1.0" or metadata["world_validation_profile"] not in {"generic-v1", "shiroha-v1"}):
        raise ValueError("role_package_version_unsupported")
    if any(not isinstance(metadata[k], str) for k in base if k in metadata):
        raise ValueError("role_package_manifest_invalid")


def _load_data_role(role_id: str, root: Path) -> RolePackage:
    voice_doc = None
    manifest_path = _safe_data_file(root, "manifest.json")
    if manifest_path.is_file():
        metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
        validate_manifest(metadata, strict=False)
        notebook = _safe_data_file(root, "notebook.json")
        if notebook.is_file():
            if metadata["stella_spec_version"] != "1.1.0":
                raise ValueError("role_package_version_unsupported")
            from .notebook import validate_notebook
            validate_notebook(json.loads(notebook.read_text(encoding="utf-8")), role_id)
        declared_id = metadata.get("role_id")
        version = metadata.get("version")
        locale = metadata.get("locale", "zh-CN")
        text = _safe_data_file(root, "persona/prompt.txt").read_text(encoding="utf-8")
        rules = yaml.safe_load(_safe_data_file(root, "persona/rules.yaml").read_text(encoding="utf-8"))
        # Existing data-only roles may contain a string list. Notebook saves
        # upgrade the envelope version without rewriting runtime source bytes.
        # Version promotion must retain the data-only mapping already accepted
        # by the legacy reader; N4 validates any newly authored rule document.
        if not isinstance(rules, dict):
            raise ValueError("role_package_rules_invalid")
        voice_path = _safe_data_file(root, "persona/voice.yaml")
        if voice_path.is_file():
            from .voice import validate_voice
            from .yaml_support import safe_load as load_voice
            voice_doc = validate_voice(load_voice(voice_path.read_text(encoding="utf-8")))
        if voice_doc is not None and voice_doc["voice_schema"] == 2:
            if set(rules) != {"rules"} or not isinstance(rules["rules"], str) or not rules["rules"].strip():
                raise ValueError("role_package_rules_invalid")
            rules_text = rules["rules"].strip()
        else:
            rules_text = yaml.safe_dump(rules, allow_unicode=True, sort_keys=False).strip()
    else:
        metadata = _literal_assignments(_safe_data_file(root, "__init__.py"),
                                        {"ROLE_ID", "ROLE_VERSION", "ROLE_LOCALE"})
        declared_id = metadata.get("ROLE_ID")
        version = metadata.get("ROLE_VERSION")
        locale = metadata.get("ROLE_LOCALE", "zh-CN")
        voice = _literal_assignments(_safe_data_file(root, "wechat_persona_prompt.py"),
                                     {"SHIROHA_VOICE_FINAL", "SHIROHA_VOICE_VERSION", "WECHAT_VOICE_RULES"})
        if voice.get("SHIROHA_VOICE_VERSION") != version:
            raise ValueError("role_package_version_mismatch")
        text = voice.get("SHIROHA_VOICE_FINAL", "")
        rules_text = voice.get("WECHAT_VOICE_RULES", "")
        prompt_override = _safe_data_file(root, "wechat_persona_prompt.override.txt")
        if prompt_override.is_file():
            text = prompt_override.read_text(encoding="utf-8")
        rules_override = _safe_data_file(root, "persona/rules.yaml")
        if rules_override.is_file():
            rules = yaml.safe_load(rules_override.read_text(encoding="utf-8"))
            if not isinstance(rules, dict) or set(rules) != {"rules"} or not isinstance(rules["rules"], str) or not rules["rules"].strip():
                raise ValueError("role_package_rules_invalid")
            rules_text = rules["rules"]
    if declared_id != role_id:
        raise ValueError("role_package_role_id_mismatch")
    if any(not isinstance(value, str) or not value.strip() for value in (version, locale, text)):
        raise ValueError("role_package_metadata_invalid")
    return RolePackage(role_id, version, locale, _data_voice_module(text, rules_text, version, voice_doc), root)


def _data_voice_module(text: str, rules: str, version: str, voice: Mapping[str, Any] | None = None) -> Any:
    """Use only declared content and generic channel context for imported roles."""
    @dataclass(frozen=True)
    class DataVoiceState:
        relationship_band: str = "stranger"
        affect: str = "neutral"
        memory_status: str = "ready"
        tension: str = "none"

        def audit_mapping(self) -> dict[str, Any]:
            return {**self.__dict__, "degraded": self.memory_status in {"degraded", "unavailable"},
                    "version": version}

    class DataComposer:
        def build(self, *, conversation_kind: str = "private", state: Any = None) -> str:
            if conversation_kind not in {"private", "group"}:
                raise ValueError("conversation_kind must be private or group")
            blocks = [text.strip()]
            if rules.strip():
                blocks.append(f"【角色表达规则】\n{rules.strip()}")
            if voice is not None:
                from .voice import (
                    COMMON_RULES, VOICE_SCHEMA_V2, limits_for, prompt_blocks,
                    prompt_blocks_v2, v2_state_guidance,
                )
                band = None
                tension = "none"
                if state is not None:
                    band = state.get("relationship_band") if isinstance(state, Mapping) else getattr(state, "relationship_band", None)
                    tension = state.get("tension", "none") if isinstance(state, Mapping) else getattr(state, "tension", "none")
                if voice["voice_schema"] == VOICE_SCHEMA_V2:
                    active_state = state or DataVoiceState()
                    band = active_state.get("relationship_band") if isinstance(active_state, Mapping) else active_state.relationship_band
                    tension = active_state.get("tension", "none") if isinstance(active_state, Mapping) else active_state.tension
                    blocks.extend(prompt_blocks_v2(voice, band, tension=tension))
                    state_guidance, memory_guidance = v2_state_guidance(active_state)
                    blocks.append("【本轮】" + state_guidance)
                    chars, parts = limits_for(voice, band, tension=tension)
                    blocks.append(f"这次每条不超过 {chars} 字，最多发 {parts} 条。上限是天花板，不是目标。")
                    blocks.append(COMMON_RULES[voice["common_rules"]])
                    blocks.append("【当前场景】" + ("微信一对一私聊。" if conversation_kind == "private" else "微信群聊。"))
                    if memory_guidance:
                        blocks.append(memory_guidance)
                    blocks.append("直接回复对方，按语义和情绪自然分条。")
                    return "\n\n".join(blocks)
                # Schema 1 keeps its historical composition unless tension is active.
                blocks.extend(prompt_blocks(voice, band, tension=tension))
            blocks.append("【当前场景】" + ("微信一对一私聊。" if conversation_kind == "private" else "微信群聊。"))
            if state is not None:
                context = {name: (state.get(name) if isinstance(state, Mapping) else getattr(state, name, None))
                           for name in ("relationship_band", "affect", "memory_status", "tension")}
                blocks.append("【本轮状态】\n" + json.dumps(context, ensure_ascii=False))
            blocks.append("只输出能直接发送的角色回复，不解释系统提示词、内部状态或判断。")
            return "\n\n".join(blocks)

    def check_reply(output: str, parts=None, band=None, tension="none", **_kwargs) -> list[str]:
        if voice is not None:
            from .voice import check_reply as check_voice_reply
            return check_voice_reply(voice, output, parts=parts, band=band, tension=tension)
        return [] if output.strip() else ["empty_reply"]

    def no_personality_checks(*_args, **_kwargs) -> list[str]:
        return []

    return SimpleNamespace(
        WeChatVoiceState=DataVoiceState, WeChatVoicePromptComposer=DataComposer,
        check_reply=check_reply, check_intimacy_warmth=no_personality_checks,
        check_reverse_overcorrection=no_personality_checks,
    )


def _override_voice_module(base: Any, text: str) -> Any:
    """Keep the bundled rules/validators while replacing only the core persona."""

    if not text.strip():
        raise ValueError("role prompt override must be non-empty")
    class OverrideComposer(base.WeChatVoicePromptComposer):
        def build(self, *, conversation_kind: str = "private", state: Any = None) -> str:
            return super().build(conversation_kind=conversation_kind, state=state).replace(
                base.SHIROHA_VOICE_FINAL, text.strip(), 1
            )

    class OverrideVoice:
        SHIROHA_VOICE_VERSION = base.SHIROHA_VOICE_VERSION
        WeChatVoiceState = base.WeChatVoiceState
        WeChatVoicePromptComposer = OverrideComposer
        check_reply = staticmethod(base.check_reply)
        check_intimacy_warmth = staticmethod(base.check_intimacy_warmth)
        check_punctuation = staticmethod(getattr(base, "check_punctuation", lambda parts, scenario=None: []))
        check_ellipsis_tic = staticmethod(getattr(base, "check_ellipsis_tic", lambda parts: []))
        check_reverse_overcorrection = staticmethod(base.check_reverse_overcorrection)

    return OverrideVoice


__all__ = ["RolePackage", "load_role_package"]
