"""K60 D28 §1.1 and §10.2–10.3: WeChat video preflight gates."""

import pytest

from test_k50_bilibili import service


def settings(*, enabled=True, watch_frames=True):
    return lambda _role: {
        "enabled": enabled,
        "sources": {"bilibili": {"enabled": enabled, "watch_frames": watch_frames}},
    }


@pytest.mark.parametrize("enabled", [False, True])
def test_wechat_watch_is_independent_of_surfing_toggle_and_login_state(tmp_path, enabled):
    value, _upstream, _clock = service(tmp_path, settings=settings(enabled=enabled))
    value._state["login_state"] = "logged_in"
    value._login = {"state": "waiting"}

    assert value.wechat_watch_guard("shiroha") is None


def test_watch_frames_is_the_wechat_enable_switch(tmp_path):
    value, _upstream, _clock = service(tmp_path, settings=settings(watch_frames=False))

    assert value.wechat_watch_guard("shiroha") == "disabled"


def test_budget_and_pause_prevent_wechat_watch(tmp_path):
    value, _upstream, clock = service(tmp_path, settings=settings())
    value._state["hour"] = {"key": int(clock() // 3600), "used": 51}
    assert value.wechat_watch_guard("shiroha") == "budget"

    value._state["hour"]["used"] = 0
    value._state.update(paused_until=clock() + 3600, pause_reason="risk_control")
    assert value.wechat_watch_guard("shiroha") == "paused"


def test_short_link_failure_falls_back_to_k48_when_not_paused_or_out_of_budget(tmp_path, monkeypatch):
    value, _upstream, _clock = service(tmp_path, settings=settings())
    monkeypatch.setattr(value, "expand_short", lambda *_args, **_kwargs: ("short_link", None))

    result = value.wechat_preview("https://b23.tv/abc123", "shiroha", False, 9999999999)

    assert result == {"legacy": True, "skip": "short_link"}


def test_short_link_failure_does_not_bypass_pause_for_k48(tmp_path, monkeypatch):
    value, _upstream, clock = service(tmp_path, settings=settings())
    monkeypatch.setattr(value, "expand_short", lambda *_args, **_kwargs: ("short_link", None))
    value._state.update(paused_until=clock() + 3600, pause_reason="risk_control")

    result = value.wechat_preview("https://b23.tv/abc123", "shiroha", False, 9999999999)

    assert result == {"status": "not_read", "skip": "paused"}
