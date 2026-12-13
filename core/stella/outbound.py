from __future__ import annotations

import concurrent.futures
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Protocol

from .media import StickerAsset, StickerResolver, parse_sticker_intent
from .media.stickers import DrawRequest


LOGGER = logging.getLogger("stella.outbound")


class OutboundChannel(Protocol):
    def send_text(self, scope_id: str, entity_id: str, text: str) -> str: ...

    def send_sticker(self, scope_id: str, entity_id: str, sticker: StickerAsset) -> str: ...


class OutboundDispatchError(RuntimeError):
    """Raised only when an outbound turn delivered nothing."""

    def __init__(self, message: str, *, failure_causes: tuple[BaseException, ...] = ()) -> None:
        super().__init__(message)
        self.failure_causes = tuple(failure_causes)


class OutboundDeliveryGuardRejected(RuntimeError):
    """Raised when a turn becomes ineligible before any part is delivered."""


@dataclass(frozen=True)
class OutboundPart:
    index: int
    kind: str
    text: str = ""
    message_id: str = ""
    sticker_slug: str = ""
    error: str = ""
    occurred_at: str = ""


@dataclass(frozen=True)
class OutboundDispatchResult:
    status: str
    text_id: str = ""
    sticker_id: str = ""
    text: str = ""
    sticker_slug: str = ""
    error: str = ""
    text_ids: tuple[str, ...] = ()
    parts: tuple[OutboundPart, ...] = ()
    failure_causes: tuple[BaseException, ...] = ()
    # Desktop N12 §5: "drawn" when a companion drawing was sent, "failed" when one was
    # attempted and gave nothing (text only), "" when none was attempted.
    drawn: str = ""

    @property
    def delivered(self) -> bool:
        return bool(self.text_id or self.sticker_id)


class OutboundResponseDispatcher:
    """Deliver one model turn through Stella's provider-neutral channel.

    Model output can contain at most one controlled sticker directive. Text
    and sticker delivery are attempted independently; a sticker failure never
    causes already-sent text to be sent again.
    """

    def __init__(self, channel: OutboundChannel, *, sticker_resolver: StickerResolver | None = None, diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None,
                 draw_sticker: Callable[[str, str, str, float], StickerAsset | None] | None = None,
                 draw_timeout_seconds: float = 120.0) -> None:
        self.channel = channel
        self.sticker_resolver = sticker_resolver
        self.diagnostic_sink = diagnostic_sink
        # Desktop D22: the host draws [draw_sticker: …] pictures, for replies and proactive
        # messages alike. Core never talks to an image provider itself.
        self.draw_sticker = draw_sticker
        self.draw_timeout_seconds = draw_timeout_seconds

    def _draw(self, request: DrawRequest) -> StickerAsset | None:
        """Ask the host to draw what the companion described; at most ``draw_timeout_seconds``. Never raises."""
        deadline = time.monotonic() + self.draw_timeout_seconds
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="stella-sticker-draw")
        try:
            future = executor.submit(self.draw_sticker, request.prompt, request.emotion, request.scene, deadline)
            result = future.result(timeout=self.draw_timeout_seconds)
        except concurrent.futures.TimeoutError:
            LOGGER.warning("stella_outbound_sticker_draw_failed reason=timeout")
            return None
        except Exception as exc:
            LOGGER.warning("stella_outbound_sticker_draw_failed reason=error error_type=%s", type(exc).__name__)
            return None
        finally:
            # A late drawing is abandoned; the host's own timeout ends it.
            executor.shutdown(wait=False, cancel_futures=True)
        return result if isinstance(result, StickerAsset) else None

    def _diagnostic(self, action, subject, detail):
        try:
            if self.diagnostic_sink:
                self.diagnostic_sink(action, subject, detail)
        except Exception:
            LOGGER.exception("stella_outbound_diagnostic_failed action=%s", action)

    def _send_sticker_asset(self, scope_id: str, entity_id: str, sticker: StickerAsset) -> str:
        """N11 (v1.1.3): a static image (delivery_mode "image") goes out as an image message.

        Channels that paste only animated GIFs as stickers (wechatauto) reject static
        files, so the image path is used when the channel offers ``send_image``.
        Without it the sticker part fails and the text still stands.
        """
        if sticker.delivery_mode == "image" and sticker.path:
            send_image = getattr(self.channel, "send_image", None)
            if not callable(send_image):
                raise OutboundDispatchError("image_send_unsupported")
            return send_image(scope_id, entity_id, sticker.path)
        return self.channel.send_sticker(scope_id, entity_id, sticker)

    def dispatch(
        self,
        scope_id: str,
        entity_id: str,
        model_output: str,
        *,
        sticker_slug: str | None = None,
        sticker_query: str | None = None,
        part_sink: Callable[[OutboundPart], None] | None = None,
        delivery_guard: Callable[[], None] | None = None,
        draw_request: DrawRequest | None = None,
    ) -> OutboundDispatchResult:
        if not isinstance(model_output, str):
            raise TypeError("model_output must be a string")
        if not scope_id.strip() or not entity_id.strip():
            raise ValueError("scope_id and entity_id are required")

        if sticker_slug is None and sticker_query is None and draw_request is None:
            intent = parse_sticker_intent(model_output)
            text = intent.text
            sticker_slug = intent.slug
            sticker_query = intent.query
            draw_request = intent.draw
        else:
            text = model_output.strip()

        text_id = ""
        text_ids: list[str] = []
        sticker_id = ""
        drawn = ""
        errors: list[str] = []
        parts: list[OutboundPart] = []
        send_failures: list[BaseException] = []
        guard_rejected: OutboundDeliveryGuardRejected | None = None

        def receipt(kind: str, *, content: str = "", message_id: str = "", slug: str = "", error: str = "") -> None:
            part = OutboundPart(len(parts), kind, content, message_id, slug, error, datetime.now(timezone.utc).isoformat())
            parts.append(part)
            if part_sink is not None:
                try:
                    part_sink(part)
                except Exception as exc:
                    errors.append("outbound_history_failed")
                    LOGGER.exception("stella_outbound_history_failed kind=%s part=%s", kind, part.index)
                    if self.diagnostic_sink is not None:
                        self._diagnostic("outbound_history_failed", entity_id, {**part.__dict__, "error_type": type(exc).__name__})

        text_segments = split_outbound_text(text)
        for segment in text_segments:
            if delivery_guard:
                try:
                    delivery_guard()
                except OutboundDeliveryGuardRejected as exc:
                    guard_rejected = exc
                    errors.append("delivery_guard_rejected")
                    break
            try:
                sent_id = self.channel.send_text(scope_id, entity_id, segment)
                if not sent_id:
                    raise OutboundDispatchError("empty_provider_message_id")
                text_ids.append(sent_id)
                text_id = text_id or sent_id
                receipt("text", content=segment, message_id=sent_id)
            except Exception as exc:
                send_failures.append(exc)
                errors.append("text_send_failed")
                receipt("text", content=segment, error=type(exc).__name__)
                if self.diagnostic_sink is not None:
                    self._diagnostic("outbound_text_failed", entity_id, {"error_type": type(exc).__name__})

        if (sticker_slug or sticker_query) and guard_rejected is None:
            try:
                sticker = self.sticker_resolver.resolve(slug=sticker_slug, query=sticker_query) if self.sticker_resolver else None
            except Exception as exc:
                sticker = None
                errors.append("sticker_resolve_failed")
                LOGGER.exception("stella_outbound_sticker_resolve_failed")
            if sticker is None:
                errors.append("sticker_unresolved")
                receipt("sticker", slug=sticker_slug or "", error="sticker_unresolved")
                LOGGER.warning(
                    "stella_outbound_sticker_unresolved slug_present=%s query_present=%s",
                    bool(sticker_slug),
                    bool(sticker_query),
                )
                if self.diagnostic_sink is not None:
                    self._diagnostic("outbound_sticker_unresolved", entity_id, {"slug_present": bool(sticker_slug), "query_present": bool(sticker_query)})
            else:
                resolution = dict(getattr(self.sticker_resolver, "last_resolution", {}) or {})
                LOGGER.info(
                    "stella_outbound_sticker_selected source=%s slug=%s confidence=%s",
                    resolution.get("source", "local"),
                    sticker.slug,
                    resolution.get("confidence", 1.0 if sticker_slug else 0.0),
                )
                if self.diagnostic_sink is not None:
                    self._diagnostic(
                        "outbound_sticker_selected",
                        entity_id,
                        {
                            "source": resolution.get("source", "local"),
                            "slug": sticker.slug,
                            "confidence": resolution.get("confidence", 1.0 if sticker_slug else 0.0),
                            "delivery_mode": sticker.metadata.get("delivery_mode", ""),
                        },
                    )
                try:
                    if delivery_guard:
                        try:
                            delivery_guard()
                        except OutboundDeliveryGuardRejected as exc:
                            guard_rejected = exc
                            errors.append("delivery_guard_rejected")
                            if not text_id:
                                raise exc
                    if guard_rejected is None:
                        sticker_id = self._send_sticker_asset(scope_id, entity_id, sticker)
                        if not sticker_id:
                            raise OutboundDispatchError("empty_provider_message_id")
                        receipt("sticker", message_id=sticker_id, slug=sticker.slug)
                        sticker_slug = sticker.slug
                        LOGGER.info(
                            "stella_outbound_sticker_sent slug=%s message_id_present=%s",
                            sticker.slug,
                            bool(sticker_id),
                        )
                        if self.diagnostic_sink is not None:
                            self._diagnostic(
                                "outbound_sticker_sent",
                                entity_id,
                                {"slug": sticker.slug, "message_id_present": bool(sticker_id)},
                            )
                        # N11 (v1.1.3): per-role send statistics. Subject is the slug, never the
                        # recipient; the role is the one the sticker belongs to (not shared).
                        role_id = next(iter(sticker.persona_tags), "") or str(
                            getattr(getattr(self.sticker_resolver, "policy", None), "persona_id", "") or "")
                        self._diagnostic("sticker_sent", sticker.slug,
                                         {"role_id": role_id, "delivery_mode": sticker.delivery_mode})
                except Exception as exc:
                    if isinstance(exc, OutboundDeliveryGuardRejected):
                        raise
                    send_failures.append(exc)
                    errors.append("sticker_send_failed")
                    receipt("sticker", slug=sticker.slug, error=type(exc).__name__)
                    LOGGER.error(
                        "stella_outbound_sticker_failed slug=%s error_type=%s",
                        sticker.slug,
                        type(exc).__name__,
                    )
                    if self.diagnostic_sink is not None:
                        self._diagnostic("outbound_sticker_failed", entity_id, {"error_type": type(exc).__name__, "slug": sticker.slug})

        if draw_request is not None and not (sticker_slug or sticker_query) and guard_rejected is None \
                and self.draw_sticker is not None:
            # D22: the text above is already out; the picture follows or never comes.
            drawing = self._draw(draw_request)
            drawn = "drawn" if drawing is not None else "failed"
            self._diagnostic("outbound_sticker_drawn", entity_id, {"status": "committed" if drawing else "failed"})
            if drawing is not None:
                try:
                    if delivery_guard:
                        delivery_guard()
                    sticker_id = self._send_sticker_asset(scope_id, entity_id, drawing)
                    if not sticker_id:
                        raise OutboundDispatchError("empty_provider_message_id")
                    sticker_slug = drawing.slug
                    receipt("sticker", message_id=sticker_id, slug=drawing.slug)
                    role_id = next(iter(drawing.persona_tags), "")
                    self._diagnostic("sticker_sent", drawing.slug, {"role_id": role_id, "delivery_mode": drawing.delivery_mode})
                except OutboundDeliveryGuardRejected:
                    drawn = "failed"
                except Exception as exc:
                    drawn = "failed"
                    receipt("sticker", slug=drawing.slug, error=type(exc).__name__)
                    LOGGER.error("stella_outbound_sticker_failed slug=%s error_type=%s", drawing.slug, type(exc).__name__)

        if not text_id and not sticker_id:
            if guard_rejected is not None:
                raise guard_rejected
            raise OutboundDispatchError(
                ",".join(errors) or "empty_outbound_turn",
                failure_causes=tuple(send_failures),
            )

        requested = len(text_segments) + int(bool(sticker_slug or sticker_query))
        # A companion drawing (D22) is optional: it never makes a sent turn "partial".
        delivered = len(text_ids) + int(bool(sticker_id) and requested > len(text_segments))
        status = "sent" if delivered == requested and not errors else "partial"
        return OutboundDispatchResult(
            status=status,
            text_id=text_id,
            sticker_id=sticker_id,
            text="\n".join(part.text for part in parts if part.kind == "text" and part.message_id),
            sticker_slug=sticker_slug or "",
            error=",".join(errors),
            text_ids=tuple(text_ids),
            parts=tuple(parts),
            failure_causes=tuple(send_failures),
            drawn=drawn if drawn != "drawn" or sticker_id else "failed",
        )


def split_outbound_text(text: str, *, max_segments: int = 8, max_chars: int = 240) -> tuple[str, ...]:
    """Split a model turn into chat-sized messages while preserving paragraphs."""
    if not isinstance(text, str) or not text.strip():
        return ()
    if type(max_segments) is not int or max_segments < 1:
        raise ValueError("max_segments must be positive")
    if type(max_chars) is not int or max_chars < 32:
        raise ValueError("max_chars must be at least 32")
    paragraphs = [" ".join(part.split()) for part in text.splitlines() if part.strip()]
    segments: list[str] = []
    for paragraph in paragraphs or [" ".join(text.split())]:
        remaining = paragraph
        # Desktop K49: a shared link sits alone on its line; cutting it would break it.
        while len(remaining) > max_chars and not _BARE_URL.fullmatch(remaining):
            cut = _find_split_point(remaining, max_chars)
            segments.append(remaining[:cut].strip())
            remaining = remaining[cut:].strip()
        if remaining:
            segments.append(remaining)
        if len(segments) > max_segments:
            raise OutboundDispatchError("outbound_turn_exceeds_segment_limit")
    return tuple(segment for segment in segments if segment)


_BARE_URL = re.compile(r"https?://\S+", re.IGNORECASE)


def _find_split_point(text: str, maximum: int) -> int:
    punctuation = "。！？!?；;，,、 "
    for index in range(maximum, max(0, maximum // 2), -1):
        if text[index - 1] in punctuation:
            return index
    return maximum


__all__ = [
    "OutboundChannel",
    "OutboundDispatchError",
    "OutboundDispatchResult",
    "OutboundPart",
    "OutboundResponseDispatcher",
    "split_outbound_text",
]
