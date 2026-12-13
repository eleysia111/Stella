from __future__ import annotations

import json
import hashlib
import base64
import binascii
import importlib.util
import io
import logging
import socket
import ssl
import urllib.parse
import urllib.error
import urllib.request

from stella.net import build_opener, urlopen  # K52: never through a port proxy
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlencode, urlsplit

from ..channels import InboundMessage
from ..capabilities import CapabilityStatus
from ..media import DocumentExtractionError, MediaAttachment, MediaKind, NormalizedInbound, StickerAsset, extract_document, normalize_inbound
from ..media.image import ImagePreparationError, image_payload_profile, prepare_image_for_upload


class WeChatPadProAdapterError(RuntimeError):
    pass


class _WeChatCdnRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: tuple[str, ...]) -> None:
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, request, response, code, message, headers, new_url):
        if not _is_allowed_document_url(new_url, self.allowed_hosts):
            raise WeChatPadProAdapterError("provider_document_redirect_host_rejected")
        return super().redirect_request(request, response, code, message, headers, new_url)


@dataclass(frozen=True)
class WeChatPadProEndpoints:
    send_text_path: str = "/Msg/SendTxt"
    send_sticker_path: str = "/Msg/SendEmoji"
    send_image_path: str = "/Msg/UploadImg"
    sticker_search_path: str = "/Search/Stickers"
    download_image_path: str = "/Tools/DownloadImg"
    # DownloadFile returns a provider-side descriptor; Binary returns the
    # original bytes required by document extraction.
    download_file_path: str = "/Tools/DownloadFileBinary"
    auth_name: str = "authcode"
    send_sticker_payload: Callable[[str, str, StickerAsset], Mapping[str, Any]] | None = None

    def __post_init__(self) -> None:
        for name in ("send_text_path", "send_sticker_path", "send_image_path", "sticker_search_path", "download_image_path", "download_file_path", "auth_name"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if not all(getattr(self, name).startswith("/") for name in ("send_text_path", "send_sticker_path", "send_image_path", "sticker_search_path", "download_image_path", "download_file_path")):
            raise ValueError("endpoint paths must be relative")


@dataclass(frozen=True)
class WeChatPadProSettings:
    base_url: str
    authcode: str
    endpoints: WeChatPadProEndpoints = field(default_factory=WeChatPadProEndpoints)
    api_prefix: str = "/api"
    timeout_seconds: float = 15.0
    document_retry_attempts: int = 2
    document_retry_backoff_seconds: float = 0.5
    allowed_document_hosts: tuple[str, ...] = ("qq.com", "qpic.cn", "qlogo.cn", "weixin.qq.com", "wechat.com")
    account_wxid: str = ""

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("base_url must be an absolute http(s) URL without query")
        if not self.authcode.strip():
            raise ValueError("authcode must be non-empty")
        if not isinstance(self.api_prefix, str) or (self.api_prefix and not self.api_prefix.startswith("/")):
            raise ValueError("api_prefix must be empty or start with '/'")
        if not 0.1 <= float(self.timeout_seconds) <= 120:
            raise ValueError("timeout_seconds out of range")
        if type(self.document_retry_attempts) is not int or not 0 <= self.document_retry_attempts <= 5:
            raise ValueError("document_retry_attempts out of range")
        if not 0 <= float(self.document_retry_backoff_seconds) <= 30:
            raise ValueError("document_retry_backoff_seconds out of range")
        if not isinstance(self.allowed_document_hosts, tuple) or any(not isinstance(host, str) or not host.strip() for host in self.allowed_document_hosts):
            raise ValueError("allowed_document_hosts must be a tuple of non-empty host suffixes")
        if not isinstance(self.account_wxid, str):
            raise ValueError("account_wxid must be a string")


class WeChatPadProAdapter:
    """Independent Stella channel adapter for the pinned WeChatPadPro API.

    The text mapping matches the verified business API.  Sticker endpoint and
    payload are intentionally configurable because provider builds differ.
    No Sakura module is imported and credentials are kept only in memory.
    """

    def __init__(self, settings: WeChatPadProSettings) -> None:
        self.settings = settings
        self._sent: dict[str, str] = {}
        self.logger = logging.getLogger("stella.wechatpadpro")

    def capability_status(self) -> dict[str, CapabilityStatus]:
        pdf_available = importlib.util.find_spec("pypdf") is not None
        return {
            "normalize": CapabilityStatus("normalize", "ready", details={"provider": "wechatpadpro"}),
            "send_text": CapabilityStatus("send_text", "ready", details={"endpoint": self.settings.endpoints.send_text_path}),
            "send_sticker": CapabilityStatus("send_sticker", "ready", details={"endpoint": self.settings.endpoints.send_sticker_path}),
            "media_understanding": CapabilityStatus(
                "media_understanding",
                "ready" if pdf_available else "degraded",
                "" if pdf_available else "required_pdf_dependency_missing",
                {"inbound_image_hydration": True, "document_formats": ["txt", "md", "markdown", "docx"] + (["pdf"] if pdf_available else []), "pdf_available": pdf_available, "document_max_bytes": 10 * 1024 * 1024},
            ),
        }

    def normalize(self, payload: Mapping[str, Any], *, scope_id: str, entity_id: str, message_id: str = "provider-message", conversation_kind: str = "private") -> InboundMessage:
        normalized = normalize_inbound(payload, message_id=message_id, scope_id=scope_id, entity_id=entity_id, conversation_kind=conversation_kind)
        return self.to_channel_message(normalized)

    def normalize_sync_event(self, payload: Mapping[str, Any], *, scope_prefix: str = "wechatpadpro") -> tuple[NormalizedInbound, ...]:
        """Normalize the pinned ``Data.data.messages`` event envelope.

        Self messages and provider/system notices are discarded at the
        adapter boundary. Private conversations use the sender as the entity;
        group conversations use the room id so history and proactive state do
        not split by whichever member spoke last.
        """
        if not isinstance(payload, Mapping):
            return ()
        data = payload.get("Data")
        envelope = data.get("data") if isinstance(data, Mapping) else None
        rows = envelope.get("messages") if isinstance(envelope, Mapping) else None
        if not isinstance(rows, list):
            # The persistent sync listener dispatches each row individually;
            # replay and diagnostics may still provide the complete envelope.
            rows = [payload] if _looks_like_sync_message(payload) else []
        normalized: list[NormalizedInbound] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            sender_id = _first_text(row, "sender_id", "SenderId", "from_user", "FromUserName")
            conversation_id = _first_text(row, "conversation_id", "ConversationId", "from_user", "FromUserName")
            message_id = _first_text(row, "new_msg_id", "MsgId", "msg_id", "message_id")
            is_group = _boolish(row.get("is_group", row.get("IsGroup"))) or "@chatroom" in conversation_id
            kind = "group" if is_group else "private"
            if not message_id or not sender_id or not conversation_id:
                continue
            if _boolish(row.get("direction", row.get("IsSend", row.get("is_self")))) or sender_id.casefold() in {"weixin", "filehelper", "fmessage", "newsapp"}:
                continue
            inbound = normalize_inbound(
                row,
                message_id=message_id,
                scope_id=f"{scope_prefix}-{kind}",
                entity_id=conversation_id if is_group else sender_id,
                conversation_kind=kind,
                received_at=_normalize_provider_timestamp(_first_value(row, "created_at", "CreateTime", "received_at")),
                sender_id=sender_id,
            )
            normalized.append(
                NormalizedInbound(
                    message_id=inbound.message_id,
                    scope_id=inbound.scope_id,
                    entity_id=inbound.entity_id,
                    text=inbound.text,
                    attachments=inbound.attachments,
                    received_at=inbound.received_at,
                    sender_id=inbound.sender_id,
                    conversation_kind=inbound.conversation_kind,
                    metadata={**inbound.metadata, "conversation_id": conversation_id},
                )
            )
        return tuple(normalized)

    @staticmethod
    def to_channel_message(message: NormalizedInbound) -> InboundMessage:
        return InboundMessage(
            message_id=message.message_id,
            scope_id=message.scope_id,
            entity_id=message.entity_id,
            text=message.text,
            received_at=message.received_at,
            sender_id=message.sender_id,
            conversation_kind=message.conversation_kind,
            content=tuple({"kind": item.kind.value, "media_id": item.media_id, "mime_type": item.mime_type, "url": item.url, "filename": item.filename, "caption": item.caption} for item in message.attachments),
            metadata=message.metadata,
        )

    def hydrate_for_llm(
        self,
        message: NormalizedInbound,
        *,
        max_bytes: int = 10 * 1024 * 1024,
    ) -> NormalizedInbound:
        """Resolve inbound media into bounded model-ready content.

        WeChatPadPro's sync event carries an encrypted ``download_context``;
        it does not carry a model-ready URL. The returned value is bounded and
        contains no provider credentials or raw provider objects.
        """
        if not isinstance(message, NormalizedInbound):
            raise TypeError("message must be NormalizedInbound")
        attachments: list[MediaAttachment] = []
        for attachment in message.attachments:
            if attachment.kind is MediaKind.FILE:
                try:
                    document = self._download_document_with_retry(attachment, max_bytes=max_bytes)
                    attachments.append(
                        MediaAttachment(
                            kind=attachment.kind,
                            media_id=attachment.media_id,
                            mime_type=attachment.mime_type,
                            filename=attachment.filename,
                            size=attachment.size,
                            caption=attachment.caption,
                            provider_type=attachment.provider_type,
                            metadata={**attachment.metadata, "document_text": document.text, "document_format": document.format, "document_truncated": document.truncated},
                        )
                    )
                except (DocumentExtractionError, WeChatPadProAdapterError) as exc:
                    attachments.append(
                        MediaAttachment(
                            kind=attachment.kind,
                            media_id=attachment.media_id,
                            mime_type=attachment.mime_type,
                            filename=attachment.filename,
                            size=attachment.size,
                            caption=attachment.caption,
                            provider_type=attachment.provider_type,
                            metadata={**attachment.metadata, "document_extraction_error": str(exc)},
                        )
                    )
                continue
            if attachment.kind not in {MediaKind.IMAGE, MediaKind.STICKER}:
                attachments.append(attachment)
                continue
            prepared = self.download_image(attachment, max_bytes=max_bytes)
            data_url = f"data:{prepared.mime_type};base64,{base64.b64encode(prepared.data).decode('ascii')}"
            attachments.append(
                MediaAttachment(
                    kind=attachment.kind,
                    media_id=attachment.media_id,
                    mime_type=prepared.mime_type,
                    url=data_url,
                    filename=attachment.filename,
                    size=len(prepared.data),
                    caption=attachment.caption,
                    provider_type=attachment.provider_type,
                    metadata={
                        "hydrated": True,
                        "source_format": prepared.source_format,
                        "width": prepared.width,
                        "height": prepared.height,
                        "frame_count": prepared.frame_count,
                    },
                )
            )
        return NormalizedInbound(
            message_id=message.message_id,
            scope_id=message.scope_id,
            entity_id=message.entity_id,
            text=message.text,
            attachments=tuple(attachments),
            received_at=message.received_at,
            sender_id=message.sender_id,
            conversation_kind=message.conversation_kind,
            metadata={**message.metadata, "media_hydrated": True},
        )

    def _download_document_with_retry(self, attachment: MediaAttachment, *, max_bytes: int):
        total_attempts = self.settings.document_retry_attempts + 1
        for attempt in range(1, total_attempts + 1):
            try:
                return self.download_document(attachment, max_bytes=max_bytes)
            except (DocumentExtractionError, WeChatPadProAdapterError) as exc:
                reason = str(exc)
                if not _is_retryable_document_error(reason) or attempt >= total_attempts:
                    raise
                delay = self.settings.document_retry_backoff_seconds * (2 ** (attempt - 1))
                self.logger.warning(
                    "wechatpadpro_document_retry message_media_id=%s attempt=%d/%d error=%s retry_in_seconds=%s",
                    attachment.media_id or "unknown",
                    attempt,
                    total_attempts,
                    reason,
                    delay,
                )
                if delay:
                    time.sleep(delay)
        raise AssertionError("unreachable")

    def download_document(self, attachment: MediaAttachment, *, max_bytes: int = 10 * 1024 * 1024):
        """Fetch and extract a supported document without forwarding auth to its host."""
        if not isinstance(attachment, MediaAttachment) or attachment.kind is not MediaKind.FILE:
            raise ValueError("attachment must be a file")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 10 * 1024 * 1024:
            raise ValueError("max_bytes out of range")
        if attachment.size is not None and attachment.size > max_bytes:
            raise DocumentExtractionError("document_too_large")
        inline_error = attachment.metadata.get("inline_data_error")
        if inline_error:
            raise DocumentExtractionError(str(inline_error))
        encoded = attachment.metadata.get("inline_data")
        if isinstance(encoded, bytes):
            data = encoded
        elif isinstance(attachment.metadata.get("file_download_context"), Mapping):
            context = dict(attachment.metadata["file_download_context"])
            context.setdefault("file_name", attachment.filename)
            data = self._download_document_chunks(context, max_bytes=max_bytes)
        elif isinstance(attachment.url, str) and attachment.url.strip():
            if not _is_allowed_document_url(attachment.url, self.settings.allowed_document_hosts):
                raise WeChatPadProAdapterError("provider_document_host_rejected")
            request = urllib.request.Request(attachment.url, headers={"Accept": "application/octet-stream", "User-Agent": "Stella-WeChatPadPro/1.0"})
            opener = build_opener(_WeChatCdnRedirectHandler(self.settings.allowed_document_hosts))
            try:
                with opener.open(request, timeout=self.settings.timeout_seconds) as response:
                    final_url = getattr(response, "url", attachment.url)
                    if not _is_allowed_document_url(final_url, self.settings.allowed_document_hosts):
                        raise WeChatPadProAdapterError("provider_document_redirect_host_rejected")
                    data = _read_bounded(response, max_bytes)
            except WeChatPadProAdapterError:
                raise
            except urllib.error.HTTPError as exc:
                raise WeChatPadProAdapterError(f"provider_document_http_{exc.code}") from exc
            except OSError as exc:
                raise WeChatPadProAdapterError("provider_document_download_failed") from exc
        else:
            raise WeChatPadProAdapterError("provider_document_download_context_missing")
        return extract_document(data, attachment.filename, max_bytes=max_bytes)

    def _download_document_chunks(self, context: Mapping[str, Any], *, max_bytes: int) -> bytes:
        total = _positive_int(_first_value(context, "DataLen", "data_len", "TotalLen", "total_len", "FileSize", "file_size"))
        if total <= 0:
            raw, _ = self._post_document_bytes(self.settings.endpoints.download_file_path, context, max_bytes=max_bytes)
            return raw
        if total > max_bytes:
            raise WeChatPadProAdapterError("provider_document_response_too_large")
        section = context.get("section", context.get("Section"))
        requested = _positive_int(_first_value(section, "data_len", "DataLen")) if isinstance(section, Mapping) else 0
        chunk_size = min(max(requested, 64 * 1024), 1024 * 1024)
        chunks: list[bytes] = []
        offset = 0
        while offset < total:
            request_size = min(chunk_size, total - offset)
            payload = dict(context)
            payload["section"] = {"start_pos": offset, "data_len": request_size}
            chunk, _ = self._post_document_bytes(self.settings.endpoints.download_file_path, payload, max_bytes=max_bytes - offset)
            if not chunk:
                raise WeChatPadProAdapterError("provider_document_chunk_empty")
            if len(chunk) > request_size or offset + len(chunk) > total:
                raise WeChatPadProAdapterError("provider_document_chunk_out_of_range")
            chunks.append(chunk)
            offset += len(chunk)
            if len(chunk) < request_size and offset < total:
                raise WeChatPadProAdapterError("provider_document_chunk_incomplete")
        return b"".join(chunks)

    def _post_document_bytes(self, path: str, payload: Mapping[str, Any], *, max_bytes: int) -> tuple[bytes, str]:
        request = self._media_post_request(path, payload)
        try:
            with urlopen(request, timeout=self.settings.timeout_seconds) as response:
                raw = _read_bounded(response, max_bytes)
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raise WeChatPadProAdapterError(f"provider_document_http_{exc.code}") from exc
        except OSError as exc:
            raise WeChatPadProAdapterError("provider_document_request_failed") from exc
        return _decode_provider_document_response(raw, content_type, max_bytes=max_bytes)

    def download_image(
        self,
        attachment: MediaAttachment,
        *,
        max_bytes: int = 10 * 1024 * 1024,
    ):
        """Download and normalize one inbound WeChat image or sticker."""
        if not isinstance(attachment, MediaAttachment):
            raise TypeError("attachment must be MediaAttachment")
        if attachment.kind not in {MediaKind.IMAGE, MediaKind.STICKER}:
            raise ValueError("attachment is not an image or sticker")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 50 * 1024 * 1024:
            raise ValueError("max_bytes out of range")
        cdn_context = _select_cdn_context(attachment.metadata.get("cdn_download_contexts"))
        context = cdn_context or attachment.metadata.get("download_context")
        if not isinstance(context, Mapping):
            raise WeChatPadProAdapterError("provider_image_download_context_missing")
        endpoint = context.get("endpoint")
        default_path = "/Tools/CdnDownloadImage" if cdn_context else self.settings.endpoints.download_image_path
        path = str(endpoint).strip() if isinstance(endpoint, str) and endpoint.strip() else default_path
        if not path.startswith("/"):
            path = "/" + path
        if path.casefold() in {"/tools/downloadimg", "/api/tools/downloadimg"}:
            path = "/Tools/DownloadImg"
        elif path.casefold() in {"/tools/cdndownloadimage", "/api/tools/cdndownloadimage"}:
            path = "/Tools/CdnDownloadImage"
        else:
            raise WeChatPadProAdapterError("provider_image_download_endpoint_rejected")
        if path.casefold() == "/tools/downloadimg":
            raw, content_type = self._download_image_chunks(path, context, max_bytes=max_bytes)
        else:
            raw, content_type = self._post_bytes(path, context, max_bytes=max_bytes)
        if raw is None:
            raise WeChatPadProAdapterError("provider_image_download_empty")
        try:
            return prepare_image_for_upload(raw, max_output_bytes=max_bytes)
        except ImagePreparationError as exc:
            raise WeChatPadProAdapterError(f"provider_image_decode_failed:{exc}") from exc

    def send_text(self, scope_id: str, entity_id: str, text: str) -> str:
        if not text.strip() or not entity_id.strip():
            raise ValueError("entity_id and text are required")
        payload = {"At": "", "Content": text, "ToWxid": entity_id, "Type": 1}
        return self._post(self.settings.endpoints.send_text_path, payload)

    def send_sticker(self, scope_id: str, entity_id: str, sticker: StickerAsset) -> str:
        if not entity_id.strip():
            raise ValueError("entity_id is required")
        if not isinstance(sticker, StickerAsset) or not sticker.enabled or not sticker.approved:
            raise ValueError("sticker must be an approved StickerAsset")
        asset = sticker
        delivery_mode = str(asset.metadata.get("delivery_mode") or "").strip().casefold()
        # The curated library currently contains static JPEG captures, not
        # native WeChat emoji payloads. Send those through UploadImg; sending
        # only their MD5/length to SendEmoji can be accepted by the API while
        # producing no visible message in WeChat.
        static_image = asset.mime_type.casefold() in {"image/jpeg", "image/png"} or Path(asset.path).suffix.casefold() in {".jpg", ".jpeg", ".png"}
        if delivery_mode == "image" or static_image:
            if asset.content:
                return self.send_image_bytes(scope_id, entity_id, asset.content)
            if asset.path:
                return self.send_image(scope_id, entity_id, asset.path)
            if asset.url:
                return self.send_image_url(scope_id, entity_id, asset.url)
        factory = self.settings.endpoints.send_sticker_payload
        payload = dict(factory(entity_id, scope_id, asset) if factory else _default_sticker_payload(entity_id, asset))
        return self._post(self.settings.endpoints.send_sticker_path, payload)

    def send_image(self, scope_id: str, entity_id: str, path: str | Path) -> str:
        """Send a normal image through UploadImg, not the Emoji endpoint."""
        if not entity_id.strip():
            raise ValueError("entity_id is required")
        image_path = Path(path).expanduser()
        if not image_path.is_file():
            raise ValueError("image file not found")
        data = image_path.read_bytes()
        if not data:
            raise ValueError("image file is empty")
        return self.send_image_bytes(scope_id, entity_id, data)

    def send_image_bytes(self, scope_id: str, entity_id: str, data: bytes) -> str:
        """Send in-memory image bytes through UploadImg."""
        if not entity_id.strip():
            raise ValueError("entity_id is required")
        if not isinstance(data, bytes) or not data:
            raise ValueError("image data is empty")
        payload = {"Base64": base64.b64encode(data).decode("ascii"), "ToWxid": entity_id}
        return self._post(self.settings.endpoints.send_image_path, payload)

    def send_image_url(self, scope_id: str, entity_id: str, url: str, *, max_bytes: int = 10 * 1024 * 1024) -> str:
        """Fetch a remote image in memory and send it through UploadImg."""
        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("image URL must be absolute http(s)")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 50 * 1024 * 1024:
            raise ValueError("max_bytes out of range")
        request = urllib.request.Request(url, headers={"Accept": "image/*", "User-Agent": "Stella-WeChatPadPro/1.0"})
        try:
            with urlopen(request, timeout=self.settings.timeout_seconds) as response:
                data = response.read(max_bytes + 1)
        except OSError as exc:
            raise WeChatPadProAdapterError("provider_image_download_failed") from exc
        if len(data) > max_bytes:
            raise ValueError("image is too large")
        return self.send_image_bytes(scope_id, entity_id, data)

    def _post_bytes(self, path: str, payload: Mapping[str, Any], *, max_bytes: int) -> tuple[bytes, str]:
        """Resolve a provider media response into bounded raw bytes.

        DownloadImg may return image bytes directly, a JSON Base64 field, or a
        short-lived URL in ``Data.url``.  The latter is deliberately fetched
        separately so the local access token is never sent to a CDN origin.
        """
        request = self._media_post_request(path, payload)
        try:
            with urlopen(request, timeout=self.settings.timeout_seconds) as response:
                raw = _read_bounded(response, max_bytes)
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raise WeChatPadProAdapterError(f"provider_media_http_{exc.code}") from exc
        except OSError as exc:
            raise WeChatPadProAdapterError("provider_media_request_failed") from exc

        image_bytes, image_type, resource_url = _decode_provider_media_response(raw, content_type)
        if image_bytes is not None:
            return image_bytes, image_type
        if not resource_url:
            raise WeChatPadProAdapterError("provider_image_download_empty")

        parsed_resource = urlsplit(resource_url)
        if parsed_resource.scheme not in {"http", "https"} or not parsed_resource.netloc:
            raise WeChatPadProAdapterError("provider_media_url_invalid")
        resource_request = urllib.request.Request(
            resource_url,
            method="GET",
            headers={"Accept": "image/*", "User-Agent": "Stella-WeChatPadPro/1.0"},
        )
        try:
            with urlopen(resource_request, timeout=self.settings.timeout_seconds) as response:
                resource_body = _read_bounded(response, max_bytes)
                resource_type = response.headers.get("Content-Type", image_type)
        except urllib.error.HTTPError as exc:
            raise WeChatPadProAdapterError(f"provider_media_resource_http_{exc.code}") from exc
        except OSError as exc:
            raise WeChatPadProAdapterError("provider_media_resource_failed") from exc
        if not _looks_like_image(resource_body, resource_type):
            raise WeChatPadProAdapterError("provider_media_resource_not_image")
        return resource_body, _content_type(resource_type)

    def _download_image_chunks(
        self, path: str, context: Mapping[str, Any], *, max_bytes: int
    ) -> tuple[bytes, str]:
        total = _positive_int(context.get("data_len"))
        section = context.get("section")
        requested = _positive_int(section.get("data_len")) if isinstance(section, Mapping) else 0
        if total <= 0:
            return self._post_bytes(path, context, max_bytes=max_bytes)
        if total > max_bytes:
            raise WeChatPadProAdapterError("provider_media_response_too_large")
        chunk_size = min(max(requested, 64 * 1024), 1024 * 1024)
        chunks: list[bytes] = []
        offset = 0
        content_type = "application/octet-stream"
        while offset < total:
            request_size = min(chunk_size, total - offset)
            request_payload = dict(context)
            request_payload["section"] = {"start_pos": offset, "data_len": request_size}
            chunk, content_type = self._post_bytes(path, request_payload, max_bytes=max_bytes - offset)
            if not chunk:
                raise WeChatPadProAdapterError("provider_image_chunk_empty")
            if len(chunk) > request_size or offset + len(chunk) > total:
                raise WeChatPadProAdapterError("provider_image_chunk_out_of_range")
            chunks.append(chunk)
            offset += len(chunk)
            if len(chunk) < request_size and offset < total:
                raise WeChatPadProAdapterError("provider_image_chunk_incomplete")
        return b"".join(chunks), content_type

    def _media_post_request(self, path: str, payload: Mapping[str, Any]) -> urllib.request.Request:
        query = urlencode({self.settings.endpoints.auth_name: self.settings.authcode})
        local_url = f"{self.settings.base_url.rstrip('/')}{_join_api_path(self.settings.api_prefix, path)}?{query}"
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        return urllib.request.Request(
            local_url,
            method="POST",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, image/*",
                "User-Agent": "Stella-WeChatPadPro/1.0",
                "X-Access-Token": self.settings.authcode,
            },
        )

    def _post(self, path: str, payload: Mapping[str, Any]) -> str:
        query = urlencode({self.settings.endpoints.auth_name: self.settings.authcode})
        url = f"{self.settings.base_url.rstrip('/')}{_join_api_path(self.settings.api_prefix, path)}?{query}"
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            method="POST",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "Stella-WeChatPadPro/1.0",
                "X-Access-Token": self.settings.authcode,
            },
        )
        try:
            with urlopen(request, timeout=self.settings.timeout_seconds) as response:
                raw = response.read(2 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            raise WeChatPadProAdapterError(f"provider_http_{exc.code}") from exc
        except OSError as exc:
            raise WeChatPadProAdapterError("provider_request_failed") from exc
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WeChatPadProAdapterError("provider_response_invalid") from exc
        if not isinstance(result, Mapping):
            raise WeChatPadProAdapterError("provider_response_invalid")
        code = result.get("Code", result.get("code", 0))
        if str(code) not in {"0", "200", "true"} and result.get("Success") is not True:
            raise WeChatPadProAdapterError("provider_rejected_send")
        data = result.get("Data")
        if isinstance(data, Mapping):
            for key in ("MsgId", "msg_id", "MessageId", "message_id", "id"):
                if data.get(key):
                    return str(data[key])
        for key in ("MsgId", "msg_id", "MessageId", "message_id", "request_id"):
            if result.get(key):
                return str(result[key])
        return "accepted"


def _default_sticker_payload(entity_id: str, asset: StickerAsset) -> Mapping[str, Any]:
    md5, total_len = _sticker_digest(asset)
    return {"Md5": md5, "ToWxid": entity_id, "TotalLen": total_len}


def _read_bounded(response: Any, max_bytes: int) -> bytes:
    data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise WeChatPadProAdapterError("provider_media_response_too_large")
    return data


def _content_type(value: str) -> str:
    return value.split(";", 1)[0].strip().lower() or "application/octet-stream"


def _positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _first_text(value: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        candidate = value.get(key)
        if isinstance(candidate, (str, int, float)) and str(candidate).strip():
            return str(candidate).strip()
    return ""


def _normalize_provider_timestamp(value: Any) -> str:
    """Convert provider timestamps to the ISO format used by Stella models.

    WeChatPadPro sends ``CreateTime`` as Unix seconds. Some provider builds
    use milliseconds, while replay tools may already provide ISO 8601.
    Invalid or missing values are left unchanged/empty so the normal model
    validation can emit its usual diagnostic instead of silently inventing a
    timestamp.
    """
    if value in (None, ""):
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            numeric = float(text)
            if not numeric == numeric or numeric in {float("inf"), float("-inf")}:
                return text
            if abs(numeric) >= 100_000_000_000:
                numeric /= 1000
            parsed = datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return text
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return text
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().casefold() in {"1", "true", "yes", "send", "sent", "self", "outbound", "outgoing"}


def _select_cdn_context(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        if any(key in value for key in ("file_no", "file_aes_key", "url", "endpoint")):
            return value
        for quality in ("standard", "original", "thumbnail", "thumb"):
            candidate = value.get(quality)
            if isinstance(candidate, Mapping):
                return candidate
        for candidate in value.values():
            if isinstance(candidate, Mapping):
                selected = _select_cdn_context(candidate)
                if selected is not None:
                    return selected
    elif isinstance(value, (list, tuple)):
        for candidate in value:
            if isinstance(candidate, Mapping):
                selected = _select_cdn_context(candidate)
                if selected is not None:
                    return selected
    return None


def _is_allowed_document_url(value: str, allowed_hosts: tuple[str, ...]) -> bool:
    parsed = urlsplit(str(value).strip())
    if parsed.scheme.casefold() != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        return False
    hostname = parsed.hostname.casefold().rstrip(".")
    return any(hostname == suffix.casefold().lstrip(".") or hostname.endswith("." + suffix.casefold().lstrip(".")) for suffix in allowed_hosts)


def _looks_like_image(data: bytes, content_type: str) -> bool:
    return _content_type(content_type).startswith("image/") or data.startswith(
        (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"RIFF")
    )


def _decode_provider_media_response(
    raw: bytes, content_type: str
) -> tuple[bytes | None, str, str | None]:
    if _looks_like_image(raw, content_type):
        return raw, _content_type(content_type), None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WeChatPadProAdapterError("provider_media_response_invalid") from exc
    if not isinstance(payload, Mapping):
        raise WeChatPadProAdapterError("provider_media_response_invalid")
    code = payload.get("Code", payload.get("code", 0))
    if str(code) not in {"0", "200", "true"} and payload.get("Success") is not True:
        raise WeChatPadProAdapterError("provider_media_rejected")
    root = payload.get("Data", payload.get("data", payload))
    for data in _mapping_nodes(root):
        declared_type = str(data.get("content_type") or data.get("ContentType") or "application/octet-stream")
        for key in ("Image", "image", "Base64", "base64", "Buffer", "buffer", "content"):
            value = data.get(key)
            if isinstance(value, (bytes, bytearray)):
                decoded = bytes(value)
                if decoded:
                    return decoded, _content_type(declared_type), None
                continue
            if isinstance(value, list) and all(isinstance(item, int) and 0 <= item <= 255 for item in value):
                decoded = bytes(value)
                if decoded:
                    return decoded, _content_type(declared_type), None
                continue
            if not isinstance(value, str) or not value.strip():
                continue
            encoded = value.strip()
            mime_type = declared_type
            if encoded.startswith("data:") and "," in encoded:
                header, encoded = encoded.split(",", 1)
                mime_type = header[5:].split(";", 1)[0] or declared_type
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                continue
            if decoded:
                return decoded, _content_type(mime_type), None
        for key in ("url", "Url", "download_url", "downloadUrl"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return None, _content_type(declared_type), value.strip()
    raise WeChatPadProAdapterError("provider_media_bytes_missing")


def _decode_provider_document_response(raw: bytes, content_type: str, *, max_bytes: int) -> tuple[bytes, str]:
    declared = _content_type(content_type)
    if not raw:
        raise WeChatPadProAdapterError("provider_document_bytes_missing")
    if not (declared in {"application/json", "text/json"} or raw.lstrip()[:1] in {b"{", b"["}):
        return raw, declared
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WeChatPadProAdapterError("provider_document_response_invalid") from exc
    code = payload.get("Code", payload.get("code", 0)) if isinstance(payload, Mapping) else -1
    if str(code) not in {"0", "200", "true"} and (not isinstance(payload, Mapping) or payload.get("Success") is not True):
        raise WeChatPadProAdapterError(_provider_document_rejection(payload))
    root = payload.get("Data", payload.get("data", payload)) if isinstance(payload, Mapping) else payload
    for node in _mapping_nodes(root):
        declared_node = str(node.get("content_type") or node.get("ContentType") or declared)
        for key in ("File", "file", "Base64", "base64", "Buffer", "buffer", "Content", "content", "Data", "data"):
            value = node.get(key)
            if isinstance(value, (bytes, bytearray)):
                decoded = bytes(value)
            elif isinstance(value, list) and all(isinstance(item, int) and 0 <= item <= 255 for item in value):
                decoded = bytes(value)
            elif isinstance(value, str) and value.strip():
                encoded = value.strip()
                if encoded.startswith("data:") and "," in encoded:
                    _, encoded = encoded.split(",", 1)
                try:
                    decoded = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error):
                    continue
            else:
                continue
            if not decoded:
                continue
            if len(decoded) > max_bytes:
                raise WeChatPadProAdapterError("provider_document_response_too_large")
            return decoded, _content_type(declared_node)
    raise WeChatPadProAdapterError("provider_document_bytes_missing")


def _provider_document_rejection(payload: Any) -> str:
    """Keep provider rejection diagnostics without retaining the raw payload."""
    if not isinstance(payload, Mapping):
        return "provider_document_rejected"
    code = payload.get("Code", payload.get("code", ""))
    code_value = payload.get("CodeValue", payload.get("code_value", ""))
    message = payload.get("Message", payload.get("message", ""))
    request_id = payload.get("request_id", payload.get("RequestId", ""))
    data = payload.get("Data", payload.get("data"))
    base_response = data.get("baseResponse", data.get("BaseResponse")) if isinstance(data, Mapping) else None
    ret = base_response.get("ret", base_response.get("Ret")) if isinstance(base_response, Mapping) else ""
    details = ["provider_document_rejected"]
    for name, value in (("code", code), ("code_value", code_value), ("ret", ret), ("request_id", request_id)):
        if value not in (None, ""):
            details.append(f"{name}={str(value).strip()[:120]}")
    if message not in (None, ""):
        escaped = str(message).strip()[:240].encode("unicode_escape").decode("ascii")
        details.append(f"message={escaped}")
    return " ".join(details)


def _is_retryable_document_error(reason: str) -> bool:
    """Retry only provider transport/availability failures, not bad input."""
    normalized = str(reason).strip().casefold()
    if not normalized.startswith("provider_document_"):
        return False
    if any(token in normalized for token in ("host_rejected", "context_missing", "too_large", "out_of_range", "rejected")):
        return False
    if "http_" in normalized:
        return any(f"http_{code}" in normalized for code in ("408", "425", "429", "500", "502", "503", "504"))
    return any(token in normalized for token in ("request_failed", "bytes_missing", "chunk_empty", "chunk_incomplete", "response_invalid"))


def _first_value(value: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in value and value[key] not in (None, ""):
            return value[key]
    return None


def _mapping_nodes(value: Any, *, depth: int = 0):
    if depth > 5:
        return
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from _mapping_nodes(child, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for child in value[:20]:
            yield from _mapping_nodes(child, depth=depth + 1)


def _join_api_path(prefix: str, path: str) -> str:
    normalized_path = "/" + path.lstrip("/")
    normalized_prefix = prefix.rstrip("/")
    if not normalized_prefix or normalized_path == normalized_prefix or normalized_path.startswith(normalized_prefix + "/"):
        return normalized_path
    return normalized_prefix + normalized_path


def _sticker_digest(asset: StickerAsset) -> tuple[str, int]:
    if asset.md5 and asset.total_len:
        return asset.md5.lower(), asset.total_len
    if asset.path:
        path = Path(asset.path).expanduser()
        if path.is_file():
            digest = hashlib.md5()
            total_len = 0
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
                    total_len += len(chunk)
            return digest.hexdigest(), total_len
    raise ValueError("sticker requires md5 and total_len, or an existing local path")


class WeChatPadProStickerSearchProvider:
    """Candidate discovery adapter for the Business/MAX search endpoint.

    `/Search/Stickers` returns downloadable resources on the deployed build
    used by Stella. `/Search/Emoji` remains configurable for builds that expose
    resource URLs there. Search results commonly omit the MD5 and total length
    required by `/Msg/SendEmoji`; the provider therefore downloads candidate
    bytes to validate and normalize them. The endpoint's provenance and visual
    relevance are not verified as the official WeChat sticker store, so every
    result is marked review-required and cannot be auto-sent.
    """

    def __init__(
        self,
        base_url: str,
        authcode: str,
        *,
        endpoint: str = "/Search/Stickers",
        api_prefix: str = "/api",
        timeout_seconds: float = 8.0,
        max_bytes: int = 10 * 1024 * 1024,
        hydrate_limit: int = 1,
        request_retries: int = 2,
        allow_preview_fallback: bool = False,
    ) -> None:
        parsed = urlsplit(base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("base_url must be an absolute http(s) URL without query")
        if not authcode.strip():
            raise ValueError("authcode must be non-empty")
        if not endpoint.startswith("/"):
            raise ValueError("endpoint must be relative")
        if not isinstance(api_prefix, str) or (api_prefix and not api_prefix.startswith("/")):
            raise ValueError("api_prefix must be empty or start with '/'")
        if not 0.2 <= float(timeout_seconds) <= 60:
            raise ValueError("timeout_seconds out of range")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 50 * 1024 * 1024:
            raise ValueError("max_bytes out of range")
        if type(hydrate_limit) is not int or not 1 <= hydrate_limit <= 5:
            raise ValueError("hydrate_limit out of range")
        if type(request_retries) is not int or not 1 <= request_retries <= 3:
            raise ValueError("request_retries out of range")
        if type(allow_preview_fallback) is not bool:
            raise ValueError("allow_preview_fallback must be a boolean")
        self.base_url = base_url.rstrip("/")
        self.authcode = authcode.strip()
        self.endpoint = endpoint
        self.api_prefix = api_prefix.rstrip("/")
        self.timeout_seconds = float(timeout_seconds)
        self.max_bytes = max_bytes
        self.hydrate_limit = hydrate_limit
        self.request_retries = request_retries
        self.allow_preview_fallback = allow_preview_fallback
        self.last_search_diagnostics: dict[str, object] = {}

    def search(self, query: str, *, limit: int = 5) -> tuple[StickerAsset, ...]:
        if not query.strip():
            return ()
        limit = max(1, min(int(limit), 20))
        diagnostics: dict[str, object] = {
            "query": query,
            "requested": limit,
            "endpoint": self.endpoint,
            "api_items": 0,
            "url_items": 0,
            "hydrated": 0,
            "preview_items": 0,
            "preview_rejected": 0,
            "hydrate_failures": [],
            "row_schemas": [],
            "request_attempts": 0,
            "request_error": "",
            "response_code": "",
            "response_success": False,
        }
        self.last_search_diagnostics = diagnostics
        body = json.dumps({"query": query, "offset": 0, "limit": limit}, ensure_ascii=False).encode("utf-8")
        search_url = f"{self.base_url}{_join_api_path(self.api_prefix, self.endpoint)}?{urllib.parse.urlencode({'authcode': self.authcode})}"
        request = urllib.request.Request(
            search_url,
            method="POST",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", "X-Access-Token": self.authcode, "User-Agent": "Stella-WeChatPadPro/1.0"},
        )
        payload: Any = None
        last_error: BaseException | None = None
        for attempt in range(1, self.request_retries + 1):
            diagnostics["request_attempts"] = attempt
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
                last_error = None
                diagnostics["request_error"] = ""
                break
            except urllib.error.HTTPError as exc:
                last_error = exc
                diagnostics["request_error"] = f"http_{exc.code}"
                if exc.code not in {408, 425, 429} and not 500 <= exc.code <= 599:
                    break
            except OSError as exc:
                last_error = exc
                diagnostics["request_error"] = _safe_search_error_kind(exc)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                last_error = exc
                diagnostics["request_error"] = "invalid_json_response"
            if attempt < self.request_retries:
                time.sleep(0.25 * attempt)
        if last_error is not None:
            if isinstance(last_error, urllib.error.HTTPError):
                raise RuntimeError(f"wechatpadpro_sticker_search_http_{last_error.code}") from last_error
            raise RuntimeError("wechatpadpro_sticker_search_failed") from last_error
        if not isinstance(payload, Mapping):
            raise RuntimeError("wechatpadpro_sticker_search_rejected")
        response_code = payload.get("Code", payload.get("code", ""))
        response_success = payload.get("Success", payload.get("success")) is True
        diagnostics["response_code"] = str(response_code)[:40]
        diagnostics["response_success"] = response_success
        if str(response_code) not in {"0", "200", "true"} and not response_success:
            raise RuntimeError("wechatpadpro_sticker_search_rejected")
        data = payload.get("Data")
        rows = _search_rows(data)
        if not isinstance(rows, list):
            raise RuntimeError("wechatpadpro_sticker_search_response_invalid")
        diagnostics["api_items"] = len(rows)
        assets: list[StickerAsset] = []
        for index, row in enumerate(rows[:limit]):
            if not isinstance(row, Mapping):
                continue
            schemas = diagnostics["row_schemas"]
            assert isinstance(schemas, list)
            schemas.append(_safe_mapping_schema(row))
            resource_url = _extract_sticker_url(row, base_url=self.base_url, keys=_STICKER_CONTENT_URL_KEYS)
            thumbnail_url = _extract_sticker_url(
                row,
                base_url=self.base_url,
                keys={"thumbnail_url", "thumbnailurl", "thumburl", "preview_url", "previewurl"},
            )
            candidates: list[tuple[str, str]] = []
            if resource_url:
                candidates.append(("resource", resource_url))
            if thumbnail_url and thumbnail_url != resource_url:
                diagnostics["preview_items"] = int(diagnostics["preview_items"]) + 1
                if self.allow_preview_fallback:
                    candidates.append(("thumbnail", thumbnail_url))
                else:
                    diagnostics["preview_rejected"] = int(diagnostics["preview_rejected"]) + 1
            if not candidates:
                continue
            diagnostics["url_items"] = int(diagnostics["url_items"]) + 1
            resource_id = _extract_text(row, {"doc_id", "docid", "id", "emoji_id", "sticker_id"})
            title = _safe_label(_extract_text(row, {"title"}), 120)
            source_name = _safe_label(_extract_text(row, {"source_name"}), 120)
            label = title or source_name or resource_id or f"search-result-{index + 1}"
            hydrated = None
            for candidate_kind, candidate_url in candidates:
                asset = StickerAsset(
                    slug=f"remote:wechatpadpro:{resource_id or index}",
                    url=candidate_url,
                    name=label,
                    description=" | ".join(part for part in (title, source_name) if part),
                    tags=(),
                    approved=False,
                    metadata={
                        "thumbnail_url": thumbnail_url or "",
                        "source_url_kind": candidate_kind,
                        "provider_title": title,
                        "provider_source_name": source_name,
                        "provider_endpoint": self.endpoint,
                        "delivery_mode": "image",
                        "preview_only": candidate_kind == "thumbnail",
                        "source": "wechatpadpro_search_candidate",
                        "review_required": True,
                    },
                )
                try:
                    hydrated = self._hydrate(asset)
                    break
                except RuntimeError as exc:
                    failures = diagnostics["hydrate_failures"]
                    assert isinstance(failures, list)
                    host = urlsplit(candidate_url).hostname or "unknown"
                    failures.append(f"candidate={candidate_kind} host={host} resource={asset.slug} {exc}")
            if hydrated is None:
                continue
            assets.append(hydrated)
            diagnostics["hydrated"] = int(diagnostics["hydrated"]) + 1
            if len(assets) >= self.hydrate_limit:
                break
        return tuple(assets)

    def _hydrate(self, asset: StickerAsset) -> StickerAsset:
        request = urllib.request.Request(asset.url, headers={"Accept": "image/*", "User-Agent": "Stella-WeChatPadPro/1.0"})
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                data = response.read(self.max_bytes + 1)
                headers = getattr(response, "headers", {})
                content_type = str(headers.get("Content-Type", "") if headers else "").split(";", 1)[0].strip().lower()
        except OSError as exc:
            raise RuntimeError("wechatpadpro_sticker_download_failed") from exc
        if len(data) > self.max_bytes:
            raise RuntimeError("wechatpadpro_sticker_too_large")
        try:
            prepared = prepare_image_for_upload(
                data,
                max_output_bytes=self.max_bytes,
            )
        except ImagePreparationError as exc:
            profile = image_payload_profile(data, content_type)
            details = " ".join(f"{key}={value}" for key, value in profile.items())
            raise RuntimeError(f"wechatpadpro_sticker_{exc} {details}") from exc
        return asset.with_file_digest(
            prepared.data,
            mime_type=prepared.mime_type,
            metadata={
                "download_content_type": content_type or "unknown",
                "source_image_format": prepared.source_format,
                "upload_image_format": prepared.output_format,
                "image_width": prepared.width,
                "image_height": prepared.height,
                "image_frame_count": prepared.frame_count,
                "image_color_stddev": prepared.color_stddev,
                "download_bytes": len(data),
                "upload_bytes": len(prepared.data),
            },
        )


_STICKER_CONTENT_URL_KEYS = {
    "url",
    "imageurl",
    "image_url",
    "cdnurl",
    "cdn_url",
    "encrypturl",
    "encrypt_url",
    "externurl",
    "extern_url",
    "tpurl",
    "mediaurl",
    "media_url",
    "downloadurl",
    "download_url",
    "resourceurl",
    "resource_url",
    "href",
    "uri",
    "src",
    "source",
}
_STICKER_PREVIEW_URL_KEYS = {
    "thumburl",
    "thumb_url",
    "thumbnailurl",
    "thumbnail_url",
    "previewurl",
    "preview_url",
}


def _search_rows(data: Any) -> list[Any]:
    """Read provider result rows while tolerating casing and wrapper drift."""
    if isinstance(data, list):
        return data
    if not isinstance(data, Mapping):
        return []
    for key, value in data.items():
        if str(key).lower() == "items" and isinstance(value, list):
            return value
    return []


def _looks_like_sync_message(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    return bool(
        _first_text(value, "new_msg_id", "MsgId", "msg_id", "message_id")
        and _first_text(value, "sender_id", "SenderId", "from_user", "FromUserName", "talker")
        and _first_text(value, "conversation_id", "ConversationId", "from_user", "FromUserName", "talker")
    )


def _extract_text(row: Mapping[str, Any], keys: set[str]) -> str:
    for key, value in _walk_mapping(row):
        if key.lower().replace("-", "_") in keys and isinstance(value, (str, int)):
            text = str(value).strip()
            if text:
                return text
    return ""


def _safe_label(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def _extract_sticker_url(row: Mapping[str, Any], *, base_url: str, keys: set[str] | None = None) -> str:
    wanted = keys or (_STICKER_CONTENT_URL_KEYS | _STICKER_PREVIEW_URL_KEYS)
    for key, value in _walk_mapping(row):
        normalized = key.lower().replace("-", "_")
        if normalized not in wanted or not isinstance(value, str):
            continue
        value = value.strip()
        if not value or value.lower() in {"null", "none"}:
            continue
        candidate = urllib.parse.urljoin(base_url.rstrip("/") + "/", value)
        if urlsplit(candidate).scheme in {"http", "https"} and urlsplit(candidate).netloc:
            return candidate
    return ""


def _walk_mapping(value: Any) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            found.append((str(key), child))
            found.extend(_walk_mapping(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_walk_mapping(child))
    elif isinstance(value, str):
        text = value.strip()
        if text[:1] in {"{", "["} and text[-1:] in {"}", "]"}:
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, (Mapping, list)):
                found.extend(_walk_mapping(decoded))
    return found


def _safe_mapping_schema(value: Mapping[str, Any]) -> dict[str, str]:
    """Expose only field names and types in diagnostics, never credential/data values."""
    schema: dict[str, str] = {}

    def visit(item: Any, prefix: str = "") -> None:
        if isinstance(item, Mapping):
            for key, child in item.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                schema[path] = type(child).__name__
                if isinstance(child, Mapping):
                    visit(child, path)
                elif isinstance(child, list) and child:
                    visit(child[0], f"{path}[]")

    visit(value)
    return schema


def _safe_search_error_kind(error: OSError) -> str:
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(error, ssl.SSLError):
        return "tls"
    if isinstance(error, urllib.error.URLError):
        reason = error.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(reason, ssl.SSLError):
            return "tls"
        if isinstance(reason, socket.gaierror):
            return "dns"
        return "url_error"
    if isinstance(error, socket.gaierror):
        return "dns"
    return "network"


__all__ = ["WeChatPadProAdapter", "WeChatPadProAdapterError", "WeChatPadProEndpoints", "WeChatPadProSettings", "WeChatPadProStickerSearchProvider"]
