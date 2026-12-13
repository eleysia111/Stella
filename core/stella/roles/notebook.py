"""Data-only notebook schema shared by API and package readers."""
from __future__ import annotations
import hashlib
import json
import re

CHAPTERS = ("identity", "personality_history", "speaking_style", "home_world", "customs_festivals", "daily_life", "relationships")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def digest(value):
    if isinstance(value, str):
        data = value.replace("\r\n", "\n").encode("utf-8")
    else:
        data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def valid_text(value, limit):
    return isinstance(value, str) and len(value) <= limit and not any((ord(c) < 32 and c not in "\t\r\n") or 0xD800 <= ord(c) <= 0xDFFF or ord(c) == 127 for c in value)


def validate_chapters(value):
    if not isinstance(value, dict) or set(value) != set(CHAPTERS) or any(not valid_text(v, 20000) for v in value.values()) or sum(map(len, value.values())) > 100000:
        raise ValueError("notebook_invalid")
    return dict(value)


def validate_notebook(value, role_id):
    if not isinstance(value, dict):
        raise ValueError("notebook_invalid")
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError("notebook_version_unsupported")
    required = {"schema_version", "role_id", "chapters", "origin", "base_source_revision", "base_chapter_revisions", "last_application"}
    # generation_managed (B5 §7): chapters whose runtime fields the generation
    # chain owns; the notebook is only a readable view for them.
    if not required <= set(value) or set(value) - required - {"generation_managed"} or value["role_id"] != role_id or value["origin"] not in {"manual", "reverse_generated", "imported"}:
        raise ValueError("notebook_invalid")
    validate_chapters(value["chapters"])
    if "generation_managed" in value:
        managed = value["generation_managed"]
        if not isinstance(managed, list) or any(not isinstance(c, str) or c not in CHAPTERS for c in managed) or len(set(managed)) != len(managed):
            raise ValueError("notebook_invalid")
    if not isinstance(value["base_source_revision"], str) or not DIGEST.fullmatch(value["base_source_revision"]):
        raise ValueError("notebook_invalid")
    revisions = value["base_chapter_revisions"]
    if not isinstance(revisions, dict) or set(revisions) != set(CHAPTERS) or any(v is not None and (not isinstance(v, str) or not DIGEST.fullmatch(v)) for v in revisions.values()):
        raise ValueError("notebook_invalid")
    last = value["last_application"]
    if last is not None:
        keys = {"chapter_revisions", "source_revision", "conversion_version", "prompt_version", "provider_id", "model", "applied_at", "operation_id"}
        if not isinstance(last, dict) or not keys <= set(last) or set(last) - keys - {"imported_history", "source_role_id"}:
            raise ValueError("notebook_invalid")
        if not isinstance(last["chapter_revisions"], dict) or set(last["chapter_revisions"]) != set(CHAPTERS) or any(not isinstance(v, str) or not DIGEST.fullmatch(v) for v in last["chapter_revisions"].values()):
            raise ValueError("notebook_invalid")
        if not isinstance(last["source_revision"], str) or not DIGEST.fullmatch(last["source_revision"]):
            raise ValueError("notebook_invalid")
        from datetime import datetime
        from uuid import UUID
        if not isinstance(last["operation_id"], str) or not isinstance(last["applied_at"], str):
            raise ValueError("notebook_invalid")
        UUID(last["operation_id"])
        if datetime.fromisoformat(last["applied_at"]).utcoffset() is None:
            raise ValueError("notebook_invalid")
        for k in ("conversion_version", "prompt_version", "provider_id", "model", "source_role_id"):
            if k in last and last[k] is not None and not valid_text(last[k], 256):
                raise ValueError("notebook_invalid")
        if "imported_history" in last and last["imported_history"] is not True:
            raise ValueError("notebook_invalid")
    return value
