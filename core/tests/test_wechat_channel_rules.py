"""K4 Core rules: explicit bridge settings, group mention gate, allowlists, events."""
from __future__ import annotations

import asyncio
import logging
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from stella.adapters.wechatauto_runtime import WeChatAutoSettings
from stella.media import NormalizedInbound
from stella.outbound import OutboundPart
from stella.proactive import ProactiveTarget
from stella.service import StellaService, StellaServiceConfig


def _inbound(text: str, *, kind: str = "group", conversation: str = "room@chatroom", message_id: str = "m1") -> NormalizedInbound:
    return NormalizedInbound(
        message_id=message_id,
        scope_id=f"wechatauto-{kind}",
        entity_id=conversation if kind == "group" else "wxid_friend",
        text=text,
        received_at="2026-11-15T12:00:00Z",
        sender_id="wxid_friend",
        conversation_kind=kind,
        metadata={"conversation_id": conversation},
    )


def _bare_service(config: StellaServiceConfig, events: list) -> StellaService:
    service = object.__new__(StellaService)
    service.config = config
    service.event_sink = lambda name, data: events.append((name, data))
    service.runtime = SimpleNamespace(config=SimpleNamespace(role_id="shiroha"))
    service.logger = logging.getLogger("test.stella.k4")
    return service


class ExplicitSettingsTest(unittest.TestCase):
    def test_environment_has_no_built_in_account_root_or_version(self) -> None:
        with patch.dict(os.environ, {"STELLA_WECHATAUTO_SESSIONS": "wxid_a"}, clear=True):
            settings = WeChatAutoSettings.from_environment()
        self.assertEqual(settings.account, "")
        self.assertIsNone(settings.source_root)
        self.assertEqual(settings.client_version, "")
        self.assertEqual(settings.scope_prefix, "wechatauto")

    def test_explicit_settings_validate_sessions_and_interval(self) -> None:
        with self.assertRaises(ValueError):
            WeChatAutoSettings(sessions=())
        with self.assertRaises(ValueError):
            WeChatAutoSettings(sessions=("wxid_a",), interval_seconds=60)
        settings = WeChatAutoSettings(sessions=("custom_id",), sessions_are_ids=True, state_dir=Path("x"))
        self.assertTrue(settings.sessions_are_ids)

    def test_explicit_ids_skip_display_name_resolution(self) -> None:
        from stella.adapters.wechatauto_runtime import _resolve_sessions

        db = SimpleNamespace(group_name_to_id=lambda name: (_ for _ in ()).throw(AssertionError("resolved by name")))
        self.assertEqual(_resolve_sessions(db, ("custom_id",), already_ids=True), ("custom_id",))


class GroupMentionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = StellaServiceConfig(model="m", scope_prefix="wechatauto", group_reply_policy="mention",
                                          group_mention_names=("小号",), group_trigger_names=("白羽",))
        self.service = _bare_service(self.config, [])

    def test_only_at_nickname_or_role_name_triggers_a_reply(self) -> None:
        allowed = self.service._group_reply_allowed
        self.assertFalse(allowed(_inbound("今天天气不错"), ()))
        self.assertFalse(allowed(_inbound("小号你好"), ()), "nickname without @ is not a mention")
        self.assertTrue(allowed(_inbound("@小号 在吗"), ()))
        self.assertTrue(allowed(_inbound("白羽觉得呢"), ()))
        self.assertTrue(allowed(_inbound("x", kind="private"), ()), "private chats always reply")

    def test_default_policy_keeps_historical_behaviour(self) -> None:
        service = _bare_service(StellaServiceConfig(model="m"), [])
        self.assertTrue(service._group_reply_allowed(_inbound("普通消息"), ()))

    def test_invalid_policy_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StellaServiceConfig(model="m", group_reply_policy="sometimes")
        with self.assertRaises(ValueError):
            StellaServiceConfig(model="m", inbound_allowed_conversation_ids=("",))


class AllowlistTest(unittest.TestCase):
    def test_unlisted_conversation_is_dropped_before_staging(self) -> None:
        events: list = []
        staged: list = []
        service = _bare_service(StellaServiceConfig(
            model="m", scope_prefix="wechatauto", inbound_allowed_conversation_ids=("wxid_friend",)), events)
        service._role_staging_history = None
        service._started = True
        service._accepting = True
        service.channel = SimpleNamespace(normalize_sync_event=lambda payload, scope_prefix: (
            _inbound("hi", kind="private", conversation="wxid_stranger"),))
        service.runtime = SimpleNamespace(config=SimpleNamespace(role_id="shiroha"),
                                          history=SimpleNamespace(stage_inbound=lambda item: staged.append(item) or True))
        asyncio.run(service._on_provider_event({"row": 1}))
        self.assertEqual(staged, [])
        self.assertEqual(events, [])


class ProactiveSnapshotFilterTest(unittest.TestCase):
    def test_discovered_history_is_filtered_by_the_allowlist(self) -> None:
        import tempfile
        from stella.runtime import StellaConfig, StellaRuntime
        from stella.history import ConversationMessage

        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory), role_id="shiroha", world_role_id="shiroha"))
            try:
                for entity in ("wxid_primary", "wxid_other"):
                    runtime.store.register_role_scope(role_id="shiroha", scope_id="wechatauto-private")
                    runtime.history.append(ConversationMessage(
                        message_id=f"in-{entity}", scope_id="wechatauto-private", conversation_id=entity,
                        entity_id=entity, role="user", text="hi", occurred_at="2026-11-15T01:00:00Z",
                        metadata={"conversation_kind": "private"}))
                snapshots = runtime.proactive_snapshots(
                    discover_existing=True, allowed_private_entity_ids=frozenset({"wxid_primary"}))
                self.assertEqual({item.target.entity_id for item in snapshots}, {"wxid_primary"})
            finally:
                runtime.close()


class EventSinkTest(unittest.TestCase):
    def test_reply_parts_report_verified_receipts_and_failures(self) -> None:
        events: list = []
        recorded: list = []
        interactions: list = []
        service = _bare_service(StellaServiceConfig(model="m"), events)
        service.runtime = SimpleNamespace(config=SimpleNamespace(role_id="shiroha"),
                                          record_outbound_part=lambda part, **kwargs: recorded.append(part),
                                          record_interaction=lambda **kwargs: interactions.append(kwargs))
        inbound = _inbound("hi", kind="private", conversation="wxid_friend")
        service._record_reply_part(OutboundPart(0, "text", "你好", "receipt-1", "", "", "2026-11-15T04:00:00Z"), inbound)
        service._record_reply_part(OutboundPart(1, "text", "再见", "", "", "SendOutcomeUnknownError", "2026-11-15T04:00:01Z"), inbound)
        self.assertEqual(len(recorded), 2)
        # K21: only the confirmed part counts as an answered turn.
        self.assertEqual([(item["turn_id"], item["conversation_kind"]) for item in interactions],
                         [(inbound.message_id, "private")])
        (sent_name, sent), (failed_name, failed) = events
        self.assertEqual(sent_name, "reply_sent")
        self.assertEqual((sent["role_id"], sent["reply_id"], sent["verified"], sent["message_id"]),
                         ("shiroha", "receipt-1", True, "m1"))
        self.assertEqual(failed_name, "reply_failed")
        self.assertEqual(failed["error_type"], "SendOutcomeUnknownError")
        self.assertEqual((failed["text"], failed["part_index"], failed["entity_id"]), ("再见", 1, inbound.entity_id))
        self.assertEqual(failed["conversation_id"], str(inbound.metadata.get("conversation_id") or inbound.scope_id))

    def test_a_failing_sink_never_breaks_the_turn(self) -> None:
        service = _bare_service(StellaServiceConfig(model="m"), [])
        service.event_sink = lambda name, data: (_ for _ in ()).throw(RuntimeError("boom"))
        service._emit("inbound_message", {"scope_id": "s"})


if __name__ == "__main__":
    unittest.main()


class K4ReviewFollowUpTest(unittest.TestCase):
    def test_mention_needs_a_boundary_and_short_role_names_are_ignored(self) -> None:
        config = StellaServiceConfig(model="m", group_reply_policy="mention",
                                     group_mention_names=("小号",), group_trigger_names=("白", "白羽"))
        allowed = _bare_service(config, [])._group_reply_allowed
        self.assertFalse(allowed(_inbound("@小号码 你好"), ()))
        self.assertTrue(allowed(_inbound("@小号\u2005在吗"), ()))
        self.assertTrue(allowed(_inbound("找@小号，有事"), ()))
        self.assertTrue(allowed(_inbound("@小号"), ()))
        self.assertFalse(allowed(_inbound("白天去哪"), ()), "one-character role names never trigger")
        self.assertTrue(allowed(_inbound("白羽呢"), ()))

    def test_unresolved_sticker_after_text_is_not_a_failed_reply(self) -> None:
        events: list = []
        service = _bare_service(StellaServiceConfig(model="m"), events)
        service.runtime = SimpleNamespace(config=SimpleNamespace(role_id="shiroha"),
                                          record_outbound_part=lambda part, **kwargs: None)
        inbound = _inbound("hi", kind="private", conversation="wxid_friend")
        service._record_reply_part(OutboundPart(1, "sticker", "", "", "", "sticker_unresolved", "t"), inbound)
        self.assertEqual(events, [])

    def test_service_keeps_only_allowlisted_private_proactive_targets(self) -> None:
        import tempfile
        from stella.history import ConversationMessage
        from stella.proactive import PollConfig
        from stella.runtime import StellaConfig, StellaRuntime

        class Provider:
            def complete(self, request):
                return "你好"

        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory), role_id="shiroha", world_role_id="shiroha"))
            try:
                runtime.store.register_role_scope(role_id="shiroha", scope_id="wechatauto-private")
                for entity in ("wxid_primary", "wxid_other"):
                    runtime.history.append(ConversationMessage(
                        message_id=f"in-{entity}", scope_id="wechatauto-private", conversation_id=entity,
                        entity_id=entity, role="user", text="hi", occurred_at="2026-11-15T01:00:00Z",
                        metadata={"conversation_kind": "private"}))
                channel = SimpleNamespace(send_text=lambda *a: "id", capability_status=lambda: {})
                poller = runtime.create_proactive_poller(Provider(), channel, model="m",
                                                         config=PollConfig(enabled=False))
                config = StellaServiceConfig(
                    model="m", scope_prefix="wechatauto", proactive_discover_existing=True,
                    proactive_allowed_entity_ids=("wxid_primary",), memory_extraction_enabled=False,
                    belief_extraction_enabled=False, consolidation_enabled=False, promotion_enabled=False,
                    embedding_index_enabled=False, retention_enabled=False, mood_expression_enabled=False)
                targets = (ProactiveTarget("wechatauto-private", "wxid_primary", "wxid_primary", "private"),
                           ProactiveTarget("wechatauto-private", "wxid_other", "wxid_other", "private"),
                           ProactiveTarget("wechatauto-group", "wxid_primary", "room@chatroom", "group"))
                service = StellaService(runtime, Provider(), channel, config=config, poller=poller,
                                        proactive_targets=targets)
                self.assertEqual([(t.entity_id, t.conversation_kind) for t in service._proactive_targets],
                                 [("wxid_primary", "private")])
                self.assertEqual({item.target.entity_id for item in service._snapshot_provider()}, {"wxid_primary"})
            finally:
                runtime.close()

    def test_components_report_nickname_and_resolved_sessions(self) -> None:
        from stella.adapters.wechatauto_runtime import create_wechat_auto_components

        class Database:
            def __init__(self, **kwargs):
                self.wxid = "wxid_self"

            def group_name_to_id(self, name):
                return {"测试群": "123@chatroom"}.get(name, "")

            def get_self_info(self):
                return {"username": "wxid_self", "nick_name": "测试小号"}

            def close(self):
                pass

        class Adapter:
            def __init__(self, **kwargs):
                self._listener = None

            def close(self):
                pass

        class Listener:
            def __init__(self, adapter, *, sessions, discover):
                self.sessions = sessions

        dependencies = (Database, lambda: [{"account": "acc"}], object, Adapter, Listener,
                        SimpleNamespace(ENABLE_FILE_LOGGER=True), SimpleNamespace(console_handler=None))
        components = create_wechat_auto_components(
            WeChatAutoSettings(sessions=("测试群", "wxid_a")), data_dir=Path("C:/stella-data"),
            dependencies=dependencies)
        self.assertEqual(components.account_nickname, "测试小号")
        self.assertEqual(components.sessions, ("123@chatroom", "wxid_a"))
        components.close()


class AccountWorkdirTest(unittest.TestCase):
    def test_one_workdir_per_account_under_the_state_dir(self) -> None:
        from stella.adapters.wechatauto_runtime import account_workdir

        root = Path("C:/data/wechatauto")
        self.assertEqual(account_workdir(root, "a").parent, root / "accounts")
        self.assertNotEqual(account_workdir(root, "a"), account_workdir(root, "b"))
        self.assertEqual(account_workdir(root, "a"), account_workdir(root, "a"))
