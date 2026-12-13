"""Desktop D17: received images and stickers the role cannot open.

WeChat stores an animated sticker or an image message as XML. When the media
itself cannot be read (no decoder, cache miss, decode failure), that XML must
never reach the model, history or memory as if the user had typed it. Each
image/sticker attachment carries ``metadata.media_status`` (``hydrated`` or
``unavailable`` plus ``media_status_reason``); the model sees one plain sentence
instead (``MediaAttachment.prompt_label``).
"""
from __future__ import annotations

import re
from dataclasses import replace

from .models import MediaAttachment, MediaKind, NormalizedInbound

MEDIA_STATUS_REASONS = ("key_missing", "cache_miss", "decode_failed", "unsupported",
                        # K22a: sticker CDN fetch failed; the chat model rejected image input.
                        "download_failed", "model_no_vision",
                        # K40: why a received sticker could not be read, one code per miss.
                        "cdn_missing", "cdn_expired", "http_error", "aes_decrypt_failed", "wxgf_unsupported",
                        "timeout",
                        # K57: a sticker over the 20 MB limit (not a network failure).
                        "too_large")
# Added to the role prompt only for a turn that contains media she cannot open.
UNAVAILABLE_MEDIA_RULE = ("对方这一轮发来的表情、图片或动图你这边打不开，看不到内容。"
                          "自然地问一句是什么，或者略过接着聊；不要说对方乱发、发错了或者在发乱码。")

# Optional "wxid_x:\n" group prefix, optional XML declaration, then the <msg> root.
_WECHAT_MEDIA_XML = re.compile(r"^\s*(?:[\w.@-]+:\s*\n)?\s*(?:<\?xml[^>]*\?>\s*)?<msg\b", re.IGNORECASE)
_STICKER_TAG = re.compile(r"<emoji\b", re.IGNORECASE)
_IMAGE_TAG = re.compile(r"<img\b", re.IGNORECASE)
_VISUAL = (MediaKind.IMAGE, MediaKind.STICKER)


def media_xml_kind(text: str) -> MediaKind | None:
    """The media kind of a raw WeChat sticker/image XML body, or None for anything else."""
    if not text or not _WECHAT_MEDIA_XML.match(text):
        return None
    if _STICKER_TAG.search(text):
        return MediaKind.STICKER
    if _IMAGE_TAG.search(text):
        return MediaKind.IMAGE
    return None


def _reason(metadata) -> str:
    explicit = metadata.get("media_status_reason")
    if explicit in MEDIA_STATUS_REASONS:
        return explicit
    error = str(metadata.get("media_preparation_error") or "")
    if error in MEDIA_STATUS_REASONS:
        return error
    # No resolver was wired for this channel (bridge default): nothing tried to decode.
    if not error or error == "media_not_hydrated":
        return "unsupported"
    return "decode_failed"


def _with_status(item: MediaAttachment) -> MediaAttachment:
    if item.kind not in _VISUAL:
        return item
    metadata = dict(item.metadata)
    if item.url or metadata.get("media_available") is True and not metadata.get("media_preparation_error"):
        metadata["media_status"] = "hydrated"
        metadata.pop("media_status_reason", None)
    else:
        metadata["media_status"] = "unavailable"
        metadata["media_status_reason"] = _reason(metadata)
    return replace(item, metadata=metadata)


def mark_media_status(inbound: NormalizedInbound) -> NormalizedInbound:
    """Strip raw media XML from ``text`` and (re)compute every visual attachment's status.

    Idempotent: call it after normalization and again after any hydration attempt."""
    text, attachments = inbound.text, list(inbound.attachments)
    kind = media_xml_kind(text)
    if kind is not None:
        text = ""
        if not any(item.kind is kind for item in attachments):
            attachments.append(MediaAttachment(kind=kind, metadata={
                "media_available": False, "media_preparation_error": "media_not_hydrated"}))
    attachments = [_with_status(item) for item in attachments]
    if text == inbound.text and attachments == list(inbound.attachments):
        return inbound
    return replace(inbound, text=text, attachments=tuple(attachments))


def has_unavailable_media(*inbounds: NormalizedInbound) -> bool:
    return any(item.kind in _VISUAL and item.metadata.get("media_status") == "unavailable"
               for inbound in inbounds for item in inbound.attachments)


__all__ = ["MEDIA_STATUS_REASONS", "UNAVAILABLE_MEDIA_RULE", "has_unavailable_media", "mark_media_status",
           "media_xml_kind"]
