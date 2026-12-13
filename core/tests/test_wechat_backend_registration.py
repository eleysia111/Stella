from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from stella import __main__ as entrypoint


class WeChatBackendRegistrationTest(unittest.TestCase):
    def test_padpro_remains_explicit_default_backend_factory(self) -> None:
        adapter = object()
        listener = object()
        with patch.object(entrypoint, "WeChatPadProAdapter", return_value=adapter) as adapter_factory, patch.object(
            entrypoint, "WeChatPadProSyncListener", return_value=listener
        ) as listener_factory:
            result = entrypoint._create_wechat_backend(
                "padpro",
                api_url="http://127.0.0.1:28062",
                sync_url="http://127.0.0.1:28089",
                credential="test-token",
                scope_prefix="wechatpadpro",
                data_dir=Path("C:/stella-data"),
            )
        self.assertEqual(result, (adapter, listener, None))
        adapter_factory.assert_called_once()
        listener_factory.assert_called_once()

    def test_wechatauto_backend_registers_runtime_components(self) -> None:
        components = SimpleNamespace(adapter=object(), listener=object())
        with patch.object(
            entrypoint, "create_wechat_auto_components", return_value=components
        ) as factory, patch.dict("os.environ", {"STELLA_WECHATAUTO_SESSIONS": "test"}, clear=False):
            result = entrypoint._create_wechat_backend(
                "wechatauto",
                api_url="",
                sync_url="",
                credential="",
                scope_prefix="wechatauto",
                data_dir=Path("C:/stella-data"),
            )
        self.assertEqual(result, (components.adapter, components.listener, components))
        settings = factory.call_args.args[0]
        self.assertEqual(settings.sessions, ("test",))
        self.assertEqual(settings.scope_prefix, "wechatauto")
        self.assertEqual(factory.call_args.kwargs["data_dir"], Path("C:/stella-data"))

    def test_unknown_backend_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "invalid_environment:STELLA_WECHAT_BACKEND"):
            entrypoint._create_wechat_backend(
                "other",
                api_url="",
                sync_url="",
                credential="",
                scope_prefix="test",
                data_dir=Path("C:/stella-data"),
            )


if __name__ == "__main__":
    unittest.main()
