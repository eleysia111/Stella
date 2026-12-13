"""Desktop K22 step 3: a photo the host resolver could not read keeps its reason (D17)."""
from __future__ import annotations

import unittest

from stella.adapters.wechatauto_runtime import _report_media_reasons
from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import mark_media_status


class Resolver:
    def __init__(self):
        self.reasons = {("wxid_a", "7"): "key_missing", ("wxid_a", "8"): "not-a-reason"}

    def __call__(self, row):
        return None

    def failure_reason(self, conversation_id, local_id):
        return self.reasons.get((conversation_id, str(local_id)))


class Adapter:
    def hydrate_for_llm(self, inbound):
        return inbound


def photo(local_id):
    return MediaAttachment(kind=MediaKind.IMAGE, metadata={"media_available": False, "source_local_id": local_id,
                                                           "media_preparation_error": "media_not_hydrated"})


class PhotoReasonTest(unittest.TestCase):
    def test_reason_reaches_the_attachment_status(self):
        adapter = Adapter()
        _report_media_reasons(adapter, Resolver())
        inbound = NormalizedInbound(message_id="m", scope_id="wechatauto-private", entity_id="wxid_a", text="",
                                    attachments=(photo(7), photo(8), photo(9)), metadata={"conversation_id": "wxid_a"})
        result = mark_media_status(adapter.hydrate_for_llm(inbound))
        reasons = [item.metadata["media_status_reason"] for item in result.attachments]
        self.assertEqual(reasons, ["key_missing", "unsupported", "unsupported"])
        self.assertEqual(result.attachments[0].prompt_label(), "[对方发来一张图片，你这边打不开，看不到内容]")

    def test_adapters_without_hydration_or_resolvers_without_reasons_are_left_alone(self):
        adapter = object()
        _report_media_reasons(adapter, Resolver())
        plain = Adapter()
        original = plain.hydrate_for_llm
        _report_media_reasons(plain, lambda row: None)
        self.assertEqual(plain.hydrate_for_llm.__func__, original.__func__)


if __name__ == "__main__":
    unittest.main()
