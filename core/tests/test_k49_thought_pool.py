"""Desktop K49 (D27 §1–§4): the thought pool. Fake model, fake channel, temporary database only.

Addresses are made up (``example.test`` and BV numbers of zeros); no real token, wxid or name."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from stella.media import MediaKind, NormalizedInbound
from stella.media.links import mark_links, with_link_result
from stella.outbound import split_outbound_text
from stella.proactive import PollConfig, ProactiveTarget
from stella.proactive.generator import ProactiveMessageGenerator
from stella.proactive.models import CandidateKind, ProactiveEvent
from stella.rate_limit import BACKGROUND_PURPOSES, ModelCooldownActive
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig
from stella.surfing import migration, thoughts
from stella.surfing.companion import ASKED_NOTHING_RULE, ASKED_RULE, Surfing
from stella.surfing.pool import KEEP_DAYS, ThoughtPool, thought_id
from stella.surfing.urls import DENYLIST_EXACT, clean_url, keep_allowed_urls, strip_urls, with_link

SCOPE, FRIEND, OTHER = "wechatauto-private", "wxid_friend", "wxid_other"
VIDEO = "https://www.bilibili.com/video/BV0000000000/"


def card(url="https://b23.tv/AAAAAAA", title="卡片标题") -> str:
    return (f"<?xml version=\"1.0\"?>\n<msg><appmsg appid=\"wx0000000000000000\" sdkver=\"0\"><title>{title}</title>"
            f"<des>简介</des><type>5</type><url>{url}</url></appmsg></msg>")


def link_message(*, final=VIDEO + "?share_source=copy&vd_source=abc&t=30", text="正文开头，讲了一只猫。",
                 sender=FRIEND, message_id="in-1", status="ok", url="https://b23.tv/AAAAAAA") -> NormalizedInbound:
    inbound = mark_links(NormalizedInbound(message_id=message_id, scope_id=SCOPE, entity_id=sender, sender_id=sender,
                                           text=card(url), conversation_kind="private",
                                           received_at=datetime.now(timezone.utc).isoformat(),
                                           metadata={"conversation_id": sender, "conversation_kind": "private"}))
    result = {"status": status, "title": "猫的视频", "text": text}
    if final:
        result["final_url"] = final
    return with_link_result(inbound, 0, result)


class Provider:
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        value = self.outputs.pop(0) if self.outputs else "好呀"
        if isinstance(value, BaseException):
            raise value
        return value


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


# ---- §4.3 cleaning --------------------------------------------------------------------
class CleanUrlTest(unittest.TestCase):
    def test_bilibili_video_keeps_only_p_and_t_and_becomes_canonical(self):
        cleaned = clean_url("http://M.Bilibili.com/video/BV0000000000?p=2&t=30&share_source=copy_web"
                            "&spm_id_from=333.1&vd_source=abc&mid=123#reply")
        self.assertEqual(cleaned.url, VIDEO + "?p=2&t=30")
        self.assertEqual((cleaned.rule, cleaned.removed_params, cleaned.kept_params), ("allowlist", 4, 2))
        self.assertEqual(clean_url("https://bilibili.com/video/BV0000000000").url, VIDEO)

    def test_other_bilibili_pages_and_wechat_articles(self):
        self.assertEqual(clean_url("https://www.bilibili.com/read/cv000?from=x&spm=1").url,
                         "https://www.bilibili.com/read/cv000")
        self.assertEqual(clean_url("https://mp.weixin.qq.com/s?__biz=AA==&mid=1&idx=1&sn=ff&chksm=zz&scene=1"
                                   "&sessionid=9#rd").url,
                         "https://mp.weixin.qq.com/s?__biz=AA%3D%3D&mid=1&idx=1&sn=ff")
        self.assertEqual(clean_url("https://mp.weixin.qq.com/s/AbCd?scene=1").url, "https://mp.weixin.qq.com/s/AbCd")

    def test_every_denylisted_name_is_removed_elsewhere_and_the_rest_kept(self):
        for name in sorted(DENYLIST_EXACT) + ["utm_source", "UTM_Medium", "spm", "spmx", "share_token"]:
            with self.subTest(name=name):
                cleaned = clean_url(f"https://Example.test/a?id=7&{name}=x#frag")
                self.assertEqual(cleaned.url, "https://example.test/a?id=7")
                self.assertEqual(cleaned.rule, "denylist")
        self.assertEqual(clean_url("https://example.test/a?page=2&q=cat").kept_params, 2)

    def test_refused_addresses(self):
        for bad in ("https://b23.tv/AAAAAAA", "https://bili2233.cn/x", "ftp://example.test/a", "javascript:alert(1)",
                    "https://user:pw@example.test/", "", "not a url", "https://[::1"):
            with self.subTest(bad=bad):
                self.assertIsNone(clean_url(bad))

    def test_model_addresses_are_removed_and_the_link_goes_on_its_own_line(self):
        self.assertEqual(strip_urls("看这个 https://evil.test/x?a=1 好玩"), "看这个  好玩")
        self.assertEqual(keep_allowed_urls(f"给你 {VIDEO} 还有 https://evil.test/", {VIDEO}), f"给你 {VIDEO} 还有")
        self.assertEqual(with_link("刚看到一个视频 https://evil.test/", VIDEO), f"刚看到一个视频\n{VIDEO}")
        self.assertEqual(with_link("", VIDEO), VIDEO)

    def test_a_long_link_alone_on_its_line_is_never_cut(self):
        long_url = "https://example.test/" + "a" * 400
        self.assertEqual(split_outbound_text(f"说两句\n{long_url}"), ("说两句", long_url))


# ---- §3 thought ----------------------------------------------------------------------
class ThoughtTest(unittest.TestCase):
    def test_parse_accepts_only_short_json_without_addresses(self):
        self.assertEqual(thoughts.parse('好的 {"thought": "  这只猫  好可爱 "}'), "这只猫 好可爱")
        for bad in ("这只猫好可爱", '{"thought": ""}', '{"thought": 3}', '{"thought": "' + "字" * 121 + '"}',
                    '{"thought": "看 https://example.test"}', '{"thought": "去 www.example.test 看"}', "{oops}"):
            with self.subTest(bad=bad):
                with self.assertRaises(thoughts.ThoughtInvalid):
                    thoughts.parse(bad)

    def test_one_retry_then_give_up_and_the_request_is_a_background_purpose(self):
        provider = Provider("不是 JSON", '{"thought": "好看"}')
        self.assertEqual(thoughts.write(provider.complete, persona="你是她。", title="t", excerpt="正" * 900,
                                        model="m"), "好看")
        self.assertEqual(len(provider.requests), 2)
        request = provider.requests[0]
        self.assertEqual(request.purpose, "surfing_thought")
        self.assertIn("surfing_thought", BACKGROUND_PURPOSES)
        self.assertEqual(len(json.loads(request.messages[1]["content"])["text"]), 600)
        with self.assertRaises(thoughts.ThoughtInvalid):
            thoughts.write(Provider("x", "y").complete, persona="", title="t", excerpt="e", model="m")


# ---- §2 table and pool --------------------------------------------------------------
class PoolTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha",
                                                  world_role_id="shiroha"))
        self.pool = ThoughtPool(self.runtime.store)
        self.now = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def add(self, url=VIDEO, sender=FRIEND, now=None):
        return self.pool.add(role_id="shiroha", source="user_shared", url=url, title="猫的视频", excerpt="正文",
                             thought="好可爱", from_entity_id=sender, now=now or self.now)

    def test_migration_creates_the_table_once_and_backs_up_only_real_data(self):
        self.assertFalse(self.pool.ready())
        with self.assertRaises(RuntimeError):
            self.add()
        backups = Path(self.directory.name) / "backups"
        backups.mkdir()
        self.assertEqual(migration.migrate(self.runtime.store, backup_dir=backups)["state"], "migrated")
        self.assertFalse((backups / migration.BACKUP_NAME).exists())  # nothing to protect yet
        self.assertTrue(self.pool.ready() and migration.ready(self.runtime.store))
        self.assertEqual(migration.migrate(self.runtime.store, backup_dir=backups)["state"], "done")

    def test_same_link_is_one_row_and_only_its_days_start_over(self):
        migration.migrate(self.runtime.store)
        first, created = self.add()
        self.assertTrue(created)
        self.assertEqual(first.thought_id, thought_id("shiroha", VIDEO))
        later = self.now + timedelta(days=3)
        again, created = self.pool.add(role_id="shiroha", source="user_shared", url=VIDEO, title="别的", excerpt="别的",
                                       thought="别的想法", from_entity_id=OTHER, now=later)
        self.assertFalse(created)
        self.assertEqual((again.thought, again.from_entity_id), ("好可爱", FRIEND))
        self.assertEqual(again.expires_at, (later + timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds"))
        self.assertEqual(self.pool.counts("shiroha"), {"pending": 1, "shared": 0, "expired": 0})

    def test_who_may_get_it_shares_and_expiry(self):
        migration.migrate(self.runtime.store)
        item, _ = self.add()
        self.assertEqual(self.pool.for_recipient("shiroha", FRIEND, now=self.now), [])  # the sender never
        self.assertEqual(len(self.pool.for_recipient("shiroha", OTHER, now=self.now)), 1)
        self.assertTrue(self.pool.record_share("shiroha", item.thought_id, OTHER, via="proactive", now=self.now))
        self.assertFalse(self.pool.record_share("shiroha", item.thought_id, OTHER, via="asked", now=self.now))
        self.assertEqual(self.pool.for_recipient("shiroha", OTHER, now=self.now), [])
        self.assertEqual(self.pool.get("shiroha", item.thought_id).status, "shared")
        self.assertEqual(self.pool.proactive_shares_since("shiroha", self.now - timedelta(hours=1)), 1)
        self.assertEqual(self.pool.proactive_shares_since("shiroha", self.now + timedelta(hours=1)), 0)
        self.assertEqual(self.pool.expire(now=self.now + timedelta(days=KEEP_DAYS)), {"shiroha": 1})
        self.assertEqual(self.pool.live("shiroha", now=self.now), [])
        with self.assertRaises(sqlite3.IntegrityError):
            with self.runtime.store.transaction() as tx:
                tx.execute("INSERT INTO thought_pool VALUES('r','t','rss',NULL,'u','t','e','x','pending','[]','a','b',NULL)")


# ---- service: write after the reply, asked for a link, proactive share ----------------
class SurfingFlowTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha",
                                                  world_role_id="shiroha"))
        self.runtime.store.register_role_scope(role_id="shiroha", scope_id=SCOPE)
        migration.migrate(self.runtime.store)
        self.diagnostics = []
        record = self.runtime.record_diagnostic
        self.runtime.record_diagnostic = lambda action, subject, detail=None: (
            self.diagnostics.append((action, dict(detail or {}))), record(action, subject, detail))[1]
        self.settings = {"enabled": True, "daily_share_limit": 2}

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def service(self, *outputs):
        self.provider, self.channel = Provider(*outputs), Channel()
        poller = self.runtime.create_proactive_poller(self.provider, self.channel, model="m",
                                                      config=PollConfig(enabled=False))
        service = StellaService(self.runtime, self.provider, self.channel, poller=poller, config=StellaServiceConfig(
            model="m", role_prompt="你是白羽。", scope_prefix="wechatauto", memory_extraction_enabled=False,
            belief_extraction_enabled=False, consolidation_enabled=False, promotion_enabled=False,
            embedding_index_enabled=False, retention_enabled=False, mood_expression_enabled=False,
            natural_end_enabled=False))
        service.role_package = AcceptAll()
        service._role_state = lambda *_args: None
        service.set_surfing_settings(lambda role_id: self.settings)
        return service

    def run_turn(self, service, inbound):
        async def turn():
            result = await service._process_inbound(inbound, inputs=(inbound,), new_inputs=(inbound,))
            if service._thought_tasks:
                await asyncio.gather(*tuple(service._thought_tasks))
            return result
        return asyncio.run(turn())

    def actions(self, name):
        return [detail for action, detail in self.diagnostics if action == name]

    def pool(self):
        return ThoughtPool(self.runtime.store).listing("shiroha")

    def test_after_the_reply_a_thought_is_written_with_the_cleaned_link(self):
        service = self.service("哈哈这只猫好可爱", '{"thought": "那只猫打滚的样子好好笑"}')
        self.assertEqual(self.run_turn(service, link_message()), "delivered")
        self.assertEqual(self.channel.sent, ["哈哈这只猫好可爱"])
        (item,) = self.pool()
        self.assertEqual((item.url, item.title, item.thought, item.from_entity_id, item.status),
                         (VIDEO + "?t=30", "猫的视频", "那只猫打滚的样子好好笑", FRIEND, "pending"))
        self.assertEqual(self.provider.requests[1].purpose, "surfing_thought")
        self.assertEqual(self.actions("thought_url_cleaned")[0],
                         {"role_id": "shiroha", "host": "www.bilibili.com", "rule": "allowlist",
                          "removed_params": 2, "kept_params": 1})
        self.assertEqual(self.actions("thought_pool_added"), [{"role_id": "shiroha", "source": "user_shared"}])
        # Diagnostics never carry the address, the title, the text or a contact.
        dumped = json.dumps(self.diagnostics, ensure_ascii=False)
        for secret in ("bilibili.com/video", "猫的视频", "正文开头", FRIEND, "b23.tv/AAAAAAA"):
            self.assertNotIn(secret, dumped)

    def test_nothing_is_written_when_off_unread_or_still_short(self):
        self.settings = {"enabled": False}
        service = self.service("嗯嗯")
        self.run_turn(service, link_message())
        self.assertEqual(self.pool(), [])
        self.assertEqual(len(self.provider.requests), 1)
        self.settings = {"enabled": True, "sources": {"user_shared": {"enabled": False}}}
        self.run_turn(service, link_message(message_id="in-2"))
        self.assertEqual(self.pool(), [])
        self.settings = {"enabled": True}
        self.run_turn(service, link_message(message_id="in-3", status="timeout"))
        self.run_turn(service, link_message(message_id="in-4", final=None))  # b23.tv never expanded
        self.assertEqual(self.pool(), [])
        self.assertEqual(self.actions("thought_url_unresolved"),
                         [{"role_id": "shiroha", "host": "b23.tv", "status": "short_link"}])

    def test_a_bad_thought_twice_is_dropped_and_logged(self):
        service = self.service("嗯嗯", "不是 JSON", '{"thought": "看 https://example.test"}')
        self.run_turn(service, link_message())
        self.assertEqual(self.pool(), [])
        self.assertEqual(self.actions("thought_generation_failed"), [{"role_id": "shiroha", "reason": "invalid_output"}])

    def test_a_cooldown_waits_instead_of_failing(self):
        import stella.service as service_module
        service = self.service("嗯嗯", ModelCooldownActive(), '{"thought": "好看"}')
        original = service_module.COOLDOWN_RETRY_SECONDS
        service_module.COOLDOWN_RETRY_SECONDS = 0.01
        try:
            self.run_turn(service, link_message())
        finally:
            service_module.COOLDOWN_RETRY_SECONDS = original
        self.assertEqual(len(self.pool()), 1)
        self.assertEqual(self.actions("thought_generation_failed"), [])

    def test_the_same_link_again_costs_no_model_call(self):
        service = self.service("嗯嗯", '{"thought": "好看"}', "又是它")
        self.run_turn(service, link_message())
        self.run_turn(service, link_message(message_id="in-2", final=VIDEO + "?t=30&spm_id_from=9", sender=OTHER))
        self.assertEqual(len(self.provider.requests), 3)
        self.assertEqual(len(self.pool()), 1)

    def seed(self, sender=OTHER, url=VIDEO):
        item, _ = ThoughtPool(self.runtime.store).add(
            role_id="shiroha", source="user_shared", url=url, title="猫的视频", excerpt="正文", thought="好好笑",
            from_entity_id=sender, now=datetime.now(timezone.utc))
        return item

    def ask(self, service, text="刚才那个视频链接发我一下", sender=FRIEND, message_id="in-9"):
        inbound = NormalizedInbound(message_id=message_id, scope_id=SCOPE, entity_id=sender, sender_id=sender,
                                    text=text, conversation_kind="private",
                                    received_at=datetime.now(timezone.utc).isoformat(),
                                    metadata={"conversation_id": sender, "conversation_kind": "private"})
        return self.run_turn(service, inbound)

    def system(self, index=-1):
        return "\n".join(str(m.get("content")) for m in self.provider.requests[index].messages if m["role"] == "system")

    def test_asked_for_a_link_she_may_give_only_listed_ones(self):
        item = self.seed()
        service = self.service(f"这个 {VIDEO} 还有 https://made-up.test/x")
        self.ask(service)
        self.assertIn(ASKED_RULE, self.system())
        self.assertIn(VIDEO, self.system())
        self.assertEqual(self.channel.sent, [f"这个 {VIDEO} 还有"])
        self.assertNotIn("made-up.test", "".join(self.channel.sent))
        shared = ThoughtPool(self.runtime.store).get("shiroha", item.thought_id)
        self.assertEqual([(s["entity_id"], s["via"]) for s in shared.shared_to], [(FRIEND, "asked")])
        self.assertEqual(self.actions("thought_shared"), [{"role_id": "shiroha", "source": "user_shared", "via": "asked"}])

    def test_the_sender_is_never_offered_their_own_link_and_nothing_means_say_so(self):
        self.seed(sender=FRIEND)
        service = self.service("我不记得了 https://made-up.test/x")
        self.ask(service)
        self.assertIn(ASKED_NOTHING_RULE, self.system())
        self.assertNotIn(VIDEO, self.system())
        self.assertEqual(self.channel.sent, ["我不记得了"])
        self.ask(service, text="今天好冷", message_id="in-10")  # not asking: no list, reply untouched
        self.assertNotIn(ASKED_RULE, self.system())

    def proactive_event(self, item, entity_id=FRIEND):
        return ProactiveEvent(
            event_id=f"share-{entity_id}", target=ProactiveTarget(SCOPE, entity_id, entity_id, "private"),
            kind=CandidateKind.SHARE_EVENT, occurred_at=datetime.now(timezone.utc).isoformat(),
            reason_code="share_event", hint=item.thought,
            payload={"title": item.title, "details": item.thought, "source": "thought_pool:user_shared",
                     "url": item.url, "share_value": 0.6},
            dedupe_key=f"share:{entity_id}:{item.thought_id}")

    def test_proactive_share_appends_the_link_and_counts_only_after_delivery(self):
        item = self.seed()
        service = self.service()
        events = service.surfing.share_source.discover(ProactiveTarget(SCOPE, FRIEND, FRIEND, "private"),
                                                       now=datetime.now(timezone.utc))
        self.assertEqual([(e.event_id, e.url, e.details, e.source) for e in events],
                         [(item.thought_id, VIDEO, "好好笑", "thought_pool:user_shared")])
        self.assertEqual(service.surfing.share_source.discover(ProactiveTarget(SCOPE, OTHER, OTHER, "private"),
                                                               now=datetime.now(timezone.utc)), ())  # the sender
        generator = ProactiveMessageGenerator(Provider("刚看到个视频笑死我了 https://made-up.test/x"), model="m")
        self.assertEqual(generator.generate(self.proactive_event(item), now=datetime.now(timezone.utc)).should_send, False)
        generator.thought_share = service.surfing
        reply = generator.generate(self.proactive_event(item), now=datetime.now(timezone.utc))
        self.assertEqual(reply.text, f"刚看到个视频笑死我了\n{VIDEO}")
        self.assertIn("program adds the link", "\n".join(m["content"] for m in generator.provider.requests[0].messages))
        self.assertEqual(ThoughtPool(self.runtime.store).get("shiroha", item.thought_id).shared_to, ())
        self.runtime._record_proactive_delivery(self.proactive_event(item))  # the poller calls this after a send
        self.assertEqual([s["via"] for s in ThoughtPool(self.runtime.store).get("shiroha", item.thought_id).shared_to],
                         ["proactive"])
        self.assertEqual(service.surfing.share_blocked(self.proactive_event(item), now=datetime.now(timezone.utc)),
                         "thought_already_shared")

    def test_share_gate_reasons_and_daily_limit_for_everyone_together(self):
        service = self.service()
        now = datetime.now(timezone.utc)
        first = self.seed(url=VIDEO)
        second = self.seed(url="https://example.test/b")
        third = self.seed(url="https://example.test/c")
        gate = service.surfing.share_blocked
        self.assertIsNone(gate(self.proactive_event(first), now=now))
        self.assertEqual(gate(self.proactive_event(first, OTHER), now=now), "thought_already_shared")  # sender
        for item, person in ((first, FRIEND), (second, "wxid_c")):
            self.runtime._record_proactive_delivery(self.proactive_event(item, person))
        self.assertEqual(gate(self.proactive_event(third), now=now), "thought_share_daily_limit")
        self.assertEqual(service.surfing.share_source.discover(ProactiveTarget(SCOPE, "wxid_d", "wxid_d", "private"),
                                                               now=now), ())
        self.settings = {"enabled": True, "daily_share_limit": 0}
        self.assertEqual(gate(self.proactive_event(third), now=now), "thought_share_daily_limit")
        self.settings = {"enabled": False}
        self.assertEqual(gate(self.proactive_event(third), now=now), "thought_share_disabled")
        self.settings = {"enabled": True, "daily_share_limit": 5}
        tampered = self.proactive_event(third)
        tampered = ProactiveEvent(**{**tampered.__dict__, "payload": {**tampered.payload,
                                                                     "url": "https://example.test/c?utm_source=x"}})
        self.assertEqual(gate(tampered, now=now), "thought_url_unclean")
        self.assertEqual(gate(self.proactive_event(third), now=now + timedelta(days=KEEP_DAYS + 1)),
                         "thought_share_expired")

    def test_expiry_is_counted_without_details_and_the_log_message_leads_with_the_event(self):
        self.seed()
        with self.assertLogs("stella.surfing", level="INFO") as logs:
            Surfing(store=self.runtime.store, role_id=lambda: "shiroha", timezone_name="Asia/Shanghai",
                    diagnostic=self.runtime.record_diagnostic).expire(now=datetime.now(timezone.utc) + timedelta(days=8))
        self.assertEqual(self.actions("thought_pool_expired"), [{"role_id": "shiroha", "count": 1}])
        self.assertTrue(logs.records[0].msg.startswith("thought_pool_expired "))


if __name__ == "__main__":
    unittest.main()
