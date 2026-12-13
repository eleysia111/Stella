"""Desktop K32: a recovered sticker/photo message keeps the same text, so its source event replays.

12-01 09:14 and 11-30: ``stella_inbound_failed ValueError`` at ``memory.pipeline.ingest_event``
("idempotency key was reused with different content"). A turn that failed (or was cut off
by a restart) is recovered from the inbox; the recovered attachment had lost its D17
``media_status``, so its prompt label changed and the per-message source event no longer
matched the one written the first time.
"""

import tempfile
import unittest
from pathlib import Path

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import mark_media_status
from stella.runtime import StellaConfig, StellaRuntime

PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def sticker(message_id: str, *, url: str, text: str = "", description: str = "") -> NormalizedInbound:
    metadata = {"media_available": bool(url)}
    if not url:
        metadata["media_preparation_error"] = "download_failed"
    if description:
        metadata["description"] = description
    inbound = NormalizedInbound(
        message_id=message_id, scope_id="wechatauto-private", entity_id="wxid_friend", text=text,
        attachments=(MediaAttachment(kind=MediaKind.STICKER, url=url, mime_type="image/png", metadata=metadata),),
        received_at="2026-12-01T01:14:00+00:00", sender_id="wxid_friend", conversation_kind="private",
        metadata={"conversation_id": "wxid_friend"})
    return mark_media_status(inbound)


class InboundRecoveryMediaLabelTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name)))

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def replay_after_failure(self, inbound):
        history = self.runtime.history
        history.stage_inbound(inbound, prepared=True)
        self.runtime.handle_turn((inbound,))
        history.fail_inbound((inbound,))  # the reply failed (e.g. the provider returned 503)
        recovered = history.recover_inbound()
        self.assertEqual([item.message_id for item in recovered], [inbound.message_id])
        return recovered[0]

    def test_hydrated_sticker_keeps_its_label(self):
        original = sticker("msg-hydrated", url=PNG)
        recovered = self.replay_after_failure(original)
        self.assertEqual(recovered.prompt_text(), original.prompt_text())
        self.runtime.handle_turn((recovered,))  # used to raise ValueError

    def test_unavailable_sticker_keeps_its_label(self):
        original = sticker("msg-unavailable", url="")
        recovered = self.replay_after_failure(original)
        self.assertEqual(recovered.prompt_text(), original.prompt_text())
        self.runtime.handle_turn((recovered,))

    def test_a_changed_label_on_replay_keeps_the_first_event_instead_of_failing_the_turn(self):
        # The cached picture can be gone by the time a message is recovered; the message is
        # still the same one, so its first source event stands and the turn goes on.
        # K37: only a read sticker (with a description) enters the source event.
        original = sticker("msg-cache-gone", url=PNG, text="看这个", description="一只猫")
        self.runtime.handle_turn((original,))
        changed = sticker("msg-cache-gone", url="", text="看这个")
        self.assertNotEqual(changed.memory_text(), original.memory_text())
        self.runtime.handle_turn((changed,))
        events = [item for item in self.runtime.diagnostics(limit=200) if item["action"] == "source_event_replayed"]
        self.assertTrue(events)
        self.assertNotIn("表情", str(events))


if __name__ == "__main__":
    unittest.main()
