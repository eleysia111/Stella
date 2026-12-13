"""前端 DTO 的边界校验，不允许通过管理资料写入 Core 配置或代码。"""
from __future__ import annotations

from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Scope = Text
RoleId = Text
Labels = Annotated[list[Text], Field(max_length=100)]
PathId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256, pattern=r"^[^/\\\x00-\x1f\x7f]+$")]
Secret = Annotated[str, StringConstraints(max_length=4096, pattern=r"^[^\r\n]*$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @model_validator(mode="after")
    def no_explicit_null(self):
        if any(field != "selected_model" and getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Null fields are not supported; omit unchanged fields")
        return self


def validate_endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
    except (ValueError, UnicodeError):
        raise ValueError("An HTTP(S) endpoint without credentials, query or fragment is required") from None
    if parsed.scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("An HTTP(S) endpoint without credentials, query or fragment is required")
    try:
        parsed.port
    except ValueError:
        raise ValueError("Endpoint port is invalid") from None
    return value.rstrip("/")


def validate_path_id(value: str | None) -> str | None:
    if value in {".", ".."}:
        raise ValueError("Identifier must be a single path segment")
    return value


class ApiPatch(Input):
    baseUrl: Annotated[str, Field(min_length=1, max_length=2000)] | None = None
    # 临时 X-API-Key 由宿主内存传递，不是可保存的桌面设置。
    apiKey: Literal[""] | None = None
    timeout: Annotated[int, Field(strict=True, ge=100, le=120000)] | None = None
    retryAttempts: Annotated[int, Field(strict=True, ge=0, le=10)] | None = None
    apiKeyConfigured: bool | None = Field(default=None, exclude=True)
    _endpoint = field_validator("baseUrl")(validate_endpoint)


class ProviderCreate(Input):
    id: PathId
    name: Text
    type: Literal["openai", "custom"]
    # N12 §2: chat or image; fixed at creation.
    kind: Literal["chat", "image"] = "chat"
    endpoint: Annotated[str, Field(min_length=1, max_length=2000)]
    apiKey: Secret = ""
    selected_model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = None
    enabled: bool = True
    description: Annotated[str, Field(max_length=4000)] = ""
    apiKeyConfigured: bool | None = Field(default=None, exclude=True)
    _path_id = field_validator("id")(validate_path_id)
    _endpoint = field_validator("endpoint")(validate_endpoint)


class ProviderPatch(Input):
    name: Text | None = None
    type: Literal["openai", "custom"] | None = None
    kind: Literal["chat", "image"] | None = None
    endpoint: Annotated[str, Field(min_length=1, max_length=2000)] | None = None
    apiKey: Secret | None = None
    selected_model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = None
    enabled: bool | None = None
    description: Annotated[str, Field(max_length=4000)] | None = None
    apiKeyConfigured: bool | None = Field(default=None, exclude=True)
    _endpoint = field_validator("endpoint")(validate_endpoint)


class ActiveProviderInput(Input):
    provider_id: PathId
    _provider_id = field_validator("provider_id")(validate_path_id)


class ProviderTestInput(Input):
    # "image" only for kind=image providers (N12 §2), "generation" only for chat providers.
    mode: Literal["models", "generation", "image"] = "models"


class UnsavedProviderTestInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    mode: Literal["models", "generation"] = "models"
    type: Literal["openai", "custom"]
    endpoint: Annotated[str, Field(min_length=1, max_length=2000)]
    apiKey: Secret | None = Field(default=None, repr=False)
    selected_model: Text | None = None
    provider_id: PathId | None = None
    _endpoint = field_validator("endpoint")(validate_endpoint)
    _provider_id = field_validator("provider_id")(validate_path_id)

    @field_validator("apiKey")
    @classmethod
    def printable_header(cls, value):
        if value is None or any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise ValueError("API key must be a printable ASCII header value")
        return value


class AdvancedPatch(Input):
    logLevel: Literal["debug", "info", "warn", "error"] | None = None
    enableCache: bool | None = None
    cacheTTL: Annotated[int, Field(strict=True, ge=0, le=86400)] | None = None
    enableMetrics: bool | None = None
    autoBackup: bool | None = None


class SettingsPatch(Input):
    api: ApiPatch | None = None
    providers: Annotated[list[ProviderCreate], Field(max_length=100)] | None = None
    advanced: AdvancedPatch | None = None

    @field_validator("providers")
    @classmethod
    def unique_providers(cls, value):
        if value is None:
            raise ValueError("Null fields are not supported; omit unchanged fields")
        if len({p.id for p in value}) != len(value):
            raise ValueError("Provider ids must be unique")
        return value


class ContactCreate(Input):
    id: PathId | None = None
    entity_id: PathId | None = None
    name: Text
    email: Annotated[str, Field(max_length=320)] = ""
    phone: Annotated[str, Field(max_length=64)] = ""
    tags: Labels = Field(default_factory=list)
    description: Annotated[str, Field(max_length=10000)] = ""
    relatedRoles: Labels = Field(default_factory=list)
    _path_id = field_validator("id", "entity_id")(validate_path_id)


class ContactPatch(Input):
    entity_id: PathId | None = None
    name: Text | None = None
    email: Annotated[str, Field(max_length=320)] | None = None
    phone: Annotated[str, Field(max_length=64)] | None = None
    tags: Labels | None = None
    description: Annotated[str, Field(max_length=10000)] | None = None
    relatedRoles: Labels | None = None
    _path_id = field_validator("entity_id")(validate_path_id)


class RoleCreate(Input):
    id: PathId | None = None
    role_id: Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,64}$")] | None = None
    name: Text
    author: Annotated[str, Field(max_length=200)] = ""
    description: Annotated[str, Field(max_length=10000)] = ""
    traits: Labels = Field(default_factory=list)
    skills: Labels = Field(default_factory=list)
    characteristics: dict[str, Any] = Field(default_factory=dict)
    relatedMemories: Labels = Field(default_factory=list)
    relatedContacts: Labels = Field(default_factory=list)
    _path_id = field_validator("id")(validate_path_id)

    @model_validator(mode="after")
    def consistent_id_alias(self):
        if self.id is not None and self.role_id is not None and self.id != self.role_id:
            raise ValueError("id and role_id must agree")
        return self

    @field_validator("characteristics")
    @classmethod
    def bounded_json(cls, value):
        import json
        if len(json.dumps(value, allow_nan=False)) > 20000:
            raise ValueError("Characteristics JSON is too large")
        return value


class RolePatch(Input):
    name: Text | None = None
    description: Annotated[str, Field(max_length=10000)] | None = None
    traits: Labels | None = None
    skills: Labels | None = None
    characteristics: dict[str, Any] | None = None
    relatedMemories: Labels | None = None
    relatedContacts: Labels | None = None
    _bounded = field_validator("characteristics")(RoleCreate.bounded_json.__func__)


class RoleAIComplete(Input):
    role_name: Text
    brief_description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] = ""
    target_field: Literal["persona", "speaking_style", "schedule", "description", "persona_prompt", "world_schedule", "notebook.identity", "notebook.personality_history", "notebook.speaking_style", "notebook.home_world", "notebook.customs_festivals", "notebook.daily_life", "notebook.relationships"] = "persona"
    existing_text: Annotated[str, Field(max_length=100_000)] | None = None
    instruction: Annotated[str, Field(max_length=10000)] | None = None
    role_id: Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,64}$")] | None = None
    stream: bool = Field(default=False, strict=True)

    notebook_version: str | None = None
    source_revision: str | None = None
    mode: Literal["polish", "expand", "answer_questions", "fix_issues"] | None = None
    answers: list[dict[str, str]] | None = None
    issue_codes: list[str] | None = None

    @field_validator("target_field")
    @classmethod
    def normalize_target(cls, value):
        return {"persona_prompt": "persona", "world_schedule": "schedule"}.get(value, value)

    @model_validator(mode="after")
    def legacy_targets_keep_original_protocol(self):
        # 契约 §4：旧 targets 保持原协议，笔记本专用字段在调用模型前拒绝。
        if not self.target_field.startswith("notebook.") and any(
            getattr(self, name) is not None
            for name in ("notebook_version", "source_revision", "mode", "answers", "issue_codes")
        ):
            raise ValueError("notebook fields require a notebook.* target_field")
        return self


class MemoryCreate(Input):
    scope_id: Scope = "wechatauto"  # D24: may be omitted; v1.1.8 aliases read as wechatauto
    title: Text
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100000)]
    tags: Labels = Field(default_factory=list)
    relatedMemories: Labels = Field(default_factory=list)
    layer: Literal["event", "episodic", "semantic", "procedural", "core_profile", "session"] = "semantic"
    tier: Literal["hot", "warm", "cold"] | None = None
    entity_ids: Labels = Field(default_factory=list)
    importance: float = Field(default=0.5, ge=0, le=1)
    confidence: float = Field(default=1, ge=0, le=1)

    @field_validator("scope_id")
    @classmethod
    def _person_scope(cls, value: str) -> str:
        from app.person_scope import normalize_scope
        return normalize_scope(value)


class MemoryPatch(Input):
    title: Text | None = None
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100000)] | None = None
    tags: Labels | None = None
    relatedMemories: Labels | None = None


class EmptyInput(Input):
    pass


# ---- B5 role generation chain ------------------------------------------------
OperationId = Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")]
GenerationStepName = Literal["appearance", "personality", "history", "speaking_style", "tone",
                             "places", "rhythm", "festivals", "people"]
# Oversized text/images are reported as 413 by the handler, so the schema
# bounds here only stop pathological bodies before they are parsed further.
GenerationFlags = Annotated[dict[Annotated[str, StringConstraints(max_length=64)],
                                 dict[Literal["pinned", "pinned_once", "once_per_year", "once_per_event", "variant_group"],
                                      bool | Annotated[str, StringConstraints(min_length=1, max_length=30)]]],
                            Field(max_length=200)]


class GenerationImage(Input):
    media_type: Literal["image/png", "image/jpeg", "image/webp"]
    data: Annotated[str, Field(min_length=1, max_length=8_000_000)]


class GenerationCreate(Input):
    operation_id: OperationId
    source_kind: Literal["text", "keywords", "image", "mixed"]
    text: Annotated[str, Field(max_length=100_000)] | None = None
    keywords: Annotated[list[Annotated[str, Field(max_length=1000)]], Field(max_length=200)] | None = None
    image: GenerationImage | None = None


class GenerationGenerate(Input):
    operation_id: OperationId
    depends_on: Annotated[dict[GenerationStepName, Annotated[int, Field(ge=1)]], Field(max_length=9)]
    instruction: Annotated[str, Field(max_length=100_000)] | None = None
    replaces_candidate_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None
    # D7: appearance only; used for this one generation, never stored in the session source.
    image: GenerationImage | None = None
    # D11: unaccepted editor content, for this one generation only; never stored.
    draft: dict[str, Any] | None = None


class GenerationAccept(Input):
    operation_id: OperationId
    expected_revision: Annotated[int, Field(ge=0)]
    candidate_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None
    content: dict[str, Any] | None = None


class GenerationKeep(Input):
    operation_id: OperationId
    expected_revision: Annotated[int, Field(ge=1)]


class GenerationAssemble(Input):
    scheduling_flags: GenerationFlags = Field(default_factory=dict)


class GenerationApply(Input):
    operation_id: OperationId
    preview_revision: Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
    scheduling_flags: GenerationFlags = Field(default_factory=dict)
