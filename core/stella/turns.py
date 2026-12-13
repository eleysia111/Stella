"""Bounded, media-aware input turns. Transport messages remain independent."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field

from .media import NormalizedInbound


def conversation_key(message: NormalizedInbound) -> tuple[str, str, str]:
    return (message.scope_id, str(message.metadata.get("conversation_id") or message.scope_id), message.entity_id)


def turn_id(messages: tuple[NormalizedInbound, ...]) -> str:
    value = "\0".join((*conversation_key(messages[0]), *(item.message_id for item in messages)))
    return "turn:" + hashlib.sha256(value.encode()).hexdigest()[:32]


@dataclass
class _Entry:
    message: NormalizedInbound
    arrived: float
    revision: int
    ready: bool = False


@dataclass
class _Conversation:
    entries: list[_Entry] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    revision: int = 0
    last_arrival: float = float("-inf")
    deadline: float = 0.0


class InboundTurnBuffer:
    def __init__(self, *, quiet: float = 2, active: float = 5, continuation: float = 2,
                 maximum: float = 8, max_messages: int = 32) -> None:
        self.quiet, self.active, self.continuation, self.maximum = quiet, active, continuation, maximum
        self.max_messages = max_messages
        self.conversations: dict[tuple[str, str, str], _Conversation] = {}

    def observe(self, message: NormalizedInbound, now: float) -> bool:
        state = self.conversations.setdefault(conversation_key(message), _Conversation())
        if any(item.message.message_id == message.message_id for item in state.entries):
            return False
        if not state.entries:
            wait = self.active if now - state.last_arrival <= 30 else self.quiet
            if message.attachments and not message.text.strip() and "image" in message.content_kinds:
                wait = max(wait, 4 if self.maximum >= 4 else self.maximum)
            state.deadline = now + min(wait, self.maximum)
        elif state.deadline > now:
            candidate = min(now + self.continuation, state.entries[0].arrived + self.maximum)
            if not message.text.strip() and message.content_kinds == ("sticker",):
                candidate = min(candidate, state.deadline)
            state.deadline = candidate
        state.revision += 1
        state.entries.append(_Entry(message, now, state.revision))
        state.last_arrival = now
        state.changed.set()
        return True

    def ready(self, message: NormalizedInbound, now: float) -> None:
        key = conversation_key(message)
        if key not in self.conversations or not any(item.message.message_id == message.message_id for item in self.conversations[key].entries):
            self.observe(message, now)
        state = self.conversations[key]
        for entry in state.entries:
            if entry.message.message_id == message.message_id:
                entry.message, entry.ready = message, True
                break
        state.changed.set()

    def discard(self, message: NormalizedInbound) -> None:
        state = self.conversations.get(conversation_key(message))
        if state:
            state.entries[:] = [item for item in state.entries if item.message.message_id != message.message_id]
            state.changed.set()

    def revision(self, key: tuple[str, str, str]) -> int:
        return self.conversations[key].revision

    def has_newer(self, key: tuple[str, str, str], revision: int) -> bool:
        return any(item.revision > revision for item in self.conversations[key].entries)

    def pending(self, key: tuple[str, str, str]) -> bool:
        state = self.conversations.get(key)
        return bool(state and state.entries)

    async def take(self, key: tuple[str, str, str], *, flush: bool = False) -> tuple[NormalizedInbound, ...]:
        state = self.conversations[key]
        while state.entries:
            state.changed.clear()
            now = asyncio.get_running_loop().time()
            # Group speakers may share history, but never share one input turn.
            sender = state.entries[0].message.sender_id
            batch = []
            for entry in state.entries[:self.max_messages]:
                if entry.message.sender_id != sender:
                    break
                batch.append(entry)
            if all(entry.ready for entry in batch) and (flush or now >= state.deadline):
                del state.entries[:len(batch)]
                return tuple(entry.message for entry in batch)
            timeout = max(0.001, state.deadline - now) if now < state.deadline else None
            try:
                await asyncio.wait_for(state.changed.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
        return ()


def combine_turn(messages: tuple[NormalizedInbound, ...]) -> NormalizedInbound:
    first = messages[0]
    return NormalizedInbound(
        message_id=turn_id(messages), scope_id=first.scope_id, entity_id=first.entity_id,
        text="\n".join(item.prompt_text() for item in messages),
        attachments=tuple(attachment for item in messages for attachment in item.attachments),
        received_at=messages[-1].received_at, sender_id=first.sender_id,
        conversation_kind=first.conversation_kind,
        metadata={**first.metadata, "source_message_ids": [item.message_id for item in messages]},
    )
