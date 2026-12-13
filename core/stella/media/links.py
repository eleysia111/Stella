"""Desktop K48: links she receives in WeChat, and what reading them found.

A shared link arrives as WeChat ``appmsg`` XML (a Bilibili share is ``type=4``, an article
``type=5``, mini-programs and others ``33`` / ``36``; a forwarded chat record ``type=19``).
Like the D17 media XML, the raw XML never becomes user text: it turns into one
``MediaKind.LINK`` attachment (title, description, source and URL in metadata) whose
prompt label is one plain sentence, e.g. 「[对方分享了一个链接：《标题》— 简介]」. A chat
record becomes 「[对方转发了一段聊天记录：标题]」 and is not expanded. ``http(s)://``
addresses typed as plain text stay in the text as they are; the first one also gets a link
attachment, so the reader can open it.

Reading is done by the host (``StellaService.set_link_reader``); this module only keeps
the outcome on the attachment: ``link_status`` ``unread`` / ``read`` / ``unavailable``
and, when read, the page title and up to ``LINK_TEXT_MAX_CHARS`` characters of text.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from .models import MediaAttachment, MediaKind, NormalizedInbound

LINK_CARD_TYPES = frozenset({"4", "5", "33", "36"})
CHAT_RECORD_TYPE = "19"
LINK_TEXT_MAX_CHARS = 3000
# The host reader gives up after this many seconds (the reply waits at most one second more).
LINK_READ_TIMEOUT_SECONDS = 10.0
TITLE_MAX_CHARS = 120
DESCRIPTION_MAX_CHARS = 160
# Links opened per message: a card, or the first address typed in the text.
MAX_LINKS_PER_MESSAGE = 1
LINK_STATUSES = ("unread", "read", "unavailable")
# Why a link could not be read (the host's fetch codes, plus "not_read" when nothing tried).
LINK_STATUS_REASONS = ("timeout", "blocked_address", "too_large", "not_html", "http_error", "invalid_url",
                       "needs_login", "not_read")
# Metadata kept when an inbound is staged, so a recovered message reads exactly the same.
LINK_METADATA_KEYS = frozenset({"link_url", "link_title", "link_description", "link_source", "link_card_type",
                                "link_origin", "link_status", "link_status_reason", "link_page_title",
                                "link_text", "link_final_url"})

# Added to the role prompt for a turn that carries a link.
LINK_RULE = ("对方这一轮发来了链接。只能根据你真正读到的正文回应，不许凭标题或网址去猜、去编内容；"
             "写明「打不开」的链接，照实说你打不开、只看到了卡片上的标题。")

_WECHAT_XML = re.compile(r"^\s*(?:[\w.@-]+:\s*\n)?\s*(?:<\?xml[^>]*\?>\s*)?<msg\b", re.IGNORECASE)
_GROUP_PREFIX = re.compile(r"^\s*[\w.@-]+:\s*\n")
_APPMSG = re.compile(r"<appmsg\b", re.IGNORECASE)
_TEXT_URL = re.compile(r"https?://[^\s<>\"'，。！？、；）】》]+", re.IGNORECASE)
_SPACES = re.compile(r"\s+")


def _clean(value: str | None, limit: int) -> str:
    text = _SPACES.sub(" ", str(value or "")).strip()
    return text[:limit]


def _child(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def _http_url(value: str) -> str:
    value = (value or "").strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in {"http", "https"} or not parts.hostname:
        return ""
    return value


def parse_link_card(text: str) -> dict[str, Any] | None:
    """The card of a WeChat link / chat-record ``appmsg``, or None for anything else."""
    if not text or len(text) > 512_000 or not _WECHAT_XML.match(text) or not _APPMSG.search(text):
        return None
    body = _GROUP_PREFIX.sub("", text, count=1)
    try:
        root = ET.fromstring(body.strip())
    except ET.ParseError:
        return None
    appmsg = root.find(".//appmsg")
    if appmsg is None:
        return None
    card_type = _child(appmsg, "type")
    title = _clean(_child(appmsg, "title"), TITLE_MAX_CHARS)
    if card_type == CHAT_RECORD_TYPE:
        return {"link_card_type": "chat_record", "link_title": title}
    if card_type not in LINK_CARD_TYPES:
        return None
    url = _http_url(_child(appmsg, "url"))
    if not url:
        return None
    source = _child(appmsg, "sourcedisplayname") or _child(root, "appinfo/appname") or (urlsplit(url).hostname or "")
    return {"link_card_type": "link", "link_url": url, "link_title": title,
            "link_description": _clean(_child(appmsg, "des"), DESCRIPTION_MAX_CHARS),
            "link_source": _clean(source, 40)}


def mark_links(inbound: NormalizedInbound) -> NormalizedInbound:
    """Turn a link / chat-record card into a sentence plus a link attachment; give the first
    typed address a link attachment. Idempotent."""
    if any(item.kind is MediaKind.LINK for item in inbound.attachments):
        return inbound
    card = parse_link_card(inbound.text)
    if card is not None:
        metadata = {**card, "link_origin": "card"}
        if card["link_card_type"] == "link":
            metadata["link_status"] = "unread"
        return replace(inbound, text="", attachments=(*inbound.attachments,
                                                       MediaAttachment(kind=MediaKind.LINK, metadata=metadata)))
    match = _TEXT_URL.search(inbound.text or "")
    url = _http_url(match.group(0)) if match else ""
    if not url:
        return inbound
    return replace(inbound, attachments=(*inbound.attachments, MediaAttachment(kind=MediaKind.LINK, metadata={
        "link_card_type": "link", "link_origin": "text", "link_url": url, "link_status": "unread"})))


def links_to_read(inbound: NormalizedInbound) -> list[int]:
    """Indexes of the link attachments still to be read (at most ``MAX_LINKS_PER_MESSAGE``)."""
    found = [index for index, item in enumerate(inbound.attachments)
             if item.kind is MediaKind.LINK and item.metadata.get("link_status") == "unread"
             and item.metadata.get("link_url")]
    return found[:MAX_LINKS_PER_MESSAGE]


def with_link_result(inbound: NormalizedInbound, index: int, result: Any) -> NormalizedInbound:
    """Store what the host's reader returned: ``{"status": "ok", "title", "text"}`` or a failure code."""
    attachment = inbound.attachments[index]
    metadata = dict(attachment.metadata)
    status = result.get("status") if isinstance(result, dict) else None
    text = _clean(result.get("text") if isinstance(result, dict) else "", LINK_TEXT_MAX_CHARS)
    if status == "ok" and text:
        metadata.update(link_status="read", link_page_title=_clean(result.get("title"), TITLE_MAX_CHARS),
                        link_text=text)
        metadata.pop("link_status_reason", None)
        # Desktop K49: where the reader really landed after redirects (a b23.tv short link
        # becomes the video page); the thought pool cleans and stores this one.
        final = result.get("final_url")
        if isinstance(final, str) and final.startswith(("http://", "https://")) and len(final) <= 2048:
            metadata["link_final_url"] = final
        else:
            metadata.pop("link_final_url", None)
    else:
        reason = status if status in LINK_STATUS_REASONS else ("not_read" if status == "ok" else "http_error")
        metadata.update(link_status="unavailable", link_status_reason=reason)
        metadata.pop("link_text", None)
        metadata.pop("link_final_url", None)
    updated = replace(attachment, metadata=metadata)
    return replace(inbound, attachments=(*inbound.attachments[:index], updated, *inbound.attachments[index + 1:]))


def has_links(*inbounds: NormalizedInbound) -> bool:
    return any(item.kind is MediaKind.LINK and item.metadata.get("link_card_type") == "link"
               for inbound in inbounds for item in inbound.attachments)


__all__ = ["LINK_METADATA_KEYS", "LINK_READ_TIMEOUT_SECONDS", "LINK_RULE", "LINK_STATUS_REASONS", "LINK_TEXT_MAX_CHARS", "has_links",
           "links_to_read", "mark_links", "parse_link_card", "with_link_result"]
