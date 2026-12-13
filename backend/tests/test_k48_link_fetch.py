"""Desktop K48 (Q23): the link reader. Fake DNS and fake HTTP only; nothing leaves the machine."""
from __future__ import annotations

import json
import logging
import socket

import httpx
import pytest

from app import link_fetch
from app.link_fetch import LINK_MAX_BODY_BYTES, LINK_TEXT_MAX_CHARS, LinkReader, address_allowed, extract

PUBLIC = "93.184.216.34"
PUBLIC_2 = "93.184.216.35"


def resolver(table):
    def resolve(host, port, type=0):
        if host not in table:
            raise socket.gaierror("no such host")
        values = table[host] if isinstance(table[host], list) else [table[host]]
        return [(socket.AF_INET6 if ":" in value else socket.AF_INET, socket.SOCK_STREAM, 6, "", (value, port))
                for value in values]
    return resolve


def page(title="一篇文章", body="<p>第一段。</p><p>第二段。</p>"):
    return f"<html><head><title>{title}</title><script>var x='脚本'</script></head><body>{body}</body></html>"


class Server:
    """Answers by the Host header; records which address each request really went to."""

    def __init__(self, routes):
        self.routes = routes
        self.seen = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.headers["host"], request.url.host, request.extensions.get("sni_hostname")))
        route = self.routes[(request.headers["host"], request.url.path)]
        return route(request) if callable(route) else route


def reader(tmp_path, routes, dns, **kwargs):
    server = Server(routes)
    return LinkReader(tmp_path / "links", resolver=resolver(dns), transport=httpx.MockTransport(server),
                      **kwargs), server


def html(text, status=200, headers=None):
    return httpx.Response(status, headers={"content-type": "text/html; charset=utf-8", **(headers or {})},
                          content=text.encode("utf-8"))


def test_a_public_page_is_read_through_the_checked_address(tmp_path):
    read, server = reader(tmp_path, {("news.example.test", "/a/1"): html(page())},
                          {"news.example.test": PUBLIC})
    result = read("https://news.example.test/a/1?token=secret")
    assert result == {"status": "ok", "title": "一篇文章", "text": "第一段。\n第二段。",
                      "final_url": "https://news.example.test/a/1?token=secret"}  # K49: Core cleans it
    # Connected to the resolved address; the name rides in Host and SNI.
    assert server.seen == [("news.example.test", PUBLIC, "news.example.test")]


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "172.16.0.9", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "239.255.255.250", "255.255.255.255", "::1", "fe80::1", "fc00::1", "ff02::1", "::",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "2002:7f00:0001::1", "64:ff9b::a00:1",
    "2001:0:4136:e378:8000:63bf:80ff:fffe",  # Teredo hiding 127.0.0.1
])
def test_internal_addresses_are_refused_before_any_connection(tmp_path, address):
    read, server = reader(tmp_path, {}, {"inside.example.test": address})
    assert read("http://inside.example.test/")["status"] == "blocked_address"
    assert server.seen == []
    literal = f"[{address}]" if ":" in address else address
    assert read(f"http://{literal}/")["status"] == "blocked_address"
    assert not address_allowed(address)


def test_a_name_with_any_internal_address_is_refused(tmp_path):
    read, server = reader(tmp_path, {}, {"mixed.example.test": [PUBLIC, "127.0.0.1"]})
    assert read("http://mixed.example.test/")["status"] == "blocked_address" and server.seen == []
    assert address_allowed(PUBLIC) and address_allowed("2606:4700::1111")


def test_every_redirect_hop_is_checked_again(tmp_path):
    routes = {("short.example.test", "/x"): httpx.Response(302, headers={"location": "http://inside.example.test/admin"}),
              ("inside.example.test", "/admin"): html(page("不该读到"))}
    read, server = reader(tmp_path, routes, {"short.example.test": PUBLIC, "inside.example.test": "192.168.0.2"})
    assert read("https://short.example.test/x")["status"] == "blocked_address"
    assert [host for host, _ip, _sni in server.seen] == ["short.example.test"]


def test_a_short_link_is_followed_to_its_page(tmp_path):
    routes = {("b23.example.test", "/abc"): httpx.Response(301, headers={"location": "https://www.example.test/video/1"}),
              ("www.example.test", "/video/1"): httpx.Response(302, headers={"location": "/video/1/"}),
              ("www.example.test", "/video/1/"): html(page("视频标题", "<p>简介</p>"))}
    read, server = reader(tmp_path, routes, {"b23.example.test": PUBLIC, "www.example.test": PUBLIC_2})
    assert read("https://b23.example.test/abc") == {"status": "ok", "title": "视频标题", "text": "简介",
                                                     # K49: where it landed, for the thought pool
                                                     "final_url": "https://www.example.test/video/1/"}
    assert [ip for _host, ip, _sni in server.seen] == [PUBLIC, PUBLIC_2, PUBLIC_2]


def test_more_than_three_redirects_give_up(tmp_path):
    routes = {("loop.example.test", f"/{n}"): httpx.Response(302, headers={"location": f"/{n + 1}"}) for n in range(5)}
    read, server = reader(tmp_path, routes, {"loop.example.test": PUBLIC})
    assert read("http://loop.example.test/0")["status"] == "http_error"
    assert len(server.seen) == 4


def test_too_large_pages_stop_reading(tmp_path):
    declared = html(page(), headers={"content-length": str(LINK_MAX_BODY_BYTES + 1)})
    streamed = httpx.Response(200, headers={"content-type": "text/html"},
                              stream=httpx.ByteStream(b"<p>" + b"x" * (LINK_MAX_BODY_BYTES + 10)))
    read, _ = reader(tmp_path, {("a.example.test", "/"): declared, ("b.example.test", "/"): streamed},
                     {"a.example.test": PUBLIC, "b.example.test": PUBLIC})
    assert read("http://a.example.test/")["status"] == "too_large"
    assert read("http://b.example.test/")["status"] == "too_large"


def test_only_html_and_plain_text_are_read(tmp_path):
    routes = {("a.example.test", "/x.pdf"): httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"),
              ("a.example.test", "/x.json"): httpx.Response(200, headers={"content-type": "application/json"}, content=b"{}"),
              ("a.example.test", "/x.txt"): httpx.Response(200, headers={"content-type": "text/plain"},
                                                          content="纯文本  内容".encode("utf-8"))}
    read, _ = reader(tmp_path, routes, {"a.example.test": PUBLIC})
    assert read("http://a.example.test/x.pdf")["status"] == "not_html"
    assert read("http://a.example.test/x.json")["status"] == "not_html"
    assert read("http://a.example.test/x.txt") == {"status": "ok", "title": "", "text": "纯文本 内容",
                                                    "final_url": "http://a.example.test/x.txt"}


def test_errors_and_logins(tmp_path):
    routes = {("a.example.test", "/login"): html("no", 403), ("a.example.test", "/gone"): html("no", 404)}
    read, _ = reader(tmp_path, routes, {"a.example.test": PUBLIC})
    assert read("http://a.example.test/login")["status"] == "needs_login"
    assert read("http://a.example.test/gone")["status"] == "http_error"
    assert read("http://nowhere.example.test/")["status"] == "http_error"
    for bad in ("ftp://a.example.test/", "javascript:alert(1)", "http://user:pw@a.example.test/", "http:///x",
                "http://a.example.test:99999/"):
        assert read(bad)["status"] == "invalid_url"


def test_a_slow_page_times_out_inside_the_budget(tmp_path):
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    read, _ = reader(tmp_path, {("slow.example.test", "/"): slow}, {"slow.example.test": PUBLIC})
    assert read("http://slow.example.test/")["status"] == "timeout"

    ticks = iter([0.0, 11.0])  # the budget is spent before the first connection
    read, server = reader(tmp_path, {("late.example.test", "/"): html(page())}, {"late.example.test": PUBLIC},
                          clock=lambda: next(ticks, 11.0))
    assert read("http://late.example.test/")["status"] == "timeout" and server.seen == []


def test_results_are_cached_for_a_day_by_hash_without_the_address(tmp_path):
    now = [1_000_000.0]
    read, server = reader(tmp_path, {("a.example.test", "/p"): html(page())}, {"a.example.test": PUBLIC},
                          wall_clock=lambda: now[0])
    url = "https://a.example.test/p?token=secret-value"
    assert read(url)["status"] == "ok" and read(url)["status"] == "ok"
    assert len(server.seen) == 1
    (cached,) = (tmp_path / "links").iterdir()
    stored = cached.read_text(encoding="utf-8")
    assert "secret-value" not in stored and "a.example.test" not in stored and "<p>" not in stored
    assert set(json.loads(stored)) == {"status", "title", "text", "fetched_at"}
    now[0] += 24 * 3600 + 1
    read(url)
    assert len(server.seen) == 2


def test_timeouts_are_not_cached(tmp_path):
    def slow(request):
        raise httpx.ConnectTimeout("slow", request=request)
    read, server = reader(tmp_path, {("a.example.test", "/"): slow}, {"a.example.test": PUBLIC})
    read("http://a.example.test/")
    read("http://a.example.test/")
    assert len(server.seen) == 2


def test_the_diagnostic_names_the_host_only(tmp_path, caplog):
    from app.runtime_logs import RuntimeLogBuffer
    read, _ = reader(tmp_path, {("a.example.test", "/p"): html(page())}, {"a.example.test": PUBLIC})
    with caplog.at_level(logging.INFO, logger="stella.desktop.link_fetch"):
        read("https://a.example.test/p?token=secret-value")
    (record,) = [item for item in caplog.records if item.getMessage().startswith("link_fetch ")]
    assert record.host == "a.example.test" and record.status == "ok" and record.chars == len("第一段。\n第二段。")
    buffer = RuntimeLogBuffer()
    buffer.append_record(record)
    (entry,) = buffer.snapshot()
    text = json.dumps(entry, ensure_ascii=False)
    assert "secret-value" not in text and "/p" not in text and "第一段" not in text
    assert entry["message"] == "link_fetch"
    assert entry["detail"]["host"] == "a.example.test" and entry["detail"]["status"] == "ok"


def test_extraction_skips_scripts_and_keeps_description():
    body = ("<html><head><meta charset='gbk'><title> 标题 </title><meta name='description' content='页面简介'>"
            "<style>.a{}</style></head><body><nav>导航</nav><script>alert(1)</script><p>正文</p></body></html>")
    title, text = extract(body.encode("gbk"), "text/html")
    assert title == "标题" and text.startswith("页面简介\n") and "正文" in text
    assert "alert" not in text and ".a{}" not in text
    _title, long_text = extract(("<p>" + "字" * 10_000 + "</p>").encode(), "text/html; charset=utf-8")
    assert len(long_text) == LINK_TEXT_MAX_CHARS


def test_the_reader_is_wired_into_the_full_service():
    import inspect
    from app import channel_host, wechat_channel
    assert "read_link" in inspect.signature(channel_host.build_full_service).parameters
    assert "make_link_reader(" in inspect.getsource(wechat_channel)
    assert link_fetch.make_link_reader("D:/data").cache_dir.as_posix().endswith("media_cache/links")
    assert link_fetch.make_link_reader(None).cache_dir is None
