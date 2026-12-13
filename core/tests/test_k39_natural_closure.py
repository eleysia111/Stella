"""Desktop D26 (K39): continue / linger / close. Fake model and fake channel only."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from stella import closure as natural_end
from stella.closure_migration import BACKUP_NAME, migrate, ready
from stella.history import ConversationMessage
from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.person_migration import MigrationError
from stella.proactive import PollConfig, ProactiveTarget
from stella.proactive.models import CandidateKind, PollState, ProactiveEvent
from stella.proactive.scheduler import PollAction, ProactiveScheduler
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig

SCOPE, FRIEND = "wechatauto-private", "wxid_friend"
SHANGHAI = timezone(timedelta(hours=8))


class Provider:
    """Scripted chat model: each call pops the next output and records the request."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        return self.outputs.pop(0) if self.outputs else "好呀[closure:continue]"


class Channel:
    def __init__(self):
        self.sent = []

    def send_text(self, scope_id, entity_id, text):
        self.sent.append(text)
        return f"receipt-{len(self.sent)}"

    def send_sticker(self, scope_id, entity_id, sticker):
        self.sent.append(f"sticker:{sticker}")
        return f"receipt-{len(self.sent)}"

    def capability_status(self):
        return {}


class AcceptAll:
    def validate_reply(self, output, *, state=None):
        return ("empty_reply",) if not str(output).strip() else ()


def system_prompt(request) -> str:
    return "\n".join(str(message.get("content")) for message in request.messages if message.get("role") == "system")


class ClosureFlowTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha",
                                                  world_role_id="shiroha"))
        self.runtime.store.register_role_scope(role_id="shiroha", scope_id=SCOPE)
        migrate(self.runtime.store)
        self.diagnostics = []
        record = self.runtime.record_diagnostic
        self.runtime.record_diagnostic = lambda action, subject, detail=None: (
            self.diagnostics.append((action, dict(detail or {}))), record(action, subject, detail))[1]
        self.base = datetime.now(timezone.utc).replace(microsecond=0)
        self.count = 0

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def service(self, *outputs, **config):
        self.provider, self.channel = Provider(*outputs), Channel()
        poller = self.runtime.create_proactive_poller(self.provider, self.channel, model="m",
                                                      config=PollConfig(enabled=False))
        settings = dict(model="m", role_prompt="你是白羽。", scope_prefix="wechatauto",
                        group_trigger_names=("白羽",), memory_extraction_enabled=False,
                        belief_extraction_enabled=False, consolidation_enabled=False, promotion_enabled=False,
                        embedding_index_enabled=False, retention_enabled=False, mood_expression_enabled=False)
        settings.update(config)
        service = StellaService(self.runtime, self.provider, self.channel, config=StellaServiceConfig(**settings),
                                poller=poller)
        service.role_package = AcceptAll()
        service._role_state = lambda *_args: None
        return service

    def say(self, service, text="", *, at=None, attachments=(), kind="private", output=None):
        self.count += 1
        if output is not None:
            self.provider.outputs.append(output)
        when = at or self.base + timedelta(seconds=self.count)
        conversation = "room@chatroom" if kind == "group" else FRIEND
        inbound = NormalizedInbound(
            message_id=f"in-{self.count}", scope_id=SCOPE if kind == "private" else "wechatauto-group",
            entity_id=FRIEND, text=text, sender_id=FRIEND, received_at=when.isoformat(),
            attachments=tuple(attachments), conversation_kind=kind,
            metadata={"conversation_id": conversation, "conversation_kind": kind})
        return asyncio.run(service._process_inbound(inbound, inputs=(inbound,), new_inputs=(inbound,)))

    def record(self):
        return self.runtime.history.closure(scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND)

    def actions(self, name):
        return [detail for action, detail in self.diagnostics if action == name]

    def history_texts(self, role="assistant"):
        return [item.text for _seq, item in self.runtime.history.transcript(
            scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND) if item.role == role]

    def linger_goodnight(self, service):
        self.assertEqual(self.say(service, "我去睡啦，晚安", output="晚安，好梦[closure:linger:goodnight]"), "delivered")
        self.assertEqual(self.record()["state"], "linger")

    # ---- §10 ------------------------------------------------------------------------
    def test_1_ack_after_goodnight_is_not_answered(self):
        service = self.service()
        self.linger_goodnight(service)
        result = self.say(service, "嗯", output="嗯嗯，晚安[closure:close:ack_after_linger]")
        self.assertEqual(result, "closed")
        self.assertEqual(self.channel.sent, ["晚安，好梦"])
        self.assertIn("嗯", self.history_texts("user"))
        self.assertEqual(self.actions("reply_skipped_natural_end"), [{"reason": "ack_after_linger", "decided_by": "model"}])
        self.assertEqual(self.record()["state"], "closed")

    def test_2_seven_hours_later_is_a_new_conversation(self):
        service = self.service()
        self.linger_goodnight(service)
        result = self.say(service, "嗯", at=self.base + timedelta(hours=7),
                          output="早呀[closure:close:ack_after_linger]")
        self.assertEqual(result, "delivered")
        self.assertEqual(self.channel.sent[-1], "早呀")
        self.assertIsNone(self.record())

    def test_2_g5_overrides_a_close_after_a_long_gap(self):
        service = self.service()
        self.runtime.history.append(ConversationMessage(
            message_id="old-reply", scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND, role="assistant",
            text="下午好", occurred_at=(self.base - timedelta(hours=7)).isoformat()))
        self.assertEqual(self.say(service, "拜拜", output="拜拜[closure:close:goodbye]"), "delivered")
        self.assertEqual(self.actions("reply_closure_overridden"), [{"from": "close", "to": "continue", "guard": "G5"}])

    def test_3_question_photo_and_help_are_always_answered(self):
        service = self.service()
        cases = (("晚安，明天几点见？", (), "G1"),
                 ("", (MediaAttachment(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA",
                                       metadata={"media_available": True}),), "G3"),
                 ("白羽帮我看下", (), "G2"))
        for text, attachments, guard in cases:
            with self.subTest(guard=guard):
                self.assertEqual(self.say(service, text, attachments=attachments,
                                          output="好的[closure:close:goodbye]"), "delivered")
                self.assertEqual(self.actions("reply_closure_overridden")[-1],
                                 {"from": "close", "to": "continue", "guard": guard})

    def test_3a_an_empty_close_is_regenerated_once_without_the_rule(self):
        service = self.service()
        result = self.say(service, "明天去哪玩？", output="[closure:close:goodbye]")
        self.provider.outputs.clear()
        self.assertEqual(result, "delivered")
        self.assertEqual(len(self.provider.requests), 2)
        self.assertIn("【聊天收尾】", system_prompt(self.provider.requests[0]))
        self.assertNotIn("【聊天收尾】", system_prompt(self.provider.requests[1]))
        self.assertEqual(self.channel.sent, ["好呀"])
        self.assertEqual(self.actions("persona_validation_retry")[-1]["reason"], "closure_empty_after_override")

    def test_3b_ack_words_are_not_questions(self):
        for word in ("嗯呢", "好嘛", "么么"):
            with self.subTest(word=word):
                service = self.service()
                self.linger_goodnight(service)
                self.assertEqual(self.say(service, word, output="嗯[closure:close:ack_after_linger]"), "closed")
                self.runtime.history.clear_closure(scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND)
        self.assertEqual(self.actions("reply_closure_overridden"), [])

    def test_3c_a_lone_sticker_after_linger_closes(self):
        service = self.service()
        self.linger_goodnight(service)
        sticker = MediaAttachment(kind=MediaKind.STICKER, metadata={"media_available": False,
                                                                   "media_preparation_error": "cdn_missing"})
        self.assertEqual(self.say(service, "", attachments=(sticker,),
                                  output="[closure:close:ack_after_linger]"), "closed")

    def test_3d_her_name_alone_keeps_the_closure_a_question_ends_it(self):
        service = self.service()
        self.linger_goodnight(service)
        hold = self.record()["proactive_hold_until"]
        self.assertEqual(self.say(service, "晚安白羽", output="晚安呀[closure:close:goodnight]"), "delivered")
        self.assertEqual(self.channel.sent[-1], "晚安呀")
        self.assertEqual(self.actions("reply_closure_overridden")[-1], {"from": "close", "to": "linger", "guard": "G2"})
        self.assertEqual(self.record()["state"], "linger")
        self.assertGreaterEqual(self.record()["proactive_hold_until"], hold)
        self.assertEqual(self.say(service, "白羽你睡了吗", output="还没呢[closure:close:goodnight]"), "delivered")
        self.assertEqual(self.actions("reply_closure_overridden")[-1]["guard"], "G1")
        self.assertIsNone(self.record())

    def test_3e_confiding_uses_this_turns_appraisal_without_another_call(self):
        service = self.service()
        self.assertEqual(self.say(service, "今天好难过", output="抱抱[closure:close:goodbye]"), "delivered")
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(self.actions("reply_closure_overridden")[-1]["guard"], "G4")
        context = SimpleNamespace(turn_appraisal=SimpleNamespace(valence=-0.6))
        verdict = service._closure_verdict(natural_end.Marker("close", "goodbye"), service_inbound(), (service_inbound(),),
                                           context, {"scope_id": SCOPE, "conversation_id": FRIEND, "entity_id": FRIEND},
                                           self.base, False)
        self.assertEqual((verdict.result, verdict.guard), ("continue", "G4"))

    def test_3f_g5_reads_only_delivered_messages_from_history(self):
        service = self.service()
        self.runtime.history.append(ConversationMessage(
            message_id="old-reply", scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND, role="assistant",
            text="下午好", occurred_at=(self.base - timedelta(hours=7)).isoformat()))
        # A reply part without a receipt never reaches history.
        from stella.outbound import OutboundPart
        self.runtime.record_outbound_part(
            OutboundPart(0, "text", "没发出去", "", "", "SendOutcomeUnknownError", self.base.isoformat()),
            target=ProactiveTarget(SCOPE, FRIEND, FRIEND, "private"), turn_id="t-failed", source="reply")
        self.assertEqual(self.history_texts(), ["下午好"])
        self.assertEqual(self.say(service, "拜拜", output="拜拜[closure:close:goodbye]"), "delivered")
        self.assertEqual(self.actions("reply_closure_overridden")[-1]["guard"], "G5")

    def test_3g_a_second_ack_after_close_stays_silent(self):
        service = self.service()
        self.linger_goodnight(service)
        self.assertEqual(self.say(service, "嗯", output="[closure:close:ack_after_linger]"), "closed")
        hold = self.record()["proactive_hold_until"]
        self.assertEqual(self.say(service, "嗯嗯", output="嗯[closure:close:ack_after_linger]"), "closed")
        self.assertEqual(self.channel.sent, ["晚安，好梦"])
        self.assertEqual(self.record()["proactive_hold_until"], hold)  # not extended

    def test_3h_unsent_words_stay_out_and_the_prompt_carries_the_state(self):
        service = self.service()
        self.linger_goodnight(service)
        self.assertEqual(self.say(service, "嗯", output="那我也睡啦[closure:close:ack_after_linger]"), "closed")
        self.assertNotIn("那我也睡啦", self.history_texts())
        self.assertNotIn("那我也睡啦", repr(self.runtime.store.list_memory_page(scope_id=SCOPE, role_id="shiroha", page=1, page_size=100)))
        self.say(service, "嗯嗯", output="[closure:close:ack_after_linger]")
        self.assertIn("这段聊天已经收尾", system_prompt(self.provider.requests[-1]))
        self.say(service, "在吗", at=self.base + timedelta(hours=8), output="在呀[closure:continue]")
        self.assertNotIn("【当前聊天状态】", system_prompt(self.provider.requests[-1]))
        off = self.service(natural_end_enabled=False)
        self.say(off, "晚安", output="晚安[closure:close:goodnight]")
        self.assertNotIn("【聊天收尾】", system_prompt(self.provider.requests[-1]))

    def test_4_missing_or_bad_markers_mean_continue_and_never_show(self):
        service = self.service()
        for output in ("你好呀", "你好呀[closure:close]", "你好呀[closure:close:whatever]", "你好呀[closure:shut:goodbye]"):
            with self.subTest(output=output):
                self.assertEqual(self.say(service, "嗨", output=output), "delivered")
        self.assertEqual(self.channel.sent, ["你好呀"] * 4)
        self.assertNotIn("closure", repr(self.history_texts()))

    def test_5_closures_hold_proactive_messages_until_continue(self):
        service = self.service()
        self.linger_goodnight(service)
        hold = self.record()["proactive_hold_until"]
        snapshot = next(item for item in self.runtime.proactive_snapshots(
            (ProactiveTarget(SCOPE, FRIEND, FRIEND, "private"),), now=self.base + timedelta(minutes=5)))
        self.assertEqual(snapshot.natural_end_hold_until, hold)
        self.say(service, "嗯", output="[closure:close:ack_after_linger]")
        self.assertEqual(self.record()["proactive_hold_until"], hold)
        self.say(service, "对了，明天几点出发？", output="九点[closure:continue]")
        self.assertIsNone(self.record())

    def test_6_disabled_always_answers(self):
        service = self.service(natural_end_enabled=False)
        self.assertEqual(self.say(service, "晚安", output="晚安[closure:close:goodnight]"), "delivered")
        self.assertEqual(self.channel.sent, ["晚安"])
        self.assertEqual(self.actions("reply_closure_overridden"), [{"from": "close", "to": "continue", "guard": "G6"}])
        self.assertIsNone(self.record())

    def test_7_close_never_sends_counts_or_trips_a_circuit(self):
        service = self.service()
        self.assertEqual(self.say(service, "拜拜", output="拜拜[closure:close:goodbye]"), "closed")
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(service._replied_count, 0)
        self.assertEqual(service._failed_count, 0)
        state = service.poller.states.get(ProactiveTarget(SCOPE, FRIEND, FRIEND, "private"))
        self.assertEqual((state.consecutive_failures, state.sent_today), (0, 0))

    def test_8_group_chats_are_untouched(self):
        service = self.service()
        self.assertEqual(self.say(service, "大家晚安", kind="group", output="晚安[closure:close:goodnight]"),
                         "delivered")
        self.assertEqual(self.channel.sent, ["晚安"])
        self.assertNotIn("【聊天收尾】", system_prompt(self.provider.requests[-1]))

    def test_9_closures_are_per_role(self):
        service = self.service()
        self.linger_goodnight(service)
        self.assertIsNotNone(self.record())
        self.assertIsNone(self.runtime.history.closure(scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND,
                                                       role_id="other-role"))


def service_inbound():
    return NormalizedInbound(message_id="x", scope_id=SCOPE, entity_id=FRIEND, text="唉", sender_id=FRIEND,
                             metadata={"conversation_id": FRIEND})


class RuleTest(unittest.TestCase):
    def test_parse_keeps_only_the_last_valid_marker(self):
        self.assertEqual(natural_end.parse("嗯[closure:continue] 晚安[closure:linger:goodnight]"),
                         ("嗯 晚安", natural_end.Marker("linger", "goodnight")))
        self.assertEqual(natural_end.parse("x[closure:close:nope]")[1], natural_end.Marker())

    def test_ack_list_and_question_rules(self):
        for word in ("嗯呢", "好嘛", "么么", "OK!", "晚安~", "拜拜[微笑]"):
            self.assertFalse(natural_end.asks_question(word), word)
        for text in ("你吃饭了吗", "在干嘛呢", "几点", "好嘛你说呢"):
            self.assertTrue(natural_end.asks_question(text), text)

    def test_shares_ignore_stickers_and_emoji(self):
        self.assertFalse(natural_end.shares_something("😂😂😂" * 20, ("sticker",)))
        self.assertTrue(natural_end.shares_something("看这个 https://example.test", ()))
        self.assertTrue(natural_end.shares_something("", ("image",)))

    def test_5_hold_lengths(self):
        night = datetime(2026, 12, 5, 21, 30, tzinfo=SHANGHAI)
        until = natural_end.hold_until("goodnight", night, quiet_start_minute=23 * 60, quiet_end_minute=7 * 60)
        self.assertEqual(until.astimezone(SHANGHAI), datetime(2026, 12, 6, 7, 0, tzinfo=SHANGHAI))
        late = datetime(2026, 12, 6, 5, 0, tzinfo=SHANGHAI)  # less than 4 hours before 07:00
        self.assertEqual(natural_end.hold_until("sleep", late, quiet_start_minute=1380, quiet_end_minute=420)
                         - late, timedelta(hours=4))
        busy = datetime(2026, 12, 5, 15, 0, tzinfo=SHANGHAI)
        self.assertEqual(natural_end.hold_until("busy", busy, quiet_start_minute=1380, quiet_end_minute=420)
                         - busy, timedelta(hours=3))

    def test_5a_a_daytime_nap_is_not_a_night(self):
        nap = datetime(2026, 12, 5, 14, 0, tzinfo=SHANGHAI)
        self.assertEqual(natural_end.hold_until("sleep", nap, quiet_start_minute=1380, quiet_end_minute=420) - nap,
                         timedelta(hours=3))
        self.assertTrue(natural_end.is_night(datetime(2026, 12, 5, 20, 0, tzinfo=SHANGHAI),
                                             quiet_start_minute=1380, quiet_end_minute=420))
        self.assertFalse(natural_end.is_night(datetime(2026, 12, 5, 19, 59, tzinfo=SHANGHAI),
                                              quiet_start_minute=1380, quiet_end_minute=420))

    def test_5_scheduler_defers_with_natural_end_hold(self):
        scheduler = ProactiveScheduler(PollConfig(cooldown_seconds=0, silence_after_seconds=0,
                                                  quiet_start_minute=0, quiet_end_minute=0))
        now = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
        hold = (now + timedelta(hours=3)).isoformat()
        event = ProactiveEvent(event_id="e1", kind=CandidateKind.MANUAL, target=ProactiveTarget(SCOPE, FRIEND, FRIEND),
                               occurred_at=now.isoformat(), reason_code="manual",
                               payload={"natural_end_hold_until": hold, "relationship_tier": "romantic_interest"})
        decision = scheduler.evaluate(event, PollState(), now=now)
        self.assertEqual((decision.action, decision.reasons), (PollAction.DEFER, ("natural_end_hold",)))
        self.assertEqual(decision.next_at[:16], hold[:16])

    def test_summary_template(self):
        now = datetime(2026, 12, 6, 9, 0, tzinfo=SHANGHAI)
        self.assertEqual(natural_end.summary("goodnight", datetime(2026, 12, 5, 23, 40, tzinfo=SHANGHAI), now=now),
                         "昨晚 23:40 双方道了晚安")


class MigrationTest(unittest.TestCase):
    def test_backup_once_one_transaction_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory), role_id="shiroha", world_role_id="shiroha"))
            try:
                runtime.history.append(ConversationMessage(
                    message_id="m", scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND, role="user",
                    text="hi", occurred_at="2026-12-05T00:00:00Z"))
                self.assertFalse(ready(runtime.store))
                self.assertIsNone(runtime.history.closure(scope_id=SCOPE, conversation_id=FRIEND, entity_id=FRIEND))
                original = runtime.store.backup
                runtime.store.backup = lambda target: (_ for _ in ()).throw(OSError("disk full"))
                with self.assertRaises(MigrationError) as caught:
                    migrate(runtime.store, backup_dir=Path(directory) / "upgrade-backups")
                self.assertEqual(str(caught.exception), "backup_failed")
                self.assertFalse(ready(runtime.store))
                runtime.store.backup = original
                report = migrate(runtime.store, backup_dir=Path(directory) / "upgrade-backups")
                self.assertEqual((report["state"], report["backup"]), ("migrated", BACKUP_NAME))
                self.assertTrue((Path(directory) / "upgrade-backups" / BACKUP_NAME).exists())
                self.assertEqual(migrate(runtime.store)["state"], "done")
            finally:
                runtime.close()


if __name__ == "__main__":
    unittest.main()
