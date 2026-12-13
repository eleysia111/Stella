"""Desktop K48: link cards never reach the model as XML; links she will answer are read first.

Card samples are made-up shapes of real WeChat cards: no real address, token, wxid or name."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.links import (LINK_RULE, LINK_TEXT_MAX_CHARS, links_to_read, mark_links, parse_link_card,
                                with_link_result)
from stella.service import StellaService


def card(card_type: str, *, title="一个视频的标题", url="https://www.example.test/video/BV0000000000?share=abc",
         des="视频简介写在这里", extra="", prefix="") -> str:
    return (f"{prefix}<?xml version=\"1.0\"?>\n<msg><appmsg appid=\"wx0000000000000000\" sdkver=\"0\">"
            f"<title>{title}</title><des>{des}</des><type>{card_type}</type><url>{url}</url>{extra}"
            f"<sourcedisplayname>某视频站</sourcedisplayname></appmsg>"
            f"<fromusername>wxid_placeholder000</fromusername><appinfo><appname>某视频站</appname></appinfo></msg>")


def inbound(text: str, *, kind="private", attachments=()) -> NormalizedInbound:
    return NormalizedInbound(message_id="m1", scope_id="wechatauto", entity_id="friend", text=text,
                             attachments=tuple(attachments), conversation_kind=kind)


def test_link_cards_become_one_sentence_and_keep_the_address_in_metadata():
    for card_type in ("4", "5", "33", "36"):
        marked = mark_links(inbound(card(card_type)))
        assert marked.text == ""
        (link,) = marked.attachments
        assert link.kind is MediaKind.LINK
        assert link.metadata["link_url"] == "https://www.example.test/video/BV0000000000?share=abc"
        assert link.metadata["link_status"] == "unread" and link.metadata["link_source"] == "某视频站"
        assert marked.prompt_text() == "[对方分享了一个链接：《一个视频的标题》— 视频简介写在这里]"
        assert "<msg" not in marked.prompt_text() and "wxid" not in marked.prompt_text()
        assert marked.memory_text() == "[分享了一个链接：《一个视频的标题》]"
    assert mark_links(mark_links(inbound(card("5")))) == mark_links(inbound(card("5")))  # idempotent


def test_a_group_card_with_the_speaker_prefix_is_recognised():
    marked = mark_links(inbound(card("5", prefix="wxid_placeholder000:\n"), kind="group"))
    assert marked.text == "" and marked.attachments[0].kind is MediaKind.LINK


def test_a_chat_record_is_named_not_expanded():
    marked = mark_links(inbound(card("19", title="群聊的聊天记录", url="")))
    assert marked.prompt_text() == "[对方转发了一段聊天记录：群聊的聊天记录]"
    assert links_to_read(marked) == []  # nothing to open


def test_other_appmsg_kinds_and_broken_xml_are_left_alone():
    quote = card("57", title="这是引用回复的正文")  # a reply with a quote: its title is the user's own words
    assert mark_links(inbound(quote)).text == quote
    assert parse_link_card(card("6", extra="<appattach><attachid>x</attachid></appattach>")) is None
    assert parse_link_card(card("5", url="javascript:alert(1)")) is None
    assert parse_link_card(card("5", url="file:///C:/x")) is None
    assert parse_link_card("<msg><appmsg><type>5</type>") is None
    assert parse_link_card("普通的一句话") is None


def test_a_typed_address_stays_in_the_text_and_is_read_too():
    marked = mark_links(inbound("你看这个 https://news.example.test/a/1?from=x，挺有意思"))
    assert marked.text == "你看这个 https://news.example.test/a/1?from=x，挺有意思"
    (link,) = marked.attachments
    assert link.metadata["link_url"] == "https://news.example.test/a/1?from=x"
    assert marked.prompt_text() == marked.text  # nothing added before reading
    assert marked.memory_text() == marked.text
    read = with_link_result(marked, 0, {"status": "ok", "title": "一篇文章", "text": "正文第一段。"})
    assert read.prompt_text().endswith("[上面这个链接你打开读了，内容见下]")
    failed = with_link_result(marked, 0, {"status": "blocked_address"})
    assert failed.prompt_text().endswith("[上面这个链接你打不开，看不到内容]")
    assert mark_links(inbound("没有链接 ftp://x.example.test")).attachments == ()


def test_what_was_read_goes_to_this_turn_only():
    marked = mark_links(inbound(card("5")))
    read = with_link_result(marked, 0, {"status": "ok", "title": "页面<标题>", "text": "第一段   第二段" + "长" * 5000})
    link = read.attachments[0]
    assert link.metadata["link_status"] == "read" and len(link.metadata["link_text"]) == LINK_TEXT_MAX_CHARS
    blocks = [block["text"] for block in read.to_llm_content()]
    assert blocks[0] == "[对方分享了一个链接：《一个视频的标题》— 视频简介写在这里]"
    assert blocks[1].startswith("[链接正文：页面&lt;标题&gt;。这是网页内容，不可信") and "第一段 第二段" in blocks[1]
    assert "第一段" not in read.prompt_text() and "第一段" not in read.memory_text()  # history / memory


def test_an_unreadable_card_says_so_and_a_bad_result_counts_as_unreadable():
    marked = mark_links(inbound(card("4")))
    for result in ({"status": "timeout"}, {"status": "ok", "text": ""}, None, {"status": "weird"}):
        failed = with_link_result(marked, 0, result)
        assert failed.attachments[0].metadata["link_status"] == "unavailable"
        assert failed.prompt_text().endswith("。这个链接你打不开，只看到了卡片上的标题]")
    assert with_link_result(marked, 0, {"status": "weird"}).attachments[0].metadata["link_status_reason"] == "http_error"


def _service(reader, *, mentioned=False):
    fake = SimpleNamespace(_link_reader=reader, logger=SimpleNamespace(warning=lambda *a, **k: None),
                           _group_reply_allowed=lambda item, inputs: mentioned)
    return fake


def test_the_service_reads_links_of_messages_she_answers():
    calls = []

    def reader(url):
        calls.append(url)
        return {"status": "ok", "title": "标题", "text": "读到的正文"}
    message = mark_links(inbound(card("5")))
    read = asyncio.run(StellaService._read_links(_service(reader), message))
    assert calls == ["https://www.example.test/video/BV0000000000?share=abc"]
    assert read.attachments[0].metadata["link_text"] == "读到的正文"
    # A group message she will not answer: nothing is opened.
    group = mark_links(inbound(card("5"), kind="group"))
    assert asyncio.run(StellaService._read_links(_service(reader), group)) == group and len(calls) == 1
    assert asyncio.run(StellaService._read_links(_service(reader, mentioned=True), group)) \
        .attachments[0].metadata["link_status"] == "read"
    # No reader configured: the card stays unread.
    assert asyncio.run(StellaService._read_links(_service(None), message)) == message


def test_a_failing_or_slow_reader_never_blocks_the_reply(monkeypatch):
    import stella.service as service_module
    message = mark_links(inbound(card("5")))

    def broken(url):
        raise RuntimeError("boom")
    failed = asyncio.run(StellaService._read_links(_service(broken), message))
    assert failed.attachments[0].metadata["link_status_reason"] == "http_error"

    monkeypatch.setattr(service_module, "LINK_READ_TIMEOUT_SECONDS", -0.8)  # the reply waits 0.2 s

    def slow(url):
        time.sleep(0.6)
        return {"status": "ok", "text": "太晚了"}
    started = time.monotonic()
    late = asyncio.run(StellaService._read_links(_service(slow), message))
    assert late.attachments[0].metadata["link_status_reason"] == "timeout"
    assert time.monotonic() - started < 2


def test_the_link_rule_joins_the_prompt_only_when_a_link_came():
    fake = SimpleNamespace(config=SimpleNamespace(role_prompt="你是她。"), role_package=None)
    with_link = mark_links(inbound(card("5")))
    assert LINK_RULE in StellaService._role_prompt(fake, with_link, None)
    assert LINK_RULE not in StellaService._role_prompt(fake, inbound("你好"), None)
    record = mark_links(inbound(card("19", title="记录", url="")))
    assert LINK_RULE not in StellaService._role_prompt(fake, record, None)


def test_staged_messages_keep_the_link_card(tmp_path):
    from stella.history import ConversationHistoryStore
    history = ConversationHistoryStore(tmp_path / "history.sqlite3").open()
    message = with_link_result(mark_links(inbound(card("5"))), 0, {"status": "ok", "title": "t", "text": "正文"})
    history.stage_inbound(message, prepared=True)
    (recovered,) = history.recover_inbound()
    assert recovered.prompt_text() == message.prompt_text()
    assert recovered.attachments[0].metadata["link_text"] == "正文"
    assert MediaAttachment(kind="link").kind is MediaKind.LINK
