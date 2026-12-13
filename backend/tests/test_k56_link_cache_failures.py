"""K56: the link cache keeps ``ok`` for a day and failures for at most 10 minutes; failures cached
before K56 are removed at startup. Fake DNS and fake HTTP only; nothing leaves the machine."""
from __future__ import annotations

import inspect
import json
import logging

from app import link_fetch, main
from app.link_fetch import LINK_FAILURE_CACHE_SECONDS, purge_failed_cache

from test_k48_link_fetch import PUBLIC, html, page, reader


def test_a_failure_is_fetched_again_after_ten_minutes(tmp_path):
    now = [1_000_000.0]
    dns = {"a.example.test": "192.168.1.1"}
    read, server = reader(tmp_path, {("a.example.test", "/p"): html(page())}, dns, wall_clock=lambda: now[0])
    url = "https://a.example.test/p"
    assert read(url)["status"] == "blocked_address"
    dns["a.example.test"] = PUBLIC
    now[0] += LINK_FAILURE_CACHE_SECONDS - 1
    assert read(url)["status"] == "blocked_address"  # still the same message's burst
    assert server.seen == []
    now[0] += 2
    assert read(url)["status"] == "ok"
    assert len(server.seen) == 1


def test_an_http_error_is_also_kept_ten_minutes_only(tmp_path):
    now = [1_000_000.0]
    routes = {("a.example.test", "/p"): html("busy", status=503)}
    read, server = reader(tmp_path, routes, {"a.example.test": PUBLIC}, wall_clock=lambda: now[0])
    url = "https://a.example.test/p"
    assert read(url)["status"] == "http_error" and read(url)["status"] == "http_error"
    assert len(server.seen) == 1
    routes[("a.example.test", "/p")] = html(page())
    now[0] += LINK_FAILURE_CACHE_SECONDS + 1
    assert read(url)["status"] == "ok"
    assert len(server.seen) == 2


def test_ok_is_still_served_from_the_cache_within_a_day(tmp_path):
    now = [1_000_000.0]
    read, server = reader(tmp_path, {("a.example.test", "/p"): html(page())}, {"a.example.test": PUBLIC},
                          wall_clock=lambda: now[0])
    url = "https://a.example.test/p"
    assert read(url)["status"] == "ok"
    now[0] += 24 * 3600 - 1
    assert read(url)["status"] == "ok"
    assert len(server.seen) == 1


def _write(directory, name, value):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.json"
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


def test_startup_purge_removes_only_failure_entries(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    links = tmp_path / "media_cache" / "links"
    good = _write(links, "a" * 64, {"status": "ok", "title": "t", "text": "x", "fetched_at": 1.0})
    blocked = _write(links, "b" * 64, {"status": "blocked_address", "fetched_at": 1.0})
    failed = _write(links, "c" * 64, {"status": "http_error", "fetched_at": 1.0})
    broken = _write(links, "d" * 64, "{not json")
    other = _write(tmp_path / "media_cache" / "stickers", "e" * 64, {"status": "http_error"})
    assert purge_failed_cache(tmp_path) == 2
    assert good.exists() and broken.exists() and other.exists()
    assert not blocked.exists() and not failed.exists()
    assert "link_cache_purged count=2" in caplog.text
    assert purge_failed_cache(tmp_path) == 0
    assert purge_failed_cache(tmp_path / "missing") == 0


def test_the_purge_runs_at_startup_after_the_data_upgrade():
    source = inspect.getsource(main)
    upgrade = source.index("person_scope.run_startup_migration")
    purge = source.index("run_in_threadpool(purge_failed_cache, runtime.data_dir)")
    assert upgrade < purge
    assert link_fetch.LINK_CACHE_SECONDS == 24 * 3600 and LINK_FAILURE_CACHE_SECONDS == 600
