"""Desktop K31: a proactive message whose words never arrived is not counted as sent."""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from stella.media import StickerAsset, StickerCatalog
from stella.proactive import ConversationSnapshot, ProactiveTarget
from stella.proactive.generator import GeneratedReply
from stella.runtime import StellaConfig, StellaRuntime

TARGET = ProactiveTarget("k31-test", "contact", "contact")
DAY = "2026-10-21"


def local(value):
    return datetime.fromisoformat(value + "+08:00")


class Channel:
    """Text parts fail while ``text_down``; the sticker always goes out."""

    def __init__(self, *, text_down=True, fail_first_only=False):
        self.text_down = text_down
        self.fail_first_only = fail_first_only
        self.sent = []
        self.text_attempts = 0

    def generate(self, event, **kwargs):
        return GeneratedReply("第一段\n第二段", "smile")

    def send_text(self, scope, entity, text):
        self.text_attempts += 1
        if self.text_down and (not self.fail_first_only or self.text_attempts == 1):
            raise RuntimeError("injected_text_failure")
        self.sent.append(text)
        return f"text-{self.text_attempts}"

    def send_sticker(self, scope, entity, sticker):
        self.sent.append(sticker.slug)
        return f"sticker-{len(self.sent)}"


class ProactiveTextAccountingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name),
                                                  relationship_min_tiers=((TARGET.scope_id, TARGET.entity_id, "close"),)))

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def poller(self, channel):
        catalog = StickerCatalog((StickerAsset("smile", path="smile.jpg", approved=True),))
        poller = self.runtime.create_proactive_poller(None, channel, model="unused", sticker_catalog=catalog)
        poller.generator = channel
        return poller

    def snapshot(self):
        mood = self.runtime.mood.snapshot(scope_id=TARGET.scope_id, subject_entity_id=TARGET.entity_id, day_key=DAY,
                                          relationship=None)
        return ConversationSnapshot(TARGET, manual_hint="test", relationship_tier="close", quota=2, hard_cap=3,
                                    day_key=mood.day_key)

    def sent_today(self):
        row = self.runtime.store.get_mood_daily(scope_id=TARGET.scope_id, role_id="stella",
                                                subject_entity_id=TARGET.entity_id, day_key=DAY)
        return int((row or {}).get("sent") or 0)

    def audits(self, action):
        return [item for item in self.runtime.diagnostics(limit=500) if item["action"] == action]

    def test_text_failure_is_not_counted_and_the_candidate_stays(self):
        channel = Channel()
        poller = self.poller(channel)
        outcome = poller.run_once((self.snapshot(),), now=local(f"{DAY}T12:00:00"))[0]
        self.assertEqual(outcome.action, "failed")
        self.assertEqual(channel.sent, ["smile"])  # only the sticker went out
        self.assertEqual(self.sent_today(), 0)
        self.assertEqual(self.audits("proactive_mood_delivery"), [])
        decisions = [item["detail"] for item in self.audits("proactive_decision")]
        self.assertTrue(any(d["action"] == "failed" and d["reason"] == "text_send_failed" for d in decisions), decisions)
        self.assertFalse(any(d["action"] == "sent" for d in decisions))
        # The candidate was not used up: once text sends again, a later poll delivers it.
        channel.text_down = False
        later = poller.run_once((self.snapshot(),), now=local(f"{DAY}T14:00:00"))[0]
        self.assertEqual(later.action, "sent")
        self.assertEqual(self.sent_today(), 1)

    def test_some_text_delivered_counts_as_sent(self):
        channel = Channel(fail_first_only=True)
        outcome = self.poller(channel).run_once((self.snapshot(),), now=local(f"{DAY}T12:00:00"))[0]
        self.assertEqual(outcome.action, "sent")
        self.assertIn("第二段", channel.sent)
        self.assertEqual(self.sent_today(), 1)

    def test_sticker_failure_with_text_delivered_still_counts(self):
        class NoSticker(Channel):
            def send_sticker(self, scope, entity, sticker):
                raise RuntimeError("sticker_down")

        outcome = self.poller(NoSticker(text_down=False)).run_once((self.snapshot(),), now=local(f"{DAY}T12:00:00"))[0]
        self.assertEqual(outcome.action, "sent")
        self.assertEqual(self.sent_today(), 1)


if __name__ == "__main__":
    unittest.main()
