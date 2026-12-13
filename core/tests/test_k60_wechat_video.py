"""D28 §1.1: real service/dispatcher, fake host, channel and model."""
import asyncio
import logging
import threading
import time
from dataclasses import replace

import pytest

import test_k49_thought_pool as k49
from stella.media import NormalizedInbound
from stella.media import MediaAttachment, MediaKind
from stella.media.links import mark_links
from stella.media import wechat_video
from stella.surfing.thoughts import Attempt
from stella.turns import conversation_key


@pytest.fixture
def flow():
    case = k49.SurfingFlowTest()
    case.setUp()
    case.settings = {"enabled": False}
    yield case
    case.tearDown()


def setup(flow, *outputs, watch=None, skip=None):
    service = flow.service(*outputs)
    service._accepting = True
    service.set_link_reader(lambda url: {"status": "ok", "text": "网页"})
    def preview(url, role, group, deadline):
        return {"status": "ok", "text": "一只猫", "bvid": "BV0000000000", "skip": skip}
    calls = []
    def watching(ticket, role, cancelled):
        assert flow.channel.sent
        calls.append(ticket["bvid"])
        if watch:
            return watch(ticket, role, cancelled)
        return {"attempts": [Attempt("frames", ({"type": "image_url", "image_url": {"url": "mock"}},))],
                "context": "弹幕", "description": "一只猫"}
    service.set_wechat_video_watch(preview, watching)
    return service, calls


async def turn(service, mid="m1", *, age=0, group=False):
    msg = mark_links(NormalizedInbound(mid, k49.SCOPE, k49.FRIEND, k49.card(), sender_id=k49.FRIEND,
                                      conversation_kind="group" if group else "private"))
    key = conversation_key(msg)
    buf = service._turn_buffer
    buf.observe(msg, time.monotonic() - age)
    if age > 10:  # the preview was ready when the first reply stalled
        service._video_tickets[(*key, mid)] = {"bvid": "BV0000000000", "started": time.monotonic() - age}
    else:
        msg = await service._read_links(msg)
    buf.ready(msg, time.monotonic())
    await buf.take(key, flush=True)
    return await service._process_inbound(msg, revision=buf.revision(key))


async def drain(service):
    jobs = tuple(service._wechat_video.active.values())
    await asyncio.gather(*(job.task for job in jobs), *tuple(service._thought_tasks))


def test_receipt_then_storyboard_reply_and_per_chat_cache(flow):
    service, calls = setup(flow, "我看看", "猫把杯子推下去了", "我记得")
    async def run():
        assert await turn(service) == "delivered"
        await drain(service)
        assert await turn(service, "m2") == "delivered"
        await drain(service)
    asyncio.run(run())
    assert calls == ["BV0000000000"]
    assert flow.channel.sent == ["我看看", "猫把杯子推下去了", "我记得", "猫把杯子推下去了"]
    first, second, _ = flow.provider.requests
    assert "还没看" in str(first.messages)
    assert "image_url" in str(second.messages) and second.max_tokens >= 1024
    assert second.timeout_seconds == 240     # D28 §11.2: no longer squeezed by the time since receipt


def test_only_first_video_link_gets_a_ticket(flow, monkeypatch):
    service, _ = setup(flow, "先回一句")
    previews = []
    def preview(url, role, group, deadline):
        previews.append(url)
        return {"status": "ok", "text": url, "bvid": f"BV{len(previews):010d}"}
    service.set_wechat_video_watch(preview, lambda *_: None)
    msg = NormalizedInbound("multi", k49.SCOPE, k49.FRIEND, "两个视频", sender_id=k49.FRIEND,
                            attachments=(
                                MediaAttachment(MediaKind.LINK, metadata={
                                    "link_url": "https://www.bilibili.com/video/first", "link_status": "unread"}),
                                MediaAttachment(MediaKind.LINK, metadata={
                                    "link_url": "https://www.bilibili.com/video/second", "link_status": "unread"}),
                            ))
    monkeypatch.setattr("stella.service.links_to_read", lambda _inbound: [0, 1])

    async def run():
        result = await service._read_links(msg)
        return result

    result = asyncio.run(run())
    ticket_key = (*conversation_key(msg), msg.message_id)
    assert previews == ["https://www.bilibili.com/video/first"]
    assert service._video_tickets[ticket_key]["bvid"] == "BV0000000001"
    assert result.attachments[0].metadata["link_status"] == "read"
    assert result.attachments[1].metadata["link_status"] == "read"


@pytest.mark.parametrize("skip", ["budget", "paused", "disabled", "decoder_missing", "group_chat"])
def test_unavailable_only_one_normal_reply(flow, skip, caplog):
    service, calls = setup(flow, "看到标题了", skip=skip)
    service._group_reply_allowed = lambda *_: True
    async def run():
        assert await turn(service, group=skip == "group_chat") == "delivered"
        await drain(service)
    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert not calls and len(flow.channel.sent) == 1
    assert "准备去看" not in str(flow.provider.requests[0].messages)
    assert any(getattr(r, "reason", "") == skip for r in caplog.records)


@pytest.mark.parametrize("case", ["first_blocked", "second_blocked", "close", "empty", "network", "expired"])
def test_failure_and_deadlines(flow, case, caplog):
    def watch(*_):
        if case == "network":   # §11.3: nothing arrived in the fetch window
            return {"attempts": (), "fetch_failed": "network_slow"}
        if case == "expired":   # §11.2: the safety net ran out while watching
            return {"attempts": (), "watch_started": time.monotonic() - wechat_video.WATCH_CAP_SECONDS}
        return None
    service, calls = setup(flow, "我看看", "" if case == "empty" else "没看完",
                           watch=watch if case in ("network", "expired") else None)
    if case.endswith("blocked"):
        send = flow.channel.send_text
        def guarded(*args):
            if case == "first_blocked" or flow.channel.sent:
                raise RuntimeError("account_not_verified")
            return send(*args)
        flow.channel.send_text = guarded
    if case == "close":
        from stella.closure import Verdict
        service._closure_verdict = lambda *_: Verdict("close", "")
        service._save_closure = lambda *_: None
    async def run():
        await turn(service)
        await drain(service)
    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    reason = {"first_blocked": "first_reply_not_sent", "close": "first_reply_not_sent",
              "second_blocked": "send_blocked", "empty": "empty", "network": "", "expired": "timeout"}[case]
    if reason:
        assert any(getattr(r, "reason", "") == reason for r in caplog.records)
    if case in ("first_blocked", "close"):
        assert not calls
    if case == "expired":
        assert any(getattr(r, "phase", "") == "watch" for r in caplog.records
                   if r.getMessage() == "video_followup_skipped")
    if case == "network":
        assert flow.channel.sent == ["我看看", "没看完"]
        prompt = str(flow.provider.requests[-1].messages)
        assert "网太卡" in prompt and "不编画面" in prompt
    else:
        assert len(flow.channel.sent) <= 1


def test_same_chat_merges_while_other_chat_does_not_wait(flow):
    release = threading.Event()
    def watch(*_):
        assert release.wait(4)
        return None
    service, calls = setup(flow, "我看看", "没打开", "那下次再看", watch=watch)
    async def run():
        await turn(service)
        msg = NormalizedInbound("m2", k49.SCOPE, k49.FRIEND, "那就算了", sender_id=k49.FRIEND)
        key = conversation_key(msg)
        service._turn_buffer.observe(msg, time.monotonic())
        assert await service._wechat_video.merge(conversation_key(replace(msg, entity_id="someone")), 2) == ""
        service.runtime.history.stage_inbound(msg)
        service._turn_buffer.ready(msg, time.monotonic())
        service._flushing = True
        release.set()
        await service._conversation_worker(key)
        await drain(service)
    asyncio.run(run())
    assert calls and flow.channel.sent == ["我看看", "那下次再看"]
    assert "没打开" in str(flow.provider.requests[-1].messages)


def test_shutdown_cancels_without_late_send(flow):
    entered = threading.Event()
    def watch(ticket, role, cancelled):
        entered.set()
        assert cancelled.wait(3)
    service, _ = setup(flow, "我看看", watch=watch)
    async def run():
        await turn(service)
        assert await asyncio.to_thread(entered.wait, 2)
        await service._wechat_video.close()
        await drain(service)
    asyncio.run(run())
    assert flow.channel.sent == ["我看看"] and not service._wechat_video.active


def test_a_slow_first_reply_does_not_eat_the_viewing(flow):
    """§11.1: the 50 s the first reply took (the 2026-12-12 case) no longer counts."""
    service, calls = setup(flow, "我看看", "猫把杯子推下去了")
    async def run():
        assert await turn(service, age=50) == "delivered"
        await drain(service)
    asyncio.run(run())
    assert calls and flow.channel.sent == ["我看看", "猫把杯子推下去了"]
    assert "image_url" in str(flow.provider.requests[-1].messages)


@pytest.mark.parametrize("error", [TimeoutError("timeout"), RuntimeError("connection reset")])
def test_a_slow_or_failed_model_call_is_tried_once_more(flow, error):
    service, _ = setup(flow, "我看看", error, "看完了，猫好皮")
    async def run():
        await turn(service)
        await drain(service)
    asyncio.run(run())
    assert flow.channel.sent == ["我看看", "看完了，猫好皮"]
    assert len(flow.provider.requests) == 3


def test_two_failed_model_calls_give_up(flow, caplog):
    service, _ = setup(flow, "我看看", TimeoutError("timeout"), TimeoutError("timeout"))
    async def run():
        await turn(service)
        await drain(service)
    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert flow.channel.sent == ["我看看"]
    assert any(getattr(r, "reason", "") == "timeout" for r in caplog.records
               if r.getMessage() == "video_followup_skipped")


def test_a_long_viewing_does_not_hold_up_the_next_reply(flow, monkeypatch):
    """§11.2: the new turn waits only briefly; she sends the second message when she is done."""
    monkeypatch.setattr(wechat_video, "MERGE_WAIT_SECONDS", 0.05)
    release = threading.Event()
    def watch(*_):
        assert release.wait(4)
        return None
    service, calls = setup(flow, "我看看", "那就算了吧", "视频没打开", watch=watch)
    async def run():
        await turn(service)
        msg = NormalizedInbound("m2", k49.SCOPE, k49.FRIEND, "你在干嘛", sender_id=k49.FRIEND)
        key = conversation_key(msg)
        service._turn_buffer.observe(msg, time.monotonic())
        service.runtime.history.stage_inbound(msg)
        service._turn_buffer.ready(msg, time.monotonic())
        service._flushing = True
        await service._conversation_worker(key)
        assert flow.channel.sent == ["我看看", "那就算了吧"]     # answered while still watching
        release.set()
        await drain(service)
    asyncio.run(run())
    assert flow.channel.sent == ["我看看", "那就算了吧", "视频没打开"]
