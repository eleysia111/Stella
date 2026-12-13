"""K50b: Core's surfing rounds read the API's settings off the event loop.

``browse_bilibili_once`` used to call the settings provider (a DesktopStore read, i.e. a
``MemoryStore.transaction()``) and ``interest_tags()`` on the loop thread. The conftest
guard ``lock_discipline`` turns that into an AssertionError, which the provider swallowed
and logged as ``surfing_settings_read_failed`` — and the extra warnings pushed other
diagnostics out of the log window. This runs one round on the real loop with the guard on."""
from __future__ import annotations

import logging
import threading

from test_wechat_channel import _connect, env, inbound  # noqa: F401 (fixture)

PATH = "/roles/shiroha/surfing"


def _surfing_on(env):
    response = env.patch(PATH, json={"enabled": True, "sources": {"bilibili": {"enabled": True}}})
    assert response.status_code == 200, response.text


def _service(env):
    service = env.app.state.stella_service
    assert callable(getattr(service, "browse_bilibili_once", None))
    return service


async def _loop_thread():
    return threading.current_thread().name


def test_a_bilibili_round_reads_settings_off_the_loop(env, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    _connect(env)
    _surfing_on(env)
    service = _service(env)
    seen = {}

    def browser(role_id, interests):
        seen["browser"] = (role_id, list(interests))
        return None  # nothing due: no network, no thought

    def interests():
        seen["interests_thread"] = threading.current_thread().name
        return ["钓鱼"]
    monkeypatch.setattr(service, "_bilibili_browser", browser)
    monkeypatch.setattr(service, "bilibili_idle", lambda _now: True)
    monkeypatch.setattr(service, "interest_tags", interests)
    loop_thread = {}

    async def once():
        loop_thread["name"] = threading.current_thread().name
        return await service.browse_bilibili_once()
    assert env.call(once) is False
    messages = [record.getMessage() for record in caplog.records]
    assert not any(message.startswith("surfing_settings_read_failed") for message in messages), messages
    assert seen["browser"][0] == "shiroha" and seen["browser"][1] == ["钓鱼"]  # settings read as "on"
    assert seen["interests_thread"] != loop_thread["name"]


def test_after_a_reply_the_links_are_read_off_the_loop(env, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    _connect(env)
    _surfing_on(env)
    surfing = _service(env).surfing
    original = surfing.read_links
    calls = []

    def read_links(inputs):
        calls.append(threading.current_thread().name)
        return original(inputs)
    monkeypatch.setattr(surfing, "read_links", read_links)
    adapter = env.bridge.components[-1].adapter
    env.inject(inbound("在吗", message_id="msg-k50b"))
    env.wait(lambda: len(adapter.sent) == 1 and calls)
    loop_thread = env.call(_loop_thread)
    assert len(calls) == 1 and calls[0] != loop_thread
    messages = [record.getMessage() for record in caplog.records]
    assert not any(message.startswith(("surfing_settings_read_failed", "surfing_read_links_failed"))
                   for message in messages), messages
