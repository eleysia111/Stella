"""Desktop K59 (D28 §4, §5): she sees the video (or its storyboard) when she writes the thought.

The host's browser and the model are fakes; nothing reaches Bilibili or a provider."""
from __future__ import annotations

import io
import time
from unittest.mock import patch
from urllib.error import HTTPError

import asyncio
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from stella.person_migration import MigrationError
from stella.providers import NO_RETRY_PURPOSES
from stella.surfing import migration, thoughts, watched_migration
from stella.surfing.pool import ThoughtPool
from stella.surfing.thoughts import Attempt

from test_k50_bilibili_browse import VIDEO, BrowseTest

VIDEO_BLOCK = {"type": "image_url", "image_url": {"url": "data:video/mp4;base64,AAAA"}}
IMAGE_BLOCK = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/"}}


def attempts():
    return (Attempt("native", (VIDEO_BLOCK,), 120.0), Attempt("frames", (IMAGE_BLOCK,), 60.0),
            Attempt("text_only", (), 30.0))


class WatchedThoughtTest(BrowseTest):
    def watch(self, *outputs):
        reports = []
        found = {"url": VIDEO, "title": "做饭", "excerpt": "简介。", "context": "简介。弹幕：好香",
                 "attempts": attempts(), "report": lambda watched, outcome: reports.append((watched, outcome))}
        service = self.service(*outputs, found=found)
        written = asyncio.run(service.browse_bilibili_once())
        return written, reports

    def test_the_whole_video_goes_first_with_its_text_and_1024_tokens(self):
        written, reports = self.watch('{"thought": "这锅汤听着就香"}')
        self.assertTrue(written)
        (request,) = self.provider.requests
        content = request.messages[1]["content"]
        self.assertEqual(content[1:], [VIDEO_BLOCK])
        self.assertIn("弹幕：好香", content[0]["text"])
        self.assertIn("有画面也有声音", request.messages[0]["content"])
        self.assertEqual((request.max_tokens, request.timeout_seconds, request.purpose), (1024, 120.0, "surfing_video"))
        (item,) = ThoughtPool(self.runtime.store).listing("shiroha")
        self.assertEqual((item.watched, item.excerpt), ("native", "简介。"))
        self.assertEqual(reports, [("native", "ok")])

    def test_a_refused_or_too_large_video_falls_back_to_the_storyboard(self):
        for error, reason in ((RuntimeError("llm_http_413"), "payload_too_large"),
                              (RuntimeError("llm_http_400"), "model_rejected"),
                              (RuntimeError("llm_tls_or_timeout"), "timeout"),
                              (RuntimeError("llm_http_502"), "upstream_error"),
                              ('不是 JSON', "empty")):
            with self.subTest(reason=reason):
                ThoughtPool(self.runtime.store)
                with self.runtime.store.transaction() as tx:
                    tx.execute("DELETE FROM thought_pool")
                written, reports = self.watch(error, '{"thought": "看画面挺治愈"}')
                self.assertTrue(written)
                self.assertEqual(reports, [("native", reason), ("frames", "ok")])
                first, second = self.provider.requests
                self.assertEqual(second.messages[1]["content"][1:], [IMAGE_BLOCK])
                self.assertIn("截下来的画面", second.messages[0]["content"])
                self.assertEqual(second.timeout_seconds, 60.0)
                self.assertEqual(ThoughtPool(self.runtime.store).listing("shiroha")[0].watched, "frames")

    def test_text_only_is_the_last_way_and_has_no_picture(self):
        written, reports = self.watch(RuntimeError("llm_http_413"), RuntimeError("llm_http_400"),
                                      '{"thought": "简介写得挺有意思"}')
        self.assertTrue(written)
        self.assertEqual([r[0] for r in reports], ["native", "frames", "text_only"])
        last = self.provider.requests[-1]
        self.assertIsInstance(last.messages[1]["content"], str)
        self.assertEqual(last.purpose, "surfing_video")
        self.assertEqual(ThoughtPool(self.runtime.store).listing("shiroha")[0].watched, "text_only")

    def test_all_ways_failing_writes_nothing_and_is_logged(self):
        _written, reports = self.watch(RuntimeError("llm_http_413"), RuntimeError("llm_http_400"),
                                       RuntimeError("llm_http_500"))
        self.assertEqual(len(reports), 3)
        self.assertEqual(ThoughtPool(self.runtime.store).listing("shiroha"), [])
        self.assertIn(("thought_generation_failed", {"role_id": "shiroha", "error_type": "RuntimeError"}),
                      self.diagnostics)

    def test_a_429_waits_for_the_cooldown_instead_of_falling_back(self):
        from stella.surfing.companion import ReadLink
        service = self.service()
        reports = []
        link = ReadLink(VIDEO, "www.bilibili.com", "做饭", "简介。", "", source="bilibili", attempts=attempts(),
                        report=lambda watched, outcome: reports.append((watched, outcome)))

        def complete(request):
            raise RuntimeError("llm_http_429")
        with self.assertRaises(RuntimeError):
            service.surfing.write_thoughts([link], complete=complete, model="m", persona="")
        self.assertEqual(reports, [])                     # the caller waits; not a native fallback

    def test_deadline_skips_expired_preparation_and_caps_the_next_model_call(self):
        from stella.surfing.companion import ReadLink
        reports = []
        attempts = (Attempt("native", deadline=time.monotonic() - 1),
                    Attempt("frames", prepare=lambda: Attempt("frames", (IMAGE_BLOCK,),
                                                              deadline=time.monotonic() + 2)))
        link = ReadLink(VIDEO, "www.bilibili.com", "做饭", "简介", "", source="bilibili",
                        attempts=attempts, report=lambda *result: reports.append(result))
        service = self.service('{"thought":"颜色很好看"}')
        count = service.surfing.write_thoughts([link], complete=self.provider.complete, model="m", persona="")
        self.assertEqual(count, 1)
        self.assertEqual(reports, [("native", "timeout"), ("frames", "ok")])
        self.assertGreater(self.provider.requests[0].timeout_seconds, 0)
        self.assertLessEqual(self.provider.requests[0].timeout_seconds, 2)

    def test_provider_classifies_oversize_without_exposing_the_body_or_retrying(self):
        from stella.providers import OpenAICompatibleProvider
        provider = OpenAICompatibleProvider("https://provider.test", retry_attempts=2)
        request = thoughts._video_request(persona="", title="t", context="c", model="m", attempt=attempts()[0])
        for code, message, expected in [(400, b"request body too large: private", "payload_too_large"),
                                        (415, b"unsupported video private", "model_rejected"),
                                        (503, b"private", "upstream_error")]:
            error = HTTPError(provider.api_url, code, "", {}, io.BytesIO(message))
            with patch.object(provider, "_request", side_effect=error) as send, self.assertRaises(RuntimeError) as caught:
                provider.complete(request)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(thoughts.failure_reason(caught.exception), expected)
            self.assertNotIn("private", str(caught.exception))

    def test_video_requests_are_never_resent_by_the_provider(self):
        self.assertIn(thoughts.VIDEO_PURPOSE, NO_RETRY_PURPOSES)
        self.assertNotIn(thoughts.PURPOSE, NO_RETRY_PURPOSES)


class WatchedMigrationTest(unittest.TestCase):
    def setUp(self):
        from stella.runtime import StellaConfig, StellaRuntime
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha",
                                                  world_role_id="shiroha"))
        self.store = self.runtime.store

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def old_table(self):
        """A K49 table from before K59 (no ``watched``), with one thought in it."""
        with self.store.transaction() as tx:
            tx.execute(migration.SCHEMA.replace(
                "    -- D28 §5 (K59): a new table has it from the start; older ones get it from k59-thought-watched.\n"
                "    watched TEXT CHECK(watched IS NULL OR watched IN ('native','frames','text_only')),\n", ""))
            tx.execute("INSERT INTO thought_pool VALUES('shiroha','t1','bilibili',NULL,'u','t','e','x','pending','[]','a','b')")
            tx.execute("INSERT INTO role_scope_contract_migrations(version, default_role_id, applied_at) VALUES(?,?,?)",
                       (migration.VERSION, self.store.default_role_id, "2026-12-10T00:00:00+00:00"))

    def test_an_old_table_gets_the_column_after_a_backup_and_keeps_its_rows(self):
        self.old_table()
        self.assertFalse(ThoughtPool(self.store).ready())          # not usable until migrated
        backups = Path(self.directory.name) / "backups"
        backups.mkdir()
        self.assertEqual(watched_migration.migrate(self.store, dry_run=True),
                         {"state": "planned", "version": "k59-thought-watched", "dry_run": True, "rows": 1,
                          "column_added": True})
        report = watched_migration.migrate(self.store, backup_dir=backups)
        self.assertEqual((report["state"], report["backup"]), ("migrated", "stella-pre-k59.sqlite3"))
        self.assertTrue((backups / "stella-pre-k59.sqlite3").is_file())
        self.assertEqual(watched_migration.migrate(self.store, backup_dir=backups)["state"], "done")
        (item,) = ThoughtPool(self.store).listing("shiroha")
        self.assertEqual((item.thought_id, item.watched), ("t1", None))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.transaction() as tx:
                tx.execute("UPDATE thought_pool SET watched='hd' WHERE thought_id='t1'")

    def test_a_new_table_already_has_the_column_and_is_only_recorded(self):
        migration.migrate(self.store)
        report = watched_migration.migrate(self.store)
        self.assertEqual((report["state"], report["column_added"]), ("migrated", False))
        self.assertTrue(watched_migration.ready(self.store))

    def test_without_the_k49_table_it_fails_closed(self):
        with self.assertRaises(MigrationError):
            watched_migration.migrate(self.store)

    def test_a_failed_backup_stops_before_any_change(self):
        self.old_table()
        blocker = Path(self.directory.name) / "blocker"
        blocker.write_text("a file, not a folder", encoding="utf-8")
        missing = blocker / "backups"
        with self.assertRaises(MigrationError):
            watched_migration.migrate(self.store, backup_dir=missing)
        self.assertFalse(watched_migration.ready(self.store))
        self.assertFalse(ThoughtPool(self.store).ready())

    def test_partial_backup_is_never_published_and_retry_copies_all_rows(self):
        self.old_table()
        backups = Path(self.directory.name) / "backups"
        def interrupted(path):
            path.write_bytes(b"partial")
            raise OSError("disk full")
        with patch.object(self.store, "backup", side_effect=interrupted), self.assertRaises(MigrationError):
            watched_migration.migrate(self.store, backup_dir=backups)
        self.assertFalse((backups / watched_migration.BACKUP_NAME).exists())
        watched_migration.migrate(self.store, backup_dir=backups)
        with closing(sqlite3.connect(backups / watched_migration.BACKUP_NAME)) as saved:
            self.assertFalse(watched_migration.has_column(saved))
            self.assertEqual(saved.execute("SELECT thought_id FROM thought_pool").fetchone(), ("t1",))

    def test_pool_rejects_an_unknown_watched_value(self):
        from datetime import datetime, timezone
        migration.migrate(self.store)
        with self.assertRaises(ValueError):
            ThoughtPool(self.store).add(role_id="shiroha", source="bilibili", url=VIDEO, title="t", excerpt="e",
                                        thought="x", from_entity_id=None, now=datetime.now(timezone.utc),
                                        watched="hd")


if __name__ == "__main__":
    unittest.main()
