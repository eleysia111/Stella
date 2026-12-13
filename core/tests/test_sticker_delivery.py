"""N11 (v1.1.3): static stickers go out as images; the catalog reloads without a restart."""
from __future__ import annotations

import json
from pathlib import Path

from stella.media.stickers import StickerAsset, StickerCatalog, StickerPolicy, StickerResolver
from stella.outbound import OutboundResponseDispatcher


class Channel:
    def __init__(self, *, with_image=True):
        self.calls = []
        if with_image:
            self.send_image = lambda scope, entity, path: self.calls.append(("image", Path(path).name)) or "img-1"

    def send(self, scope_id, entity_id, text):
        self.calls.append(("text", text))
        return "txt-1"

    send_text = send

    def send_sticker(self, scope_id, entity_id, sticker):
        self.calls.append(("sticker", sticker.slug))
        return "stk-1"


def dispatcher(channel, *assets):
    resolver = StickerResolver(StickerCatalog(assets), policy=StickerPolicy(persona_id="shiroha"))
    return OutboundResponseDispatcher(channel, sticker_resolver=resolver)


def asset(slug, suffix, mode):
    return StickerAsset(slug=slug, path=f"C:/stickers/{slug}.{suffix}", mime_type="image/png" if suffix == "png" else "image/gif",
                        persona_tags=("shiroha",), metadata={"delivery_mode": mode, "animated": suffix == "gif"})


def test_static_sticker_goes_out_through_send_image():
    channel = Channel()
    dispatcher(channel, asset("s-blush", "png", "image")).dispatch("scope", "u", "好呀", sticker_slug="s-blush")
    assert ("image", "s-blush.png") in channel.calls and not any(kind == "sticker" for kind, _ in channel.calls)


def test_animated_sticker_still_uses_send_sticker():
    channel = Channel()
    dispatcher(channel, asset("s-wave", "gif", "paste_gif")).dispatch("scope", "u", "早", sticker_slug="s-wave")
    assert ("sticker", "s-wave") in channel.calls


def test_static_sticker_without_send_image_fails_the_part_and_keeps_the_text():
    channel = Channel(with_image=False)
    result = dispatcher(channel, asset("s-blush", "png", "image")).dispatch("scope", "u", "好呀", sticker_slug="s-blush")
    assert ("text", "好呀") in channel.calls and not any(kind in {"image", "sticker"} for kind, _ in channel.calls)
    assert "sticker_send_failed" in result.error


def test_service_reload_swaps_every_catalog(tmp_path):
    from types import SimpleNamespace
    from stella.service import StellaService

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"assets": []}), encoding="utf-8")
    runtime = SimpleNamespace(load_sticker_catalog=lambda: StickerCatalog.from_json(manifest))
    reply_resolver = StickerResolver(StickerCatalog())
    proactive_resolver = StickerResolver(StickerCatalog())
    service = SimpleNamespace(runtime=runtime, _sticker_catalog=StickerCatalog(),
                              _dispatcher=SimpleNamespace(sticker_resolver=reply_resolver),
                              poller=SimpleNamespace(sticker_resolver=proactive_resolver,
                                                     generator=SimpleNamespace(sticker_catalog=StickerCatalog())))
    (tmp_path / "s-wave.gif").write_bytes(b"GIF89a")
    manifest.write_text(json.dumps({"assets": [{"slug": "s-wave", "path": "s-wave.gif", "persona_tags": ["shiroha"]}]}), encoding="utf-8")
    assert StellaService.reload_sticker_catalog(service) == 1
    for catalog in (service._sticker_catalog, reply_resolver.catalog, proactive_resolver.catalog, service.poller.generator.sticker_catalog):
        assert catalog.slugs() == ("s-wave",)


def test_successful_send_records_sticker_sent_for_the_owning_role():
    events = []
    channel = Channel()
    resolver = StickerResolver(StickerCatalog((asset("s-wave", "gif", "paste_gif"), asset("s-blush", "png", "image"))),
                               policy=StickerPolicy(persona_id="shiroha"))
    sink = lambda action, subject, detail: events.append((action, subject, detail))  # noqa: E731
    OutboundResponseDispatcher(channel, sticker_resolver=resolver, diagnostic_sink=sink).dispatch(
        "scope", "wxid-private", "早", sticker_slug="s-wave")
    OutboundResponseDispatcher(Channel(with_image=False), sticker_resolver=resolver, diagnostic_sink=sink).dispatch(
        "scope", "wxid-private", "好", sticker_slug="s-blush")
    sent = [event for event in events if event[0] == "sticker_sent"]
    assert sent == [("sticker_sent", "s-wave", {"role_id": "shiroha", "delivery_mode": "paste_gif"})]
