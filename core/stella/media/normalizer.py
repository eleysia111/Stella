from __future__ import annotations

import base64
import binascii
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from typing import Any

from .models import MediaAttachment, MediaKind, NormalizedInbound


def normalize_inbound(
    payload: Mapping[str, Any],
    *,
    message_id: str = "provider-message",
    scope_id: str,
    entity_id: str,
    received_at: str = "",
    sender_id: str = "",
    conversation_kind: str = "private",
) -> NormalizedInbound:
    """Normalize common WeChat/provider shapes into text + typed media.

    WeChatPadPro commonly exposes numeric ``MsgType`` values: 1 text, 3 image,
    6 file and 47 emoji.  Named values and nested media objects are accepted as
    well, so the core does not depend on one provider's wire spelling.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("inbound payload must be a mapping")
    item = _unwrap(payload)
    raw_type = _first(item, "MsgType", "msg_type", "content_type", "type", "Type")
    kind = _kind_from_type(raw_type, item)
    file_xml = _parse_file_xml(_first(item, "Content", "content", "Text", "text")) if kind is MediaKind.FILE else {}
    if file_xml:
        item = {**item, **{key: value for key, value in file_xml.items() if key not in item or item[key] in (None, "")}}
        item["Content"] = ""
    text = _text_from(item)
    attachments: list[MediaAttachment] = []

    nested_media = any(
        isinstance(item.get(key), Mapping)
        for key in ("Image", "image", "Emoji", "emoji", "Sticker", "sticker", "File", "file")
    )
    if (kind is not MediaKind.TEXT or _has_media_fields(item)) and not nested_media:
        attachments.append(_attachment(kind, item, raw_type))
    for key, child_kind in (("Image", MediaKind.IMAGE), ("image", MediaKind.IMAGE), ("Emoji", MediaKind.STICKER), ("emoji", MediaKind.STICKER), ("File", MediaKind.FILE), ("file", MediaKind.FILE)):
        child = item.get(key)
        if isinstance(child, Mapping):
            attachments.append(_attachment(child_kind, child, raw_type))

    attachments = _deduplicate(attachments)
    return NormalizedInbound(
        message_id=str(_first(item, "MsgId", "msg_id", "message_id") or message_id),
        scope_id=scope_id,
        entity_id=entity_id,
        text=text,
        attachments=tuple(attachments),
        received_at=received_at or str(_first(item, "CreateTime", "create_time", "received_at") or ""),
        sender_id=sender_id or str(_first(item, "FromUserName", "from_user", "sender_id") or ""),
        conversation_kind=conversation_kind,
        metadata={"provider_type": str(raw_type) if raw_type is not None else ""},
    )


def _unwrap(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    data = payload.get("Data")
    if isinstance(data, Mapping):
        return data
    return payload


def _first(item: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in item and item[key] not in (None, ""):
            return item[key]
    return None


def _text_from(item: Mapping[str, Any]) -> str:
    value = _first(item, "Content", "content", "Text", "text", "caption")
    if isinstance(value, Mapping):
        value = _first(value, "text", "Content", "content")
    return str(value or "").strip()


def _kind_from_type(raw_type: Any, item: Mapping[str, Any]) -> MediaKind:
    if raw_type is None:
        if any(key in item for key in ("Image", "image", "Url", "url", "ImageUrl")):
            return MediaKind.IMAGE
        if any(key in item for key in ("Emoji", "emoji", "Sticker", "sticker")):
            return MediaKind.STICKER
        if any(key in item for key in ("File", "file", "FileName", "filename")):
            return MediaKind.FILE
        return MediaKind.TEXT
    normalized = str(raw_type).strip().lower()
    numeric = {"1": MediaKind.TEXT, "3": MediaKind.IMAGE, "6": MediaKind.FILE, "47": MediaKind.STICKER, "49": MediaKind.FILE}
    if normalized in numeric:
        return numeric[normalized]
    if any(token in normalized for token in ("sticker", "emoji", "emoticon")):
        return MediaKind.STICKER
    if "image" in normalized or normalized in {"img", "photo", "picture"}:
        return MediaKind.IMAGE
    if "file" in normalized or "document" in normalized:
        return MediaKind.FILE
    if normalized in {"text", "txt", "1"}:
        return MediaKind.TEXT
    return MediaKind.UNKNOWN


def _has_media_fields(item: Mapping[str, Any]) -> bool:
    return any(key in item for key in ("Url", "url", "ImageUrl", "MediaId", "media_id", "FileName", "filename", "Md5", "md5"))


def _attachment(kind: MediaKind, item: Mapping[str, Any], raw_type: Any) -> MediaAttachment:
    size = _first(item, "Size", "size", "FileSize", "file_size")
    try:
        size = int(size) if size is not None else None
    except (TypeError, ValueError):
        size = None
    metadata: dict[str, Any] = {
        "has_inline_data": bool(_first(item, "Base64", "base64", "Data", "data")),
    }
    inline = _first(item, "Base64", "base64")
    if isinstance(inline, (bytes, bytearray)):
        if len(inline) <= 10 * 1024 * 1024:
            metadata["inline_data"] = bytes(inline)
        else:
            metadata["inline_data_error"] = "document_too_large"
    elif isinstance(inline, str) and inline.strip():
        try:
            decoded = base64.b64decode(inline, validate=True)
        except (ValueError, binascii.Error):
            metadata["inline_data_error"] = "inline_media_base64_invalid"
        else:
            if len(decoded) <= 10 * 1024 * 1024:
                metadata["inline_data"] = decoded
            else:
                metadata["inline_data_error"] = "document_too_large"
    for key in ("download_context", "DownloadContext"):
        context = item.get(key)
        if isinstance(context, Mapping):
            metadata["download_context"] = dict(context)
            break
    for key in ("cdn_download_contexts", "CdnDownloadContexts"):
        contexts = item.get(key)
        if isinstance(contexts, (Mapping, list, tuple)):
            metadata["cdn_download_contexts"] = contexts
            break
    file_context = _file_download_context(item)
    if file_context:
        metadata["file_download_context"] = file_context
    return MediaAttachment(
        kind=kind,
        media_id=str(_first(item, "MediaId", "media_id", "Md5", "md5", "Id", "id") or ""),
        mime_type=str(_first(item, "MimeType", "mime_type", "ContentType", "content_type") or ""),
        url=str(_first(item, "Url", "url", "ImageUrl", "image_url", "DownloadUrl", "download_url") or ""),
        filename=str(_first(item, "FileName", "filename", "file_name", "Name", "name") or ""),
        size=size,
        caption=str(_first(item, "Caption", "caption", "Content", "content") or "") if kind is not MediaKind.TEXT else "",
        provider_type=str(raw_type or ""),
        metadata=metadata,
    )


def _file_download_context(item: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only provider file-download fields; never copy arbitrary payloads."""
    aliases = {
        "app_id": ("AppID", "AppId", "appid", "app_id"),
        "user_name": ("UserName", "username", "user_name", "FromUserName", "from_user", "sender_id"),
        "attach_id": ("AttachId", "AttachID", "attach_id", "AttachKey", "attach_key"),
        "data_len": ("DataLen", "data_len", "TotalLen", "total_len", "FileSize", "file_size"),
        "section": ("Section", "section"),
        "file_name": ("FileName", "filename", "Name", "name"),
    }
    result: dict[str, Any] = {}
    for output, keys in aliases.items():
        value = _first(item, *keys)
        if isinstance(value, Mapping) and output == "section":
            section = {}
            for output_name, names in {
                "start_pos": ("StartPos", "start_pos"),
                "data_len": ("DataLen", "data_len"),
            }.items():
                nested_value = _first(value, *names)
                if nested_value not in (None, ""):
                    section[output_name] = nested_value
            if section:
                result[output] = section
        elif value not in (None, ""):
            result[output] = value
    nested = _first(item, "AppAttach", "appattach", "AppAttachInfo", "app_attach")
    if isinstance(nested, Mapping):
        nested_context = _file_download_context(nested)
        for key, value in nested_context.items():
            result.setdefault(key, value)
    download_context = _first(item, "DownloadContext", "download_context")
    if isinstance(download_context, Mapping):
        nested_context = _file_download_context(download_context)
        for key, value in nested_context.items():
            result.setdefault(key, value)
    return result


def _parse_file_xml(value: Any) -> dict[str, Any]:
    """Extract only the bounded attachment fields needed by DownloadFile."""
    if not isinstance(value, str) or not value.lstrip().startswith("<") or len(value) > 512_000:
        return {}
    try:
        root = ET.fromstring(value)
    except ET.ParseError:
        return {}
    appmsg = root.find(".//appmsg")
    attach = root.find(".//appattach")
    if appmsg is None or attach is None:
        return {}

    def attr_or_child(node: ET.Element, *names: str) -> str:
        for name in names:
            value = node.attrib.get(name)
            if value:
                return str(value).strip()
            child = node.find(name)
            if child is not None and child.text:
                return child.text.strip()
        return ""

    title = attr_or_child(appmsg, "title")
    fileext = attr_or_child(attach, "fileext", "fileExt")
    filename = title
    if filename and fileext and not filename.casefold().endswith("." + fileext.casefold().lstrip(".")):
        filename = f"{filename}.{fileext.lstrip('.') }"
    result: dict[str, Any] = {
        "FileName": filename,
        "AppID": attr_or_child(appmsg, "appid", "appId") or attr_or_child(root, "appinfo/appid", "appinfo/appId"),
        "AttachId": attr_or_child(attach, "attachid", "attachId"),
        "DataLen": attr_or_child(attach, "totallen", "totalLen", "datalen", "dataLen"),
        "FileType": attr_or_child(appmsg, "type"),
        "FromUserName": attr_or_child(root, "fromusername", "fromUserName"),
    }
    return {key: value for key, value in result.items() if value not in (None, "")}


def _deduplicate(items: Sequence[MediaAttachment]) -> list[MediaAttachment]:
    result: list[MediaAttachment] = []
    seen: set[tuple[str, str, str]] = set()
    for item in items:
        key = (item.kind.value, item.media_id, item.url)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
