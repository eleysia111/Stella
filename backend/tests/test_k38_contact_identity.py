"""K38 (D25): contact display names and avatars from the local WeChat cache.

Fake bridge, temporary data directory, in-memory fake avatars; no channel process."""
from __future__ import annotations

import logging
import threading

import pytest

from app import person_scope
from app.channel_identity import (
    MAX_AVATAR_BYTES, IdentityCache, IdentityResolver, groups_of, masked_name, sniff_image,
)
from test_wechat_channel import FRIEND, PRIMARY, ROOM, STRANGER, _connect, env, inbound  # noqa: F401 (fixture)

ROLE = "shiroha"
ROOM2 = "7654321@chatroom"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
SECRET_NAMES = ("老婆大人", "小白白", "阿明同学", "周末羽毛球", "第二个群")


class FakeContacts:
    """What the fake WeChat databases know; counts reads per ID."""

    def __init__(self) -> None:
        self.records = {
            PRIMARY: {"remark": "老婆大人", "nickname": "小白白"},
            FRIEND: {"nickname": "阿明同学", "avatar": PNG, "avatar_updated_at": "2026-12-05T08:00:00+00:00"},
            ROOM2: {"nickname": "第二个群"},
        }
        self.reads: dict[str, int] = {}
        self.gate: threading.Event | None = None
        self.started = threading.Event()
        self.lock = threading.Lock()

    def read_identities(self, account, entity_ids, *, database=None):
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        with self.lock:
            for item in entity_ids:
                self.reads[item] = self.reads.get(item, 0) + 1
            return {item: dict(self.records[item]) for item in entity_ids if item in self.records}


@pytest.fixture
def contacts(env):
    fake = FakeContacts()
    env.bridge.read_identities = fake.read_identities
    person_scope.GROUP_NAMES.clear()
    yield fake
    person_scope.GROUP_NAMES.clear()


def _manager(env):
    return env.app.state.channel_manager


def _settled(env):
    manager = _manager(env)
    env.wait(lambda: not manager._identity_pending)
    executor = manager._identity_executor
    if executor is not None:
        executor.submit(lambda: None).result(timeout=5)


def _seen(env, *items):
    """Make the role see these conversations (conversation records), then wait for names."""
    runtime = env.service.runtime
    for message in items:
        env.inject(message)
    env.wait(lambda: all(runtime.history.conversation_summary(
        scope_id="wechatauto", conversation_id=item.entity_id, entity_id=item.entity_id,
        role_id=runtime.config.role_id) is not None for item in items))
    _settled(env)


def _resolve(env, *ids, role_id=ROLE):
    return IdentityResolver(env.app, env.service.runtime, role_id).resolve(ids)


def test_name_precedence_masked_id_and_group_names(env, contacts):
    _connect(env)
    _seen(env, inbound("在吗", conversation=PRIMARY, message_id="k38-p"),
          inbound("hi", conversation=FRIEND, message_id="k38-f"),
          inbound("大家好", conversation=ROOM, sender=STRANGER, kind="group", message_id="k38-g"))
    # A group WeChat no longer knows falls back to the allowlist label, then to the masked ID.
    names = _resolve(env, PRIMARY, FRIEND, STRANGER, ROOM)
    assert (names[PRIMARY]["display_name"], names[PRIMARY]["display_name_source"]) == ("老婆大人", "channel_remark")
    assert (names[FRIEND]["display_name"], names[FRIEND]["display_name_source"]) == ("阿明同学", "channel_nickname")
    assert (names[STRANGER]["display_name"], names[STRANGER]["display_name_source"]) == ("微信用户 ··er03", "masked_id")
    assert (names[ROOM]["display_name"], names[ROOM]["kind"]) == ("测试群", "group")
    assert names[FRIEND]["avatar"]["url"] == f"/api/v1/contacts/{FRIEND}/avatar?role_id={ROLE}"
    assert names[PRIMARY]["avatar"] is None
    # WeChat's group name wins over the allowlist label once it is read.
    contacts.records[ROOM] = {"nickname": "周末羽毛球"}
    _manager(env).schedule_identity_refresh([ROOM], "start", force=True)
    _settled(env)
    assert _resolve(env, ROOM)[ROOM]["display_name"] == "周末羽毛球"
    assert masked_name("abcdef@chatroom") == "群聊 ··cdef"
    # The address book beats everything; the list carries the new fields and matches by remark.
    created = env.post("/contacts", params={"role_id": ROLE}, json={"name": "明明", "entity_id": FRIEND})
    assert created.status_code == 201, created.text
    assert created.json()["data"]["display_name"] == "明明"
    assert created.json()["data"]["display_name_source"] == "address_book"
    listed = env.get("/contacts/list", params={"role_id": ROLE}).json()["data"]["contacts"]
    friend = next(item for item in listed if item["entity_id"] == FRIEND)
    assert friend["display_name"] == friend["nickname"] == "明明" and friend["in_address_book"] is True
    assert friend["address_book_contact_id"] == created.json()["data"]["id"]
    by_remark = env.get("/contacts/list", params={"role_id": ROLE, "keyword": "老婆"}).json()["data"]["contacts"]
    assert [item["entity_id"] for item in by_remark] == [PRIMARY]


def test_other_role_gets_masked_names_and_no_avatar(env, contacts):
    _connect(env)
    _seen(env, inbound("hi", conversation=FRIEND, message_id="k38-v"))
    other = _resolve(env, FRIEND, role_id="another-role")[FRIEND]
    assert other["display_name_source"] == "masked_id" and other["avatar"] is None
    never = env.get("/contacts/wxid_never_seen1/avatar", params={"role_id": ROLE})
    no_avatar = env.get(f"/contacts/{STRANGER}/avatar", params={"role_id": ROLE})
    for response in (never, no_avatar):
        assert response.status_code == 404 and response.json()["error"]["code"] == "CONTACT_AVATAR_NOT_FOUND"


def test_avatar_route_etag_and_304(env, contacts):
    _connect(env)
    _seen(env, inbound("hi", conversation=FRIEND, message_id="k38-a"))
    response = env.get(f"/contacts/{FRIEND}/avatar", params={"role_id": ROLE})
    assert response.status_code == 200 and response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, no-cache"
    again = env.get(f"/contacts/{FRIEND}/avatar", params={"role_id": ROLE},
                    headers={"If-None-Match": response.headers["etag"]})
    assert again.status_code == 304 and again.content == b""


def test_account_change_purges_rows_and_files_and_k36_blocks_reads(env, contacts):
    _connect(env)
    _seen(env, inbound("hi", conversation=FRIEND, message_id="k38-c"))
    manager = _manager(env)
    cache = manager.identity_cache()
    ref = manager.current_account_ref()
    assert cache.rows(ref, [FRIEND])[FRIEND]["avatar_sha256"]
    assert list(cache.avatar_dir.iterdir())
    env.call(manager._remove_account_state, "wxid_self_account_ab12")
    assert cache.rows(ref, [FRIEND, PRIMARY, ROOM]) == {} and list(cache.avatar_dir.iterdir()) == []
    # While the K36 account check is failing nothing is read from WeChat.
    manager.status = "awaiting_account"
    before = dict(contacts.reads)
    manager.schedule_identity_refresh([FRIEND], "inbound")
    _settled(env)
    assert contacts.reads == before


def test_inbound_refresh_never_blocks_the_reply_and_reads_once_a_day(env, contacts):
    _connect(env)
    _settled(env)
    manager = _manager(env)
    manager.identity_cache().purge(manager.current_account_ref())  # FRIEND is due again
    adapter = env.bridge.components[-1].adapter
    contacts.gate = threading.Event()
    contacts.started.clear()
    reads = contacts.reads.get(FRIEND, 0)
    try:
        env.inject(inbound("你好呀", conversation=FRIEND, message_id="k38-b1"))
        env.wait(lambda: contacts.started.is_set())
        env.wait(lambda: any(item[1] == FRIEND for item in adapter.sent))  # replied while the read blocks
    finally:
        contacts.gate.set()
    _settled(env)
    assert contacts.reads[FRIEND] == reads + 1
    env.inject(inbound("还在吗", conversation=FRIEND, message_id="k38-b2"))
    env.wait(lambda: sum(item[1] == FRIEND for item in adapter.sent) >= 2)
    _settled(env)
    assert contacts.reads[FRIEND] == reads + 1  # within 24 hours: no second read


def test_avatar_files_are_checked_by_content(tmp_path):
    assert sniff_image(PNG) == "image/png" and sniff_image(JPEG) == "image/jpeg"
    assert sniff_image(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image(b"GIF89a" + b"\x00" * 10) is None
    assert sniff_image(b"<svg/>") is None
    assert sniff_image(PNG + b"\x00" * MAX_AVATAR_BYTES) is None
    from datetime import datetime, timezone
    cache = IdentityCache(tmp_path)
    now = datetime.now(timezone.utc)
    stored = cache.store("acct_x", ["a", "b", "c", "d"], {
        "a": {"avatar": PNG}, "b": {"avatar": b"not an image"}, "c": {"avatar": PNG + b"\x00" * MAX_AVATAR_BYTES},
        "d": {"avatar": PNG}}, now)
    rows = cache.rows("acct_x", ["a", "b", "c", "d"])
    assert stored == 2 and rows["b"]["avatar_sha256"] is None and rows["c"]["avatar_sha256"] is None
    assert rows["a"]["avatar_sha256"] == rows["d"]["avatar_sha256"]
    assert len(list(cache.avatar_dir.iterdir())) == 1  # same image stored once
    assert cache.due("acct_x", ["a", "z"], now) == ["z"]


def test_groups_a_person_spoke_in_newest_first(env, contacts):
    _connect(env)
    runtime = env.service.runtime
    env.inject(inbound("第一个群里说话", conversation=ROOM, sender=FRIEND, kind="group", message_id="k38-g1"))
    env.wait(lambda: groups_of(runtime, ROLE, FRIEND))
    # A group outside the allowlist only shows up in imported history; write one record directly.
    from datetime import datetime, timedelta, timezone
    from stella.history import ConversationMessage
    later = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    runtime.history.append(ConversationMessage(
        message_id="k38-g2", scope_id="wechatauto", conversation_id=ROOM2, entity_id=ROOM2, role="user",
        text="第二个群里说话", occurred_at=later, sender_id=FRIEND,
        metadata={"conversation_kind": "group"}), role_id=ROLE)
    assert len(groups_of(runtime, ROLE, FRIEND)) == 2
    assert [group for group, _ in groups_of(runtime, ROLE, FRIEND)] == [ROOM2, ROOM]
    env.inject(inbound("只在私聊", conversation=PRIMARY, message_id="k38-g3"))
    _settled(env)
    assert groups_of(runtime, ROLE, PRIMARY) == []
    _manager(env).schedule_identity_refresh([ROOM2], "start", force=True)
    _settled(env)
    assert _resolve(env, ROOM2)[ROOM2]["display_name"] == "第二个群"


def test_memory_entities_follow_entity_ids_and_resolve_each_id_once(env, contacts, monkeypatch):
    _connect(env)
    _seen(env, inbound("hi", conversation=FRIEND, message_id="k38-m"))
    created = env.post("/memory", params={"role_id": ROLE}, json={
        "title": "打球", "content": "阿明周末打球", "layer": "semantic", "entity_ids": [FRIEND, STRANGER]})
    assert created.status_code == 201, created.text
    items = env.get("/memory", params={"role_id": ROLE}).json()["data"]["items"]
    item = next(entry for entry in items if entry["content"] == "阿明周末打球")
    assert [entry["entity_id"] for entry in item["entities"]] == item["entity_ids"] == [FRIEND, STRANGER]
    assert item["entities"][0]["display_name"] == "阿明同学"
    calls = []
    cache = _manager(env).identity_cache()
    original = cache.rows
    monkeypatch.setattr(cache, "rows", lambda ref, ids: (calls.append(1), original(ref, ids))[1])
    payload = {"items": [{"entity_ids": [FRIEND]} for _ in range(50)]}
    IdentityResolver(env.app, env.service.runtime, ROLE).attach(payload)
    assert len(calls) == 1 and all(entry["entities"][0]["display_name"] == "阿明同学" for entry in payload["items"])


def test_names_never_reach_logs_or_the_diagnostics_export(env, contacts, caplog):
    caplog.set_level(logging.INFO)
    _connect(env)
    _seen(env, inbound("hi", conversation=FRIEND, message_id="k38-l"),
          inbound("在吗", conversation=PRIMARY, message_id="k38-l2"))
    assert "channel_identity_refreshed" in caplog.text
    exported = env.get("/diagnostics/export", params={"source": "all"})
    assert exported.status_code == 200, exported.text
    for name in SECRET_NAMES:
        assert name not in caplog.text and name not in exported.text
