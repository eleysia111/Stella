"""Desktop K52 (Q28): Stella's own HTTP requests never go through a port proxy.

A local HTTP server stands in for the upstream; the "proxy" (environment and a simulated
Windows system proxy) points at a closed port, so a request that used it would fail."""
from __future__ import annotations

import ast
import json
import socket
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from stella import net
from stella.media import wechat_emoji
from stella.providers import OpenAICompatibleProvider, TextGenerationRequest

ROOT = Path(__file__).resolve().parents[1]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._reply(b"\x89PNG-made-up", "image/png")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"choices": [{"message": {"content": "直连成功"}, "finish_reason": "stop"}]}).encode()
        self._reply(body, "application/json")

    def _reply(self, body, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class NoProxyTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        dead = f"http://127.0.0.1:{_closed_port()}"
        proxies = {"http": dead, "https": dead}
        self.patches = [
            mock.patch.dict("os.environ", {"HTTP_PROXY": dead, "HTTPS_PROXY": dead, "http_proxy": dead,
                                           "https_proxy": dead, "NO_PROXY": "", "no_proxy": ""}),
            # The Windows system proxy as urllib reads it (registry) — pointing at the dead port.
            mock.patch("urllib.request.getproxies", return_value=proxies),
            mock.patch("urllib.request.proxy_bypass", return_value=False),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.server.shutdown()
        self.server.server_close()

    def test_plain_urllib_would_have_used_the_dead_proxy(self):
        with self.assertRaises(OSError):
            urllib.request.urlopen(self.base + "/x", timeout=3)

    def test_the_sticker_fetch_goes_direct(self):
        with mock.patch.object(wechat_emoji, "allowed_url", return_value=True):
            data = wechat_emoji.default_http_get(self.base + "/emoji", timeout=3, max_bytes=1024)
        self.assertEqual(data, b"\x89PNG-made-up")

    def test_a_model_call_goes_direct(self):
        provider = OpenAICompatibleProvider(self.base + "/v1", "k", timeout_seconds=5, retry_attempts=0)
        output = provider.complete(TextGenerationRequest(messages=({"role": "user", "content": "hi"},), model="m"))
        self.assertEqual(output, "直连成功")

    def test_net_helpers_go_direct(self):
        with net.urlopen(self.base + "/x", timeout=3) as response:
            self.assertEqual(response.status, 200)


class GuardTest(unittest.TestCase):
    """No module may open an HTTP connection except through ``stella.net``."""

    def test_no_bare_urlopen_or_build_opener(self):
        offenders = []
        # The shipped package. ``tools/`` holds manual live-test scripts that are not packaged.
        for path in sorted((ROOT / "stella").rglob("*.py")):
            if path == ROOT / "stella" / "net.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "urllib.request":
                    names = {alias.name for alias in node.names} & {"urlopen", "build_opener"}
                    if names:
                        offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {sorted(names)}")
                elif isinstance(node, ast.Attribute) and node.attr in {"urlopen", "build_opener"} \
                        and isinstance(node.value, ast.Attribute) and node.value.attr == "request":
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} urllib.request.{node.attr}")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                        and node.func.attr in {"Client", "AsyncClient", "get", "post", "stream", "request"} \
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx" \
                        and not any(k.arg == "trust_env" and isinstance(k.value, ast.Constant)
                                    and k.value.value is False for k in node.keywords):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} httpx without trust_env=False")
        self.assertEqual(offenders, [])

    def test_the_guard_catches_a_new_bare_call(self):
        sample = "import urllib.request\nurllib.request.urlopen('http://x')\n"
        tree = ast.parse(sample)
        hits = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "urlopen"
                and isinstance(n.value, ast.Attribute) and n.value.attr == "request"]
        self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main()
