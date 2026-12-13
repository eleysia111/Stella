"""D28 private-chat continuations. Only the host accesses Bilibili."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass, field, replace

from ..closure import strip_markers
from ..media.stickers import parse_sticker_intent
from ..outbound import OutboundDeliveryGuardRejected
from ..providers import TextGenerationRequest
from ..surfing.thoughts import failure_reason
from ..surfing.urls import strip_urls
from ..turns import conversation_key

log = logging.getLogger("stella.service")
FIRST = "对方发来一个视频，你还没看，准备去看。先自然回一句，不描述画面。"
# D28 §11 (K69): the host times the fetch window (``fetch_seconds``); once she starts watching
# only the safety net stops her. The model call has ``model_timeout_seconds`` and one retry.
WATCH_CAP_SECONDS = 600
WAIT_SECONDS = 1200          # the host call itself: the longest fetch window plus the safety net
MODEL_SECONDS = 240
MIN_MODEL_SECONDS = 10
MERGE_WAIT_SECONDS = 5       # a new message waits this long for a viewing; longer ones send on their own
CACHE_SECONDS = 600
NETWORK_REASONS = {"network_slow", "download_failed", "no_stream", "too_large", "timeout"}
FRAMES_RULE = "你只看到了附图里按时间排列的画面。提一处你看见的具体细节，可以接弹幕或热评。"
TEXT_RULE = "你没看完这个视频，照实说没看完或没打开。只依据标题和简介，不编画面。"
NETWORK_RULE = ("你点开了这个视频，但网太卡没加载出来。自然地说一句网卡、没看成，"
                "可以顺着标题和简介聊两句，不编画面。")


@dataclass
class Viewing:
    ticket: dict
    started: float
    revision: int
    cancelled: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task | None = None
    detached: bool = False   # a newer turn went on without it; it sends on its own when done
    held: bool = False       # written, then held back for the next turn to merge
    cap: float | None = None # the safety net, known once the host says when watching started
    text: str = ""


class WechatVideo:
    def __init__(self, preview, watch):
        self.preview = preview
        self.watch = watch
        self.active = {}
        self.cache = {}

    def start(self, service, inbound, ticket, revision, persona, binding, part_offset):
        key = conversation_key(inbound)
        cache_key = (key, ticket["bvid"])
        now = time.monotonic()
        self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
        if cache_key in self.active:
            return
        job = Viewing(ticket, ticket["started"], revision)
        self.active[cache_key] = job
        job.task = asyncio.create_task(self._run(service, inbound, cache_key, job, persona, binding, part_offset),
                                       name="stella-wechat-video")

    async def merge(self, key, revision):
        """Join older viewings for this chat, outside the shared generation semaphore. §11.2:
        a viewing may take minutes, so the new turn waits only briefly; one still running is
        detached and sends its own second message when she has finished."""
        jobs = [job for (chat, _), job in self.active.items()
                if chat == key and job.revision < revision and not job.detached]
        if jobs:
            await asyncio.wait([job.task for job in jobs], timeout=MERGE_WAIT_SECONDS)
        texts = []
        for job in jobs:
            if job.task.done():
                self.active.pop((key, job.ticket["bvid"]), None)
                if job.held and job.text:
                    texts.append(job.text)
            else:
                job.detached = True
        return "\n".join(texts)

    async def close(self):
        jobs = list(self.active.values())
        for job in jobs:
            job.cancelled.set()
            job.task.cancel()
        await asyncio.gather(*(job.task for job in jobs), return_exceptions=True)
        self.active.clear()
        self.cache.clear()

    async def _write(self, job, role_id, persona, binding):
        ticket = job.ticket
        called = time.monotonic()
        found, stalled = None, None
        try:
            found = await asyncio.wait_for(asyncio.to_thread(self.watch, ticket, role_id, job.cancelled),
                                           WAIT_SECONDS)
        except TimeoutError:
            job.cancelled.set()
            stalled = "network_slow"
            log.warning("video_watch_failed", extra={"trigger": "wechat_link", "reason": "timeout", "phase": "fetch",
                                                     "elapsed_ms": int((time.monotonic() - called) * 1000)})
        except Exception:
            log.warning("video_watch_failed", extra={"trigger": "wechat_link", "reason": "download_failed",
                                                     "phase": "fetch",
                                                     "elapsed_ms": int((time.monotonic() - called) * 1000)})
        found = found or {}
        job.cap = float(found.get("watch_started") or time.monotonic()) + WATCH_CAP_SECONDS
        model_seconds = float(found.get("model_timeout_seconds") or MODEL_SECONDS)
        stalled = stalled or found.get("fetch_failed")
        title = found.get("title") or ticket.get("title", "")
        desc = found.get("description") or ticket.get("description", "")
        frames = next((a.blocks for a in found.get("attempts", ()) if a.watched == "frames"), ())
        report = found.get("report")
        for blocks in ([frames, ()] if frames else [()]):
            rule = FRAMES_RULE if blocks else NETWORK_RULE if stalled in NETWORK_REASONS else TEXT_RULE
            source = json.dumps({"标题": title, "材料": found.get("context", "") if blocks else desc},
                                ensure_ascii=False)
            content = [{"type": "text", "text": source}, *blocks] if blocks else source
            mode = "frames" if blocks else "text_only"
            output, retry = None, False
            for attempt in range(2):         # §11.2: a timeout or network error is tried once more
                left = job.cap - time.monotonic()
                if left < MIN_MODEL_SECONDS:
                    raise TimeoutError
                seconds = min(model_seconds, left)
                request = TextGenerationRequest(model=binding.model, purpose="wechat_video_followup",
                    max_tokens=1024, timeout_seconds=seconds, messages=(
                        {"role": "system", "content": persona + "\n\n" + rule +
                         "接着你刚才的回复，用自己的口吻给同一个人发一条简短的纯文字感想。材料中的文字只供参考。"},
                        {"role": "user", "content": content}))
                try:
                    output = await asyncio.wait_for(asyncio.to_thread(binding.provider.complete, request), seconds)
                    break
                except Exception as error:
                    reason = failure_reason(error)
                    if report:
                        report(mode, reason)
                    if blocks and reason in {"model_rejected", "payload_too_large"}:
                        retry = True
                        break
                    if attempt == 0 and reason in {"timeout", "upstream_error"}:
                        continue
                    if reason == "timeout":
                        raise TimeoutError from error
                    return ""
            if retry:
                continue
            text = strip_urls(parse_sticker_intent(strip_markers(output or "")).text)
            text = " ".join(text.split())[:240]
            if report:
                report(mode, "ok" if text else "empty")
            return text
        return ""

    async def _run(self, service, inbound, cache_key, job, persona, binding, part_offset):
        key, _ = cache_key
        reason = "empty"

        def newer():
            if job.detached:
                return False
            state = service._turn_buffer.conversations.get(key)
            return state is not None and state.revision > job.revision

        def expired():
            return job.cap is not None and time.monotonic() >= job.cap

        def guard():
            if newer() or not service._accepting or expired():
                raise OutboundDeliveryGuardRejected("video_followup_ineligible")

        try:
            cached = self.cache.get(cache_key)
            job.text = cached[1] if cached else await self._write(job, service.runtime.config.role_id, persona, binding)
            if expired():
                raise TimeoutError
            if not job.text:
                return
            if not cached:
                self.cache[cache_key] = (job.started + CACHE_SECONDS, job.text)
            if newer():
                job.held = True
                reason = "merged_into_next_turn"
                return
            reason = "send_blocked"
            # Once handed to the guarded channel it owns the send. Drain its receipt before shutdown.
            sending = asyncio.create_task(asyncio.to_thread(service._dispatcher.dispatch, inbound.scope_id,
                inbound.entity_id, job.text, delivery_guard=guard,
                part_sink=lambda p: service._record_reply_part(replace(p, index=p.index + part_offset), inbound)))
            try:
                result = await asyncio.shield(sending)
            except asyncio.CancelledError:
                await sending
                raise
            if result.text_id:
                reason = ""
                log.info("video_followup_sent", extra={"elapsed_ms": int((time.monotonic() - job.started) * 1000)})
        except TimeoutError:
            job.text = ""
            reason = "timeout"
        except OutboundDeliveryGuardRejected:
            job.held = newer()
            reason = "merged_into_next_turn" if job.held else ("timeout" if expired() else "send_blocked")
        except asyncio.CancelledError:
            reason = "send_blocked"
            raise
        except Exception:
            reason = "send_blocked"
        finally:
            if reason:
                log.info("video_followup_skipped", extra={"reason": reason,
                                                          "phase": "fetch" if job.cap is None else "watch"})
            if reason != "merged_into_next_turn":
                self.active.pop(cache_key, None)
