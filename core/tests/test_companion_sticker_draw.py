"""Desktop D22 (v1.1.6 K26): [draw_sticker: 画面描述|情绪|场景] — the companion draws herself."""
from __future__ import annotations

import logging
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from stella.media import StickerAsset, StickerCatalog, StickerResolver, parse_sticker_intent
from stella.media.stickers import DrawRequest
from stella.outbound import OutboundResponseDispatcher
from stella.service import StellaService, StellaServiceConfig


class Channel:
    def __init__(self):
        self.events = []

    def send_text(self, scope_id, entity_id, text):
        self.events.append(("text", text, time.monotonic()))
        return f"t{len(self.events)}"

    def send_image(self, scope_id, entity_id, path):
        self.events.append(("image", Path(path).name, time.monotonic()))
        return f"i{len(self.events)}"

    def send_sticker(self, scope_id, entity_id, sticker):
        self.events.append(("sticker", sticker.slug, time.monotonic()))
        return f"s{len(self.events)}"


class DirectiveParsingTest(unittest.TestCase):
    def test_draw_directive_with_labels_and_the_first_directive_wins(self):
        intent = parse_sticker_intent("早呀[draw_sticker: 抱着枕头打哈欠|困|晚安]")
        self.assertEqual(intent.text, "早呀")
        self.assertEqual(intent.draw, DrawRequest("抱着枕头打哈欠", "困", "晚安"))
        self.assertEqual(parse_sticker_intent("好[draw_sticker：举起键盘||]").draw, DrawRequest("举起键盘", "", ""))
        first_query = parse_sticker_intent("好[sticker_query:开心][draw_sticker: 挥手|开心|打招呼]")
        self.assertEqual((first_query.query, first_query.draw, first_query.text), ("开心", None, "好"))
        first_draw = parse_sticker_intent("好[draw_sticker: 挥手|开心|打招呼][sticker_query:开心]")
        self.assertEqual((first_draw.query, first_draw.draw.prompt), (None, "挥手"))
        self.assertIsNone(parse_sticker_intent("好[draw_sticker: |开心|]").draw)
        self.assertEqual(len(parse_sticker_intent("[draw_sticker: " + "长" * 380 + "]").draw.prompt), 300)


class DispatcherDrawTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.picture = Path(self.directory.name) / "s-0123456789ab.png"
        self.picture.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.channel = Channel()
        self.calls = []

    def tearDown(self):
        self.directory.cleanup()

    def asset(self):
        return StickerAsset(slug="s-0123456789ab", path=str(self.picture), mime_type="image/png",
                            persona_tags=("shiroha",), metadata={"delivery_mode": "image"})

    def dispatcher(self, draw, *, timeout=1.0):
        return OutboundResponseDispatcher(self.channel, sticker_resolver=StickerResolver(StickerCatalog()),
                                          draw_sticker=draw, draw_timeout_seconds=timeout)

    def test_text_goes_first_then_her_picture(self):
        def draw(prompt, emotion, scene, deadline):
            self.calls.append((prompt, emotion, scene, round(deadline - time.monotonic())))
            self.channel.events.append(("draw", prompt, time.monotonic()))
            return self.asset()

        result = self.dispatcher(draw).dispatch("scope", "user", "早呀[draw_sticker: 抱着枕头打哈欠|困|晚安]")
        self.assertEqual([kind for kind, *_ in self.channel.events], ["text", "draw", "image"])
        self.assertEqual(self.calls, [("抱着枕头打哈欠", "困", "晚安", 1)])
        self.assertEqual((result.status, result.drawn, result.sticker_slug), ("sent", "drawn", "s-0123456789ab"))
        self.assertEqual(OutboundResponseDispatcher(self.channel).draw_timeout_seconds, 120.0)

    def test_timeout_none_or_error_leave_text_only(self):
        def slow(prompt, emotion, scene, deadline):
            time.sleep(1.5)
            return self.asset()

        started = time.monotonic()
        result = self.dispatcher(slow, timeout=0.2).dispatch("scope", "user", "在吗[draw_sticker: 想你]")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual((result.status, result.drawn), ("sent", "failed"))
        for draw in (lambda *args: None, lambda *args: (_ for _ in ()).throw(RuntimeError("x"))):
            self.assertEqual(self.dispatcher(draw).dispatch("scope", "user", "在吗[draw_sticker: 想你]").drawn, "failed")
        self.assertEqual({kind for kind, *_ in self.channel.events}, {"text"})

    def test_without_a_drawer_the_directive_is_only_removed(self):
        result = OutboundResponseDispatcher(self.channel).dispatch("scope", "user", "晚安[draw_sticker: 打哈欠|困|晚安]")
        self.assertEqual((result.text, result.drawn), ("晚安", ""))
        self.assertEqual([item[1] for item in self.channel.events], ["晚安"])

    def test_an_unmatched_sticker_query_is_no_longer_drawn(self):
        drawn = []
        result = self.dispatcher(lambda *args: drawn.append(args) or self.asset()).dispatch(
            "scope", "user", "好[sticker_query:开心 打招呼]")
        self.assertEqual((result.drawn, drawn), ("", []))


class ServiceWiringTest(unittest.TestCase):
    def test_both_dispatchers_and_the_prompts_are_wired(self):
        from stella.media import NormalizedInbound
        service = object.__new__(StellaService)
        service.config = StellaServiceConfig(model="m", role_prompt="你是白羽。")
        service.logger = logging.getLogger("test.k26")
        service._dispatcher = OutboundResponseDispatcher(Channel())
        generator = SimpleNamespace(draw_guidance=None)
        service.poller = SimpleNamespace(dispatcher=OutboundResponseDispatcher(Channel()), generator=generator)
        draw = lambda *args: None
        service.set_sticker_drawer(draw, lambda: "【自己画一张】说明")
        self.assertIs(service._dispatcher.draw_sticker, draw)
        self.assertIs(service.poller.dispatcher.draw_sticker, draw)
        self.assertEqual(generator.draw_guidance(), "【自己画一张】说明")
        inbound = NormalizedInbound(message_id="m", scope_id="s", entity_id="e", text="在吗")
        self.assertTrue(service._role_prompt(inbound, SimpleNamespace(), (inbound,)).endswith("【自己画一张】说明"))
        service.set_sticker_drawer(draw, lambda: "")
        self.assertEqual(service._role_prompt(inbound, SimpleNamespace(), (inbound,)), "你是白羽。")


if __name__ == "__main__":
    unittest.main()
