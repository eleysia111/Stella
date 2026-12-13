"""K22 step 1 / D17: a sticker she cannot open reaches neither the model nor storage as XML."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import UNAVAILABLE_MEDIA_RULE
from test_wechat_channel import PRIMARY, _connect, env  # noqa: F401 (fixture)

STICKER_XML = ('<msg><emoji fromusername="wxid_primary0001" tousername="wxid_self" type="2" '
               'md5="0123456789abcdef0123456789abcdef" len="2048" cdnurl="http://emoji.invalid/private-cdn" /></msg>')
SENTENCE = "[对方发来一个表情，你这边打不开，看不到内容]"


def sticker_inbound():
    # What the wechatauto bridge produces today: raw XML text plus an unhydrated sticker.
    return NormalizedInbound(
        message_id="msg-" + uuid4().hex[:12], scope_id="wechatauto-private", entity_id=PRIMARY, text=STICKER_XML,
        attachments=(MediaAttachment(kind=MediaKind.STICKER, provider_type="wechatauto", metadata={
            "provider": "wechatauto", "media_available": False, "media_preparation_error": "media_not_hydrated"}),),
        received_at=datetime.now(timezone.utc).isoformat(), sender_id=PRIMARY, conversation_kind="private",
        metadata={"conversation_id": PRIMARY})


def test_unopened_sticker_becomes_a_sentence_for_the_model_and_storage(env):
    _connect(env)
    requests = []
    original = env.provider.complete

    def record(request):
        requests.append(request)
        return original(request)

    env.provider.complete = record
    adapter = env.bridge.components[-1].adapter
    env.inject(sticker_inbound())
    env.wait(lambda: len(adapter.sent) == 1)
    # Background tasks (memory / belief extraction) share the fake provider and may also carry
    # the sentence, in either order; pick the reply by its request purpose (K27, Core 31ea6c1),
    # not by position. Picking by position was the intermittent failure fixed in K28.
    replies = [repr(item) for item in requests if getattr(item, "purpose", "") == "reply"]
    assert replies and all(SENTENCE in item and UNAVAILABLE_MEDIA_RULE in item for item in replies)
    for rendered in map(repr, requests):
        assert "<msg" not in rendered and "emoji.invalid" not in rendered and "md5" not in rendered
    # History, staged inbound, event memories and audits: nowhere in the database.
    runtime = env.app.state.stella_runtime
    connection = sqlite3.connect(runtime.store.path)
    try:
        dump = "\n".join(connection.iterdump())
    finally:
        connection.close()
    assert "<msg" not in dump and "emoji.invalid" not in dump
    assert SENTENCE in dump
