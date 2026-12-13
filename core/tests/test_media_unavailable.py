"""Desktop D17 (v1.1.5 K22 step 1): media she cannot open never reaches the model as XML."""
from __future__ import annotations

import logging
import unittest
from types import SimpleNamespace

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import UNAVAILABLE_MEDIA_RULE, has_unavailable_media, mark_media_status, media_xml_kind
from stella.service import StellaService, StellaServiceConfig

STICKER_XML = ('<msg><emoji fromusername="wxid_a" tousername="wxid_b" type="2" md5="0123456789abcdef" '
               'len="1024" productid="" cdnurl="http://emoji.invalid/x" /></msg>')
IMAGE_XML = '<?xml version="1.0"?>\n<msg><img aeskey="secret-aes" encryver="1" cdnthumburl="x" length="9" /></msg>'


def inbound(text, *attachments, kind="private"):
    return NormalizedInbound(message_id="m1", scope_id=f"wechatauto-{kind}", entity_id="wxid_a", text=text,
                             attachments=tuple(attachments), sender_id="wxid_a", conversation_kind=kind,
                             metadata={"conversation_id": "wxid_a"})


def unhydrated(kind):
    return MediaAttachment(kind=kind, provider_type="wechatauto",
                           metadata={"media_available": False, "media_preparation_error": "media_not_hydrated"})


class MarkMediaStatusTest(unittest.TestCase):
    def test_sticker_xml_becomes_one_plain_sentence(self):
        result = mark_media_status(inbound(STICKER_XML, unhydrated(MediaKind.STICKER)))
        self.assertEqual(result.text, "")
        [attachment] = result.attachments
        self.assertEqual(attachment.metadata["media_status"], "unavailable")
        self.assertEqual(attachment.metadata["media_status_reason"], "unsupported")
        self.assertEqual(result.prompt_text(), "[对方发来一个表情，你这边打不开，看不到内容]")
        blocks = result.to_llm_content()
        self.assertEqual(blocks, ({"type": "text", "text": "[对方发来一个表情，你这边打不开，看不到内容]"},))
        self.assertNotIn("<", result.prompt_text())
        self.assertTrue(has_unavailable_media(result))
        # Idempotent.
        self.assertEqual(mark_media_status(result), result)

    def test_image_xml_without_an_attachment_gets_one(self):
        result = mark_media_status(inbound(IMAGE_XML))
        self.assertEqual(result.text, "")
        self.assertEqual([item.kind for item in result.attachments], [MediaKind.IMAGE])
        self.assertEqual(result.prompt_text(), "[对方发来一张图片，你这边打不开，看不到内容]")
        self.assertNotIn("secret-aes", result.prompt_text())

    def test_group_prefix_and_gif_and_failure_reasons(self):
        gif = MediaAttachment(kind=MediaKind.STICKER, mime_type="image/gif",
                              metadata={"media_preparation_error": "TimeoutError"})
        result = mark_media_status(inbound("wxid_a:\n" + STICKER_XML, gif, kind="group"))
        self.assertEqual(result.text, "")
        self.assertEqual(result.attachments[0].metadata["media_status_reason"], "decode_failed")
        self.assertEqual(result.prompt_text(), "[对方发来一个动图，你这边打不开，看不到内容]")
        explicit = MediaAttachment(kind=MediaKind.IMAGE, metadata={"media_status_reason": "cache_miss"})
        self.assertEqual(mark_media_status(inbound("", explicit)).attachments[0].metadata["media_status_reason"],
                         "cache_miss")

    def test_hydrated_media_and_ordinary_text_are_left_alone(self):
        hydrated = MediaAttachment(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA",
                                   metadata={"media_available": True})
        result = mark_media_status(inbound("看这个", hydrated))
        self.assertEqual(result.text, "看这个")
        self.assertEqual(result.attachments[0].metadata["media_status"], "hydrated")
        self.assertFalse(has_unavailable_media(result))
        blocks = result.to_llm_content()
        # K22a: a hydrated picture is labelled, then shown.
        self.assertEqual([block["type"] for block in blocks], ["text", "text", "image_url"])
        self.assertEqual(blocks[1]["text"], "[对方发来一张图片]")
        self.assertIsNone(media_xml_kind("我写了 <msg> 这个词"))
        self.assertIsNone(media_xml_kind("<msg><appmsg><title>链接</title></appmsg></msg>"))
        plain = inbound("<msg> 不是表情")
        self.assertEqual(mark_media_status(plain).text, "<msg> 不是表情")


class RolePromptRuleTest(unittest.TestCase):
    def service(self):
        service = object.__new__(StellaService)
        service.config = StellaServiceConfig(model="m", role_prompt="你是白羽。")
        service.logger = logging.getLogger("test.stella.k22")
        return service

    def test_rule_is_added_only_for_a_turn_with_unavailable_media(self):
        service = self.service()
        state = SimpleNamespace()
        plain = mark_media_status(inbound("在吗"))
        sticker = mark_media_status(inbound(STICKER_XML, unhydrated(MediaKind.STICKER)))
        self.assertEqual(service._role_prompt(plain, state, (plain,)), "你是白羽。")
        self.assertTrue(service._role_prompt(plain, state, (plain, sticker)).endswith(UNAVAILABLE_MEDIA_RULE))
        self.assertIn("不要说对方乱发", UNAVAILABLE_MEDIA_RULE)

    def test_service_normalization_strips_xml_before_staging(self):
        service = self.service()
        service.channel = SimpleNamespace(normalize_sync_event=lambda payload, scope_prefix: (
            inbound(STICKER_XML, unhydrated(MediaKind.STICKER)),))
        [result] = service._normalize_sync_event({})
        self.assertEqual(result.text, "")
        self.assertEqual(result.attachments[0].metadata["media_status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
