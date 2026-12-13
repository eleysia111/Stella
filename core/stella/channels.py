from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from .capabilities import CapabilityStatus
from .media import StickerAsset


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class InboundMessage:
    message_id: str
    scope_id: str
    entity_id: str
    text: str
    received_at: str = ""
    sender_id: str = ""
    conversation_kind: str = "private"
    content: tuple[Mapping[str, Any], ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.message_id or not self.scope_id or not self.entity_id:
            raise ValueError("message_id, scope_id and entity_id are required")
        if not isinstance(self.text, str):
            raise ValueError("text must be a string")
        if not self.received_at:
            object.__setattr__(self, "received_at", utc_now())
        if self.conversation_kind not in {"private", "group"}:
            raise ValueError("conversation_kind must be private or group")
        if not isinstance(self.content, tuple) or any(not isinstance(item, Mapping) for item in self.content):
            raise ValueError("content must be a tuple of mappings")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")


class Channel(Protocol):
    """Transport boundary plus explicit lifecycle hooks for production channels."""

    def receive(self) -> InboundMessage: ...

    def send(self, scope_id: str, entity_id: str, text: str) -> str: ...

    def send_sticker(self, scope_id: str, entity_id: str, sticker: StickerAsset) -> str: ...

    async def reconnect(self) -> None: ...

    async def stop(self) -> None: ...

    def capability_status(self) -> Mapping[str, CapabilityStatus]: ...


class InboundChannel(Protocol):
    """Optional live channel boundary used by Stella's adapters."""

    def normalize(self, payload: Mapping[str, Any], *, scope_id: str, entity_id: str) -> InboundMessage: ...

    def send_text(self, scope_id: str, entity_id: str, text: str) -> str: ...

    def send_sticker(self, scope_id: str, entity_id: str, sticker: StickerAsset) -> str: ...

    def capability_status(self) -> Mapping[str, CapabilityStatus]: ...

