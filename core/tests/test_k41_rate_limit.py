"""Desktop K41: staggered background start, one shared 429 cooldown, proactive 429 is not a failure."""
from __future__ import annotations

import io
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from urllib.error import HTTPError

from stella.proactive import ConversationSnapshot, PollConfig, ProactivePoller, ProactiveTarget, ShareEvent
from stella.providers import OpenAICompatibleProvider, TextGenerationRequest
from stella.rate_limit import (SHARED_COOLDOWN, ModelCooldown, ModelCooldownActive, is_rate_limited,
                               retry_after_seconds)

TARGET = ProactiveTarget("wechatauto-private", "wxid_user", "wxid_user")
START = datetime(2026, 12, 5, 4, 0, tzinfo=timezone.utc)  # 12:00 Asia/Shanghai


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(round(seconds, 3))
        self.now += seconds


def cooldown(clock, **kwargs):
    return ModelCooldown(clock=clock, sleep=clock.sleep, **kwargs)


def http_429(retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("http://upstream.test/v1/chat/completions", 429, "Too Many Requests", headers, io.BytesIO(b""))


class CooldownTest(unittest.TestCase):
    def test_retry_after_is_read_as_seconds_or_a_date(self):
        self.assertEqual(retry_after_seconds("12"), 12.0)
        self.assertEqual(retry_after_seconds("99999"), 300.0)
        self.assertIsNone(retry_after_seconds("soon"))
        self.assertIsNone(retry_after_seconds(None))
        now = datetime(2026, 12, 5, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Sat, 05 Dec 2026 04:00:30 GMT", now=lambda: now), 30.0)

    def test_without_retry_after_the_cooldown_backs_off_exponentially(self):
        clock = Clock()
        gate = cooldown(clock)
        self.assertEqual([round(gate.note_rate_limited()) for _ in range(3)], [5, 10, 20])
        gate.note_success()
        clock.now += 100
        self.assertEqual(round(gate.note_rate_limited()), 5)
        self.assertEqual(round(gate.note_rate_limited(42.0)), 42)

    def test_background_requests_wait_and_chat_replies_do_not(self):
        clock = Clock()
        gate = cooldown(clock)
        gate.note_rate_limited(8.0)
        gate.before_request("reply")
        gate.before_request("conversation_summary")
        self.assertEqual(clock.slept, [])
        gate.before_request("memory_extraction")
        self.assertEqual(clock.slept, [8.0])
        gate.before_request("proactive")
        self.assertEqual(clock.slept, [8.0])  # one cooldown, already waited out

    def test_a_long_cooldown_defers_instead_of_blocking(self):
        clock = Clock()
        gate = cooldown(clock, max_wait=60)
        gate.note_rate_limited(120.0)
        with self.assertRaises(ModelCooldownActive) as caught:
            gate.before_request("consolidation_narrative")
        self.assertTrue(is_rate_limited(caught.exception))
        self.assertEqual(str(caught.exception), "llm_http_429")
        self.assertEqual(clock.slept, [])

    def test_background_kinds_leave_one_by_one_after_start(self):
        clock = Clock()
        gate = cooldown(clock, spacing=6)
        gate.mark_started()
        gate.before_request("memory_extraction")
        gate.before_request("belief_extraction")
        gate.before_request("proactive")
        self.assertEqual(clock.slept, [6.0, 18.0])
        gate.before_request("belief_extraction")  # only the first request of a kind takes a slot
        self.assertEqual(len(clock.slept), 2)


class ProviderTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.gate = cooldown(self.clock)

    def provider(self, responses):
        provider = OpenAICompatibleProvider("http://upstream.test/v1", "k", retry_attempts=1, retry_backoff_seconds=0)
        provider.cooldown = self.gate
        calls = []

        def request(body, model, *, timeout_seconds=None):
            calls.append(model)
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value, 200

        provider._request = request
        provider.calls = calls
        return provider

    def test_a_429_with_retry_after_opens_the_cooldown_for_every_provider(self):
        ok = b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'
        chat = self.provider([http_429("7"), ok])
        self.assertEqual(chat.complete(TextGenerationRequest(model="m", messages=(), purpose="reply")), "ok")
        self.assertEqual(self.clock.slept, [])  # the chat reply itself was not held
        other = self.provider([ok])
        other.complete(TextGenerationRequest(model="m", messages=(), purpose="memory_extraction"))
        self.assertEqual(self.clock.slept, [7.0])

    def test_the_shared_gate_is_the_default(self):
        self.assertIs(OpenAICompatibleProvider("http://upstream.test/v1").cooldown, SHARED_COOLDOWN)


class Generator:
    def __init__(self, error=None):
        self.error = error

    def generate(self, event, *, now, context=""):
        if self.error is not None:
            raise self.error
        return type("Reply", (), {"text": "想你了", "sticker_slug": None, "sticker_query": None})()


class Channel:
    def __init__(self):
        self.sent = []

    def send_text(self, scope_id, entity_id, text):
        self.sent.append(text)
        return f"sent-{len(self.sent)}"

    def send_sticker(self, scope_id, entity_id, sticker):
        return "sticker"


def snapshot():
    return ConversationSnapshot(
        target=TARGET, relationship_tier="close", quota=3, hard_cap=5, sent_today=0,
        share_events=(ShareEvent("今天的晚霞", "下班路上看到晚霞", source="test", event_id="share-1",
                                 tier_floor="acquaintance"),))


class ProactiveTest(unittest.TestCase):
    def poller(self, error):
        self.audits = []
        self.channel = Channel()
        config = PollConfig(cooldown_seconds=0, silence_after_seconds=0, quiet_start_minute=0, quiet_end_minute=0,
                            max_failures=2)
        return ProactivePoller(config, generator=Generator(error), channel=self.channel,
                               diagnostic_sink=lambda *args: self.audits.append(args))

    def test_a_429_defers_without_counting_towards_the_circuit(self):
        poller = self.poller(RuntimeError("llm_http_429"))
        for minutes in range(0, 30, 2):
            outcomes = poller.run_once((snapshot(),), now=START + timedelta(minutes=minutes))
            self.assertNotIn("failed", [item.action for item in outcomes])
        state = poller.states.get(TARGET)
        self.assertEqual(state.consecutive_failures, 0)
        self.assertEqual(poller.states.get(poller._global_circuit_target).consecutive_failures, 0)
        reasons = {detail["reason"] for action, _subject, detail in self.audits if action == "proactive_decision"}
        self.assertIn("model_rate_limited", reasons)
        self.assertNotIn("failure_circuit_open", reasons)
        self.assertNotIn("global_failure_circuit_open", reasons)
        poller.generator.error = None
        later = poller.run_once((snapshot(),), now=START + timedelta(hours=1))
        self.assertEqual([item.action for item in later], ["sent"])

    def test_other_failures_still_count(self):
        poller = self.poller(RuntimeError("llm_http_500"))
        poller.run_once((snapshot(),), now=START)
        self.assertEqual(poller.states.get(TARGET).consecutive_failures, 1)


if __name__ == "__main__":
    unittest.main()
