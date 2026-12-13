"""K50 (D27 §6): the Bilibili source. Fake upstream only (``httpx.MockTransport``); nothing
reaches Bilibili. BV numbers are zeros, UIDs and cookies are made up."""
from __future__ import annotations

import base64
import io
import json
import logging
import zipfile
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from app import bilibili
from app.bilibili import BilibiliService, ReadOnlyViolation, Unavailable, check_request
from app.link_fetch import LinkReader
from test_wechat_channel import env  # noqa: F401 (fixture)


def _ours(records):
    """What the app records: the loggers the runtime log listens on (the sidecar's root handler is a
    NullHandler, so a library's own request lines are dropped)."""
    return "\n".join(f"{r.getMessage()} {r.__dict__}" for r in records
                     if r.name in {"stella", "stella_desktop_api"} or r.name.startswith("stella."))

BV = "BV0000000000"
BV2 = "BV0000000001"
SECRET = "SESSDATA-made-up-0000"
QR_URL = "https://passport.example.test/qr?key=made-up"
IMG = "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png"
SUB = "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png"
_FERNET = Fernet(Fernet.generate_key())


class Clock:
    def __init__(self, start=1_800_000_000.0):
        self.now = start
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Upstream:
    """Answers by path. ``codes[path]`` overrides the envelope code; ``http[path]`` the HTTP status."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.codes: dict[str, list[int]] = {}
        self.http: dict[str, int] = {}
        self.poll_codes = [86101]
        self.logged_in_cookie = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.http:
            return httpx.Response(self.http[path], text="blocked")
        queued = self.codes.get(path)
        code = queued.pop(0) if queued else 0
        data: object = {}
        headers = {}
        if path.endswith("/finger/spi"):
            data = {"b_3": "buvid3-made-up", "b_4": "buvid4-made-up"}
        elif path.endswith("/nav"):
            data = {"wbi_img": {"img_url": IMG, "sub_url": SUB}}
            code = code or -101
        elif path.endswith("/popular") or path.endswith("/ranking/v2"):
            data = {"list": [{"bvid": BV, "title": "钓鱼日记", "desc": "海边钓鱼", "tname": "生活"},
                             {"bvid": BV2, "title": "股票分析", "desc": "K 线", "tname": "财经"}]}
        elif path.endswith("/top/feed/rcmd"):
            data = {"item": [{"bvid": BV, "title": "推荐的视频", "owner": {"name": "UP"}}]}
        elif path.endswith("/arc/search"):
            data = {"list": {"vlist": [{"bvid": BV2, "title": "UP 的视频", "description": "简介"}]}}
        elif path.endswith("/web-interface/view"):
            data = {"title": "钓鱼日记", "desc": "今天在海边钓到一条大鱼。", "aid": 1, "cid": 2, "tname": "生活"}
        elif path.endswith("/reply/main"):
            data = {"replies": [{"content": {"message": f"热评{i}"}, "member": {"uname": "评论者"}} for i in range(7)]}
        elif path.endswith("/player/wbi/v2"):
            data = {"subtitle": {"subtitles": [{"subtitle_url": "//aisubtitle.hdslb.com/bfs/subtitle/x.json"}]}}
        elif path.endswith("/subtitle/x.json"):
            return httpx.Response(200, json={"body": [{"content": "字幕一"}, {"content": "字幕二"}]})
        elif path.endswith("/qrcode/generate"):
            data = {"url": QR_URL, "qrcode_key": "qrkey-made-up"}
        elif path.endswith("/qrcode/poll"):
            inner = self.poll_codes.pop(0) if self.poll_codes else 86101
            data = {"code": inner}
            if inner == 0 and self.logged_in_cookie:
                headers = [("set-cookie", f"SESSDATA={SECRET}; Path=/; Domain=.bilibili.com"),
                           ("set-cookie", "bili_jct=jct-made-up; Path=/; Domain=.bilibili.com"),
                           ("set-cookie", "DedeUserID=10000; Path=/; Domain=.bilibili.com")]
        return httpx.Response(200, json={"code": code, "message": "0", "data": data}, headers=headers)

    def paths(self):
        return [request.url.path for request in self.requests]


def service(tmp_path, upstream=None, clock=None, settings=None):
    upstream = upstream or Upstream()
    clock = clock or Clock()
    value = BilibiliService(tmp_path, encrypt=lambda text: _FERNET.encrypt(text.encode()).decode(),
                            decrypt=lambda text: _FERNET.decrypt(text.encode()).decode(),
                            settings=settings or (lambda role_id: {}), transport=httpx.MockTransport(upstream),
                            wall_clock=clock, sleep=clock.sleep)
    return value, upstream, clock


def browsing(**bilibili_settings):
    source = {"enabled": True, "zones": [], "up_uids": [], "daily_read_limit": 5, **bilibili_settings}
    return lambda role_id: {"enabled": True, "sources": {"bilibili": source}} if role_id == "shiroha" else {}


# ---- §6.4 read-only guarantee ------------------------------------------------------------
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_only_get_leaves(method):
    with pytest.raises(ReadOnlyViolation):
        check_request(method, "https://api.bilibili.com/x/web-interface/view")


@pytest.mark.parametrize("url", [
    "https://api.bilibili.com/x/web-interface/archive/like",       # a write endpoint
    "https://api.bilibili.com/x/web-interface/view/",              # not the exact path
    "http://api.bilibili.com/x/web-interface/view",                # not https
    "https://api.bilibili.com:8443/x/web-interface/view",
    "https://passport.bilibili.com/x/passport-login/web/exit",
    "https://aisubtitle.hdslb.com/bfs/subtitle/x.txt",
    "https://example.test/x/web-interface/view",
])
def test_anything_off_the_allowlist_is_refused(url):
    with pytest.raises(ReadOnlyViolation):
        check_request("GET", url)


def test_a_redirect_off_the_allowlist_is_refused_before_it_is_followed(tmp_path):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://example.test/collect"})
    value = BilibiliService(tmp_path, encrypt=str, decrypt=str, transport=httpx.MockTransport(handler),
                            wall_clock=Clock(), sleep=lambda s: None)
    with pytest.raises(ReadOnlyViolation):
        value._get("popular", kind="browse")
    assert len(requests) == 1 and "example.test" not in requests[0]


def test_wbi_signing_matches_a_fixed_example():
    keys = ("7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45")
    assert bilibili.mixin_key(*keys) == "ea1db124af3c7062474693fa704f4ff8"
    signed = bilibili.sign({"foo": "114", "bar": "514", "zab": 1919810}, *keys, wts=1702204169)
    assert signed["w_rid"] == "8f6f2b5b3d485fe1886cec6a0be8c5d4" and signed["wts"] == "1702204169"


def test_requests_carry_only_a_browser_agent_and_the_referer(tmp_path):
    value, upstream, _clock = service(tmp_path)
    value._get("popular", {"ps": 20}, kind="browse")
    headers = upstream.requests[0].headers
    assert headers["referer"] == "https://www.bilibili.com/" and headers["user-agent"].startswith("Mozilla/5.0")
    assert "stella" not in json.dumps(dict(headers)).casefold()


# ---- §6.1 budget ----------------------------------------------------------------------------
def test_at_most_sixty_requests_an_hour_ten_seconds_apart(tmp_path):
    """D28 §0 (user-accepted 2026-12-12): 60 an hour; outside a viewing session still 10 s apart."""
    value, upstream, clock = service(tmp_path)
    clock.now = 3600 * 500_000.0  # the top of an hour
    for _ in range(60):
        value._get("popular", kind="browse")
    assert all(gap >= 10 for gap in clock.slept) and len(clock.slept) == 59
    with pytest.raises(Unavailable) as refused:
        value._get("popular", kind="browse")
    assert refused.value.reason_code == "BUDGET_EXHAUSTED"
    assert len(upstream.requests) == 60
    clock.now = 3600 * 500_001.0
    value._get("popular", kind="browse")
    assert len(upstream.requests) == 61


def test_the_budget_is_kept_across_a_restart(tmp_path):
    value, _upstream, clock = service(tmp_path)
    clock.now = 3600 * 500_000.0
    for _ in range(55):
        value._get("popular", kind="browse")
    again, _upstream, _clock = service(tmp_path, clock=clock)
    assert again.remaining() == 5


def test_a_link_read_never_waits_past_its_time(tmp_path):
    value, upstream, clock = service(tmp_path)
    value._get("popular", kind="browse")
    assert value.read_link(f"https://www.bilibili.com/video/{BV}/", seconds=5) is None
    assert len(upstream.requests) == 1  # nothing else was sent


# ---- §6.5 pausing --------------------------------------------------------------------------
@pytest.mark.parametrize("trigger", ["http412", -352, -412])
def test_risk_control_pauses_the_source_for_a_day(tmp_path, trigger, caplog):
    value, upstream, clock = service(tmp_path)
    if trigger == "http412":
        upstream.http["/x/web-interface/popular"] = 412
    else:
        upstream.codes["/x/web-interface/popular"] = [trigger]
    with caplog.at_level(logging.INFO, logger="stella_desktop_api"), pytest.raises(bilibili.FetchFailed):
        value._get("popular", kind="browse")
    state = value.public_state()
    assert state["pause_reason"] == "risk_control" and state["paused_until"]
    with pytest.raises(Unavailable) as refused:
        value._get("view", {"bvid": BV}, kind="link")
    assert refused.value.reason_code == "PAUSED"
    assert len(upstream.requests) == 1
    paused = [r for r in caplog.records if r.getMessage().startswith("bilibili_paused")]
    assert paused and paused[0].reason == "risk_control"
    clock.now += 24 * 3600 + 1
    assert value.public_state()["paused_until"] is None
    value._get("view", {"bvid": BV}, kind="link")


def test_three_failures_in_a_row_pause_and_a_success_resets_the_count(tmp_path):
    value, upstream, _clock = service(tmp_path)
    upstream.http["/x/web-interface/popular"] = 503
    for _ in range(2):
        with pytest.raises(bilibili.FetchFailed):
            value._get("popular", kind="browse")
    value._get("view", {"bvid": BV}, kind="browse")
    for _ in range(2):
        with pytest.raises(bilibili.FetchFailed):
            value._get("popular", kind="browse")
    assert value.public_state()["paused_until"] is None
    with pytest.raises(bilibili.FetchFailed):
        value._get("popular", kind="browse")
    assert value.public_state()["pause_reason"] == "consecutive_failures"


def test_a_hidden_video_is_skipped_not_counted(tmp_path):
    value, upstream, _clock = service(tmp_path)
    upstream.codes["/x/web-interface/view"] = [62002, 62004, -404]
    for _ in range(3):
        assert value._video(BV, kind="browse", deadline=None) is None
    assert value.public_state()["paused_until"] is None


def test_signing_failure_retries_with_fresh_keys_once_then_pauses(tmp_path):
    value, upstream, _clock = service(tmp_path)
    upstream.codes["/x/space/wbi/arc/search"] = [-403, 0]
    value._signed("up_uploads", {"mid": "1"}, kind="browse")
    assert upstream.paths().count("/x/web-interface/nav") == 2  # keys fetched again before the retry
    upstream.codes["/x/space/wbi/arc/search"] = [-352, -403]
    with pytest.raises(bilibili.FetchFailed):
        value._signed("up_uploads", {"mid": "1"}, kind="browse")
    assert value.public_state()["pause_reason"] == "sign_failed"
    signed = [r for r in upstream.requests if r.url.path.endswith("/arc/search")][0]
    assert {"wts", "w_rid"} <= set(signed.url.params)


# ---- §6.3 / §6.4 QR login and credentials ------------------------------------------------
def _png(data_url):
    assert data_url.startswith("data:image/png;base64,")
    return base64.b64decode(data_url.split(",", 1)[1])


def test_login_end_to_end_keeps_the_cookies_encrypted_and_out_of_logs(tmp_path, caplog):
    value, upstream, clock = service(tmp_path)
    upstream.poll_codes = [86101, 86090, 0]
    with caplog.at_level(logging.DEBUG):
        started = value.start_login()
        assert _png(started["qr_image"]).startswith(b"\x89PNG")
        with pytest.raises(bilibili.LoginInProgress):
            value.start_login()
        assert value.poll_login(started["login_id"]) == {"state": "waiting"}  # too soon: not asked
        assert upstream.paths().count("/x/passport-login/web/qrcode/poll") == 0
        states = []
        for _ in range(3):
            clock.now += 10
            states.append(value.poll_login(started["login_id"])["state"])
        assert states == ["waiting", "scanned", "logged_in"]
    stored = (tmp_path / "surfing" / "bilibili.cred").read_bytes()
    assert SECRET.encode() not in stored and b"SESSDATA" not in stored
    state = value.public_state()
    assert state["login_state"] == "logged_in" and state["logged_in_at"]
    dumped = json.dumps(state) + (tmp_path / "surfing" / "bilibili-state.json").read_text(encoding="utf-8")
    logged = _ours(caplog.records)
    for secret in (SECRET, "jct-made-up", "qrkey-made-up", QR_URL, "10000"):
        assert secret not in dumped and secret not in logged
    with pytest.raises(bilibili.LoginNotFound):
        value.poll_login(started["login_id"])
    # Logged in: the cookie goes along to Bilibili, never anywhere else.
    value._get("view", {"bvid": BV}, kind="browse")
    assert SECRET in upstream.requests[-1].headers["cookie"]
    value.logout()
    assert not (tmp_path / "surfing" / "bilibili.cred").exists()
    assert value.public_state()["login_state"] == "anonymous"


def test_a_login_reserves_its_nineteen_requests_and_holds_browsing(tmp_path):
    value, upstream, clock = service(tmp_path)
    clock.now = 3600 * 500_000.0
    for _ in range(42):
        value._get("popular", kind="browse")
    with pytest.raises(Unavailable) as refused:
        value.start_login()  # 18 left < 19
    assert refused.value.reason_code == "BUDGET_EXHAUSTED" and refused.value.retry_at
    clock.now = 3600 * 500_001.0
    value.start_login()
    with pytest.raises(Unavailable) as held:
        value._get("popular", kind="browse")
    assert held.value.reason_code == "LOGIN_IN_PROGRESS"
    for _ in range(41):  # 60 - 1 (qr_generate) - 18 still held for the polls
        value._get("view", {"bvid": BV}, kind="link")
    with pytest.raises(Unavailable):
        value._get("view", {"bvid": BV}, kind="link")


def test_a_qr_code_is_asked_about_at_most_eighteen_times(tmp_path):
    value, upstream, clock = service(tmp_path)
    started = value.start_login()
    seen = []
    for _ in range(40):
        clock.now += 5
        seen.append(value.poll_login(started["login_id"])["state"])
        if seen[-1] == "expired":
            break
    assert seen[-1] == "expired"
    assert upstream.paths().count("/x/passport-login/web/qrcode/poll") <= 18


def test_logged_out_upstream_expires_the_login_and_deletes_the_file(tmp_path):
    value, upstream, clock = service(tmp_path)
    upstream.poll_codes = [0]
    started = value.start_login()
    clock.now += 10
    assert value.poll_login(started["login_id"]) == {"state": "logged_in"}
    upstream.codes["/x/web-interface/view"] = [-101]
    with pytest.raises(bilibili.FetchFailed):
        value._get("view", {"bvid": BV}, kind="browse")
    assert not (tmp_path / "surfing" / "bilibili.cred").exists()
    assert value.public_state()["login_state"] == "expired"


def test_an_unreadable_credential_file_is_deleted_and_counts_as_expired(tmp_path):
    value, _upstream, _clock = service(tmp_path)
    path = tmp_path / "surfing" / "bilibili.cred"
    path.parent.mkdir(parents=True)
    path.write_text("not-encrypted", encoding="ascii")
    value._state["login_state"] = "logged_in"
    value._get("view", {"bvid": BV}, kind="browse")
    assert not path.exists() and value.public_state()["login_state"] == "expired"


# ---- §6.1 browsing and K48 ------------------------------------------------------------------
def test_browsing_picks_by_her_interests_and_keeps_to_the_daily_limit(tmp_path):
    value, upstream, _clock = service(tmp_path, settings=browsing(daily_read_limit=1))
    found = value.browse("shiroha", ["fish", "钓鱼"])
    assert found["url"] == f"https://www.bilibili.com/video/{BV}/" and found["title"] == "钓鱼日记"
    assert found["excerpt"].startswith("今天在海边钓到一条大鱼。") and "热评4" in found["excerpt"]
    assert "热评5" not in found["excerpt"] and "评论者" not in found["excerpt"] and len(found["excerpt"]) <= 600
    assert "/x/player/wbi/v2" not in upstream.paths()  # anonymous: no subtitle
    count = len(upstream.requests)
    assert value.browse("shiroha", ["fish"]) is None
    assert len(upstream.requests) == count
    assert value.browse("other", []) is None  # off for this role: nothing sent


def test_browsing_uses_zones_then_up_uploads_and_skips_what_she_saw(tmp_path):
    value, upstream, _clock = service(tmp_path, settings=browsing(zones=[17], up_uids=["10000"]))
    first = value.browse("shiroha", [])
    assert "/x/space/wbi/arc/search" in upstream.paths() and first["url"].endswith(f"{BV2}/")
    second = value.browse("shiroha", [])
    assert "/x/web-interface/ranking/v2" in upstream.paths() and second["url"].endswith(f"{BV}/")


def test_logged_in_browsing_reads_the_subtitle(tmp_path):
    value, upstream, clock = service(tmp_path, settings=browsing())
    upstream.poll_codes = [0]
    started = value.start_login()
    clock.now += 10
    value.poll_login(started["login_id"])
    found = value.browse("shiroha", [])
    assert "/x/web-interface/wbi/index/top/feed/rcmd" in upstream.paths()
    assert "字幕一字幕二" in found["excerpt"]
    (subtitle,) = [r for r in upstream.requests if r.url.host == "aisubtitle.hdslb.com"]
    assert "cookie" not in subtitle.headers


def test_a_bilibili_link_is_read_through_the_api_not_the_page(tmp_path):
    value, upstream, _clock = service(tmp_path)
    pages = []
    reader = LinkReader(None, bilibili=value.read_link, resolver=lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))],
                        transport=httpx.MockTransport(lambda request: pages.append(request) or httpx.Response(
                            200, text="<title>page</title>", headers={"content-type": "text/html"})))
    result = reader(f"https://www.bilibili.com/video/{BV}/?spm_id_from=x")
    assert result["status"] == "ok" and result["title"] == "钓鱼日记" and "热评0" in result["text"]
    assert pages == [] and "/x/web-interface/view" in upstream.paths()
    value._state.update(paused_until=value._clock() + 3600, pause_reason="risk_control")
    result = reader(f"https://www.bilibili.com/video/{BV2}/")
    assert result["status"] == "ok" and result["title"] == "page" and len(pages) == 1


# ---- API --------------------------------------------------------------------------------------
def _install(env, upstream=None, clock=None):
    upstream = upstream or Upstream()
    clock = clock or Clock()
    runtime_dir = Path(env.app.state.stella_runtime.data_dir)
    desktop = env.app.state.desktop
    env.app.state.bilibili = BilibiliService(runtime_dir, encrypt=desktop.cipher.encrypt,
                                             decrypt=desktop.cipher.decrypt,
                                             transport=httpx.MockTransport(upstream), wall_clock=clock,
                                             sleep=clock.sleep)
    return upstream, clock


def test_login_routes_and_the_settings_view(env, caplog):
    upstream, clock = _install(env)
    upstream.poll_codes = [0]
    with caplog.at_level(logging.DEBUG):
        started = env.post("/surfing/bilibili/login")
        assert started.status_code == 200, started.text
        data = started.json()["data"]
        assert set(data) == {"login_id", "qr_image", "expires_at"}
        assert env.post("/surfing/bilibili/login").json()["error"]["code"] == "BILIBILI_LOGIN_IN_PROGRESS"
        assert env.get("/surfing/bilibili/login/nope").json()["error"]["code"] == "BILIBILI_LOGIN_NOT_FOUND"
        clock.now += 10
        assert env.get(f"/surfing/bilibili/login/{data['login_id']}").json()["data"] == {"state": "logged_in"}
        view = env.get("/roles/shiroha/surfing").json()["data"]["sources"]["bilibili"]
        assert view["login_state"] == "logged_in" and view["logged_in_at"]
        everything = json.dumps(view) + json.dumps(env.get("/system/logs").json() if env.get(
            "/system/logs").status_code == 200 else {})
        assert SECRET not in everything
        assert env.client.delete("/api/v1/surfing/bilibili/login").status_code == 204
    assert env.get("/roles/shiroha/surfing").json()["data"]["sources"]["bilibili"]["login_state"] == "anonymous"
    assert SECRET not in _ours(caplog.records)


def test_a_login_without_budget_or_while_paused_is_503(env):
    upstream, clock = _install(env)
    service_ = env.app.state.bilibili
    service_._state.update(paused_until=clock() + 100, pause_reason="risk_control")
    refused = env.post("/surfing/bilibili/login").json()["error"]
    assert (refused["code"], refused["details"]["reason_code"]) == ("BILIBILI_UNAVAILABLE", "PAUSED")
    assert refused["details"]["retry_at"]
    service_._state.update(paused_until=None, pause_reason=None)
    upstream.http["/x/passport-login/web/qrcode/generate"] = 500
    refused = env.post("/surfing/bilibili/login").json()["error"]
    assert refused["details"]["reason_code"] == "UPSTREAM_ERROR"
    assert upstream.paths() == ["/x/passport-login/web/qrcode/generate"]


def _members(response):
    try:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            return {name: archive.read(name) for name in archive.namelist()}
    except zipfile.BadZipFile:
        return {"body": response.content}


def test_the_credential_never_reaches_an_export(env):
    upstream, clock = _install(env)
    upstream.poll_codes = [0]
    data = env.post("/surfing/bilibili/login").json()["data"]
    clock.now += 10
    env.get(f"/surfing/bilibili/login/{data['login_id']}")
    assert (Path(env.app.state.stella_runtime.data_dir) / "surfing" / "bilibili.cred").exists()
    for path in ("/diagnostics/export", "/roles/shiroha/export"):
        response = env.get(path)
        for name, body in _members(response).items():
            assert "surfing/" not in name and "bilibili.cred" not in name
            assert SECRET.encode() not in body


def test_the_browser_and_the_link_reader_reach_the_full_service():
    import inspect

    from app import channel_host, wechat_channel
    assert "service.set_bilibili_browser(bilibili_browser)" in inspect.getsource(channel_host.build_full_service)
    source = inspect.getsource(wechat_channel)
    assert "bilibili=bilibili.read_link" in source and "make_settings_provider(self.app), bilibili.browse" in source
