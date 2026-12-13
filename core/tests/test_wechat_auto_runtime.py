from __future__ import annotations

import asyncio
import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from stella.adapters.wechatauto_runtime import (
    WeChatAutoSettings,
    _ReadyWeChatAutoListener,
    create_wechat_auto_components,
)


class _Database:
    instances = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.wxid = "wxid_self"
        self.closed = False
        type(self).instances.append(self)

    def group_name_to_id(self, name: str) -> str:
        return {"test": "test-room@chatroom"}.get(name, "")

    def get_self_info(self) -> dict[str, str]:
        return {"username": self.wxid}

    def close(self) -> None:
        self.closed = True


class _Adapter:
    instances = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.closed = False
        self._listener = None
        type(self).instances.append(self)

    def close(self) -> None:
        self.closed = True


class _Listener:
    def __init__(self, adapter, *, sessions, discover) -> None:
        self.adapter = adapter
        self.sessions = sessions
        self.discover = discover

    def capability_status(self):
        return {}

    async def run_forever(self, on_event, *, stop_event: asyncio.Event) -> None:
        await stop_event.wait()

    async def stop(self) -> None:
        return None

    async def reconnect(self) -> None:
        return None


class _Logger:
    console_handler = None


class WeChatAutoRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        _Database.instances.clear()
        _Adapter.instances.clear()

    def test_settings_require_explicit_whitelist_and_validate_interval(self) -> None:
        with patch.dict(os.environ, {"STELLA_WECHATAUTO_SESSIONS": " test, test ", "STELLA_WECHATAUTO_INTERVAL_SECONDS": "0.5"}, clear=True):
            settings = WeChatAutoSettings.from_environment(scope_prefix="wechatauto")
        self.assertEqual(settings.sessions, ("test",))
        self.assertEqual(settings.scope_prefix, "wechatauto")
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "missing_environment:STELLA_WECHATAUTO_SESSIONS"):
                WeChatAutoSettings.from_environment()
        with patch.dict(os.environ, {"STELLA_WECHATAUTO_SESSIONS": "test", "STELLA_WECHATAUTO_INTERVAL_SECONDS": "31"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "invalid_environment:STELLA_WECHATAUTO_INTERVAL_SECONDS"):
                WeChatAutoSettings.from_environment()

    def test_components_resolve_one_account_and_only_configured_sessions(self) -> None:
        class WxParam:
            ENABLE_FILE_LOGGER = True

        dependencies = (
            _Database,
            lambda: [{"account": "account-one"}],
            object,
            _Adapter,
            _Listener,
            WxParam,
            _Logger(),
        )
        settings = WeChatAutoSettings(sessions=("test",), account="account-one", scope_prefix="wechatauto")
        components = create_wechat_auto_components(
            settings, data_dir=Path("C:/stella-data"), dependencies=dependencies
        )
        self.assertEqual(components.listener._listener.sessions, ("test-room@chatroom",))
        self.assertFalse(components.listener._listener.discover)
        self.assertEqual(components.adapter.kwargs["scope_prefix"], "wechatauto")
        self.assertEqual(components.database.kwargs["account"], "account-one")
        self.assertFalse(WxParam.ENABLE_FILE_LOGGER)
        components.close()
        components.close()
        self.assertTrue(components.adapter.closed)
        self.assertTrue(components.database.closed)

    def test_ambiguous_account_selection_fails_before_database_creation(self) -> None:
        dependencies = (
            _Database,
            lambda: [{"account": "one"}, {"account": "two"}],
            object,
            _Adapter,
            _Listener,
            SimpleNamespace(ENABLE_FILE_LOGGER=True),
            _Logger(),
        )
        with self.assertRaisesRegex(RuntimeError, "wechat_account_selection_required"):
            create_wechat_auto_components(
                WeChatAutoSettings(sessions=("test",)),
                data_dir=Path("C:/stella-data"),
                dependencies=dependencies,
            )
        self.assertEqual(_Database.instances, [])

    def test_listener_readiness_tracks_running_database_thread(self) -> None:
        async def exercise() -> None:
            adapter = _Adapter()
            source_thread = threading.Thread(target=lambda: asyncio.run(asyncio.sleep(2)), daemon=True)
            source_thread.start()
            adapter._listener = SimpleNamespace(_thread=source_thread)
            wrapper = _ReadyWeChatAutoListener(_Listener(adapter, sessions=("test-room@chatroom",), discover=False), adapter)
            stop_event = asyncio.Event()
            task = asyncio.create_task(wrapper.run_forever(lambda _event: None, stop_event=stop_event))
            await wrapper.wait_until_ready(timeout_seconds=1)
            self.assertTrue(wrapper._ready.is_set())
            stop_event.set()
            await task
            source_thread.join(timeout=3)

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
