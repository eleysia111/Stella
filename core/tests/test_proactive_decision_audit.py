"""Desktop D19: every proactive decision is persisted, a repeated skip at most once per hour."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from stella.proactive import ConversationSnapshot, PollConfig, ProactivePoller, ProactiveTarget, ShareEvent

TARGET = ProactiveTarget("wechatauto-private", "wxid_user", "wxid_user")
START = datetime(2026, 11, 28, 4, 0, tzinfo=timezone.utc)  # 12:00 Asia/Shanghai


class Generator:
    def generate(self, event, *, now, context=""):
        return type("Reply", (), {"text": "想你了", "sticker_slug": None, "sticker_query": None})()


class Channel:
    def __init__(self):
        self.sent = []

    def send_text(self, scope_id, entity_id, text):
        self.sent.append(text)
        return f"sent-{len(self.sent)}"

    def send_sticker(self, scope_id, entity_id, sticker):
        return "sticker"


def snapshot(*, quota, sent_today=0, event_id="share-1"):
    return ConversationSnapshot(
        target=TARGET, relationship_tier="close", quota=quota, hard_cap=5, sent_today=sent_today,
        share_events=(ShareEvent("今天的晚霞", "下班路上看到晚霞", source="test", event_id=event_id,
                                 tier_floor="acquaintance"),))


class DecisionAuditTest(unittest.TestCase):
    def setUp(self):
        self.audits = []
        self.channel = Channel()
        config = PollConfig(cooldown_seconds=0, silence_after_seconds=0, quiet_start_minute=0, quiet_end_minute=0)
        self.poller = ProactivePoller(config, generator=Generator(), channel=self.channel,
                                      diagnostic_sink=lambda *args: self.audits.append(args))

    def decisions(self):
        return [detail for action, _subject, detail in self.audits if action == "proactive_decision"]

    def test_the_same_skip_is_audited_once_per_hour(self):
        for minutes in (0, 0.5, 1, 30, 59):
            outcomes = self.poller.run_once((snapshot(quota=0),), now=START + timedelta(minutes=minutes))
            self.assertTrue(outcomes and all(item.action != "sent" for item in outcomes))
        decisions = self.decisions()
        self.assertEqual(len(decisions), 1)
        first = decisions[0]
        self.assertIn(first["action"], {"suppress", "defer"})
        self.assertTrue(first["reason"])
        self.assertEqual((first["tier"], first["quota"], first["sent_today"]), ("close", 0, 0))
        # The audit names the target by its hash only, never the contact ID or any text.
        self.assertNotIn("wxid_user", repr(self.audits))
        self.assertNotIn("晚霞", repr(decisions))
        self.poller.run_once((snapshot(quota=0),), now=START + timedelta(minutes=61))
        self.assertEqual(len(self.decisions()), 2)

    def test_a_send_is_always_audited(self):
        self.poller.run_once((snapshot(quota=3),), now=START)
        self.assertEqual(self.channel.sent, ["想你了"])
        sent = [item for item in self.decisions() if item["action"] == "sent"]
        self.assertEqual(len(sent), 1)
        self.assertNotIn("想你了", repr(self.decisions()))

    def test_a_failing_sink_never_breaks_the_poll(self):
        def broken(*_args):
            raise RuntimeError("audit store closed")

        self.poller.diagnostic_sink = broken
        self.poller.run_once((snapshot(quota=0),), now=START)


if __name__ == "__main__":
    unittest.main()
