"""Desktop K49 (D27): what the service does with the thought pool.

- After a reply went out to a message whose link she really read, write a thought about it
  in the background (``after_reply``); the link is cleaned first (§4.3).
- Proactive messages get thought-pool share candidates (``share_source``), at most
  ``daily_share_limit`` a day for all people together, never to the person who sent it.
- When someone asks for a link (「链接发我」「在哪看的」…) the reply prompt lists at most 5
  live thoughts; her reply may only carry those exact addresses (``filter_reply``) and a link
  she gave counts as shared with that person (``record_asked``).

All of it is off unless the host's settings say ``enabled`` (and the source is enabled).
Diagnostics carry codes, counts and host names only: never URLs, titles, text or contacts.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from ..media.models import MediaKind
from ..proactive.events import ShareEvent
from ..proactive.models import ProactiveTarget
from ..proactive.temporal import day_window
from ..rate_limit import is_rate_limited
from . import thoughts
from .pool import THOUGHT_MAX_CHARS, Thought, ThoughtPool
from .urls import SHORT_LINK_HOSTS, clean_url, keep_allowed_urls

LOGGER = logging.getLogger("stella.surfing")
ASK_WORDS = ("链接", "网址", "地址", "在哪看", "哪里看", "发我", "发给我", "link", "url")
ASK_LIMIT = 5
SHARE_SOURCE_PREFIX = "thought_pool:"
MAX_COOLDOWN_RETRIES = 3
COOLDOWN_RETRY_SECONDS = 60
# D27 §6.1: how often a running role checks whether she has time to watch a Bilibili video.
BILIBILI_BROWSE_INTERVAL_SECONDS = 20 * 60.0

ASKED_RULE = (
    "对方可能在问你看过的内容的链接。下面是你最近 7 天看过的内容（标题、网址、你当时的想法）。"
    "如果对方问的是其中某一条，可以把那条的网址原样发给对方；只能从这几条里给链接，不许自己编网址；"
    "对不上的就照实说不记得了。"
)
ASKED_NOTHING_RULE = ("对方可能在问你看过的内容的链接。你最近 7 天没有记下可以给的链接：照实说不记得了，"
                      "不许自己编网址。")


@dataclass(frozen=True)
class SurfingSettings:
    enabled: bool = False
    daily_share_limit: int = 2
    user_shared: bool = True
    bilibili: bool = False

    @classmethod
    def from_mapping(cls, value: Any) -> "SurfingSettings":
        if not isinstance(value, dict):
            return cls()
        sources = value.get("sources") if isinstance(value.get("sources"), dict) else {}
        user_shared = sources.get("user_shared") if isinstance(sources.get("user_shared"), dict) else {}
        bilibili = sources.get("bilibili") if isinstance(sources.get("bilibili"), dict) else {}
        limit = value.get("daily_share_limit", 2)
        limit = limit if type(limit) is int and 0 <= limit <= 5 else 2
        return cls(enabled=value.get("enabled") is True, daily_share_limit=limit,
                   user_shared=user_shared.get("enabled", True) is not False,
                   bilibili=bilibili.get("enabled") is True)


@dataclass(frozen=True)
class ReadLink:
    url: str
    host: str
    title: str
    excerpt: str
    from_entity_id: str
    # D27 §6 (K50): ``bilibili`` for a video she watched herself; no sender then.
    source: str = "user_shared"
    # D28 §4 (K59): what the model gets to see, best first. Each is a ``thoughts.Attempt``; the
    # next one is tried when the provider refuses, times out or answers nothing usable. Empty:
    # the K49 text-only thought from ``excerpt``.
    attempts: tuple = ()
    # The text that goes with the picture or video (title, description, subtitle, danmaku
    # summary, hot replies); ``excerpt`` stays the shorter text kept in the pool.
    context: str = ""
    # ``report(watched, outcome)``: the host's diagnostics; outcome ``ok`` or a D28 §8 reason.
    report: Callable[[str, str], None] | None = None


class ThoughtPoolShareSource:
    """A ``ShareEventSource``: live thoughts this person has not had, within the daily limit."""

    def __init__(self, surfing: "Surfing") -> None:
        self.surfing = surfing

    def discover(self, target: ProactiveTarget, *, now: datetime) -> Sequence[ShareEvent]:
        surfing = self.surfing
        settings = surfing.settings()
        if not settings.enabled or settings.daily_share_limit <= 0 or not surfing.pool.ready():
            return ()
        role_id = surfing.role_id()
        day_start, day_end = day_window(now, surfing.timezone_name)
        if surfing.pool.proactive_shares_since(role_id, day_start) >= settings.daily_share_limit:
            return ()
        events = []
        for item in surfing.pool.for_recipient(role_id, target.entity_id, now=now):
            if item.source == "user_shared" and not settings.user_shared:
                continue
            if not _still_clean(item.url):
                continue  # §4.3: checked again before sharing; a mismatch is never shared
            events.append(ShareEvent(
                title=item.title or "看到的内容", details=item.thought, source=f"{SHARE_SOURCE_PREFIX}{item.source}",
                url=item.url, event_id=item.thought_id, occurred_at=item.created_at,
                expires_at=min(item.expires_at, day_end.astimezone(timezone.utc).isoformat(timespec="seconds")),
                share_value=0.6, tier_floor="acquaintance"))
        return tuple(events)


class Surfing:
    def __init__(self, *, store, role_id: Callable[[], str], timezone_name: str,
                 diagnostic: Callable[[str, str, dict], None] | None = None,
                 settings_provider: Callable[[str], Any] | None = None) -> None:
        self.pool = ThoughtPool(store)
        self.role_id = role_id
        self.timezone_name = timezone_name
        self._diagnostic = diagnostic
        self.settings_provider = settings_provider
        self.share_source = ThoughtPoolShareSource(self)
        self._lock = threading.Lock()

    # ---- settings and diagnostics -----------------------------------------------------
    def settings(self) -> SurfingSettings:
        provider = self.settings_provider
        if provider is None:
            return SurfingSettings()
        try:
            return SurfingSettings.from_mapping(provider(self.role_id()))
        except Exception as exc:  # unreadable settings: everything stays off
            LOGGER.warning("surfing_settings_read_failed error_type=%s", type(exc).__name__,
                           extra={"error_type": type(exc).__name__})
            return SurfingSettings()

    def _record(self, event: str, level: int, fields: dict[str, Any]) -> None:
        # The event name leads ``msg`` itself: the host's runtime log takes it from there.
        LOGGER.log(level, event + " %s", " ".join(f"{k}={v}" for k, v in fields.items()), extra=fields)
        if self._diagnostic is not None:
            try:
                self._diagnostic(event, self.role_id(), fields)
            except Exception:
                LOGGER.debug("surfing_diagnostic_failed event=%s", event)

    # ---- links she read ---------------------------------------------------------------
    def read_links(self, inbounds: Sequence[Any]) -> list[ReadLink]:
        """Links of these messages whose text she really read, cleaned. Unusable ones are logged."""
        settings = self.settings()
        if not settings.enabled or not settings.user_shared:
            return []
        found: list[ReadLink] = []
        seen: set[str] = set()
        role_id = self.role_id()
        for inbound in inbounds:
            sender = str(getattr(inbound, "entity_id", "") or "")
            for item in getattr(inbound, "attachments", ()) or ():
                meta = item.metadata if item.kind is MediaKind.LINK else {}
                if meta.get("link_status") != "read" or not str(meta.get("link_text") or "").strip():
                    continue
                address = str(meta.get("link_final_url") or meta.get("link_url") or "")
                cleaned = clean_url(address)
                if cleaned is None:
                    try:
                        from urllib.parse import urlsplit
                        host = (urlsplit(address).hostname or "").casefold()
                    except ValueError:
                        host = ""
                    self._record("thought_url_unresolved", logging.WARNING, {
                        "role_id": role_id, "host": host[:128],
                        "status": "short_link" if host in SHORT_LINK_HOSTS else "invalid_url"})
                    continue
                self._record("thought_url_cleaned", logging.INFO, {
                    "role_id": role_id, "host": cleaned.host, "rule": cleaned.rule,
                    "removed_params": cleaned.removed_params, "kept_params": cleaned.kept_params})
                if cleaned.url in seen:
                    continue
                seen.add(cleaned.url)
                title = str(meta.get("link_page_title") or meta.get("link_title") or "").strip()
                found.append(ReadLink(cleaned.url, cleaned.host, title, str(meta.get("link_text") or ""), sender))
        return found

    def write_thoughts(self, links: Sequence[ReadLink], *, complete, model: str, persona: str,
                       now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
        """Blocking: one thought per link (run it off the event loop). Returns how many were added.
        A 429 / shared cooldown is retried by the caller later (``reason=cooldown``)."""
        added = 0
        role_id = self.role_id()
        for link in links:
            existing = self.pool.get(role_id, _key(role_id, link.url))
            if existing is not None:
                # Same link again: no new model call, the 7 days start over.
                self.pool.add(role_id=role_id, source=existing.source, url=link.url, title=existing.title,
                              excerpt=existing.excerpt, thought=existing.thought,
                              from_entity_id=existing.from_entity_id, now=now())
                continue
            if link.attempts:
                written = self._watch(link, complete=complete, model=model, persona=persona, role_id=role_id)
                if written is None:
                    continue
                thought, watched = written
            else:
                watched = "text_only" if link.source == "bilibili" else None
                try:
                    thought = thoughts.write(complete, persona=persona, title=link.title or link.host,
                                             excerpt=link.excerpt, model=model)
                except thoughts.ThoughtInvalid:
                    self._record("thought_generation_failed", logging.WARNING, {"role_id": role_id,
                                                                                "reason": "invalid_output"})
                    continue
                except Exception as exc:
                    if is_rate_limited(exc):
                        raise
                    self._record("thought_generation_failed", logging.WARNING, {"role_id": role_id,
                                                                                "error_type": type(exc).__name__})
                    continue
            self.pool.add(role_id=role_id, source=link.source, url=link.url, title=link.title or link.host,
                          excerpt=link.excerpt, thought=thought[:THOUGHT_MAX_CHARS],
                          from_entity_id=link.from_entity_id or None, now=now(), watched=watched)
            self._record("thought_pool_added", logging.INFO, {"role_id": role_id, "source": link.source})
            added += 1
        return added

    def _watch(self, link: ReadLink, *, complete, model: str, persona: str,
               role_id: str) -> tuple[str, str] | None:
        """D28 §4: try each attempt in order (native video → storyboard → text only). A refusal,
        a timeout or an unusable answer moves on to the next; a 429 propagates (the caller waits
        for the shared cooldown). Returns ``(thought, watched)`` or ``None`` when all failed."""
        last: dict[str, Any] = {}
        for attempt in link.attempts:
            try:
                if attempt.prepare is not None:
                    attempt = attempt.prepare()
                if attempt.deadline is not None:
                    remaining = attempt.deadline - time.monotonic()
                    if remaining < 0.1:
                        raise TimeoutError("video_timeout")
                    attempt = replace(attempt, timeout=min(attempt.timeout, remaining))
                thought = thoughts.write(complete, persona=persona, title=link.title or link.host,
                                         excerpt=link.context or link.excerpt, model=model, attempt=attempt)
                if attempt.deadline is not None and time.monotonic() >= attempt.deadline:
                    raise TimeoutError("video_timeout")
            except thoughts.ThoughtInvalid:
                outcome, last = "empty", {"reason": "invalid_output"}
            except Exception as exc:
                if is_rate_limited(exc):
                    raise
                outcome, last = thoughts.failure_reason(exc), {"error_type": type(exc).__name__}
            else:
                self._report(link, attempt.watched, "ok")
                return thought, attempt.watched
            self._report(link, attempt.watched, outcome)
        self._record("thought_generation_failed", logging.WARNING, {"role_id": role_id, **last})
        return None

    @staticmethod
    def _report(link: ReadLink, watched: str, outcome: str) -> None:
        if link.report is None:
            return
        try:
            link.report(watched, outcome)
        except Exception:
            LOGGER.debug("surfing_watch_report_failed", exc_info=True)

    # ---- someone asks for a link ------------------------------------------------------
    @staticmethod
    def asks_for_link(text: str) -> bool:
        lowered = str(text or "").casefold()
        return any(word in lowered for word in ASK_WORDS)

    def offered(self, inbound, *, now: datetime) -> list[Thought] | None:
        """Thoughts listed in the prompt when this message asks for a link (never the asker's own).
        None when surfing is off or the message does not ask for a link."""
        settings = self.settings()
        if not settings.enabled or not self.asks_for_link(getattr(inbound, "text", "")):
            return None
        asker = str(getattr(inbound, "entity_id", "") or "")
        live = [item for item in self.pool.live(self.role_id(), now=now)
                if item.from_entity_id != asker and (item.source != "user_shared" or settings.user_shared)]
        return live[:ASK_LIMIT]

    @staticmethod
    def offered_prompt(items: Sequence[Thought]) -> str:
        if not items:
            return ""
        lines = [f"- 《{item.title}》 {item.url} ——你当时想：{item.thought}" for item in items]
        return ASKED_RULE + "\n" + "\n".join(lines)

    @staticmethod
    def filter_reply(output: str, offered: Sequence[Thought] | None) -> str:
        """When asked for a link, her reply may only carry addresses from ``offered`` (D27 §4.2)."""
        if offered is None:
            return output
        return keep_allowed_urls(output, {item.url for item in offered})

    def record_asked(self, text: str, offered: Sequence[Thought] | None, entity_id: str, *, now: datetime) -> int:
        count = 0
        for item in offered or ():
            if item.url in str(text or "") and self.pool.record_share(self.role_id(), item.thought_id, entity_id,
                                                                     via="asked", now=now):
                self._record("thought_shared", logging.INFO, {"role_id": self.role_id(), "source": item.source,
                                                              "via": "asked"})
                count += 1
        return count

    # ---- proactive ------------------------------------------------------------------
    @staticmethod
    def is_pool_share(payload: dict) -> bool:
        return str(payload.get("source") or "").startswith(SHARE_SOURCE_PREFIX) and bool(payload.get("url"))

    @staticmethod
    def _event_thought_id(event) -> str:
        # The builder's dedupe key is ``share:<entity_id>:<event_id>`` and event_id is the thought_id.
        return str(getattr(event, "dedupe_key", "") or "").rsplit(":", 1)[-1]

    def share_blocked(self, event, *, now: datetime) -> str | None:
        """Checked by the proactive generator right before writing a thought-pool share."""
        settings = self.settings()
        if not settings.enabled:
            return "thought_share_disabled"
        payload = getattr(event, "payload", {}) or {}
        item = self.pool.get(self.role_id(), self._event_thought_id(event))
        if item is None or item.status == "expired" or item.expires_at <= now.astimezone(timezone.utc).isoformat():
            return "thought_share_expired"
        if item.source == "user_shared" and not settings.user_shared:
            return "thought_share_disabled"
        entity_id = event.target.entity_id
        if item.from_entity_id == entity_id or item.shared_with(entity_id):
            return "thought_already_shared"
        if str(payload.get("url") or "") != item.url or not _still_clean(item.url):
            return "thought_url_unclean"
        day_start, _ = day_window(now, self.timezone_name)
        if settings.daily_share_limit <= 0 or                 self.pool.proactive_shares_since(self.role_id(), day_start) >= settings.daily_share_limit:
            return "thought_share_daily_limit"
        return None

    def record_proactive(self, event, *, now: datetime) -> bool:
        payload = getattr(event, "payload", {}) or {}
        if not self.is_pool_share(payload):
            return False
        key = self._event_thought_id(event)
        if not key or self.pool.get(self.role_id(), key) is None:
            return False
        if self.pool.record_share(self.role_id(), key, event.target.entity_id, via="proactive", now=now):
            self._record("thought_shared", logging.INFO, {"role_id": self.role_id(),
                                                          "source": str(payload["source"])[len(SHARE_SOURCE_PREFIX):],
                                                          "via": "proactive"})
            return True
        return False

    def expire(self, *, now: datetime) -> None:
        for role_id, count in self.pool.expire(now=now).items():
            if count:
                self._record("thought_pool_expired", logging.INFO, {"role_id": role_id, "count": count})


def _still_clean(url: str) -> bool:
    cleaned = clean_url(url)
    return cleaned is not None and cleaned.url == url


def _key(role_id: str, url: str) -> str:
    from .pool import thought_id
    return thought_id(role_id, url)


__all__ = ["ASKED_NOTHING_RULE", "ASKED_RULE", "ASK_WORDS", "ReadLink", "SHARE_SOURCE_PREFIX", "Surfing", "SurfingSettings", "ThoughtPoolShareSource"]
