"""K52 (Q28): every HTTP client in the API leaves directly — never via HTTP(S)_PROXY or the
Windows system proxy. Fails on a bare ``urlopen`` / ``build_opener`` without an empty
``ProxyHandler``, and on an httpx client or call without ``trust_env=False``."""
from __future__ import annotations

import ast
import asyncio
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

BACKEND = Path(__file__).resolve().parents[1]
SCANNED = ("app", "packaging", "tools")
HTTPX_CALLS = {"Client", "AsyncClient", "get", "post", "put", "patch", "delete", "stream", "request"}


def _offenders(source: str, name: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source, filename=name)):
        if isinstance(node, ast.ImportFrom) and node.module == "urllib.request":
            if {alias.name for alias in node.names} & {"urlopen"}:
                found.append(f"{name}:{node.lineno} imports urlopen")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        attr = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if attr == "urlopen":
            found.append(f"{name}:{node.lineno} urlopen")
        elif attr == "build_opener":
            first = node.args[0] if node.args else None
            direct = (isinstance(first, ast.Call) and getattr(first.func, "attr", getattr(first.func, "id", ""))
                      == "ProxyHandler" and len(first.args) == 1 and isinstance(first.args[0], ast.Dict)
                      and not first.args[0].keys)
            if not direct:
                found.append(f"{name}:{node.lineno} build_opener without ProxyHandler({{}})")
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "httpx" \
                and attr in HTTPX_CALLS:
            if not any(k.arg == "trust_env" and isinstance(k.value, ast.Constant) and k.value.value is False
                       for k in node.keywords):
                found.append(f"{name}:{node.lineno} httpx.{attr} without trust_env=False")
    return found


def test_no_client_in_the_api_reads_a_proxy():
    offenders = []
    for folder in SCANNED:
        for path in sorted((BACKEND / folder).rglob("*.py")):
            offenders += _offenders(path.read_text(encoding="utf-8"), str(path.relative_to(BACKEND)))
    assert offenders == []


@pytest.mark.parametrize("source", [
    "import urllib.request\nurllib.request.urlopen('http://x')\n",
    "from urllib.request import urlopen\n",
    "import urllib.request\nurllib.request.build_opener()\n",
    "import httpx\nhttpx.Client(timeout=3)\n",
    "import httpx\nhttpx.AsyncClient(trust_env=True)\n",
    "import httpx\nhttpx.get('http://x')\n",
])
def test_the_guard_catches_new_offenders(source):
    assert _offenders(source, "sample.py")


@pytest.mark.parametrize("source", [
    "import urllib.request\nurllib.request.build_opener(urllib.request.ProxyHandler({}))\n",
    "import httpx\nhttpx.Client(trust_env=False, timeout=3)\n",
])
def test_the_guard_accepts_direct_clients(source):
    assert _offenders(source, "sample.py") == []


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_args):
        pass


def test_trust_env_false_ignores_proxy_variables(monkeypatch):
    """The behaviour the guard relies on: with a dead proxy in the environment, a
    ``trust_env=False`` client still reaches the server directly."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{probe.getsockname()[1]}"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, dead)
    monkeypatch.setenv("NO_PROXY", "")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        with httpx.Client(trust_env=False, timeout=3) as client:
            assert client.get(url).text == "ok"

        async def call():
            async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
                return (await client.get(url)).text
        assert asyncio.run(call()) == "ok"
        with pytest.raises(httpx.HTTPError), httpx.Client(timeout=3) as client:
            client.get(url)  # the default client would have used the dead proxy
    finally:
        server.shutdown()
        server.server_close()
