"""把 wechatauto 的只读消息流接到 Stella 的隔离适配层。

本模块只依赖候选仓库公开的 ``WeChatDB`` / ``db.Listener`` 形状，不向
Stella 主树写文件，也不会在构造适配器时启动微信、激活 UIA 或发送消息。
真正使用时由调用方显式调用 :meth:`WeChatAutoStellaAdapter.start` 或
发送方法。发送结果未知后适配器会熔断，必须由人工确认并显式清除状态。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import mimetypes
import os
import re
import sqlite3
import threading
import tempfile
import time
import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from PIL import Image


class BridgeError(RuntimeError):
    """桥接层错误。"""


class SendError(BridgeError):
    """发送明确失败，调用方不得自动重试。"""


class SendOutcomeUnknownError(SendError):
    """发送动作已执行但结果未知，继续发送可能产生重复消息。"""


class UnsupportedCapabilityError(BridgeError):
    """当前候选没有可验证的能力。"""


_STICKER_MAX_BYTES = 32 * 1024 * 1024
_STICKER_MAX_PIXELS = 16_000_000
_STICKER_LIVE_ACCEPTED_CLIENTS = frozenset({"4.1.15.55"})


def _sticker_value(sticker: Any, name: str, default: Any = None) -> Any:
    if isinstance(sticker, Mapping):
        return sticker.get(name, default)
    return getattr(sticker, name, default)


def _sticker_label(sticker: Any) -> str:
    for name in ("slug", "resource_id", "name", "id"):
        value = _sticker_value(sticker, name, "")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "animated-sticker"


def _validate_animated_sticker(path: str | Path, sticker: Any) -> tuple[bool, str]:
    """验证待发送资源确实包含动画帧，避免把 GIF 首帧当作表情发送。"""

    metadata = _sticker_value(sticker, "metadata", {})
    if not isinstance(metadata, Mapping):
        metadata = {}
    explicit_animated = _sticker_value(sticker, "animated", None)
    if explicit_animated is None:
        explicit_animated = metadata.get("animated")
    if explicit_animated is False:
        return False, "sticker_not_animated"
    try:
        source = Path(path)
        size = source.stat().st_size
        if size <= 0 or size > _STICKER_MAX_BYTES:
            return False, "sticker_size_invalid"
    except OSError:
        return False, "sticker_path_unreadable"
    try:
        with Image.open(source) as image:
            if image.format != "GIF":
                return False, "sticker_format_unsupported"
            if image.width * image.height > _STICKER_MAX_PIXELS:
                return False, "sticker_pixel_limit_exceeded"
            frames = int(getattr(image, "n_frames", 1) or 1)
            if frames >= 2:
                return True, ""
            return False, "sticker_has_one_frame"
    except Exception:
        return False, "sticker_animation_unverified"


@dataclass(frozen=True)
class BridgeCapability:
    """不要求导入 Stella 即可审计的能力状态。"""

    name: str
    state: str
    reason: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.state == "ready"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state,
            "available": self.available,
            "reason": self.reason,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class BridgeMediaPayload:
    """仅存在于内存中的多模态载荷。

    ``descriptor()`` 会被放进事件内容和账本；原始 ``data`` 永远不进入
    ``BridgeInboundEvent.to_dict()``，避免把媒体正文写进持久事件日志。
    """

    kind: str
    mime: str
    data: bytes
    resource_id: str = ""
    animated: bool = False
    frame_count: int = 1
    provider: str = "wechatauto"

    def __post_init__(self) -> None:
        if not self.kind.strip() or not self.mime.strip():
            raise ValueError("media kind and mime must be non-empty")
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("media data must be non-empty bytes")
        if int(self.frame_count) < 1:
            raise ValueError("frame_count must be positive")
        object.__setattr__(self, "frame_count", int(self.frame_count))

    @property
    def size(self) -> int:
        return len(self.data)

    def descriptor(self) -> Mapping[str, Any]:
        """返回可持久化的媒体元数据，不包含 ``data``。"""
        return {
            "kind": self.kind,
            "provider": self.provider,
            "mime": self.mime,
            "resource_id": self.resource_id,
            "animated": bool(self.animated),
            "frame_count": self.frame_count,
            "bytes": self.size,
            "in_memory": True,
        }

    @classmethod
    def from_emoticon_result(cls, result: Any) -> "BridgeMediaPayload":
        """把 ``EmoticonDecodeResult`` 转成桥接层内存载荷。"""
        return cls(
            kind="sticker",
            mime=_text(getattr(result, "mime", "")),
            data=getattr(result, "data", b""),
            resource_id=_text(getattr(result, "resource_id", "")),
            animated=bool(getattr(result, "animated", False)),
            frame_count=int(getattr(result, "frame_count", 1) or 1),
            provider="wechatauto.emoticon",
        )


@dataclass(frozen=True)
class BridgeInboundEnvelope:
    """投递给下游的内存信封。

    ``event`` 是唯一允许进入 ``EventLedger`` 的部分；``media`` 只在本次
    回调期间持有解码后的字节。信封没有 ``to_dict``，避免调用方误把媒体
    正文持久化。
    """

    event: "BridgeInboundEvent"
    media: tuple[BridgeMediaPayload, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.event, BridgeInboundEvent):
            raise TypeError("event must be BridgeInboundEvent")
        if not isinstance(self.media, tuple):
            raise TypeError("media must be a tuple")
        if any(not isinstance(item, BridgeMediaPayload) for item in self.media):
            raise TypeError("media items must be BridgeMediaPayload")

    @classmethod
    def from_event(
            cls, event: "BridgeInboundEvent",
            media: Sequence[BridgeMediaPayload] = (),
    ) -> "BridgeInboundEnvelope":
        """创建信封并把媒体描述附加到事件副本。"""

        payloads = tuple(media)
        result = event
        for item in payloads:
            result = result.with_media(item)
        return cls(result, payloads)

    @property
    def has_media(self) -> bool:
        """是否包含仍在内存中的媒体正文。"""

        return bool(self.media)

    def to_stella_inbound(self, *, max_bytes: int = 10 * 1024 * 1024) -> Any:
        """显式转换为 Stella 的模型输入；只在本次调用中处理内存媒体。

        返回值可能含 data URL 或文档提取文本，不能写回 EventLedger。
        此转换不注册频道、不调用模型、不发送消息，也不写入媒体文件。
        """

        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        try:
            import base64
            from stella.media import MediaAttachment, MediaKind, NormalizedInbound
            from stella.media.documents import DocumentExtractionError, extract_document
            from stella.media.image import prepare_image_for_upload
        except ImportError as exc:
            raise BridgeError("stella_package_unavailable") from exc
        attachments = []
        available = {item.kind for item in self.media}
        required = {item.get("kind") for item in self.event.content
                    if item.get("kind") in {"image", "sticker", "file"}}
        if not required.issubset(available):
            raise BridgeError("inbound_media_not_ready")
        for media in self.media:
            if media.size > max_bytes:
                raise BridgeError("inbound_media_too_large")
            metadata = {"provider": media.provider, "animated": media.animated,
                        "frame_count": media.frame_count}
            url = ""
            mime = media.mime
            size = media.size
            filename = media.resource_id if media.kind == "file" else ""
            if media.kind in {"image", "sticker"}:
                prepared = prepare_image_for_upload(media.data, max_output_bytes=max_bytes)
                mime, size = prepared.mime_type, len(prepared.data)
                url = "data:" + mime + ";base64," + base64.b64encode(prepared.data).decode("ascii")
                metadata.update({"hydrated": True, "width": prepared.width,
                                 "height": prepared.height,
                                 "source_format": prepared.source_format})
            elif media.kind == "file":
                try:
                    document = extract_document(media.data, filename, max_bytes=max_bytes)
                    metadata.update({"document_text": document.text,
                                     "document_format": document.format,
                                     "document_truncated": document.truncated})
                except DocumentExtractionError as exc:
                    metadata["document_extraction_error"] = str(exc)
            else:
                raise UnsupportedCapabilityError("unsupported_inbound_media_kind")
            attachments.append(MediaAttachment(
                kind=MediaKind(media.kind), media_id=media.resource_id,
                mime_type=mime, url=url, filename=filename, size=size,
                provider_type=media.provider, metadata=metadata,
            ))
        event = self.event
        return NormalizedInbound(
            message_id=event.message_id, scope_id=event.scope_id,
            entity_id=event.entity_id, text=event.text, received_at=event.received_at,
            sender_id=event.sender_id, conversation_kind=event.conversation_kind,
            attachments=tuple(attachments), metadata=event.metadata,
        )


@dataclass(frozen=True)
class BridgeInboundEvent:
    """可直接转换为 Stella ``InboundMessage`` 的稳定事件。"""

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
        for name in ("message_id", "scope_id", "entity_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            object.__setattr__(self, name, value.strip())
        if not isinstance(self.text, str):
            raise ValueError("text must be a string")
        if self.conversation_kind not in {"private", "group"}:
            raise ValueError("conversation_kind must be private or group")
        if not isinstance(self.content, tuple) or any(not isinstance(item, Mapping) for item in self.content):
            raise ValueError("content must be a tuple of mappings")
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def event_id(self) -> str:
        """返回用于下游幂等的稳定事件 ID。"""

        return self.message_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "scope_id": self.scope_id,
            "entity_id": self.entity_id,
            "text": self.text,
            "received_at": self.received_at,
            "sender_id": self.sender_id,
            "conversation_kind": self.conversation_kind,
            "content": [dict(item) for item in self.content],
            "metadata": dict(self.metadata),
        }

    def with_media(self, media: BridgeMediaPayload) -> "BridgeInboundEvent":
        """返回附加媒体描述的新事件；媒体字节仍只保留在调用方内存。"""
        if not isinstance(media, BridgeMediaPayload):
            raise TypeError("media must be BridgeMediaPayload")
        descriptor = dict(media.descriptor())
        descriptor["media_available"] = True
        content = list(self.content)
        for index, item in enumerate(content):
            if item.get("kind") == media.kind:
                merged = dict(item)
                merged.update(descriptor)
                content[index] = merged
                break
        else:
            content.append(descriptor)
        return replace(self, content=tuple(content))

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "BridgeInboundEvent":
        """Restore an event saved by ``EventLedger`` for at-least-once replay."""
        data = dict(payload)
        data["content"] = tuple(data.get("content") or ())
        return cls(**data)

    def to_stella_message(self, factory: Callable[..., Any] | None = None) -> Any:
        """用传入的构造器或已安装的 Stella 类型创建入站消息。

        延迟导入使候选仓库可以在不修改、不安装 Stella 的情况下运行全部
        离线测试；正式接入时调用方可以直接把 ``stella.channels.InboundMessage``
        作为 ``factory`` 传入。
        """

        if factory is None:
            try:
                from stella.channels import InboundMessage  # type: ignore
            except ImportError as exc:
                raise BridgeError("stella_package_unavailable") from exc
            factory = InboundMessage
        return factory(
            message_id=self.message_id,
            scope_id=self.scope_id,
            entity_id=self.entity_id,
            text=self.text,
            received_at=self.received_at,
            sender_id=self.sender_id,
            conversation_kind=self.conversation_kind,
            content=self.content,
            metadata=self.metadata,
        )

    def to_stella_normalized(self) -> Any:
        """转换为 Stella 服务实际消费的 ``NormalizedInbound``。

        这里仅传递消息描述；媒体正文必须由显式的 caller-owned hydration
        路径补齐，避免服务归一化阶段读取缓存或把字节写进历史。
        """

        try:
            from stella.media import MediaAttachment, MediaKind, NormalizedInbound  # type: ignore
        except ImportError as exc:
            raise BridgeError("stella_package_unavailable") from exc
        attachments = []
        for descriptor in self.content:
            kind = _text(descriptor.get("kind"))
            if kind not in {"image", "sticker", "file"}:
                continue
            try:
                media_kind = MediaKind(kind)
            except ValueError:
                continue
            available = bool(descriptor.get("media_available"))
            metadata = {
                "provider": _text(descriptor.get("provider")) or "wechatauto",
                "provider_type": _text(descriptor.get("provider_type")),
                "media_available": available,
                "source_shard": _text(descriptor.get("shard")),
                "source_local_id": descriptor.get("local_id"),
            }
            if not available:
                metadata["media_preparation_error"] = "media_not_hydrated"
            raw_size = descriptor.get("bytes", descriptor.get("size"))
            size = None
            try:
                if raw_size is not None:
                    size = max(0, int(raw_size))
            except (TypeError, ValueError):
                size = None
            resource_id = _text(descriptor.get("resource_id"))
            filename = resource_id if kind == "file" else ""
            attachments.append(MediaAttachment(
                kind=media_kind,
                media_id=resource_id,
                mime_type=_text(descriptor.get("mime") or descriptor.get("mime_type")),
                filename=filename,
                size=size,
                provider_type=metadata["provider"],
                metadata=metadata,
            ))
        return NormalizedInbound(
            message_id=self.message_id,
            scope_id=self.scope_id,
            entity_id=self.entity_id,
            text=self.text,
            received_at=self.received_at,
            sender_id=self.sender_id,
            conversation_kind=self.conversation_kind,
            attachments=tuple(attachments),
            metadata=self.metadata,
        )


_TYPE_NAMES = {
    1: "文本",
    3: "图片",
    34: "语音",
    43: "视频",
    47: "动画表情",
    49: "文件/链接/卡片",
    10000: "系统消息",
    11000: "动画表情",
}
_GROUP_PREFIX = re.compile(r"^(wxid_[0-9A-Za-z_]+):\s*\n")
_UNKNOWN_WORDS = (
    "未知", "unknown", "uncertain", "结果不明", "停止重试",
    "已操作发送", "数据库未确认", "未确认发送",
)


def _text(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _message_type(row: Mapping[str, Any]) -> str:
    value = row.get("type")
    if value not in (None, ""):
        return _text(value)
    value = row.get("local_type")
    try:
        return _TYPE_NAMES.get(int(value), "未知")
    except (TypeError, ValueError):
        return "未知"


def _group_sender(content: str) -> str:
    match = _GROUP_PREFIX.match(content or "")
    return match.group(1) if match else ""


def _strip_group_sender(content: str) -> str:
    return _GROUP_PREFIX.sub("", content or "", count=1)


def _timestamp(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _text(value)
    if number > 10_000_000_000:
        number /= 1000.0
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return _text(value)


def _stable_message_id(account_wxid: str, conversation_id: str, row: Mapping[str, Any]) -> str:
    """用行所在分片和排序信息生成不可变的消息身份。

    ``local_id`` 只在单个 message shard 内唯一，故不能省略 ``shard``；
    ``sort_seq`` 也保留在摘要中，避免不同版本的分片重用行号时碰撞。
    """

    fields = (
        _text(account_wxid),
        conversation_id,
        _text(row.get("shard")),
        _text(row.get("local_id")),
        _text(row.get("sort_seq")),
        _text(row.get("server_id")),
        _text(row.get("sender_username")),
        _message_type(row),
    )
    digest = hashlib.sha256("\x1f".join(fields).encode("utf-8", "surrogatepass")).hexdigest()
    return f"wechatauto:{digest}"


def _content_descriptor(row: Mapping[str, Any], message_type: str) -> tuple[Mapping[str, Any], ...]:
    kind = {
        "图片": "image",
        "动画表情": "sticker",
        "文件/链接/卡片": "file",
        "语音": "voice",
        "视频": "video",
    }.get(message_type)
    if not kind:
        return ()
    return ({
        "kind": kind,
        "provider": "wechatauto",
        "provider_type": message_type,
        "local_id": row.get("local_id"),
        "shard": _text(row.get("shard")),
        "media_available": False,
    },)


class EventLedger:
    """保存观察到的事件，防止进程内重放重复提交给下游。

    ``pending`` 在 sink 抛错时保留，下一次回调可以继续尝试；如果进程在
    sink 成功后、``mark_delivered`` 之前崩溃，仍可能重放，因此 Stella 必须
    使用本事件的 ``message_id`` 做最终幂等键。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS bridge_events ("
            "event_id TEXT PRIMARY KEY, state TEXT NOT NULL, payload TEXT NOT NULL, "
            "first_seen REAL NOT NULL, delivered_at REAL)"
        )
        self._conn.commit()
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _media_enrichment(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
        """只允许同一来源事件从无媒体描述补齐为已验证的媒体描述。"""

        left, right = dict(before), dict(after)
        old_content = left.pop("content", [])
        new_content = right.pop("content", [])
        if left != right or len(old_content) != len(new_content):
            return False
        media_fields = {"provider", "media_available", "mime", "resource_id",
                        "animated", "frame_count", "bytes", "in_memory"}
        changed = False
        for old, new in zip(old_content, new_content):
            if old == new:
                continue
            provider = {"file": "wechatauto.file", "sticker": "wechatauto.emoticon",
                        "image": "wechatauto.image"}.get(old.get("kind"))
            if (not provider or old.get("media_available") is not False or
                    new.get("media_available") is not True or
                    old.get("provider") != "wechatauto" or new.get("provider") != provider or
                    not isinstance(new.get("bytes"), int) or new["bytes"] <= 0):
                return False
            if ({key: value for key, value in old.items() if key not in media_fields} !=
                    {key: value for key, value in new.items() if key not in media_fields}):
                return False
            changed = True
        return changed

    def claim(self, event: BridgeInboundEvent, *, allow_media_enrichment: bool = False) -> bool:
        """声明事件；已确认 delivered 的事件返回 False。"""

        payload = json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True, default=str)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute("SELECT state,payload FROM bridge_events WHERE event_id=?", (event.event_id,)).fetchone()
            if row and row[1] != payload:
                previous = json.loads(row[1])
                current = event.to_dict()
                # 旧回调可能在附件补齐后再次到达；不能把完整描述降级或再次投递。
                if allow_media_enrichment and self._media_enrichment(current, previous):
                    self._conn.commit()
                    return row[0] != "delivered"
                if not (allow_media_enrichment and row[0] == "pending" and
                        self._media_enrichment(previous, current)):
                    self._conn.rollback()
                    raise BridgeError("event_identity_reused_with_different_payload")
            if row and row[0] == "delivered":
                self._conn.commit()
                return False
            now = time.time()
            if row:
                self._conn.execute(
                    "UPDATE bridge_events SET state='pending', payload=? WHERE event_id=?",
                    (payload, event.event_id),
                )
            else:
                self._conn.execute(
                    "INSERT INTO bridge_events(event_id,state,payload,first_seen) VALUES(?,?,?,?)",
                    (event.event_id, "pending", payload, now),
                )
            self._conn.commit()
            return True

    def mark_delivered(self, event_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE bridge_events SET state='delivered', delivered_at=? WHERE event_id=?",
                (time.time(), event_id),
            )
            self._conn.commit()

    def state(self, event_id: str) -> str:
        with self._lock:
            row = self._conn.execute("SELECT state FROM bridge_events WHERE event_id=?", (event_id,)).fetchone()
        return row[0] if row else "missing"

    def pending_events(self) -> list[BridgeInboundEvent]:
        """Return durable pending events in first-seen order for startup replay."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM bridge_events WHERE state='pending' ORDER BY first_seen,event_id"
            ).fetchall()
        return [BridgeInboundEvent.from_dict(json.loads(row[0])) for row in rows]


class WeChatAutoStellaAdapter:
    """隔离的 wechatauto → Stella 适配器。

    ``db``、``sender`` 和 ``listener_factory`` 都可注入假对象，便于离线
    验收。默认工厂是延迟导入的真实候选实现；构造对象本身没有账号副作用。
    """

    def __init__(
        self,
        *,
        db: Any = None,
        db_factory: Callable[[], Any] | None = None,
        sender: Any = None,
        sender_factory: Callable[[], Any] | None = None,
        listener_factory: Callable[..., Any] | None = None,
        state_dir: str | Path | None = None,
        account_wxid: str = "",
        client_version: str = "",
        scope_prefix: str = "wechat-auto",
        interval: float = 1.0,
        max_retries: int = 0,
        retry_delay: float = 1.0,
        max_pending_per_user: int = 200,
        event_ledger: str | Path | None = None,
        media_resolver: Callable[[Mapping[str, Any]], BridgeMediaPayload | None] | None = None,
    ):
        if not scope_prefix.strip():
            raise ValueError("scope_prefix must be non-empty")
        self._db = db
        self._db_factory = db_factory
        self._sender = sender
        self._sender_factory = sender_factory
        self._listener_factory = listener_factory
        if media_resolver is not None and not callable(media_resolver):
            raise TypeError("media_resolver must be callable")
        self._media_resolver = media_resolver
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.account_wxid = _text(account_wxid)
        self.client_version = _text(client_version)
        self.scope_prefix = scope_prefix.strip()
        self.interval = max(0.05, float(interval))
        self.max_retries = max(0, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.max_pending_per_user = max(1, int(max_pending_per_user))
        self._listener = None
        self._self_wxid = self.account_wxid
        self._send_blocked_reason = ""
        self._send_lock = threading.RLock()
        self._envelope_lock = threading.RLock()
        self._ledger_path = Path(event_ledger) if event_ledger is not None else None
        self._ledger = EventLedger(self._ledger_path) if self._ledger_path is not None else None

    @property
    def send_blocked(self) -> bool:
        return bool(self._send_blocked_reason)

    @property
    def send_blocked_reason(self) -> str:
        return self._send_blocked_reason

    def clear_unknown_send(self) -> None:
        """人工确认数据库后清除未知结果熔断；不会自动重发原消息。"""

        with self._send_lock:
            self._send_blocked_reason = ""

    def _get_db(self) -> Any:
        if self._db is None:
            if self._db_factory is None:
                raise BridgeError("database_factory_unconfigured")
            self._db = self._db_factory()
        return self._db

    def _get_sender(self) -> Any:
        if self._sender is None:
            if self._sender_factory is None:
                raise BridgeError("sender_factory_unconfigured")
            self._sender = self._sender_factory()
            if getattr(self._sender, '_cached_db', None) is None:
                self._sender._cached_db = self._get_db()
        return self._sender

    def _resolve_self_wxid(self, db: Any | None = None) -> str:
        if self._self_wxid:
            return self._self_wxid
        db = db or self._get_db()
        try:
            info = db.get_self_info()
        except Exception:
            info = {}
        if isinstance(info, Mapping):
            self._self_wxid = _text(info.get("username"))
        if not self._self_wxid:
            self._self_wxid = _text(getattr(db, "wxid", ""))
        return self._self_wxid

    def event_from_row(
        self,
        row: Mapping[str, Any],
        *,
        conversation_id: str = "",
        self_wxid: str | None = None,
        include_self: bool = False,
    ) -> BridgeInboundEvent | None:
        """把一条 ``db.Listener`` 行映射为稳定的 Stella 事件。"""

        if not isinstance(row, Mapping):
            raise TypeError("row must be a mapping")
        conversation = _text(conversation_id or row.get("username") or row.get("conversation_id"))
        if not conversation:
            return None
        kind = "group" if conversation.casefold().endswith("@chatroom") or _text(row.get("conversation_kind")) == "group" else "private"
        message_type = _message_type(row)
        raw_content = row.get("content")
        content = raw_content.decode("utf-8", "replace") if isinstance(raw_content, bytes) else _text(raw_content)
        sender = _text(row.get("sender_username"))
        if sender.isdigit():
            sender = ""
        if kind == "group" and not sender:
            sender = _group_sender(content)
        identity = _text(self_wxid if self_wxid is not None else self._self_wxid)
        if identity and sender and sender.casefold() == identity.casefold() and not include_self:
            return None
        text = _strip_group_sender(content) if kind == "group" else content
        entity = conversation if kind == "group" else (sender or conversation)
        message_id = _stable_message_id(identity, conversation, row)
        metadata = {
            "conversation_id": conversation,
            "conversation_kind": kind,
            "sender_username": sender,
            "self_identity": identity,
            "self_identity_match": bool(identity and sender and sender.casefold() == identity.casefold()),
            "source": "wechatauto.db.Listener",
            "source_local_id": row.get("local_id"),
            "source_sort_seq": row.get("sort_seq"),
            "source_shard": _text(row.get("shard")),
            "source_type": message_type,
            "identity_confidence": "resolved" if sender else "unknown",
        }
        return BridgeInboundEvent(
            message_id=message_id,
            scope_id=f"{self.scope_prefix}-{kind}",
            entity_id=entity,
            text=text,
            received_at=_timestamp(row.get("create_time")),
            sender_id=sender or _text(row.get("sender_id")),
            conversation_kind=kind,
            content=_content_descriptor(row, message_type),
            metadata=metadata,
        )

    def normalize(
        self,
        payload: Mapping[str, Any],
        *,
        scope_id: str,
        entity_id: str,
        message_id: str = "",
    ) -> BridgeInboundEvent:
        """提供 Stella ``InboundChannel`` 形状的离线归一化入口。"""

        event = self.event_from_row(
            payload,
            conversation_id=entity_id,
            self_wxid=self._self_wxid,
            include_self=True,
        )
        if event is None:
            raise BridgeError("message_row_missing_conversation")
        return BridgeInboundEvent(
            message_id=_text(message_id) or event.message_id,
            scope_id=_text(scope_id) or event.scope_id,
            entity_id=_text(entity_id) or event.entity_id,
            text=event.text,
            received_at=event.received_at,
            sender_id=event.sender_id,
            conversation_kind=event.conversation_kind,
            content=event.content,
            metadata=event.metadata,
        )

    def normalize_sync_event(
        self,
        payload: Mapping[str, Any],
        *,
        scope_prefix: str = "wechat-auto",
    ) -> tuple[Any, ...]:
        """归一化 Listener 行，满足 Stella ``StellaService`` 的输入边界。

        Listener 通常逐行调用此方法；测试和重放也可以传入
        ``Data.data.messages`` 包络。不会读取媒体缓存或激活 GUI。
        """

        prefix = _text(scope_prefix)
        if not prefix:
            raise ValueError("scope_prefix must be non-empty")
        if isinstance(payload, BridgeInboundEvent):
            event = replace(payload, scope_id=f"{prefix}-{payload.conversation_kind}")
            return (event.to_stella_normalized(),)
        if not isinstance(payload, Mapping):
            return ()
        data = payload.get("Data")
        envelope = data.get("data") if isinstance(data, Mapping) else None
        rows = envelope.get("messages") if isinstance(envelope, Mapping) else None
        if not isinstance(rows, list):
            rows = [payload]
        normalized = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            conversation = _text(
                row.get("username") or row.get("conversation_id") or
                row.get("from_user") or row.get("FromUserName")
            )
            if not conversation:
                continue
            event = self.event_from_row(
                row,
                conversation_id=conversation,
                self_wxid=self._self_wxid,
                include_self=False,
            )
            if event is None:
                continue
            event = replace(event, scope_id=f"{prefix}-{event.conversation_kind}")
            normalized.append(event.to_stella_normalized())
        return tuple(normalized)

    def hydrate_for_llm(self, inbound: Any) -> Any:
        """通过显式 reader 按原消息分片/行号准备 Stella 多模态输入。"""

        try:
            from stella.media import MediaKind, NormalizedInbound  # type: ignore
        except ImportError as exc:
            raise BridgeError("stella_package_unavailable") from exc
        if not isinstance(inbound, NormalizedInbound):
            raise TypeError("inbound must be NormalizedInbound")
        if self._media_resolver is None or not inbound.attachments:
            return inbound
        conversation = _text(inbound.metadata.get("conversation_id"))
        if not conversation:
            return inbound

        resolved: list[BridgeMediaPayload] = []
        pending = []
        db = self._get_db()
        for attachment in inbound.attachments:
            descriptor = dict(attachment.metadata)
            if descriptor.get("media_available"):
                pending.append(attachment)
                continue
            local_id = descriptor.get("source_local_id")
            shard = _text(descriptor.get("source_shard"))
            try:
                local_id = int(local_id)
            except (TypeError, ValueError):
                pending.append(attachment)
                continue
            try:
                row = db.get_message_row(conversation, local_id, shard=shard)
                if not isinstance(row, Mapping):
                    pending.append(attachment)
                    continue
                row = {**row, "username": conversation, "kind": attachment.kind.value}
                media = self._media_resolver(row)
            except Exception:
                pending.append(attachment)
                continue
            if (not isinstance(media, BridgeMediaPayload) or
                    media.kind != attachment.kind.value):
                pending.append(attachment)
                continue
            resolved.append(media)

        if not resolved:
            return inbound
        event = BridgeInboundEvent(
            message_id=inbound.message_id,
            scope_id=inbound.scope_id,
            entity_id=inbound.entity_id,
            text=inbound.text,
            received_at=inbound.received_at,
            sender_id=inbound.sender_id,
            conversation_kind=inbound.conversation_kind,
            content=tuple({"kind": item.kind, "media_available": True}
                          for item in resolved),
            metadata=inbound.metadata,
        )
        hydrated = BridgeInboundEnvelope.from_event(event, resolved).to_stella_inbound()
        retained = tuple(item for item in hydrated.attachments if item.kind in
                         {MediaKind.IMAGE, MediaKind.STICKER, MediaKind.FILE})
        return replace(inbound, attachments=retained + tuple(pending))

    def emoticon_envelope_from_row(
        self,
        row: Mapping[str, Any],
        roots: Iterable[str | Path],
        decoder: Any,
        *,
        conversation_id: str = "",
        self_wxid: str | None = None,
        include_self: bool = False,
        media_row: Mapping[str, Any] | None = None,
    ) -> BridgeInboundEnvelope | None:
        """把历史表情消息行关联、解码并封装为一次内存投递。

        关联失败时仍返回没有媒体的事件信封；调用方可以据此保留文本/元数据
        事件，同时把 ``receive_emoji`` 标记为 degraded。解码器必须由调用方
        用显式 wxid/seed 构造，适配器不会扫描进程内存或读取配置。
        """

        event = self.event_from_row(
            row,
            conversation_id=conversation_id,
            self_wxid=self_wxid,
            include_self=include_self,
        )
        if event is None:
            return None
        try:
            from wechatauto.emoticon import resolve_emoticon_message
            resource = resolve_emoticon_message(media_row or row, roots, "full")
            if resource is None:
                return BridgeInboundEnvelope(event)
            result = decoder.decode_file(resource.path)
            media = BridgeMediaPayload.from_emoticon_result(result)
        except Exception:
            # 媒体解码失败不应丢失已经可交付的原始消息事件。
            return BridgeInboundEnvelope(event)
        return BridgeInboundEnvelope.from_event(event, (media,))

    @staticmethod
    def _safe_file_name(value: Any) -> str:
        """Return a basename-only attachment name, or an empty value."""

        raw = _text(value)
        if not raw:
            return ""
        # Weixin's MessageResourceDetail may concatenate a transport marker,
        # a control separator, and the display name (for example
        # ``F!name.pdf\x12!name.pdf``).  Keep only a strict basename token.
        parts = [part.strip() for part in re.split(r"[\x00-\x1f!]+", raw) if part.strip()]
        for name in reversed(parts or [raw]):
            if name in {".", ".."} or Path(name).name != name:
                continue
            if "\x00" in name or not Path(name).suffix:
                continue
            return name
        return ""

    def _file_resource_name(self, row: Mapping[str, Any]) -> str:
        """Resolve a file name from caller data or the read-only resource DB."""

        for key in ("file_name", "resource_name", "name"):
            name = self._safe_file_name(row.get(key))
            if name:
                return name
        candidates = []
        try:
            from wechatauto.media import MediaDownloader
            candidates.append(MediaDownloader(self._get_db())._file_name(dict(row)))
        except Exception:
            pass
        for key in ("packed_info", "content", "source", "compress_content"):
            value = row.get(key)
            if isinstance(value, bytes):
                text = value.decode("utf-8", "replace")
            elif isinstance(value, str):
                text = value
            else:
                continue
            candidates.extend(re.split(r"[\x00-\x1f!]+", text))
        for candidate in candidates:
            name = self._safe_file_name(candidate)
            if name and Path(name).suffix:
                return name
        return ""

    @classmethod
    def _read_file_resource(
        cls,
        roots: Iterable[str | Path],
        name: str,
        *,
        month: str = "",
        max_bytes: int = 50 * 1024 * 1024,
    ) -> bytes | None:
        """Read one exact or unambiguous month-scoped cache file."""

        clean_name = cls._safe_file_name(name)
        if not clean_name:
            return None
        # MessageResourceDetail occasionally prefixes a display name with a
        # transport marker ``+``; the on-disk msg/file cache omits that marker.
        # Try the exact basename first, then the marker-free variant.
        names = [clean_name]
        marker_free = clean_name[1:] if clean_name.startswith("+") else clean_name
        if marker_free and marker_free != clean_name:
            names.append(marker_free)
        for root in roots:
            base = Path(root)
            try:
                base_resolved = base.resolve()
            except OSError:
                continue
            for candidate_name in names:
                if month and re.fullmatch(r"\d{4}-\d{2}", month):
                    candidates = [base / month / candidate_name]
                    if base.name == month:
                        candidates.append(base / candidate_name)
                else:
                    candidates = [base / candidate_name]
                    try:
                        children = sorted(base.iterdir(), key=lambda item: item.name)
                    except OSError:
                        children = []
                    candidates.extend(
                        child / candidate_name for child in children
                        if child.is_dir() and not child.is_symlink()
                    )
                valid = []
                for candidate in candidates:
                    try:
                        resolved = candidate.resolve(strict=True)
                        if os.path.commonpath((str(base_resolved), str(resolved))) != str(base_resolved):
                            continue
                        if not resolved.is_file() or resolved.stat().st_size > max_bytes:
                            continue
                        valid.append(resolved)
                    except (OSError, ValueError):
                        continue
                unique = list(dict.fromkeys(valid))
                if len(unique) == 1:
                    try:
                        return unique[0].read_bytes()
                    except OSError:
                        continue
        return None

    def file_envelope_from_row(
        self,
        row: Mapping[str, Any],
        roots: Iterable[str | Path],
        *,
        conversation_id: str = "",
        self_wxid: str | None = None,
        include_self: bool = False,
        media_row: Mapping[str, Any] | None = None,
    ) -> BridgeInboundEnvelope | None:
        """Associate a received file with a caller-owned cache and keep bytes in memory."""

        event = self.event_from_row(
            row,
            conversation_id=conversation_id,
            self_wxid=self_wxid,
            include_self=include_self,
        )
        if event is None:
            return None
        source = media_row or row
        name = self._file_resource_name(source)
        month = ""
        try:
            timestamp = float(row.get("create_time") or source.get("create_time") or 0)
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            if timestamp > 0:
                month = datetime.fromtimestamp(timestamp).strftime("%Y-%m")
        except (OverflowError, OSError, TypeError, ValueError):
            pass
        data = self._read_file_resource(roots, name, month=month)
        if not name or data is None:
            return BridgeInboundEnvelope(event)
        mime = mimetypes.guess_type(name, strict=False)[0] or "application/octet-stream"
        media = BridgeMediaPayload(
            kind="file",
            mime=mime,
            data=data,
            resource_id=name,
            provider="wechatauto.file",
        )
        return BridgeInboundEnvelope.from_event(event, (media,))

    def image_envelope_from_row(
        self,
        row: Mapping[str, Any],
        reader: Callable[[Mapping[str, Any]], BridgeMediaPayload | None] | None,
        *,
        conversation_id: str = "",
        self_wxid: str | None = None,
        include_self: bool = False,
        media_row: Mapping[str, Any] | None = None,
    ) -> BridgeInboundEnvelope | None:
        """由调用方的只读缓存 reader 提供内存图片，缺失或失败时保留 pending。"""

        event = self.event_from_row(
            row, conversation_id=conversation_id, self_wxid=self_wxid,
            include_self=include_self,
        )
        if event is None:
            return None
        media = None
        if reader is not None:
            try:
                media = reader({**(media_row or row),
                                "username": event.metadata["conversation_id"]})
            except Exception:
                media = None
        if (not isinstance(media, BridgeMediaPayload) or media.kind != "image" or
                not media.mime.startswith("image/") or media.provider != "wechatauto.image"):
            return BridgeInboundEnvelope(event)
        return BridgeInboundEnvelope.from_event(event, (media,))

    def dispatch_event(self, event: BridgeInboundEvent, sink: Callable[[BridgeInboundEvent], Any]) -> bool:
        """向下游投递一条事件，账本已确认的事件直接抑制。"""

        if self._ledger is not None and not self._ledger.claim(event):
            return False
        try:
            sink(event)
        except Exception:
            # 保留 pending，让 Listener 的重试或下次人工恢复继续处理。
            raise
        if self._ledger is not None:
            self._ledger.mark_delivered(event.event_id)
        return True

    def dispatch_envelope(
        self,
        envelope: BridgeInboundEnvelope,
        sink: Callable[[BridgeInboundEnvelope], Any],
    ) -> bool:
        """媒体就绪后投递；缓存未就绪时只保留 pending，不调用下游。

        调用方可定期调用 ``retry_pending_envelopes`` 补取缓存；本方法不会
        下载附件、启动后台线程或把媒体字节保存到账本。
        """

        if not isinstance(envelope, BridgeInboundEnvelope):
            raise TypeError("envelope must be BridgeInboundEnvelope")
        with self._envelope_lock:
            event = envelope.event
            if self._ledger is not None and not self._ledger.claim(event, allow_media_enrichment=True):
                return False
            required = {item.get("kind") for item in event.content
                        if item.get("kind") in {"file", "sticker", "image"}}
            if not required.issubset({item.kind for item in envelope.media}):
                return False
            sink(envelope)
            if self._ledger is not None:
                self._ledger.mark_delivered(event.event_id)
            return True

    def retry_pending_envelopes(
        self,
        sink: Callable[[BridgeInboundEnvelope], Any],
        roots: Iterable[str | Path],
        decoder: Any = None,
        *,
        sessions: Sequence[str] | None = None,
        file_only: bool = False,
        image_only: bool = False,
        image_reader: Callable[[Mapping[str, Any]], BridgeMediaPayload | None] | None = None,
        limit: int = 100,
    ) -> int:
        """有界补取待投递附件；保持原事件身份、正文及元数据不变。

        仅按账本中的会话、分片和行号回读；缺少精确来源或缓存仍未就绪时
        保持 pending。下游失败会继续抛出，且不会确认事件。
        """

        if not callable(sink):
            raise TypeError("sink must be callable")
        roots = tuple(roots)
        allowed = set(sessions) if sessions is not None else None
        delivered = attempted = 0
        for event in self._ensure_event_ledger().pending_events():
            metadata = event.metadata
            conversation = _text(metadata.get("conversation_id"))
            source_type = metadata.get("source_type")
            if allowed is not None and conversation not in allowed:
                continue
            if file_only and source_type != "文件/链接/卡片":
                continue
            if image_only and source_type != "图片":
                continue
            if attempted >= max(0, int(limit)):
                break
            attempted += 1
            media = ()
            if source_type in {"文件/链接/卡片", "动画表情", "图片"}:
                shard = _text(metadata.get("source_shard"))
                try:
                    local_id = int(metadata.get("source_local_id"))
                except (TypeError, ValueError):
                    continue
                if not conversation or not shard or local_id <= 0:
                    continue
                try:
                    raw = self._get_db().get_message_row(conversation, local_id, shard=shard)
                except Exception:
                    continue
                if not isinstance(raw, Mapping):
                    continue
                # 只取媒体结果，避免 raw 行与紧凑 Listener 行的正文差异改写事件。
                if source_type == "文件/链接/卡片":
                    fresh = self.file_envelope_from_row(raw, roots, conversation_id=conversation,
                                                        include_self=True)
                elif source_type == "图片":
                    if image_reader is None:
                        continue
                    fresh = self.image_envelope_from_row(
                        raw, image_reader, conversation_id=conversation, include_self=True)
                elif decoder is not None:
                    fresh = self.emoticon_envelope_from_row(raw, roots, decoder,
                                                            conversation_id=conversation, include_self=True)
                else:
                    continue
                if fresh is not None:
                    media = fresh.media
            envelope = BridgeInboundEnvelope.from_event(event, media)
            delivered += int(self.dispatch_envelope(envelope, sink))
        return delivered

    def _envelope_listener_callback(
        self,
        sink: Callable[[BridgeInboundEnvelope], Any],
        roots: tuple[str | Path, ...],
        decoder: Any,
        image_reader: Callable[[Mapping[str, Any]], BridgeMediaPayload | None] | None = None,
    ) -> Callable[[Mapping[str, Any], Any], None]:
        def callback(row: Mapping[str, Any], _listener: Any = None) -> None:
            conversation = _text(row.get("username") or row.get("conversation_id"))
            # Listener rows intentionally expose a compact public shape and do
            # not include local_type/packed fields.  Media association needs
            # those raw fields, so hydrate only media-shaped rows from the
            # caller-owned DB using the row's shard identity.
            media_row = None
            row_type = _text(row.get("type"))
            if (conversation and row.get("local_type") is None and
                    row_type in {"动画表情", "文件/链接/卡片", "图片"}):
                try:
                    local_id = int(row.get("local_id"))
                except (TypeError, ValueError):
                    local_id = 0
                if local_id:
                    try:
                        raw = self._get_db().get_message_row(
                            conversation, local_id, shard=_text(row.get("shard")))
                    except Exception:
                        raw = None
                    if isinstance(raw, Mapping):
                        media_row = raw
            if row_type == "图片":
                envelope = self.image_envelope_from_row(
                    row, image_reader, conversation_id=conversation,
                    self_wxid=self._resolve_self_wxid(), media_row=media_row,
                )
            elif row_type == "文件/链接/卡片":
                envelope = self.file_envelope_from_row(
                    row,
                    roots,
                    conversation_id=conversation,
                    self_wxid=self._resolve_self_wxid(),
                    media_row=media_row,
                )
            else:
                envelope = self.emoticon_envelope_from_row(
                    row,
                    roots,
                    decoder,
                    conversation_id=conversation,
                    self_wxid=self._resolve_self_wxid(),
                    media_row=media_row,
                )
            if envelope is not None:
                self.dispatch_envelope(envelope, sink)

        return callback

    def start_file_envelopes(
        self,
        sink: Callable[[BridgeInboundEnvelope], Any],
        roots: Iterable[str | Path],
        *,
        sessions: Sequence[str] | None = None,
        discover: bool = True,
    ) -> Any:
        """Start a file-only in-memory listener without requiring an emoji decoder."""

        if not callable(sink):
            raise TypeError("sink must be callable")
        try:
            root_values = tuple(roots)
        except TypeError as exc:
            raise TypeError("roots must be iterable") from exc
        if self._listener is not None:
            return self._listener
        db = self._get_db()
        self._resolve_self_wxid(db)
        if not self._self_wxid:
            raise BridgeError("account_identity_unavailable_listener_not_started")
        self._ensure_event_ledger()
        self.retry_pending_envelopes(sink, root_values, sessions=sessions, file_only=True)

        def callback(row: Mapping[str, Any], _listener: Any = None) -> None:
            conversation = _text(row.get("username") or row.get("conversation_id"))
            if _text(row.get("type")) != "文件/链接/卡片":
                return
            media_row = None
            if conversation and row.get("local_type") is None:
                try:
                    local_id = int(row.get("local_id"))
                except (TypeError, ValueError):
                    local_id = 0
                if local_id:
                    try:
                        raw = self._get_db().get_message_row(
                            conversation, local_id, shard=_text(row.get("shard")))
                    except Exception:
                        raw = None
                    if isinstance(raw, Mapping):
                        media_row = raw
            envelope = self.file_envelope_from_row(
                row,
                root_values,
                conversation_id=conversation,
                self_wxid=self._resolve_self_wxid(),
                media_row=media_row,
            )
            if envelope is not None:
                self.dispatch_envelope(envelope, sink)

        return self._start_listener(callback, sessions, discover)

    def start_image_envelopes(
        self,
        sink: Callable[[BridgeInboundEnvelope], Any],
        reader: Callable[[Mapping[str, Any]], BridgeMediaPayload | None],
        *,
        sessions: Sequence[str] | None = None,
        discover: bool = True,
    ) -> Any:
        """显式启动普通图片监听，缓存读取由调用方提供，不扫描密钥或驱动界面。"""

        if not callable(sink) or not callable(reader):
            raise TypeError("sink and reader must be callable")
        if self._listener is not None:
            return self._listener
        self._resolve_self_wxid(self._get_db())
        if not self._self_wxid:
            raise BridgeError("account_identity_unavailable_listener_not_started")
        self._ensure_event_ledger()
        self.retry_pending_envelopes(sink, (), sessions=sessions,
                                     image_only=True, image_reader=reader)
        media_callback = self._envelope_listener_callback(sink, (), None, reader)

        def callback(row: Mapping[str, Any], listener: Any = None) -> None:
            if _message_type(row) == "图片":
                media_callback(row, listener)

        return self._start_listener(callback, sessions, discover)

    def _start_listener(
        self,
        callback: Callable[[Mapping[str, Any], Any], None],
        sessions: Sequence[str] | None,
        discover: bool,
    ) -> Any:
        """创建并启动已准备好回调的底层监听器。"""

        db = self._get_db()
        if self._listener_factory is None:
            from wechatauto.db import Listener
            factory = Listener
        else:
            factory = self._listener_factory
        kwargs = {
            "interval": self.interval,
            "watermark_file": self.watermark_file or None,
            "max_retries": self.max_retries,
            "retry_delay": self.retry_delay,
            "max_pending_per_user": self.max_pending_per_user,
        }
        self._listener = factory(db, **kwargs)
        if sessions:
            for user in sessions:
                self._listener.add_listener(str(user), callback)
        else:
            self._listener.add_all(callback, discover=discover)
        self._listener.start()
        return self._listener

    def start_envelopes(
        self,
        sink: Callable[[BridgeInboundEnvelope], Any],
        roots: Iterable[str | Path],
        decoder: Any,
        *,
        sessions: Sequence[str] | None = None,
        discover: bool = True,
    ) -> Any:
        """显式启动带内存媒体信封的监听器。

        ``roots`` 和 ``decoder`` 必须由调用方提供；本方法不会扫描 seed、读取
        配置或写入媒体文件。启动时会重新关联 pending 的缓存；运行期间由
        调用方定期调用 ``retry_pending_envelopes`` 补取尚未到达的附件。
        """

        if not callable(sink):
            raise TypeError("sink must be callable")
        if decoder is None:
            raise ValueError("decoder is required")
        try:
            root_values = tuple(roots)
        except TypeError as exc:
            raise TypeError("roots must be iterable") from exc
        if self._listener is not None:
            return self._listener
        db = self._get_db()
        self._resolve_self_wxid(db)
        if not self._self_wxid:
            raise BridgeError("account_identity_unavailable_listener_not_started")
        self._ensure_event_ledger()
        self.retry_pending_envelopes(sink, root_values, decoder, sessions=sessions)
        callback = self._envelope_listener_callback(sink, root_values, decoder)
        return self._start_listener(callback, sessions, discover)

    def _listener_callback(self, sink: Callable[[BridgeInboundEvent], Any]) -> Callable[[Mapping[str, Any], Any], None]:
        def callback(row: Mapping[str, Any], _listener: Any = None) -> None:
            event = self.event_from_row(row, self_wxid=self._resolve_self_wxid())
            if event is not None:
                self.dispatch_event(event, sink)

        return callback

    @property
    def watermark_file(self) -> str:
        if self.state_dir is None:
            return ""
        account = self._self_wxid or self.account_wxid or "unknown-account"
        account_key = hashlib.sha256(account.encode("utf-8", "replace")).hexdigest()[:16]
        target = self.state_dir / account_key
        target.mkdir(parents=True, exist_ok=True)
        return str(target / "listener_watermark.json")

    def _ensure_event_ledger(self) -> EventLedger:
        if self._ledger is None:
            if self.state_dir is None or not self._self_wxid:
                raise BridgeError("account_scoped_state_required_listener_not_started")
            account_key = hashlib.sha256(self._self_wxid.encode("utf-8", "replace")).hexdigest()[:16]
            self._ledger_path = self.state_dir / account_key / "events.sqlite3"
            self._ledger = EventLedger(self._ledger_path)
        return self._ledger

    @property
    def watermark(self) -> dict[str, int]:
        """返回当前监听器的每会话水位快照。"""

        listener = self._listener
        raw = getattr(listener, "watermark", {}) if listener is not None else {}
        return {str(key): int(value) for key, value in dict(raw or {}).items()}

    def start(
        self,
        sink: Callable[[BridgeInboundEvent], Any],
        *,
        sessions: Sequence[str] | None = None,
        discover: bool = True,
    ) -> Any:
        """显式启动数据库监听；该方法才会打开数据库并读取账号状态。"""

        if not callable(sink):
            raise TypeError("sink must be callable")
        if self._listener is not None:
            return self._listener
        db = self._get_db()
        self._resolve_self_wxid(db)
        if not self._self_wxid:
            raise BridgeError("account_identity_unavailable_listener_not_started")
        ledger = self._ensure_event_ledger()
        # Listener advances its source cursor even after its retry budget is
        # exhausted. Recover durable pending events before reading new rows.
        # Replayed events retain their message_id, so Stella can deduplicate a
        # sink that completed just before the previous process stopped.
        for event in ledger.pending_events():
            sink(event)
            ledger.mark_delivered(event.event_id)
        if self._listener_factory is None:
            from wechatauto.db import Listener
            factory = Listener
        else:
            factory = self._listener_factory
        kwargs = {
            "interval": self.interval,
            "watermark_file": self.watermark_file or None,
            "max_retries": self.max_retries,
            "retry_delay": self.retry_delay,
            "max_pending_per_user": self.max_pending_per_user,
        }
        self._listener = factory(db, **kwargs)
        callback = self._listener_callback(sink)
        if sessions:
            for user in sessions:
                self._listener.add_listener(str(user), callback)
        else:
            self._listener.add_all(callback, discover=discover)
        self._listener.start()
        return self._listener

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.stop()

    def doctor_read_only(self, *, limit: int = 500) -> dict[str, Any]:
        """读取会话与群数量，不触碰 GUI、不发送、不修改生产配置。"""

        db = self._get_db()
        self_wxid = self._resolve_self_wxid(db)
        sessions = list(db.get_sessions(limit=max(1, int(limit))))
        groups = [row for row in sessions if _text(row.get("username")).casefold().endswith("@chatroom")]
        return {
            "ok": True,
            "account_wxid": self_wxid,
            "client_version": self.client_version or "unknown",
            "session_count": len(sessions),
            "group_count": len(groups),
            "group_wxids": [_text(row.get("username")) for row in groups],
            "read_only": True,
        }

    def resolve_entity_id(self, value: str) -> str:
        """把显示名解析为 wxid；解析失败时原样返回并由发送层决定。"""

        value = _text(value)
        if not value or value.casefold().endswith("@chatroom") or value.startswith("wxid_") or value == "filehelper":
            return value
        db = self._get_db()
        try:
            group = db.group_name_to_id(value)
        except Exception:
            group = None
        if group:
            return _text(group)
        try:
            hits = db.search_contact(value)
        except Exception:
            hits = []
        for hit in hits or []:
            if not isinstance(hit, Mapping):
                continue
            if value in {_text(hit.get("remark")), _text(hit.get("nick_name")), _text(hit.get("username"))}:
                return _text(hit.get("username")) or value
        return value

    def get_group_members(self, chatroom_wxid: str) -> list[dict[str, Any]]:
        """读取群成员 wxid/昵称；此方法不激活 UI。"""

        room = _text(chatroom_wxid)
        if not room.casefold().endswith("@chatroom"):
            raise ValueError("chatroom_wxid must end with @chatroom")
        rows = self._get_db().get_group_members(room)
        return [dict(row) for row in rows or [] if isinstance(row, Mapping)]

    def capability_status(self) -> dict[str, Any]:
        """返回保守状态；单资产实测不等同于生产接入验收。"""

        sticker_method = self._find_sticker_method(self._sender)
        sticker_primitive = getattr(sticker_method, "__name__", "") if sticker_method else ""
        sticker_owner = getattr(sticker_method, "__self__", None)
        sticker_live_verified = bool(
            sticker_method is not None and
            getattr(sticker_method, "__name__", "") == "send_sticker" and
            type(sticker_owner).__module__ == "wechatauto.guia" and
            type(sticker_owner).__name__ == "WeChatGUI" and
            self.client_version in _STICKER_LIVE_ACCEPTED_CLIENTS
        )
        try:
            sticker_native_slot_capable = bool(
                sticker_method is not None and
                "custom_emoji_index" in inspect.signature(sticker_method).parameters
            )
        except (TypeError, ValueError):
            sticker_native_slot_capable = False
        details = {
            "client_version": self.client_version or "unknown",
            "live_acceptance_required": True,
            "watermark_file_configured": bool(self.watermark_file),
            "send_blocked": self.send_blocked,
            "emoji_decoder": "historical_cache_verified_first_frame_png",
            "emoji_animation_export": "unavailable",
            "sticker_sender_primitive": sticker_primitive or "unconfigured",
            "native_custom_emoji_sender": (
                "explicit_manifest_slot" if sticker_native_slot_capable else "unavailable"
            ),
            "animated_emoji_live_acceptance": (
                "single_asset_native_slot_verified" if sticker_live_verified and sticker_native_slot_capable
                else "single_multiframe_gif_verified" if sticker_live_verified
                else "pending"
            ),
        }
        status: dict[str, BridgeCapability] = {
            "database_read": BridgeCapability("database_read", "degraded", "live_read_not_checked", details),
            "listener_private": BridgeCapability("listener_private", "degraded", "live_listener_not_checked", details),
            "listener_group": BridgeCapability("listener_group", "degraded", "live_listener_not_checked", details),
            "send_private_text": BridgeCapability("send_private_text", "degraded", "live_send_not_accepted", details),
            "send_group_text": BridgeCapability("send_group_text", "degraded", "live_send_not_accepted", details),
            "send_private_image": BridgeCapability("send_private_image", "degraded", "live_media_send_not_accepted", details),
            "send_group_image": BridgeCapability("send_group_image", "degraded", "live_media_send_not_accepted", details),
            "send_private_file": BridgeCapability("send_private_file", "degraded", "live_media_send_not_accepted", details),
            "send_group_file": BridgeCapability("send_group_file", "degraded", "live_media_send_not_accepted", details),
            "receive_image": BridgeCapability("receive_image", "degraded", "current_client_media_not_checked", details),
            "receive_file": BridgeCapability("receive_file", "degraded", "current_client_media_not_checked", details),
            "receive_emoji": BridgeCapability("receive_emoji", "degraded", "live_event_media_sink_not_verified", details),
            "send_animated_emoji": BridgeCapability(
                "send_animated_emoji",
                "degraded" if sticker_method else "unavailable",
                ("single_asset_native_slot_live_acceptance_verified_production_adoption_pending"
                 if sticker_live_verified and sticker_native_slot_capable else
                 "single_asset_live_acceptance_verified_production_adoption_pending"
                 if sticker_live_verified else
                 "primitive_configured_live_acceptance_pending"
                 if sticker_method else "no_verified_outbound_primitive"),
                details,
            ),
        }
        try:
            from stella.capabilities import CapabilityStatus  # type: ignore
        except ImportError:
            return status
        return {
            name: CapabilityStatus(value.name, value.state, value.reason, value.details)
            for name, value in status.items()
        }

    @staticmethod
    def _response_success(response: Any) -> bool:
        if isinstance(response, Mapping):
            if response.get("status") in {"成功", "success", "ok", True}:
                return True
            if response.get("is_success") is True:
                return True
        if isinstance(response, str):
            lowered = response.casefold()
            return bool(response.strip()) and not any(word.casefold() in lowered for word in ("失败", "error", "unknown"))
        return response is True

    @staticmethod
    def _response_unknown(response: Any) -> bool:
        if isinstance(response, Mapping):
            text = " ".join(_text(response.get(key)) for key in ("message", "reason", "error"))
        else:
            text = _text(response)
        lowered = text.casefold()
        return any(word.casefold() in lowered for word in _UNKNOWN_WORDS)

    @staticmethod
    def _receipt(target: str, kind: str, value: str) -> str:
        stamp = f"{time.time_ns()}:{target}:{kind}:{value}"
        return "wechatauto-send:" + hashlib.sha256(stamp.encode("utf-8")).hexdigest()

    @staticmethod
    def _send_attachment(method: Callable[..., Any], path: str, target: str) -> Any:
        """按签名只调用一次，并在入口支持时要求数据库回读确认。"""

        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "verify" not in parameters:
            raise UnsupportedCapabilityError("sender_attachment_method_lacks_readback_verification")
        kwargs: dict[str, Any] = {"who": target, "verify": True}
        return method(path, **kwargs)

    @staticmethod
    def _find_sticker_method(sender: Any) -> Callable[..., Any] | None:
        """找出明确的原生动画表情发送原语，不把图片发送当作替代。"""

        owners = (getattr(sender, "_gui", None), sender)
        for owner in owners:
            if owner is None:
                continue
            for name in ("send_sticker", "send_emotion", "send_emoji",
                         "SendEmotion", "SendEmoji"):
                method = getattr(owner, name, None)
                if callable(method):
                    return method
        return None

    @staticmethod
    def _send_sticker_primitive(method: Callable[..., Any], path: str,
                                target: str, sticker: Any = None) -> Any:
        """只调用带 ``verify`` 的表情原语；旧 WCF 入口必须显式拒绝。"""

        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "verify" not in parameters:
            raise UnsupportedCapabilityError(
                "sender_sticker_method_lacks_readback_verification")
        kwargs: dict[str, Any] = {"verify": True}
        metadata = _sticker_value(sticker, "metadata", {})
        if not isinstance(metadata, Mapping):
            metadata = {}
        custom_emoji_index = metadata.get("custom_emoji_index")
        if "custom_emoji_index" in parameters and custom_emoji_index is not None:
            try:
                kwargs["custom_emoji_index"] = int(custom_emoji_index)
            except (TypeError, ValueError) as exc:
                raise UnsupportedCapabilityError(
                    "sticker_custom_emoji_index_invalid") from exc
        if "who" in parameters:
            kwargs["who"] = target
        elif "receiver" in parameters:
            kwargs["receiver"] = target
        elif "entity_id" in parameters:
            kwargs["entity_id"] = target
        else:
            # Keep the target positional only when the signature exposes a
            # second positional slot; otherwise a malformed primitive is
            # rejected before any UI action can occur.
            positional = [
                parameter for parameter in parameters.values()
                if parameter.kind in (parameter.POSITIONAL_ONLY,
                                      parameter.POSITIONAL_OR_KEYWORD)
            ]
            if len(positional) < 2:
                raise UnsupportedCapabilityError(
                    "sender_sticker_method_target_argument_missing")
            return method(path, target, **kwargs)
        return method(path, **kwargs)

    def _send_once(self, kind: str, entity_id: str, value: Any,
                   *, receipt_value: str | None = None,
                   sticker: Any = None) -> str:
        if self.send_blocked:
            raise SendOutcomeUnknownError(self._send_blocked_reason)
        target = _text(entity_id)
        if not target:
            raise ValueError("entity_id is required")
        sender = self._get_sender()
        try:
            if kind == "text":
                gui = getattr(sender, "_gui", None)
                method = getattr(gui, "send_msg", None)
                if not callable(method):
                    method = getattr(sender, "send_msg", None)
                if not callable(method):
                    method = getattr(sender, "send_text", None)
                if not callable(method):
                    raise UnsupportedCapabilityError("sender_text_method_missing")
                try:
                    parameters = inspect.signature(method).parameters
                except (TypeError, ValueError):
                    parameters = {}
                if "verify" not in parameters:
                    raise UnsupportedCapabilityError("sender_text_method_lacks_readback_verification")
                if getattr(method, "__name__", "") == "send_text":
                    response = method(target, value, verify=True)
                else:
                    response = method(value, who=target, verify=True)
            elif kind == "file":
                gui = getattr(sender, "_gui", None)
                if callable(getattr(gui, "send_file", None)):
                    response = gui.send_file(value, who=target, verify=True)
                else:
                    method = getattr(sender, "send_file", None) or getattr(sender, "SendFiles", None)
                    if not callable(method):
                        raise UnsupportedCapabilityError("sender_file_method_missing")
                    response = self._send_attachment(method, value, target)
            elif kind == "image":
                gui = getattr(sender, "_gui", None)
                if callable(getattr(gui, "send_image", None)):
                    response = gui.send_image(value, who=target, verify=True)
                else:
                    method = getattr(sender, "send_image", None) or getattr(sender, "SendImage", None)
                    if not callable(method):
                        raise UnsupportedCapabilityError("sender_image_method_missing")
                    response = self._send_attachment(method, value, target)
            elif kind == "sticker":
                method = self._find_sticker_method(sender)
                if method is None:
                    raise UnsupportedCapabilityError("sender_sticker_method_missing")
                response = self._send_sticker_primitive(method, value, target, sticker)
            else:
                raise UnsupportedCapabilityError(f"unsupported_send_kind:{kind}")
        except SendOutcomeUnknownError:
            raise
        except UnsupportedCapabilityError:
            raise
        except Exception as exc:
            # UI 事件可能已到达微信后才抛异常；没有可验证阶段信息时采取保守熔断。
            self._send_blocked_reason = "send_outcome_unknown_exception"
            raise SendOutcomeUnknownError(self._send_blocked_reason) from exc
        if not self._response_success(response):
            self._send_blocked_reason = (
                "send_outcome_unknown_response"
                if self._response_unknown(response)
                else f"send_{kind}_not_confirmed"
            )
            raise SendOutcomeUnknownError(self._send_blocked_reason)
        return self._receipt(target, kind, _text(receipt_value if receipt_value is not None else value))

    def send_text(self, scope_id: str, entity_id: str, text: str) -> str:
        if not _text(scope_id):
            raise ValueError("scope_id is required")
        if not _text(text):
            raise ValueError("text is required")
        with self._send_lock:
            return self._send_once("text", entity_id, text)

    def send_file(self, scope_id: str, entity_id: str, path: str | Path) -> str:
        if not _text(scope_id):
            raise ValueError("scope_id is required")
        with self._send_lock:
            return self._send_once("file", entity_id, str(path))

    def send_image(self, scope_id: str, entity_id: str, path: str | Path) -> str:
        if not _text(scope_id):
            raise ValueError("scope_id is required")
        with self._send_lock:
            return self._send_once("image", entity_id, str(path))

    def send_sticker(self, scope_id: str, entity_id: str, sticker: Any) -> str:
        if not _text(scope_id):
            raise ValueError("scope_id is required")
        target = _text(entity_id)
        if not target:
            raise ValueError("entity_id is required")
        if isinstance(sticker, (str, Path)):
            source = str(sticker)
            label = Path(source).name or "animated-sticker"
            sticker_value = sticker
        else:
            label = _sticker_label(sticker)
            source = _sticker_value(sticker, "path", "")
            sticker_value = sticker
            if (_sticker_value(sticker, "enabled", True) is False or
                    _sticker_value(sticker, "approved", True) is False):
                raise UnsupportedCapabilityError("sticker_not_approved_or_enabled")
            metadata = _sticker_value(sticker, "metadata", {})
            if not isinstance(metadata, Mapping):
                metadata = {}
            delivery_mode = _text(metadata.get("delivery_mode")).casefold()
            if (delivery_mode == "native_emoji"
                    and metadata.get("custom_emoji_index") is None):
                raise UnsupportedCapabilityError(
                    "sticker_custom_emoji_index_required")
        temporary: Any = None
        if not source:
            data = _sticker_value(sticker, "content", b"")
            if not isinstance(data, bytes) or not data:
                raise UnsupportedCapabilityError("sticker_path_or_content_required")
            mime = str(_sticker_value(sticker, "mime_type", "image/gif") or "image/gif")
            if mime not in {"image/gif", "application/octet-stream"}:
                raise UnsupportedCapabilityError("sticker_format_unsupported")
            suffix = ".gif"
            temporary = tempfile.TemporaryDirectory(prefix="wechatauto-sticker-")
            source = str(Path(temporary.name) / ("asset" + suffix))
            try:
                Path(source).write_bytes(data)
            except OSError as exc:
                temporary.cleanup()
                raise UnsupportedCapabilityError("sticker_tempfile_unavailable") from exc
        try:
            valid, reason = _validate_animated_sticker(source, sticker_value)
            if not valid:
                raise UnsupportedCapabilityError(reason)
            with self._send_lock:
                return self._send_once(
                    "sticker", target, source, receipt_value=label,
                    sticker=sticker_value)
        finally:
            if temporary is not None:
                temporary.cleanup()

    def close(self) -> None:
        self.stop()
        if self._ledger is not None:
            self._ledger.close()


class WeChatAutoStellaListener:
    """把同步、线程回调 Listener 暴露为 Stella 的异步生命周期。"""

    def __init__(
        self,
        adapter: WeChatAutoStellaAdapter,
        *,
        sessions: Sequence[str] | None = None,
        discover: bool = True,
        callback_timeout_seconds: float = 120.0,
    ) -> None:
        if not isinstance(adapter, WeChatAutoStellaAdapter):
            raise TypeError("adapter must be WeChatAutoStellaAdapter")
        if not 1 <= float(callback_timeout_seconds) <= 600:
            raise ValueError("callback_timeout_seconds out of range")
        self.adapter = adapter
        self.sessions = tuple(str(item) for item in sessions) if sessions else None
        self.discover = bool(discover)
        self.callback_timeout_seconds = float(callback_timeout_seconds)
        self._reconnect_requested: asyncio.Event | None = None
        self._running = False

    def capability_status(self) -> dict[str, Any]:
        try:
            from stella.capabilities import CapabilityStatus  # type: ignore
        except ImportError as exc:
            raise BridgeError("stella_package_unavailable") from exc
        return {
            "receive": CapabilityStatus(
                "receive", "degraded", "sustained_live_soak_pending",
                {"transport": "wechatauto.db.Listener", "running": self._running,
                 "single_live_events_observed": True},
            ),
            "reconnect": CapabilityStatus(
                "reconnect", "degraded", "live_reconnect_acceptance_pending",
                {"strategy": "stop_and_restart_listener"},
            ),
            "stop": CapabilityStatus(
                "stop", "ready", details={"graceful_close": True},
            ),
        }

    async def run_forever(
        self,
        on_event: Callable[[Any], Any],
        *,
        stop_event: asyncio.Event,
    ) -> None:
        if not callable(on_event):
            raise TypeError("on_event must be callable")
        loop = asyncio.get_running_loop()
        if self._reconnect_requested is None:
            self._reconnect_requested = asyncio.Event()

        def deliver(event: BridgeInboundEvent) -> None:
            future = asyncio.run_coroutine_threadsafe(on_event(event), loop)
            try:
                future.result(timeout=self.callback_timeout_seconds)
            except Exception:
                future.cancel()
                raise

        self._running = True
        try:
            while not stop_event.is_set():
                await asyncio.to_thread(
                    self.adapter.start,
                    deliver,
                    sessions=self.sessions,
                    discover=self.discover,
                )
                reconnect = self._reconnect_requested
                assert reconnect is not None
                stop_wait = asyncio.create_task(stop_event.wait())
                reconnect_wait = asyncio.create_task(reconnect.wait())
                done, pending = await asyncio.wait(
                    (stop_wait, reconnect_wait),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.to_thread(self.adapter.stop)
                if stop_wait in done and stop_event.is_set():
                    break
                reconnect.clear()
        finally:
            self._running = False
            await asyncio.to_thread(self.adapter.stop)

    async def reconnect(self) -> None:
        if self._reconnect_requested is not None:
            self._reconnect_requested.set()

    async def stop(self) -> None:
        await asyncio.to_thread(self.adapter.stop)
        if self._reconnect_requested is not None:
            self._reconnect_requested.set()


__all__ = [
    "BridgeCapability",
    "BridgeMediaPayload",
    "BridgeInboundEnvelope",
    "BridgeError",
    "BridgeInboundEvent",
    "EventLedger",
    "SendError",
    "SendOutcomeUnknownError",
    "UnsupportedCapabilityError",
    "WeChatAutoStellaAdapter",
    "WeChatAutoStellaListener",
]
