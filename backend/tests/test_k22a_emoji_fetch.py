"""K22a: a received sticker is fetched from its own CDN reference. Fake CDN and fake model only."""
from __future__ import annotations

import hashlib
import io
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import UNAVAILABLE_MEDIA_RULE
from stella.media.wechat_emoji import EmojiFetcher, EmojiFetchError
from test_wechat_channel import PRIMARY, _connect, env  # noqa: F401 (fixture)

AESKEY = "00112233445566778899aabbccddeeff"
CDN = "http://vweixinf.tc.qq.com/110/20401/stodownload?m=k22a"


def png() -> bytes:
    from PIL import Image
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    for x in range(10, 54):
        for y in range(10, 54):
            image.putpixel((x, y), (240, 120, 160, 255))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def sticker_inbound(data: bytes):
    md5 = hashlib.md5(data).hexdigest()
    text = (f'<msg><emoji fromusername="{PRIMARY}" tousername="wxid_self" type="2" md5="{md5}" len="{len(data)}" '
            f'width="64" height="64" cdnurl="{CDN}" encrypturl="" aeskey="{AESKEY}" /></msg>')
    return NormalizedInbound(
        message_id="msg-" + uuid4().hex[:12], scope_id="wechatauto-private", entity_id=PRIMARY, text=text,
        attachments=(MediaAttachment(kind=MediaKind.STICKER, provider_type="wechatauto", metadata={
            "provider": "wechatauto", "media_available": False, "media_preparation_error": "media_not_hydrated"}),),
        received_at=datetime.now(timezone.utc).isoformat(), sender_id=PRIMARY, conversation_kind="private",
        metadata={"conversation_id": PRIMARY})


def install_fake_cdn(env, data):
    calls = []

    def http_get(url, *, timeout, max_bytes):
        calls.append(url)
        if url != CDN:
            raise EmojiFetchError("download_failed")
        return data

    runtime = env.app.state.stella_runtime
    env.service._emoji_fetcher = EmojiFetcher(runtime.data_dir / "media_cache" / "stickers", http_get=http_get)
    return calls


def record_requests(env, *, reject_images=False):
    requests = []
    original = env.provider.complete

    def complete(request):
        requests.append(request)
        if reject_images and "image_url" in repr(request.messages):
            raise RuntimeError("llm_http_400")
        return original(request)

    env.provider.complete = complete
    return requests


def replies_of(requests):
    return [item for item in requests if getattr(item, "purpose", "") == "reply"]


def database_dump(env) -> str:
    connection = sqlite3.connect(env.app.state.stella_runtime.store.path)
    try:
        return "\n".join(connection.iterdump())
    finally:
        connection.close()


def test_sticker_is_fetched_and_shown_to_the_model(env):
    _connect(env)
    data = png()
    calls = install_fake_cdn(env, data)
    requests = record_requests(env)
    adapter = env.bridge.components[-1].adapter
    env.inject(sticker_inbound(data))
    env.wait(lambda: len(adapter.sent) == 1)
    assert calls == [CDN]
    # Memory / belief extraction share the fake provider and also carry the sticker (K28):
    # pick the reply by its request purpose, never by which request came first.
    replies = [repr(item.messages) for item in replies_of(requests)]
    assert replies and "[对方发来一个表情]" in replies[0] and "data:image/png;base64," in replies[0]
    assert "看不到内容" not in replies[0]
    cache = env.app.state.stella_runtime.data_dir / "media_cache" / "stickers"
    assert (cache / f"{hashlib.md5(data).hexdigest()}.png").exists()
    dump = database_dump(env)
    assert AESKEY not in dump and "vweixinf" not in dump and "<msg" not in dump
    logs = env.get("/diagnostics/logs", params={"pageSize": 100, "source": "runtime"}).text
    assert "stella_emoji_fetch_succeeded" in logs
    assert AESKEY not in logs and "vweixinf" not in logs


def test_a_model_without_vision_gets_the_sentence_once(env):
    _connect(env)
    data = png()
    install_fake_cdn(env, data)
    requests = record_requests(env, reject_images=True)
    adapter = env.bridge.components[-1].adapter
    env.inject(sticker_inbound(data))
    env.wait(lambda: len(adapter.sent) == 1)
    with_images = [item for item in replies_of(requests) if "image_url" in repr(item.messages)]
    blind = [item for item in replies_of(requests) if "这里原本是一张图片或表情" in repr(item.messages)]
    assert len(with_images) == 1 and blind
    assert UNAVAILABLE_MEDIA_RULE in repr(blind[0].messages)
    # Remembered: the next sticker is not sent to this model as a picture again.
    before = len(with_images)
    env.inject(sticker_inbound(data))
    env.wait(lambda: len(adapter.sent) == 2)
    assert len([item for item in replies_of(requests) if "image_url" in repr(item.messages)]) == before
