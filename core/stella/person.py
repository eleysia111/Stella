"""Desktop D24: one person, one memory.

Within a role, a WeChat contact is one person (their wxid) whether they write in a
private chat or in a group. Private and group conversations share one data scope (the
channel prefix, ``wechatauto``); where something was said is only its *origin*. A group
is a conversation and a place: only facts about the group as a whole stay on the group ID.

These helpers are pure and channel neutral; ``StellaService`` and ``StellaRuntime`` use
them to decide whose memory, relationship and mood an inbound message touches (Q17), and
what a reply may retrieve (Q16 / Q16a).
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Iterable, Mapping, Sequence

from .media import NormalizedInbound

CONVERSATION_KINDS = frozenset({"private", "group"})
_SPLIT_SUFFIXES = ("-private", "-group")
# Turn metadata set by the service for a group turn (D24 §3, §5).
SUBJECT_KEY = "subject_entity_id"
ADDRESSED_KEY = "addressed_subject_ids"
MENTIONED_KEY = "mentioned_entity_ids"
# D24 §4.1: what a private reply carries from the person's recent group messages.
GROUP_REMARKS_HOURS = 72
GROUP_REMARKS_LIMIT = 20
GROUP_REMARK_CHARS = 200
GROUP_REMARKS_TOTAL_CHARS = 3000

_REFER_BLOCK = re.compile(r"<refermsg>(.*?)</refermsg>", re.S | re.I)
_CHAT_USER = re.compile(r"<chatusr>\s*([^<\s]+)\s*</chatusr>", re.I)
_FROM_USER = re.compile(r"<fromusr>\s*([^<\s]+)\s*</fromusr>", re.I)


def person_scope(scope_id: str) -> str:
    """``wechatauto-private`` / ``wechatauto-group`` → ``wechatauto``; anything else unchanged."""
    value = str(scope_id or "")
    for suffix in _SPLIT_SUFFIXES:
        if value.endswith(suffix) and len(value) > len(suffix):
            return value[: -len(suffix)]
    return value


def unify_scope(inbound: NormalizedInbound) -> NormalizedInbound:
    scope = person_scope(inbound.scope_id)
    return inbound if scope == inbound.scope_id else replace(inbound, scope_id=scope)


def conversation_id_of(inbound: NormalizedInbound) -> str:
    return str(inbound.metadata.get("conversation_id") or inbound.entity_id)


def is_group(inbound: NormalizedInbound) -> bool:
    return inbound.conversation_kind == "group"


def speaker_of(inbound: NormalizedInbound) -> str:
    """The person who wrote this message: the sender in a group, the contact in private."""
    if is_group(inbound):
        return str(inbound.sender_id or "").strip() or conversation_id_of(inbound)
    return inbound.entity_id


def subject_of(inbound: NormalizedInbound) -> str:
    """Whose memory, relationship and mood a (combined) inbound turn is about."""
    chosen = inbound.metadata.get(SUBJECT_KEY)
    if isinstance(chosen, str) and chosen.strip():
        return chosen.strip()
    return speaker_of(inbound)


def origin_of(inbound: NormalizedInbound) -> dict[str, str]:
    kind = inbound.conversation_kind if inbound.conversation_kind in CONVERSATION_KINDS else "private"
    return {"conversation_kind": kind, "conversation_id": conversation_id_of(inbound)}


def merge_origins(*groups: Iterable[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    """Union of origins, deduplicated by (kind, conversation), first-seen order."""
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for group in groups:
        for item in group or ():
            if not isinstance(item, Mapping):
                continue
            kind = str(item.get("conversation_kind") or "")
            conversation = str(item.get("conversation_id") or "")
            if kind in CONVERSATION_KINDS and conversation:
                seen.setdefault((kind, conversation), {"conversation_kind": kind, "conversation_id": conversation})
    return list(seen.values())


def origins_of(metadata: Mapping[str, Any] | None) -> list[dict[str, str]]:
    return merge_origins((metadata or {}).get("origins"))


def group_only(metadata: Mapping[str, Any] | None) -> bool:
    """Q16a: every origin is a group (a memory merged with a private one is not)."""
    origins = origins_of(metadata)
    return bool(origins) and all(item["conversation_kind"] == "group" for item in origins)


def quoted_user(text: str) -> str:
    """The wxid whose message this one quotes (WeChat ``refermsg``), or ""."""
    block = _REFER_BLOCK.search(text or "")
    if not block:
        return ""
    found = _CHAT_USER.search(block.group(1)) or _FROM_USER.search(block.group(1))
    return found.group(1).strip() if found else ""


def mentions(text: str, names: Sequence[str]) -> bool:
    """WeChat ``@名字`` (ends with a space, U+2005 or punctuation); same rule as the reply policy."""
    folded = (text or "").casefold()
    for name in names:
        handle = f"@{str(name).strip()}".casefold()
        if len(handle) < 2:
            continue
        start = folded.find(handle)
        while start >= 0:
            end = start + len(handle)
            if end == len(folded) or folded[end].isspace() or not folded[end].isalnum():
                return True
            start = folded.find(handle, start + 1)
    return False


def addressed_to_her(inbound: NormalizedInbound, *, mention_names: Sequence[str], self_ids: Sequence[str]) -> bool:
    """D24 §5 rules 1 and 2: @her, or a quote of one of her messages."""
    if mentions(inbound.text, mention_names):
        return True
    quoted = quoted_user(inbound.text).casefold()
    return bool(quoted) and quoted in {str(item).casefold() for item in self_ids if item}


def mentioned_people(inbound: NormalizedInbound, names_to_ids: Mapping[str, str], *, exclude: Sequence[str] = ()) -> tuple[str, ...]:
    """People this message @-mentions or quotes, as far as their wxid is known."""
    found: list[str] = []
    for name, wxid in names_to_ids.items():
        if wxid and mentions(inbound.text, (name,)):
            found.append(wxid)
    quoted = quoted_user(inbound.text)
    if quoted:
        found.append(quoted)
    skip = {str(item).casefold() for item in exclude if item}
    return tuple(dict.fromkeys(item for item in found if item.casefold() not in skip))


def group_turn_roles(inputs: Sequence[NormalizedInbound], *, mention_names: Sequence[str],
                     self_ids: Sequence[str], will_reply: bool) -> tuple[str, tuple[str, ...]]:
    """(trigger speaker, every speaker the turn counts toward) for a group turn (D24 §5).

    The trigger is the last message addressed to her (rule 1 or 2); when none is, the
    last message of the turn (the group policy let it through). Rule 3 counts only the
    trigger's speaker, and only when she answers the turn; other speakers count only if
    their own message is addressed to her."""
    if not inputs:
        return "", ()
    addressed = [item for item in inputs if addressed_to_her(item, mention_names=mention_names, self_ids=self_ids)]
    trigger = addressed[-1] if addressed else inputs[-1]
    counted = [speaker_of(item) for item in addressed] + ([speaker_of(trigger)] if will_reply else [])
    return speaker_of(trigger), tuple(dict.fromkeys(item for item in counted if item))


__all__ = [
    "ADDRESSED_KEY", "CONVERSATION_KINDS", "GROUP_REMARKS_HOURS", "GROUP_REMARKS_LIMIT", "GROUP_REMARKS_TOTAL_CHARS",
    "GROUP_REMARK_CHARS", "MENTIONED_KEY", "SUBJECT_KEY", "addressed_to_her", "conversation_id_of", "group_only",
    "group_turn_roles", "is_group", "mentioned_people", "mentions", "merge_origins", "origin_of", "origins_of",
    "person_scope", "quoted_user", "speaker_of", "subject_of", "unify_scope",
]
