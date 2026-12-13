"""Desktop K50 (D27 §6.1): she watches a Bilibili video herself when she has time.

The host's browser is a fake; nothing reaches Bilibili. BV numbers are zeros."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from stella.proactive import PollConfig
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig
from stella.surfing import migration
from stella.surfing.companion import SurfingSettings
from stella.surfing.pool import ThoughtPool

from test_k49_thought_pool import AcceptAll, Channel, Provider

VIDEO = "https://www.bilibili.com/video/BV0000000000/"


class BrowseTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha",
                                                  world_role_id="shiroha"))
        migration.migrate(self.runtime.store)
        self.diagnostics = []
        record = self.runtime.record_diagnostic
        self.runtime.record_diagnostic = lambda action, subject, detail=None: (
            self.diagnostics.append((action, dict(detail or {}))), record(action, subject, detail))[1]
        self.settings = {"enabled": True, "sources": {"bilibili": {"enabled": True}}}
        self.calls = []

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def service(self, *outputs, found=None, idle=True):
        provider, channel = Provider(*outputs), Channel()
        self.provider = provider
        poller = self.runtime.create_proactive_poller(provider, channel, model="m", config=PollConfig(enabled=False))
        service = StellaService(self.runtime, provider, channel, poller=poller, config=StellaServiceConfig(
            model="m", role_prompt="你是白羽。", scope_prefix="wechatauto", memory_extraction_enabled=False,
            belief_extraction_enabled=False, consolidation_enabled=False, promotion_enabled=False,
            embedding_index_enabled=False, retention_enabled=False, mood_expression_enabled=False,
            natural_end_enabled=False))
        service.role_package = AcceptAll()
        service.set_surfing_settings(lambda role_id: self.settings)

        def browser(role_id, interests):
            self.calls.append((role_id, interests))
            return found
        service.set_bilibili_browser(browser)
        service.bilibili_idle = lambda now: idle
        return service

    def test_settings_read_the_bilibili_switch(self):
        self.assertFalse(SurfingSettings.from_mapping({"enabled": True}).bilibili)
        self.assertTrue(SurfingSettings.from_mapping(self.settings).bilibili)

    def test_a_watched_video_becomes_a_bilibili_thought_without_a_sender(self):
        service = self.service('{"thought": "这个做饭视频好治愈"}',
                               found={"url": VIDEO + "?spm_id_from=333&t=5", "title": "做饭", "excerpt": "简介。热评。"})
        self.assertTrue(asyncio.run(service.browse_bilibili_once()))
        (item,) = ThoughtPool(self.runtime.store).listing("shiroha")
        self.assertEqual((item.source, item.url, item.title, item.from_entity_id, item.thought),
                         ("bilibili", VIDEO + "?t=5", "做饭", None, "这个做饭视频好治愈"))
        role_id, interests = self.calls[0]
        self.assertEqual(role_id, "shiroha")
        self.assertIn("fish", interests)  # her world's own tags, no model call for them
        self.assertEqual(len(self.provider.requests), 1)
        self.assertIn(("thought_pool_added", {"role_id": "shiroha", "source": "bilibili"}), self.diagnostics)
        self.assertNotIn("BV0000000000", json.dumps(self.diagnostics))

    def test_nothing_happens_when_off_busy_or_nothing_found(self):
        for settings, idle in (({"enabled": False, "sources": {"bilibili": {"enabled": True}}}, True),
                               ({"enabled": True}, True), (self.settings, False)):
            self.settings = settings
            self.assertFalse(asyncio.run(self.service(idle=idle).browse_bilibili_once()))
        self.assertEqual(self.calls, [])
        self.settings = {"enabled": True, "sources": {"bilibili": {"enabled": True}}}
        self.assertFalse(asyncio.run(self.service(found=None).browse_bilibili_once()))
        self.assertFalse(asyncio.run(self.service(found={"url": "javascript:alert(1)"}).browse_bilibili_once()))
        self.assertEqual(ThoughtPool(self.runtime.store).listing("shiroha"), [])

    def test_k50b_settings_idle_and_tags_are_read_off_the_event_loop(self):
        # K50b: the host's settings provider reads its database; none of it may run on the loop.
        threads = {}

        def on_loop():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return False
            return True
        service = self.service(found=None)
        service.set_surfing_settings(lambda role_id: (threads.setdefault("settings", on_loop()), self.settings)[1])
        service.bilibili_idle = lambda now: threads.setdefault("idle", on_loop()) is not None
        tags = service.interest_tags
        service.interest_tags = lambda: (threads.setdefault("tags", on_loop()), tags())[1]
        self.assertFalse(asyncio.run(service.browse_bilibili_once()))
        self.assertEqual(threads, {"settings": False, "idle": False, "tags": False})
        self.assertEqual(len(self.calls), 1)

    def test_idle_means_no_activity_now_and_not_quiet_hours(self):
        service = self.service()
        del service.bilibili_idle
        night = datetime(2026, 12, 10, 16, 30, tzinfo=timezone.utc)  # 00:30 in Shanghai
        self.assertFalse(service.bilibili_idle(night))
        day = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)
        expected = self.runtime.world.state_at(day).current_entry is None
        self.assertEqual(service.bilibili_idle(day), expected)


if __name__ == "__main__":
    unittest.main()
