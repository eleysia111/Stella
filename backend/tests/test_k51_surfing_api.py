"""K51 (D27 §5): surfing settings and the thought list through the API.

Real API and Core, fake bridge and fake model only; temporary data directory. Addresses are made up."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app import surfing
from stella.surfing.pool import ThoughtPool
from test_wechat_channel import env  # noqa: F401 (fixture)

PATH = "/roles/shiroha/surfing"
BILIBILI_DEFAULT = {"enabled": False, "zones": [], "up_uids": [], "daily_read_limit": 5, "watch_frames": True,
                    "native_video": False, "native_video_daily_limit": 3, "native_video_ready": False,
                    "login_state": "anonymous", "logged_in_at": None, "paused_until": None, "pause_reason": None,
                    "watch": {"max_height": 360, "max_download_mb": 48, "fetch_seconds": 120, "max_minutes": 10,
                              "frame_count": 0, "model_timeout_seconds": 240}}


def _data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"]


def _error(response):
    assert response.status_code == 422, response.text
    return response.json()["error"]


def test_defaults_are_off_and_counts_are_zero(env):
    assert _data(env.get(PATH)) == {
        "enabled": False, "daily_share_limit": 2,
        "sources": {"user_shared": {"enabled": True}, "bilibili": BILIBILI_DEFAULT},
        "thought_counts": {"pending": 0, "shared": 0, "expired": 0}}


def test_patch_changes_only_what_was_sent_and_reaches_core(env):
    assert _data(env.patch(PATH, json={"enabled": True}))["enabled"] is True
    value = _data(env.patch(PATH, json={"daily_share_limit": 0, "sources": {"user_shared": {"enabled": False}}}))
    assert (value["enabled"], value["daily_share_limit"], value["sources"]) == (
        True, 0, {"user_shared": {"enabled": False}, "bilibili": BILIBILI_DEFAULT})
    assert _data(env.get(PATH))["daily_share_limit"] == 0
    # Core reads the same document at its next use; no restart.
    provided = surfing.make_settings_provider(env.app)("shiroha")
    assert provided["enabled"] is True and provided["daily_share_limit"] == 0


def test_bad_bodies_are_surfing_settings_invalid_and_change_nothing(env):
    env.patch(PATH, json={"enabled": True})
    for body, field in (({"daily_share_limit": 6}, "daily_share_limit"), ({"daily_share_limit": -1}, "daily_share_limit"),
                        ({"daily_share_limit": True}, "daily_share_limit"), ({"daily_share_limit": 1.5}, "daily_share_limit"),
                        ({"enabled": "yes"}, "enabled"), ({"thought_counts": {}}, "thought_counts"),
                        ({"surprise": 1}, "surprise"), ({"sources": []}, "sources"),
                        ({"sources": {"rss": {"enabled": True}}}, "sources.rss"),
                        ({"sources": {"bilibili": {"login_state": "logged_in"}}}, "sources.bilibili.login_state"),
                        ({"sources": {"bilibili": {"paused_until": None}}}, "sources.bilibili.paused_until"),
                        ({"sources": {"bilibili": {"zones": [1, 2, 3, 4, 5, 6]}}}, "sources.bilibili.zones"),
                        ({"sources": {"bilibili": {"zones": ["1"]}}}, "sources.bilibili.zones"),
                        ({"sources": {"bilibili": {"up_uids": [123]}}}, "sources.bilibili.up_uids"),
                        ({"sources": {"bilibili": {"up_uids": ["1" * 21]}}}, "sources.bilibili.up_uids"),
                        ({"sources": {"bilibili": {"up_uids": ["space.bilibili.com/1"]}}}, "sources.bilibili.up_uids"),
                        ({"sources": {"bilibili": {"daily_read_limit": 0}}}, "sources.bilibili.daily_read_limit"),
                        ({"sources": {"bilibili": {"daily_read_limit": 11}}}, "sources.bilibili.daily_read_limit"),
                        ({"sources": {"user_shared": {"enabled": 1}}}, "sources.user_shared.enabled"),
                        ({"sources": {"user_shared": {"enabled": True, "x": 1}}}, "sources.user_shared.x"),
                        ([1, 2], "body")):
        error = _error(env.patch(PATH, json=body))
        assert error["code"] == "SURFING_SETTINGS_INVALID", body
        assert error["details"]["field"] == field, body
    error = _error(env.client.patch("/api/v1" + PATH, content=b"{not json", headers={"content-type": "application/json"}))
    assert error["code"] == "SURFING_SETTINGS_INVALID"
    assert _data(env.get(PATH))["enabled"] is True and _data(env.get(PATH))["daily_share_limit"] == 2


def test_an_unknown_role_is_role_not_found(env):
    for response in (env.get("/roles/nobody/surfing"), env.patch("/roles/nobody/surfing", json={"enabled": True}),
                     env.get("/roles/nobody/surfing/thoughts")):
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "ROLE_NOT_FOUND"


def _seed(env):
    pool = ThoughtPool(env.service.runtime.store)
    now = datetime.now(timezone.utc)
    for index, url in enumerate(("https://example.test/a", "https://example.test/b", "https://example.test/c")):
        item, _ = pool.add(role_id="shiroha", source="user_shared", url=url, title=f"标题{index}", excerpt="正文摘录不外传",
                           thought=f"想法{index}", from_entity_id="wxid_sender", now=now + timedelta(seconds=index))
    pool.record_share("shiroha", item.thought_id, "wxid_other", via="proactive", now=now)
    pool.add(role_id="other_role", source="user_shared", url="https://example.test/z", title="别的角色", excerpt="e",
             thought="t", from_entity_id=None, now=now)
    return item


def test_thoughts_list_newest_first_without_excerpt_or_people(env):
    shared = _seed(env)
    items = _data(env.get(PATH + "/thoughts"))["items"]
    assert [item["title"] for item in items] == ["标题2", "标题1", "标题0"]
    assert set(items[0]) == {"thought_id", "source", "title", "thought", "url", "status", "shared_count",
                             "created_at", "expires_at", "watched"}
    assert (items[0]["thought_id"], items[0]["status"], items[0]["shared_count"]) == (shared.thought_id, "shared", 1)
    text = str(items)
    assert "正文摘录不外传" not in text and "wxid_" not in text and "别的角色" not in text
    assert [i["title"] for i in _data(env.get(PATH + "/thoughts", params={"status": "pending", "limit": 1}))["items"]] == ["标题1"]
    assert _data(env.get(PATH))["thought_counts"] == {"pending": 2, "shared": 1, "expired": 0}
    for params in ({"status": "gone"}, {"limit": 0}, {"limit": 101}):
        assert env.get(PATH + "/thoughts", params=params).status_code == 422


def test_a_saved_change_is_logged_with_role_and_switch_only(env):
    env.patch(PATH, json={"enabled": True, "daily_share_limit": 4})
    items = [item for item in env.app.state.runtime_log_buffer.snapshot() if item["message"] == "surfing_settings_updated"]
    assert items and items[-1]["detail"] == {"role_id": "shiroha", "enabled": True}


def test_bilibili_settings_round_trip_and_the_login_state_is_read_only(env):
    value = _data(env.patch(PATH, json={"sources": {"bilibili": {
        "enabled": True, "zones": [17, 17, 36], "up_uids": ["12345"], "daily_read_limit": 10}}}))
    assert value["sources"]["bilibili"] == {**BILIBILI_DEFAULT, "enabled": True, "zones": [17, 36],
                                            "up_uids": ["12345"], "daily_read_limit": 10, "watch_frames": True}
    assert _data(env.patch(PATH, json={"sources": {"bilibili": {"zones": []}}}))["sources"]["bilibili"]["zones"] == []
    assert _data(env.get(PATH))["sources"]["bilibili"]["up_uids"] == ["12345"]
