"""Desktop K53 (Q28): TUN fake-ip addresses are reachable, local names are refused before DNS,
and b23.tv / bili2233.cn short links are expanded by the Bilibili client. Fake DNS and HTTP only."""
from __future__ import annotations

import httpx
import pytest

from app import bilibili
from app.bilibili import ReadOnlyViolation, check_request
from app.link_fetch import LinkReader, address_allowed, host_blocked
from tests.test_k48_link_fetch import html, page, reader, resolver
from tests.test_k50_bilibili import BV, Upstream, service

FAKE_IP = "198.18.0.92"


def test_a_fake_ip_answer_is_read(tmp_path):
    read, server = reader(tmp_path, {("mp.weixin.qq.com", "/s/abc"): html(page("公众号文章", "<p>正文第一段。</p>"))},
                          {"mp.weixin.qq.com": FAKE_IP})
    result = read("https://mp.weixin.qq.com/s/abc")
    assert result["status"] == "ok" and result["title"] == "公众号文章"
    assert server.seen == [("mp.weixin.qq.com", FAKE_IP, "mp.weixin.qq.com")]


@pytest.mark.parametrize("address", ["198.18.0.1", "198.19.255.254", FAKE_IP])
def test_the_whole_fake_ip_block_and_its_literals_are_allowed(tmp_path, address):
    assert address_allowed(address)
    read, server = reader(tmp_path, {(address, "/"): html(page())}, {})
    assert read(f"http://{address}/")["status"] == "ok"  # one rule for a name and a literal


@pytest.mark.parametrize("address", ["198.17.255.255", "198.20.0.1", "::ffff:192.168.1.1"])
def test_just_outside_the_block_is_still_judged_as_before(address):
    assert address_allowed(address) is (not address.startswith("::ffff"))


@pytest.mark.parametrize("url", ["http://192.168.1.1/", "http://10.0.0.1/", "http://127.0.0.1:8080/", "http://[::1]/",
                                 "http://169.254.169.254/latest", "http://[fc00::1]/"])
def test_internal_literals_are_still_refused(tmp_path, url):
    read, server = reader(tmp_path, {}, {})
    assert read(url)["status"] == "blocked_address" and server.seen == []


@pytest.mark.parametrize("host", ["router.lan", "intranet", "localhost", "printer.local", "nas.home",
                                  "git.corp", "box.home.arpa", "svc.internal", "wiki.intranet", "app.localhost",
                                  "LOCALHOST.", "Router.LAN"])
def test_local_names_are_refused_before_dns(tmp_path, host):
    asked = []
    lookup = resolver({host.rstrip(".").casefold(): FAKE_IP})
    read = LinkReader(tmp_path / "links", resolver=lambda *a, **k: asked.append(a) or lookup(*a, **k),
                      transport=httpx.MockTransport(lambda request: html(page("不该读到"))))
    assert read(f"http://{host}/")["status"] == "blocked_address"
    assert asked == [] and host_blocked(host)


def test_public_names_are_not_local():
    assert not any(host_blocked(name) for name in ("www.bilibili.com", "b23.tv", "mp.weixin.qq.com", "lan.example.com"))


# ---- short links ---------------------------------------------------------------------------
class ShortUpstream(Upstream):
    def __init__(self, location=f"https://www.bilibili.com/video/{BV}/?share_source=copy", status=302):
        super().__init__()
        self.location, self.status = location, status

    def __call__(self, request):
        if request.url.host in {"b23.tv", "bili2233.cn"}:
            self.requests.append(request)
            if self.status == 302:
                return httpx.Response(302, headers={"location": self.location})
            return httpx.Response(self.status, text="x")
        return super().__call__(request)


def _reader(value, pages):
    return LinkReader(None, bilibili=value.read_link, bilibili_short=value.expand_short,
                      resolver=lambda *a, **k: [(2, 1, 6, "", (FAKE_IP, 443))],
                      transport=httpx.MockTransport(lambda request: pages.append(request) or html(page("网页"))))


@pytest.mark.parametrize("short", ["https://bili2233.cn/vucQQ0W", "https://b23.tv/AbC123", "http://b23.tv/AbC123"])
def test_a_short_link_lands_on_the_video_read(tmp_path, short):
    value, upstream, clock = service(tmp_path, upstream=ShortUpstream())
    pages = []
    result = _reader(value, pages)(short)
    assert result["status"] == "ok" and result["title"] == "钓鱼日记"
    assert result["final_url"] == f"https://www.bilibili.com/video/{BV}/"  # share parameters dropped
    assert pages == []
    hosts = [(request.url.host, request.method) for request in upstream.requests]
    assert hosts[0] == (short.split("/")[2], "GET") and len([h for h in hosts if h[0] != "api.bilibili.com"]) == 1
    # One GET, never followed; counted in the hour; it does not hold back the view request
    # (view goes out at once; only a later extra like hot comments waits its 10 s gap).
    paths = [request.url.path for request in upstream.requests]
    assert paths[1] == "/x/web-interface/view"
    assert value._state["hour"]["used"] == len(paths) and len(clock.slept) <= len(paths) - 2


def test_a_short_link_that_does_not_land_on_a_video_is_reported(tmp_path, caplog):
    value, upstream, _clock = service(tmp_path, upstream=ShortUpstream(location="https://space.bilibili.com/1"))
    pages = []
    assert _reader(value, pages)("https://b23.tv/AbC123")["status"] == "short_link"
    assert pages == [] and len(upstream.requests) == 1
    value2, upstream2, _ = service(tmp_path / "b", upstream=ShortUpstream(status=404))
    assert _reader(value2, [])("https://b23.tv/AbC123")["status"] == "short_link"
    assert not value2._state.get("failures")  # an answer, not a network failure


def test_a_paused_client_leaves_the_short_link_to_the_page_reader(tmp_path):
    value, upstream, _clock = service(tmp_path, upstream=ShortUpstream())
    value._state.update(paused_until=value._clock() + 3600, pause_reason="risk_control")
    pages = []
    result = _reader(value, pages)("https://b23.tv/AbC123")
    assert result["status"] == "ok" and result["title"] == "网页" and upstream.requests == []
    assert [request.headers["host"] for request in pages] == ["b23.tv"]


def test_short_links_are_on_the_get_only_allowlist():
    assert check_request("GET", "https://b23.tv/AbC123") == ("b23.tv", "/AbC123")
    assert check_request("GET", "https://bili2233.cn/vucQQ0W") == ("bili2233.cn", "/vucQQ0W")
    for method, url in [("POST", "https://b23.tv/AbC123"), ("GET", "https://b23.tv/a/b"),
                        ("GET", "https://b23.tv/"), ("GET", "http://b23.tv/AbC123"),
                        ("GET", "https://evil.b23.tv/AbC123")]:
        with pytest.raises(ReadOnlyViolation):
            check_request(method, url)


def test_the_short_link_request_counts_in_the_hour_budget(tmp_path):
    value, upstream, _clock = service(tmp_path, upstream=ShortUpstream())
    value._state["hour"] = {"key": int(value._clock() // 3600), "used": bilibili.HOUR_LIMIT}
    pages = []
    _reader(value, pages)("https://b23.tv/AbC123")
    assert upstream.requests == []  # budget used up: no request; the page reader took it
    assert len(pages) >= 1
