import asyncio
import unittest
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from stella.adapters.wechatpadpro_sync import WeChatPadProSyncListener
from stella.observability import process_resource_snapshot
from stella.runtime import StellaConfig, StellaRuntime
from stella.proactive import ConversationSnapshot, PollConfig, ProactivePoller, ProactiveTarget


class ObservabilityContractsTest(unittest.TestCase):
    def test_quiet_poll_decision_is_visible_in_plain_logs_without_contact_text(self) -> None:
        class NeverSend:
            def generate(self, *_args, **_kwargs):
                raise AssertionError("quiet hours must not call a model")

            def send_text(self, *_args):
                raise AssertionError("quiet hours must not send")

        target = ProactiveTarget("private", "private-contact", "private-contact")
        snapshot = ConversationSnapshot(target, manual_hint="private-message", relationship_tier="close", quota=2, hard_cap=3)
        poller = ProactivePoller(PollConfig(), generator=NeverSend(), channel=NeverSend())
        with self.assertLogs("stella.proactive", level="INFO") as captured:
            outcomes = poller.run_once((snapshot,), now=datetime(2026, 10, 21, 15, tzinfo=timezone.utc))
        self.assertEqual(outcomes[0].reason, "quiet_hours")
        rendered = "\n".join(captured.output)
        self.assertIn("reason=quiet_hours", rendered)
        self.assertIn("action=defer", rendered)
        self.assertIn("next_at=2026-10-21T23:00:00Z", rendered)
        self.assertNotIn("private-contact", rendered)
        self.assertNotIn("private-message", rendered)

    def test_process_resource_snapshot_has_safe_operator_fields(self) -> None:
        snapshot = process_resource_snapshot()
        self.assertIsInstance(snapshot["pid"], int)
        self.assertGreater(snapshot["pid"], 0)
        self.assertIsInstance(snapshot["sampled_at"], str)
        self.assertIsInstance(snapshot["cpu_time_seconds"], float)
        self.assertIsInstance(snapshot["rss_bytes"], int)
        self.assertGreater(snapshot["rss_bytes"], 0)
        self.assertIn(snapshot["rss_source"], {"windows_working_set", "getrusage_maxrss", "unavailable"})

    def test_health_exposes_resources_without_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = StellaRuntime(StellaConfig(data_dir=Path(directory)))
            try:
                health = runtime.health()
                self.assertIn("resources", health)
                self.assertNotIn("secret", repr(health).casefold())
            finally:
                runtime.close()

    def test_padpro_capability_status_does_not_expose_rotated_credentials(self) -> None:
        old = WeChatPadProSyncListener(api_base_url="http://127.0.0.1:18062", sync_base_url="http://127.0.0.1:18089", authcode="old-secret")
        rotated = WeChatPadProSyncListener(api_base_url="http://127.0.0.1:18062", sync_base_url="http://127.0.0.1:18089", authcode="new-secret")
        self.assertEqual(old.authcode, "old-secret")
        self.assertEqual(rotated.authcode, "new-secret")
        self.assertNotIn("old-secret", repr(old.capability_status()))
        self.assertNotIn("new-secret", repr(rotated.capability_status()))

    def test_sync_failure_log_exposes_port_and_error_without_credentials(self) -> None:
        async def exercise() -> None:
            stop = asyncio.Event()
            listener = WeChatPadProSyncListener(
                api_base_url="http://127.0.0.1:18063",
                sync_base_url="http://127.0.0.1:18089",
                authcode="private-token",
            )

            async def fail_connect():
                stop.set()
                raise TimeoutError("private-token must not appear in logs")

            listener._connect = fail_connect
            with self.assertLogs("stella.wechatpadpro.sync", level="INFO") as captured:
                await listener.run_forever(lambda event: None, stop_event=stop)
            rendered = "\n".join(captured.output)
            self.assertIn("error_type=TimeoutError", rendered)
            self.assertIn("sync_port=18089", rendered)
            self.assertIn("retry_seconds=1.0", rendered)
            self.assertNotIn("private-token", rendered)

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
