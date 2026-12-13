from __future__ import annotations

import tempfile
import unittest
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

from stella.memory import MemoryLayer, MemoryStore, RelationshipState
from stella.adapters.wechatpadpro import WeChatPadProAdapter, WeChatPadProAdapterError, WeChatPadProEndpoints, WeChatPadProSettings
from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.normalizer import normalize_inbound
from stella.proactive import (
    CandidateKind,
    Commitment,
    ConversationSnapshot,
    DayPlanEntry,
    PollConfig,
    PollState,
    ProactiveEvent,
    ProactiveEventBuilder,
    ProactiveTarget,
    ProactiveScheduler,
    ProactivePoller,
    ProactiveMessageGenerator,
    RoleWorld,
    RoleLifeEventSource,
    ShareEvent,
    detect_commitment_proposal,
    is_explicit_acceptance,
)
from stella.proactive.mood import MoodEngine
from stella.proactive.tiers import RelationshipTier, hysteretic_tier, resolve_tier
from stella.profile import ContactProfileService
from stella.runtime import StellaConfig, StellaRuntime
from stella.roles.shiroha.wechat_persona_prompt import WeChatVoiceState, expression_guidance


UTC = timezone.utc


class RuntimeContractsTest(unittest.TestCase):
    def test_document_transport_failure_retries_before_fallback(self) -> None:
        adapter = WeChatPadProAdapter(WeChatPadProSettings(base_url="http://127.0.0.1:18062", authcode="test", document_retry_backoff_seconds=0))
        attachment = MediaAttachment(kind=MediaKind.FILE, media_id="file-1", filename="sample.txt")
        with patch.object(adapter, "download_document", side_effect=[WeChatPadProAdapterError("provider_document_request_failed"), "document"] ) as download:
            self.assertEqual(adapter._download_document_with_retry(attachment, max_bytes=10), "document")
        self.assertEqual(download.call_count, 2)

    def test_document_deterministic_failure_does_not_retry(self) -> None:
        adapter = WeChatPadProAdapter(WeChatPadProSettings(base_url="http://127.0.0.1:18062", authcode="test", document_retry_backoff_seconds=0))
        attachment = MediaAttachment(kind=MediaKind.FILE, media_id="file-1", filename="sample.txt")
        with patch.object(adapter, "download_document", side_effect=WeChatPadProAdapterError("provider_document_context_missing")) as download:
            with self.assertRaisesRegex(WeChatPadProAdapterError, "context_missing"):
                adapter._download_document_with_retry(attachment, max_bytes=10)
        self.assertEqual(download.call_count, 1)

    def test_wechatpadpro_document_request_uses_snake_case_sections(self) -> None:
        class Response:
            headers = {"Content-Type": "application/octet-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"hello"

        adapter = WeChatPadProAdapter(WeChatPadProSettings(base_url="http://127.0.0.1:18062", authcode="test"))
        with patch("stella.adapters.wechatpadpro.urlopen", return_value=Response()) as open_url:
            data = adapter._download_document_chunks(
                {"app_id": "app", "user_name": "wxid-contact", "attach_id": "attach", "data_len": "5", "file_name": "sample.txt"},
                max_bytes=10,
            )
        self.assertEqual(data, b"hello")
        request = open_url.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["section"], {"start_pos": 0, "data_len": 5})
        self.assertNotIn("Section", payload)

    def test_file_context_matches_wechatpadpro_binary_download_contract(self) -> None:
        message = normalize_inbound(
            {
                "MsgId": "file-1",
                "MsgType": 49,
                "FromUserName": "wxid-contact",
                "Content": '<msg><appmsg><title>sample.txt</title><type>6</type><appattach><totallen>123</totallen><attachid>attach-1</attachid><fileext>txt</fileext></appattach></appmsg><fromusername>wxid-contact</fromusername></msg>',
            },
            scope_id="scope",
            entity_id="wxid-contact",
        )
        context = message.attachments[0].metadata["file_download_context"]
        self.assertEqual(context["user_name"], "wxid-contact")
        self.assertEqual(context["attach_id"], "attach-1")
        self.assertEqual(context["data_len"], "123")
        self.assertEqual(context["file_name"], "sample.txt")

    def test_file_context_reads_v2_nested_download_context(self) -> None:
        message = normalize_inbound(
            {
                "new_msg_id": "file-v2",
                "sender_id": "wxid-contact",
                "msg_type": 49,
                "file": {
                    "file_name": "sample.txt",
                    "mime_type": "text/plain",
                    "size": 123,
                    "download_context": {
                        "app_id": "app",
                        "attach_id": "attach-v2",
                        "data_len": 123,
                        "user_name": "wxid-contact",
                    },
                },
            },
            scope_id="scope",
            entity_id="wxid-contact",
        )
        attachment = message.attachments[0]
        context = attachment.metadata["file_download_context"]
        self.assertEqual(attachment.filename, "sample.txt")
        self.assertEqual(context["attach_id"], "attach-v2")
        self.assertEqual(context["data_len"], 123)
        self.assertEqual(context["user_name"], "wxid-contact")

    def test_service_logging_does_not_use_reserved_filename_record_field(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "stella" / "service.py").read_text(encoding="utf-8")
        self.assertNotIn('extra={"message_id": inbound.message_id, "filename":', source)
        self.assertIn('"document_filename": document_filename', source)

    def test_wechatpadpro_document_download_uses_binary_endpoint_by_default(self) -> None:
        self.assertEqual(WeChatPadProEndpoints().download_file_path, "/Tools/DownloadFileBinary")

    def test_wechatpadpro_document_rejection_preserves_provider_diagnostics(self) -> None:
        class Response:
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return json.dumps(
                    {
                        "Code": -8,
                        "Success": False,
                        "Message": "文件下载返回错误: ret=-2",
                        "CodeValue": "INTERNAL_ERROR",
                        "request_id": "request-1",
                    },
                    ensure_ascii=True,
                ).encode("utf-8")

        adapter = WeChatPadProAdapter(WeChatPadProSettings(base_url="http://127.0.0.1:18062", authcode="test"))
        with patch("stella.adapters.wechatpadpro.urlopen", return_value=Response()):
            with self.assertRaisesRegex(RuntimeError, r"provider_document_rejected code=-8 code_value=INTERNAL_ERROR request_id=request-1") as raised:
                adapter._download_document_chunks(
                    {"attach_id": "attach", "user_name": "wxid-contact", "data_len": "1"},
                    max_bytes=4_096,
                )
        self.assertIn(r"message=\u6587\u4ef6\u4e0b\u8f7d\u8fd4\u56de\u9519\u8bef", str(raised.exception))

    def test_wechatpadpro_normalizes_iso_and_unix_sync_timestamps(self) -> None:
        adapter = WeChatPadProAdapter(WeChatPadProSettings(base_url="http://127.0.0.1:18062", authcode="test"))
        base = {
            "new_msg_id": "msg-1",
            "sender_id": "wxid-contact",
            "conversation_id": "wxid-contact",
            "MsgType": 1,
            "Content": "hello",
        }
        seconds = adapter.normalize_sync_event({**base, "CreateTime": "1792382833"})
        self.assertEqual(len(seconds), 1)
        self.assertEqual(seconds[0].received_at, "2026-10-19T04:07:13Z")

        milliseconds = adapter.normalize_sync_event({**base, "new_msg_id": "msg-2", "CreateTime": "1792382833000"})
        self.assertEqual(milliseconds[0].received_at, "2026-10-19T04:07:13Z")

        iso = adapter.normalize_sync_event({**base, "new_msg_id": "msg-3", "CreateTime": "2026-10-19T12:07:13+08:00"})
        self.assertEqual(iso[0].received_at, "2026-10-19T04:07:13Z")

    def test_wechatpadpro_normalizes_nested_sync_envelope_with_unix_create_time(self) -> None:
        adapter = WeChatPadProAdapter(WeChatPadProSettings(base_url="http://127.0.0.1:18062", authcode="test"))
        payload = {
            "Code": 0,
            "Data": {
                "data": {
                    "messages": [{
                        "new_msg_id": "msg-nested",
                        "sender_id": "wxid-contact",
                        "conversation_id": "wxid-contact",
                        "MsgType": 1,
                        "Content": "hello",
                        "CreateTime": 1792382833,
                    }]
                }
            },
        }
        normalized = adapter.normalize_sync_event(payload)
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0].received_at, "2026-10-19T04:07:13Z")

    def test_acceptance_cross_process_output_is_utf8_safe(self) -> None:
        package_root = Path(__file__).resolve().parents[1]
        for child_encoding in (None, "utf-8"):
            with self.subTest(child_encoding=child_encoding or "default"):
                environment = dict(os.environ)
                if child_encoding is None:
                    environment.pop("PYTHONIOENCODING", None)
                else:
                    environment["PYTHONIOENCODING"] = child_encoding
                completed = subprocess.run(
                    [sys.executable, "-m", "stella.acceptance"],
                    cwd=package_root,
                    env=environment,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=60,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertTrue(json.loads(completed.stdout)["passed"])

    def test_memory_emotion_and_profile_are_entity_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                a = runtime.pipeline.remember_fact("甲喜欢海边钓鱼", scope_id="scope", entity_ids=("a",), subject="user", predicate="likes", object_value="海边钓鱼")
                runtime.pipeline.remember_fact("乙喜欢看电影", scope_id="scope", entity_ids=("b",), subject="user", predicate="likes", object_value="看电影")
                result = runtime.retriever.search("喜欢", scope_id="scope", entity_ids=("a",), role_id=None)
                self.assertEqual([item.record.memory_id for item in result.items], [a.memory_id])
                runtime.emotion.reduce(
                    runtime.appraisal.evaluate("event-a", "真开心", content_kinds=("text",)),
                    scope_id="scope", role_id=runtime.config.role_id, subject_entity_id="a",
                )
                self.assertNotEqual(runtime.emotion.load(scope_id="scope", role_id=runtime.config.role_id, subject_entity_id="a"), runtime.emotion.load(scope_id="scope", role_id=runtime.config.role_id, subject_entity_id="b"))
                profile_a = runtime.get_contact_profile(scope_id="scope", entity_id="a")
                profile_b = runtime.get_contact_profile(scope_id="scope", entity_id="b")
                self.assertIn("海边钓鱼", str(profile_a.to_dict()))
                self.assertNotIn("看电影", str(profile_a.to_dict()))
                self.assertIn("看电影", str(profile_b.to_dict()))
            finally:
                runtime.close()

    def test_world_anchor_plan_is_idempotent_and_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "state.sqlite3").open()
            try:
                world = RoleWorld.load("shiroha", store=store)
                first = world.plan_day("2026-10-15")
                second = world.plan_day("2026-10-15")
                self.assertEqual(first, second)
                self.assertEqual(store.get_world_day_plan(world_id=world.world_id, day_key="2026-10-15", role_id=world.role_id)["seed"], first.seed)
                self.assertEqual(world.plan_day("2026-10-15").day_kind, "event_day")
            finally:
                store.close()

    def test_world_day_key_changes_at_configured_local_boundary(self) -> None:
        world = RoleWorld.load("shiroha")
        before = datetime.fromisoformat("2026-10-14T22:59:00+00:00")
        after = datetime.fromisoformat("2026-10-14T23:00:00+00:00")
        self.assertEqual(world.day_key_of(before), "2026-10-14")
        self.assertEqual(world.day_key_of(after), "2026-10-15")
        self.assertEqual(world.state_at(before).day_key, "2026-10-14")
        self.assertEqual(world.state_at(after).day_key, "2026-10-15")

    def test_world_day_kind_metadata_uses_author_labels_for_the_selected_plan(self) -> None:
        world = RoleWorld.load("shiroha")
        base = world.plan_day("2026-10-15", persist=False)
        expected = {
            "weekday": (["early", "forenoon", "noon", "afternoon"], "在学校"),
            "exam": (["early", "forenoon", "noon", "afternoon"], "在学校"),
            "afterglow": (["early", "forenoon", "noon", "afternoon"], "在学校"),
            "event_prep": (["early", "forenoon", "noon"], "在学校准备文化祭"),
            "holiday": ([], None),
            "weekend": ([], None),
            "event_day": ([], None),
        }
        for day_kind, (slots, label) in expected.items():
            metadata = world.day_kind_metadata(replace(base, day_kind=day_kind))
            self.assertEqual(metadata, {"restricted_slots": slots, "restricted_label": label})
        world._day_kinds["weekday"]["restricted_slots"] = "early"
        with self.assertRaisesRegex(ValueError, "invalid_world_restricted_slots"):
            world.day_kind_metadata(replace(base, day_kind="weekday"))

    def test_role_mood_inputs_use_base_plan_without_contact_commitments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(
                data_dir=Path(directory), role_id="shiroha", world_role_id="shiroha",
            ))
            try:
                day_key = "2026-10-11"
                proposal = detect_commitment_proposal(
                    "明天一起去港口吧", source_event_id="base-plan-mood",
                    role_id="shiroha", subject_entity_id="owner",
                    now=datetime.fromisoformat("2026-10-10T12:00:00+00:00"),
                )
                runtime.propose_commitment(proposal, scope_id="scope-a", subject_entity_id="owner")
                runtime.transition_commitment(
                    proposal.commitment_id, "accepted", scope_id="scope-a", subject_entity_id="owner",
                )
                contact_plan = runtime.plan_world_day(
                    scope_id="scope-a", subject_entity_id="owner", day_key=day_key,
                )
                self.assertTrue(any(item.source == "commitment" for item in contact_plan.entries))
                seen_plans = []
                original = runtime.life_event_source.matured_events

                def capture(*, now, plan=None):
                    seen_plans.append(plan)
                    return original(now=now, plan=plan)

                runtime.life_event_source.matured_events = capture
                runtime.role_mood_inputs(
                    now=datetime.fromisoformat("2026-10-11T12:00:00+00:00"), day_key=day_key,
                )
                self.assertEqual(len(seen_plans), 1)
                self.assertFalse(any(item.source == "commitment" for item in seen_plans[0].entries))
            finally:
                runtime.close()

    def test_proactive_mood_keeps_contact_commitments_out_of_role_global_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(
                data_dir=Path(directory), role_id="shiroha", world_role_id="shiroha",
            ))
            try:
                day_key = "2026-10-11"
                proposal = detect_commitment_proposal(
                    "明天一起去港口吧", source_event_id="consumer-base-plan",
                    role_id="shiroha", subject_entity_id="owner",
                    now=datetime.fromisoformat("2026-10-10T12:00:00+00:00"),
                )
                runtime.propose_commitment(proposal, scope_id="scope-a", subject_entity_id="owner")
                runtime.transition_commitment(
                    proposal.commitment_id, "accepted", scope_id="scope-a", subject_entity_id="owner",
                )
                current = datetime.fromisoformat("2026-10-11T15:00:00+00:00")
                contact_plan = runtime.plan_world_day(
                    scope_id="scope-a", subject_entity_id="owner", day_key=day_key,
                )
                self.assertTrue(any(item.source == "commitment" for item in contact_plan.entries))
                contact_events = runtime.life_event_source.matured_events(now=current, plan=contact_plan)
                self.assertTrue(any(item.entry_id.startswith("commitment:") for item in contact_events))

                expected = runtime.role_mood_inputs(now=current, day_key=day_key)
                captured = []
                snapshot = runtime.mood.snapshot

                def capture_snapshot(**kwargs):
                    captured.append((kwargs.get("material"), kwargs.get("world_events", ())))
                    return snapshot(**kwargs)

                runtime.mood.snapshot = capture_snapshot
                targets = (ProactiveTarget("scope-a", "owner", "owner"),)
                proactive = runtime.proactive_snapshots(targets=targets, now=current)
                self.assertTrue(proactive)
                self.assertEqual(captured[-1], expected)

            finally:
                runtime.close()

    def test_inbound_claims_new_base_evidence_without_contact_commitments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with StellaRuntime(StellaConfig(data_dir=Path(directory), role_id="shiroha",
                    world_role_id="shiroha")) as runtime:
                day = "2026-10-11"
                base = runtime.world.plan_day(day, persist=False)
                entry = DayPlanEntry(f"{day}:new-evening", "evening-walk", "home", "evening",
                    "傍晚散步", 0.6, "stranger", 0.12, "confirmed", "activity")
                runtime.world._cache[day] = replace(base, entries=(entry,))
                proposal = detect_commitment_proposal("明天一起去港口吧", source_event_id="inbound-commitment",
                    role_id="shiroha", subject_entity_id="owner",
                    now=datetime.fromisoformat("2026-10-10T12:00:00+00:00"))
                runtime.propose_commitment(proposal, scope_id="scope-a", subject_entity_id="owner")
                runtime.transition_commitment(proposal.commitment_id, "accepted", scope_id="scope-a", subject_entity_id="owner")
                current = datetime.fromisoformat("2026-10-11T15:00:00+00:00")
                self.assertEqual(runtime.role_mood_inputs(now=datetime.fromisoformat("2026-10-11T07:01:00+08:00"))[1], ())
                contact_plan = runtime.plan_world_day(scope_id="scope-a", subject_entity_id="owner", day_key=day)
                contact_events = runtime.life_event_source.matured_events(now=current, plan=contact_plan)
                self.assertTrue(any(event.entry_id.startswith("commitment:") for event in contact_events))
                material, events = runtime.role_mood_inputs(now=current)
                self.assertEqual(len(events), 1)
                self.assertFalse(runtime.store.has_mood_event_claim(role_id="shiroha", kind="world", event_id=events[0][0], day_key=day))
                runtime.handle_inbound(NormalizedInbound(message_id="fresh-inbound", scope_id="scope-a",
                    entity_id="owner", text="今天怎么样？", received_at=current.isoformat()))
                persisted = runtime.store.get_role_mood_daily(role_id="shiroha", day_key=day)
                self.assertAlmostEqual(persisted["components"]["world_event_delta"], 0.12)
                self.assertAlmostEqual(persisted["components"]["material"], material * 0.05)
                self.assertTrue(runtime.store.has_mood_event_claim(role_id="shiroha", kind="world", event_id=events[0][0], day_key=day))
                for event in contact_events:
                    if event.entry_id.startswith("commitment:"):
                        self.assertFalse(runtime.store.has_mood_event_claim(role_id="shiroha", kind="world", event_id=event.event_id, day_key=day))

    def test_logical_day_life_events_keep_early_and_late_occurrence_dates(self) -> None:
        world = RoleWorld.load("shiroha")
        base = world.plan_day("2026-10-14")
        early = DayPlanEntry("early-id", "early-activity", "home", "early", "early material",
                             0.5, "stranger", 0.0, "confirmed", "activity")
        late = DayPlanEntry("late-id", "late-activity", "home", "late", "late material",
                            0.5, "stranger", 0.0, "confirmed", "activity")
        plan = replace(base, entries=(early, late))
        now = datetime.fromisoformat("2026-10-14T22:00:00+00:00")
        events = RoleLifeEventSource(world).matured_events(now=now, plan=plan)
        by_title = {event.title: event for event in events}
        self.assertEqual(set(by_title), {"early-activity", "late-activity"})
        self.assertTrue(by_title["early-activity"].occurred_at.startswith("2026-10-15T05:30"))
        self.assertTrue(by_title["late-activity"].occurred_at.startswith("2026-10-15T00:00"))
        self.assertEqual(by_title["early-activity"].entry_id, "early-id")
        self.assertEqual(by_title["late-activity"].entry_id, "late-id")
        before_early = RoleLifeEventSource(world).matured_events(
            now=datetime.fromisoformat("2026-10-14T20:00:00+00:00"), plan=plan,
        )
        early_matured = next(event for event in before_early if event.title == "early-activity")
        self.assertEqual(early_matured.occurred_at, "2026-10-14T07:00:00+08:00")
        self.assertEqual(early_matured.event_id, by_title["early-activity"].event_id)
        self.assertNotIn("early-activity", {event.title for event in RoleLifeEventSource(world).discover(
            ProactiveTarget("scope", "owner"), now=datetime.fromisoformat("2026-10-14T20:00:00+00:00"), plan=plan)})

    def test_life_events_reject_a_plan_from_the_previous_logical_day(self) -> None:
        world = RoleWorld.load("shiroha")
        now = datetime.fromisoformat("2026-10-14T23:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "world_plan_logical_day_mismatch"):
            RoleLifeEventSource(world).matured_events(
                now=now, plan=world.plan_day("2026-10-14"),
            )

    def test_world_context_reaches_proactive_generator_prompt(self) -> None:
        class Provider:
            def __init__(self):
                self.requests = []

            def complete(self, request):
                self.requests.append(request)
                return "刚在厨房把晚饭做好了。"

            def capability_status(self):
                return {}

        provider = Provider()
        generator = ProactiveMessageGenerator(provider, model="fake")
        event = ProactiveEvent(
            "world-context-test", ProactiveTarget("scope", "contact"), CandidateKind.SHARE_EVENT,
            "2026-10-15T12:00:00Z", "share_event", hint="schedule share",
            payload={"world_context": {
                "day_key": "2026-10-15", "slot": "evening", "activity_id": "cook",
                "material": "cooked dinner", "place_name": "厨房", "weather": "clear",
                "secret": "must not be sent",
            }},
        )
        generator.generate(event, now=datetime(2026, 10, 15, 12, tzinfo=UTC))
        prompt = provider.requests[0].messages[1]["content"]
        self.assertIn("slot=evening", prompt)
        self.assertIn("place_name=厨房", prompt)
        self.assertIn("weather=clear", prompt)
        self.assertNotIn("secret", prompt)

    def test_inbound_and_proactive_share_the_same_world_context(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(
                data_dir=Path(directory), role_id="shiroha", world_role_id="shiroha",
            ))
            try:
                inbound = NormalizedInbound(
                    message_id="world-context-inbound", scope_id="scope-a", entity_id="contact-a",
                    text="在做什么？", received_at="2026-10-15T12:00:00Z",
                )
                context = runtime.contexts.assemble(
                    role_id="shiroha", scope_id="scope-a", subject_entity_id="contact-a",
                    query=inbound.text, conversation_id="contact-a",
                )
                request = runtime.build_generation_request(inbound, context, model="fake")
                prompt = request.messages[0]["content"]
                now = datetime.fromisoformat(inbound.received_at.replace("Z", "+00:00"))
                snapshots = runtime.proactive_snapshots(
                    targets=(ProactiveTarget("scope-a", "contact-a", "contact-a"),), now=now,
                )
                world_context = runtime.world_state_context(
                    scope_id="scope-a", subject_entity_id="contact-a", now=now,
                )
                self.assertEqual(snapshots[0].world_context, world_context)
                self.assertIn(f"slot={world_context['slot']}", prompt)
                self.assertIn(f"weather={world_context['weather']}", prompt)
                self.assertIn(f"day_key={world_context['day_key']}", prompt)
                if world_context["activity_id"]:
                    self.assertIn(f"activity_id={world_context['activity_id']}", prompt)
                event_snapshot = replace(snapshots[0], manual_hint="synthetic context carrier")
                proactive_events = ProactiveEventBuilder(PollConfig()).build(
                    event_snapshot, now=now,
                )
                self.assertTrue(proactive_events)
                self.assertTrue(all(event.payload["world_context"] == world_context
                                    for event in proactive_events))
            finally:
                runtime.close()

    def test_world_uses_timezone_for_life_events_and_applies_exclusivity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "state.sqlite3").open()
            try:
                world = RoleWorld.load("shiroha", store=store)
                from stella.proactive.life_events import RoleLifeEventSource

                source = RoleLifeEventSource(world)
                target = ProactiveTarget("scope", "u", "u", "private")
                first = source.discover(target, now=datetime(2026, 10, 15, 4, tzinfo=UTC))
                # 04:00 and 05:00 UTC are 12:00 and 13:00 in Shanghai: the same noon slot.
                second = source.discover(target, now=datetime(2026, 10, 15, 5, tzinfo=UTC))
                self.assertEqual(tuple(item.event_id for item in first), tuple(item.event_id for item in second))
                self.assertTrue(all("+08:00" in item.occurred_at for item in first))
                self.assertEqual(len({(item.place, item.slot) for item in world.plan_day("2026-10-15").entries}), len(world.plan_day("2026-10-15").entries))
            finally:
                store.close()

    def test_world_loads_mates_and_returns_day_encounters(self) -> None:
        world = RoleWorld.load("shiroha")
        self.assertGreaterEqual(len(world.mates.get("mates", ())), 10)
        port_ids = {item.mate_id for item in world.encounter_candidates(
            ["port"], when=datetime(2026, 10, 15, 12, tzinfo=UTC)
        )}
        self.assertTrue({"kamome", "nomiki", "ryoichi", "shizuku"}.issubset(port_ids))
        self.assertNotIn("ao_blue", port_ids)

        plan = world.plan_day("2026-10-15")
        school_ids = {item.mate_id for item in plan.encounters if item.place == "high_school"}
        self.assertTrue({"ao", "tsumugi", "nomiki", "ryoichi", "tenzen"}.issubset(school_ids))
        state = world.state_at(datetime(2026, 10, 15, 12, tzinfo=UTC))
        self.assertEqual(state.encounters, plan.encounters)

    def test_world_weather_physics_and_weather_events_are_consumed(self) -> None:
        world = RoleWorld.load("shiroha")
        world._weighted_weather = lambda season, rng: "rain"
        rainy = world.plan_day("2026-04-20")
        blocked_ids = {"fish_empty", "fish_one", "port_watch_boats", "sea_evening", "sea_still_cold", "sea_gets_cold"}
        self.assertTrue(blocked_ids.isdisjoint({item.activity_id for item in rainy.entries}))
        self.assertFalse(world._physics_allows("海水结冰", "winter"))
        self.assertTrue(world._physics_allows("港口积水结一层薄冰", "winter"))
        self.assertIn("海水不会结冰。隆冬也一样，海面永远是流动的。", world.physics_facts(season="winter"))

        storm_world = RoleWorld.load("shiroha")
        storm_world._weighted_weather = lambda season, rng: "storm"
        storm = storm_world.plan_day("2026-09-24")
        self.assertTrue(any(item.source == "weather_event" for item in storm.entries))

    def test_world_applies_season_festival_weights_and_followup_hints(self) -> None:
        world = RoleWorld.load("shiroha")
        fish = {"weight": 1.0, "tags": ["fish"]}
        self.assertAlmostEqual(world._effective_weight(fish, date(2026, 7, 20), "summer", "weekday"), 1.3)
        self.assertAlmostEqual(world._effective_weight(fish, date(2026, 4, 20), "spring", "weekday"), 1.0)
        home = {"weight": 1.0, "tags": ["home"]}
        self.assertAlmostEqual(world._effective_weight(home, date(2026, 12, 31), "winter", "weekday"), 1.8)
        self.assertAlmostEqual(world._effective_weight(home, date(2026, 12, 20), "winter", "weekday"), 1.0)

        plan = world.plan_day("2026-01-04")
        self.assertIn("fish_empty", plan.unfinished)
        self.assertTrue(world.followup_hints("2026-01-04"))

    def test_mood_uses_relationship_tier_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                stranger = runtime.mood.snapshot(
                    scope_id="scope", subject_entity_id="stranger", day_key="2026-10-10",
                    relationship=None, relationship_tier=RelationshipTier.STRANGER,
                )
                close = runtime.mood.snapshot(
                    scope_id="scope", subject_entity_id="close", day_key="2026-10-10",
                    relationship=None, relationship_tier=RelationshipTier.CLOSE,
                )
                self.assertEqual(stranger.components["mu_tier_baseline"], 0.0)
                self.assertEqual(close.components["mu_tier_baseline"], 0.1)
                self.assertGreater(close.mood, stranger.mood)
            finally:
                runtime.close()

    def test_scheduler_accepts_established_followup_silence_and_manual_carriers(self) -> None:
        target = ProactiveTarget("scope", "user", "user")
        config = PollConfig(cooldown_seconds=0, silence_after_seconds=0, quiet_start_minute=0, quiet_end_minute=0)
        snapshot = ConversationSnapshot(
            target=target,
            last_inbound_at="2026-10-14T00:00:00Z",
            last_inbound_text="上次那件事",
            followup_hint="还会再去看看",
            manual_hint="运营注入测试",
            relationship_tier="acquaintance",
            quota=3,
            hard_cap=3,
        )
        events = ProactiveEventBuilder(config).build(snapshot, now=datetime(2026, 10, 15, 12, tzinfo=UTC))
        kinds = {event.kind for event in events}
        self.assertTrue({CandidateKind.SILENCE, CandidateKind.FOLLOWUP, CandidateKind.MANUAL}.issubset(kinds))
        scheduler = ProactiveScheduler(config)
        for event in events:
            if event.kind in {CandidateKind.SILENCE, CandidateKind.FOLLOWUP, CandidateKind.MANUAL}:
                self.assertEqual(scheduler.evaluate(event, PollState(), now=datetime(2026, 10, 15, 12, tzinfo=UTC)).action.value, "allow")

    def test_cross_year_festival_window_has_pre_during_post_phases(self) -> None:
        world = RoleWorld.load("shiroha")
        labels = {
            day: dict(world.plan_day(day).festivals).get("new_year")
            for day in ("2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03")
        }
        self.assertEqual(labels["2026-12-29"], "pre")
        self.assertEqual(labels["2026-12-30"], "during")
        self.assertEqual(labels["2027-01-01"], "during")
        self.assertEqual(labels["2027-01-02"], "post")
        self.assertIsNone(labels["2027-01-03"])

    def test_primary_user_identity_does_not_promote_relationship_tier(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                runtime._primary_user_ids = ("u",)
                self.assertEqual(runtime.resolve_relationship_tier(scope_id="scope", subject_entity_id="u", relationship=None), RelationshipTier.STRANGER)
            finally:
                runtime.close()

    def test_mood_uses_previous_day_not_same_day_as_carryover(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                first = runtime.mood.snapshot(scope_id="scope", subject_entity_id="u", day_key="2026-10-10", relationship=None)
                runtime.mood.persist(scope_id="scope", subject_entity_id="u", snapshot=first)
                next_day = runtime.mood.snapshot(scope_id="scope", subject_entity_id="u", day_key="2026-10-11", relationship=None)
                self.assertAlmostEqual(next_day.components["rho_carryover"], first.mood * 0.30, places=6)
            finally:
                runtime.close()

    def test_broken_commitment_reduces_mood_and_at_risk_is_audited(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                proposal = detect_commitment_proposal("明天一起去港口吧", source_event_id="m2", role_id="stella", subject_entity_id="u", now=datetime(2026, 10, 10, 12, tzinfo=UTC))
                self.assertIsNotNone(proposal)
                saved = runtime.propose_commitment(proposal, scope_id="scope", subject_entity_id="u")
                runtime.transition_commitment(saved.commitment_id, "accepted", scope_id="scope", subject_entity_id="u")
                plan = runtime.plan_world_day(scope_id="scope", subject_entity_id="u", day_key="2026-10-11")
                self.assertTrue(any(item.source == "commitment" for item in plan.entries))
                runtime.transition_commitment(saved.commitment_id, "broken", scope_id="scope", subject_entity_id="u")
                mood = runtime.mood.snapshot(scope_id="scope", subject_entity_id="u", day_key="2026-10-11", relationship=None)
                self.assertEqual(mood.components["commitment_broken"], -0.20)
            finally:
                runtime.close()

    def test_commitment_requires_explicit_acceptance_and_overrides_day(self) -> None:
        proposal = detect_commitment_proposal("明天一起去港口吧", source_event_id="m1", role_id="stella", subject_entity_id="u", now=datetime(2026, 10, 10, 12, tzinfo=UTC))
        self.assertIsNotNone(proposal)
        self.assertFalse(is_explicit_acceptance("改天吧"))
        self.assertTrue(is_explicit_acceptance("好，那就明天去"))
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                saved = runtime.propose_commitment(proposal, scope_id="scope", subject_entity_id="u")
                self.assertEqual(saved.status, "proposed")
                self.assertEqual(saved.place, "port")
                self.assertTrue(all(item.source != "commitment" for item in runtime.plan_world_day(scope_id="scope", subject_entity_id="u", day_key="2026-10-11").entries))
                runtime.transition_commitment(saved.commitment_id, "accepted", scope_id="scope", subject_entity_id="u")
                self.assertTrue(any(item.source == "commitment" for item in runtime.plan_world_day(scope_id="scope", subject_entity_id="u", day_key="2026-10-11").entries))
                invalid = replace(proposal, commitment_id="invalid-place", place="不存在的地点")
                with self.assertRaisesRegex(ValueError, "unknown_world_place"):
                    runtime.propose_commitment(invalid, scope_id="scope", subject_entity_id="u")
            finally:
                runtime.close()

    def test_scheduler_applies_quota_and_hard_cap(self) -> None:
        config = PollConfig(cooldown_seconds=0, silence_after_seconds=0)
        scheduler = ProactiveScheduler(config)
        target = ProactiveTarget("scope", "user", "user")
        now = datetime(2026, 10, 15, 12, tzinfo=UTC)
        event = ProactiveEvent("event", target, CandidateKind.MEMORY, "2026-10-15T12:00:00Z", "memory", payload={"relationship_tier": "close", "day_key": "2026-10-15", "quota": 1, "hard_cap": 2, "sent_today": 1, "over_quota_today": 0}, dedupe_key="memory:user")
        decision = scheduler.evaluate(event, PollState(), now=now)
        self.assertEqual(decision.reasons, ("daily_quota_exhausted",))
        event = ProactiveEvent("event2", target, CandidateKind.SHARE_EVENT, "2026-10-15T12:00:00Z", "share", payload={"day_key": "2026-10-15", "quota": 1, "hard_cap": 2, "sent_today": 1, "share_value": 0.9}, dedupe_key="share:user")
        self.assertEqual(scheduler.evaluate(event, PollState(), now=now).action.value, "allow")
        event = ProactiveEvent("event3", target, CandidateKind.SHARE_EVENT, "2026-10-15T12:00:00Z", "share", payload={"day_key": "2026-10-15", "quota": 1, "hard_cap": 1, "sent_today": 1}, dedupe_key="share:user:3")
        self.assertEqual(scheduler.evaluate(event, PollState(), now=now).reasons, ("daily_hard_cap",))

    def test_delivered_event_stays_consumed_after_inbound(self) -> None:
        target = ProactiveTarget("scope", "user", "user")
        event = ProactiveEvent("event", target, CandidateKind.SHARE_EVENT, "2026-10-15T12:00:00Z", "share", payload={"relationship_tier": "close", "share_value": 0.5}, dedupe_key="share:user:same")
        state = PollState().with_delivery(event, datetime(2026, 10, 15, 12, tzinfo=UTC)).with_inbound(datetime(2026, 10, 15, 12, 1, tzinfo=UTC))
        decision = ProactiveScheduler(PollConfig(cooldown_seconds=0, silence_after_seconds=0)).evaluate(event, state, now=datetime(2026, 10, 15, 12, 2, tzinfo=UTC))
        self.assertEqual(decision.reasons, ("duplicate_event",))

    def test_tier_policy_does_not_promote_unrelated_contact(self) -> None:
        relationship = RelationshipState("stella", "a", trust=0.8, affection=0.8, attachment=0.8)
        self.assertEqual(resolve_tier(relationship), RelationshipTier.CLOSE)
        self.assertEqual(resolve_tier(None), RelationshipTier.STRANGER)

    def test_tier_downgrade_requires_three_observed_sessions(self) -> None:
        current = RelationshipTier.CLOSE
        pending = None
        count = 0
        ever_close = True
        for _ in range(2):
            current, pending, count, ever_close, _ = hysteretic_tier(current, RelationshipTier.STRANGER, closeness_score=0.0, pending_tier=pending, pending_count=count, ever_close=ever_close, observe_session=True)
            self.assertEqual(current, RelationshipTier.CLOSE)
        current, pending, count, ever_close, _ = hysteretic_tier(current, RelationshipTier.STRANGER, closeness_score=0.0, pending_tier=pending, pending_count=count, ever_close=ever_close, observe_session=True)
        self.assertEqual(current, RelationshipTier.ACQUAINTANCE)

    def test_deferred_candidate_is_cleared_and_audited_when_it_expires(self) -> None:
        target = ProactiveTarget("scope", "user", "user")
        config = PollConfig(cooldown_seconds=0, silence_after_seconds=0, quiet_start_minute=0, quiet_end_minute=0)
        event = ProactiveEvent(
            "event", target, CandidateKind.SHARE_EVENT, "2026-10-15T12:00:00Z", "share",
            payload={"relationship_tier": "close", "share_value": 0.5},
            dedupe_key="share:user:expires",
            expires_at="2026-10-15T12:01:00Z",
        )

        class SourceGenerator:
            def __init__(self):
                self.calls = 0

            def generate(self, event, *, now, context=""):
                self.calls += 1
                return type("Reply", (), {"text": "测试"})()

        class Channel:
            def send_text(self, scope_id, entity_id, text):
                return "sent"

            def send_sticker(self, scope_id, entity_id, sticker):
                return "sticker"

        diagnostics = []
        poller = ProactivePoller(config, generator=SourceGenerator(), channel=Channel(), diagnostic_sink=lambda *args: diagnostics.append(args))
        poller.states.put(target, PollState().with_defer(event, "2026-10-15T12:01:00Z"))
        snapshot = ConversationSnapshot(target=target, share_events=())
        outcomes = poller.run_once((snapshot,), now=datetime(2026, 10, 15, 12, 2, tzinfo=UTC))
        self.assertEqual(outcomes, ())
        self.assertEqual(poller.states.get(target).deferred_event_key, "")
        self.assertTrue(any(item[0] == "proactive_deferred_candidate_cleared" for item in diagnostics))

    def test_poller_skips_suppressed_candidate_and_sends_next_candidate(self) -> None:
        target = ProactiveTarget("scope", "user", "user")
        config = PollConfig(cooldown_seconds=0, silence_after_seconds=0, quiet_start_minute=0, quiet_end_minute=0)
        snapshot = ConversationSnapshot(
            target=target,
            relationship_tier="close",
            quota=1,
            hard_cap=2,
            share_events=(
                ShareEvent("不可重复", "已经发送过", source="test", event_id="blocked", tier_floor="acquaintance"),
            ),
            memory_hint="有一条可用记忆",
        )

        class Generator:
            def generate(self, event, *, now, context=""):
                return type("Reply", (), {"text": "记忆回复", "sticker_slug": None, "sticker_query": None})()

        class Channel:
            sent = []

            def send_text(self, scope_id, entity_id, text):
                self.sent.append(text)
                return "sent"

            def send_sticker(self, scope_id, entity_id, sticker):
                return "sticker"

        channel = Channel()
        poller = ProactivePoller(config, generator=Generator(), channel=channel)
        poller.states.put(target, PollState(delivered_event_keys=("share:user:blocked",)))
        outcomes = poller.run_once((snapshot,), now=datetime(2026, 10, 15, 12, tzinfo=UTC))
        self.assertEqual(tuple(item.action for item in outcomes), ("suppress", "sent"))
        self.assertEqual(channel.sent, ["记忆回复"])

    def test_legacy_emotion_schema_is_migrated_to_entity_scope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE emotion_states (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, state_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id))")
            connection.execute(
                "INSERT INTO emotion_states VALUES(?,?,?,?)",
                ("scope", "stella", json.dumps({"joy": 0.7, "updated_at": "2026-10-15T12:00:00Z", "version": 1}), "2026-10-15T12:00:00Z"),
            )
            connection.commit()
            connection.close()
            store = MemoryStore(path).open()
            try:
                migrated = store.get_emotion(scope_id="scope", role_id="stella", subject_entity_id="__legacy_global__")
                self.assertEqual(migrated["joy"], 0.7)
                columns = {row[1] for row in store._ensure_open().execute("PRAGMA table_info(emotion_states)").fetchall()}
                self.assertIn("subject_entity_id", columns)
                self.assertTrue(any(row["action"] == "emotion_schema_migrated" for row in store.list_audit(limit=20)))
            finally:
                store.close()

    def test_interrupted_legacy_emotion_migration_preserves_both_old_copies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "interrupted.sqlite3"
            connection = sqlite3.connect(path)
            schema = "(scope_id TEXT NOT NULL, role_id TEXT NOT NULL, state_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id))"
            connection.execute(f"CREATE TABLE emotion_states {schema}")
            connection.execute(f"CREATE TABLE emotion_states_legacy_v1 {schema}")
            row = ("scope", "stella", json.dumps({"joy": 0.4, "updated_at": "2026-10-15T12:00:00Z", "version": 1}), "2026-10-15T12:00:00Z")
            connection.execute("INSERT INTO emotion_states VALUES(?,?,?,?)", row)
            connection.execute("INSERT INTO emotion_states_legacy_v1 VALUES(?,?,?,?)", ("scope", "stella", json.dumps({"joy": 0.6, "updated_at": "2026-10-15T12:00:00Z", "version": 1}), "2026-10-15T12:00:00Z"))
            connection.commit()
            connection.close()
            store = MemoryStore(path).open()
            try:
                migrated = store.get_emotion(scope_id="scope", role_id="stella", subject_entity_id="__legacy_global__")
                self.assertIn(migrated["joy"], {0.4, 0.6})
                self.assertTrue(store._ensure_open().execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='emotion_states_legacy_v1_recovery'").fetchone())
            finally:
                store.close()

    def test_interrupted_migration_with_new_table_recovers_legacy_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "new_table_before_copy.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE emotion_states (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, subject_entity_id TEXT NOT NULL, state_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id, subject_entity_id))")
            connection.execute("CREATE TABLE emotion_states_legacy_v1 (scope_id TEXT NOT NULL, role_id TEXT NOT NULL, state_json TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope_id, role_id))")
            connection.execute("INSERT INTO emotion_states_legacy_v1 VALUES(?,?,?,?)", ("scope", "stella", json.dumps({"joy": 0.8, "updated_at": "2026-10-15T12:00:00Z", "version": 1}), "2026-10-15T12:00:00Z"))
            connection.commit()
            connection.close()
            store = MemoryStore(path).open()
            try:
                migrated = store.get_emotion(scope_id="scope", role_id="stella", subject_entity_id="__legacy_global__")
                self.assertEqual(migrated["joy"], 0.8)
            finally:
                store.close()

    def test_tension_modulation_reaches_voice_guidance(self) -> None:
        guidance = expression_guidance(WeChatVoiceState(relationship_band="close", tension="tense"))
        self.assertIn("还在别扭", guidance)


if __name__ == "__main__":
    unittest.main()
