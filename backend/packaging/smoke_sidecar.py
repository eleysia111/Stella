"""Bounded source/frozen sidecar acceptance using temporary, offline data only."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

BACKEND = Path(__file__).resolve().parents[1]


@contextmanager
def offline_provider():
    """只绑定 loopback 的受控上游，验收不访问真实供应商。"""
    observed = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            observed.append((self.path, self.headers.get("Authorization")))
            payload = json.dumps({"data": [{"id": "smoke-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", observed
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
        assert not worker.is_alive(), "offline provider did not exit"


class SidecarProcess:
    def __init__(self, command, data_dir, *, cwd, env):
        self.key = secrets.token_urlsafe(48)
        self.frames = queue.Queue()
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.process = subprocess.Popen([*command, "--data-dir", str(data_dir)], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
        self.readers = []
        for stream, sink, frames in ((self.process.stdout, self.stdout, self.frames),
                                     (self.process.stderr, self.stderr, None)):
            def consume(stream=stream, sink=sink, frames=frames):
                while True:
                    line = stream.readline(8193)
                    if not line:
                        break
                    if len(sink) < 65536:
                        sink.extend(line)
                    if frames is not None:
                        frames.put(line)
                if frames is not None:
                    frames.put(None)
            thread = threading.Thread(target=consume, daemon=True)
            thread.start()
            self.readers.append(thread)

    def send(self, value):
        self.process.stdin.write(json.dumps(value).encode() + b"\n")
        self.process.stdin.flush()

    def frame(self, timeout=60):
        try:
            raw = self.frames.get(timeout=timeout)
        except queue.Empty:
            self.kill()
            raise AssertionError("sidecar protocol deadline exceeded") from None
        assert raw is not None, "sidecar exited before a protocol frame"
        value = json.loads(raw)
        assert isinstance(value, dict) and value["protocol"] == 1
        assert self.key.encode() not in raw
        return value

    def start(self):
        self.send({"type": "init", "protocol": 1, "api_key": self.key})
        value = self.frame()
        assert value["type"] == "ready", value
        assert value["base_url"].startswith("http://127.0.0.1:")
        assert value["api_prefix"] == "/api/v1"
        assert value["capabilities"]["mode"] == "desktop-local"
        self.base_url = value["base_url"]
        return value

    def request(self, path, *, method="GET", data=None, key=None, content_type="application/json", expected=200):
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode()
        request = urllib.request.Request(self.base_url + "/api/v1" + path, data=data, method=method,
            headers={"X-API-Key": self.key if key is None else key, "Content-Type": content_type})
        # Ignore inherited proxies; acceptance is exclusively loopback.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(request, timeout=10)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            assert response.status == expected, (path, response.status, raw[:500])
            if response.headers.get("content-type", "").startswith("application/json"):
                return json.loads(raw)
            return raw

    def stop(self, *, eof=False):
        if eof:
            self.process.stdin.close()
        else:
            self.send({"type": "shutdown", "protocol": 1})
        value = self.frame(timeout=12)
        assert value["type"] == "stopped", value
        self.wait(expected=0)

    def wait(self, expected):
        try:
            result = self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.kill()
            raise AssertionError("sidecar did not exit within host deadline") from None
        for reader in self.readers:
            reader.join(timeout=1)
        assert result == expected, (result, expected)
        assert self.key.encode() not in self.stdout + self.stderr
        assert not self.stderr, "sidecar stderr must contain no raw diagnostics"
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def kill(self):
        if self.process.poll() is None:
            # Even a failed assertion first gives the protocol EOF cleanup path
            # a chance. PyInstaller onefile owns a bootloader parent and child.
            if not self.process.stdin.closed:
                self.process.stdin.close()
            try:
                self.process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                                   capture_output=True, timeout=10, check=False)
                else:
                    self.process.kill()
                self.process.wait(timeout=10)
        for reader in self.readers:
            reader.join(timeout=2)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def imported_role(avatar):
    files = {
        "manifest.json": json.dumps({"stella_spec_version": "1.0.0", "role_id": "sidecar-smoke",
            "name": "本地验收角色", "version": "1.0.0", "author": "smoke", "description": "offline",
            "created_at": "2026-11-11T12:00:00+08:00"}).encode(),
        "persona/prompt.txt": "我是本地验收角色。".encode(), "persona/rules.yaml": b"rules: []\n",
        "world/schedule.yaml": b"schedule: []\n", "world/places.yaml": b"places: []\n",
        "assets/avatar.png": avatar,
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return stream.getvalue()


def run_smoke(command, environment):
    children = []
    with tempfile.TemporaryDirectory(prefix="stella-sidecar-") as temporary:
        root = Path(temporary)
        cwd = root / "empty-cwd"
        cwd.mkdir()
        def child(directory="data"):
            value = SidecarProcess(command, root / directory, cwd=cwd, env=environment)
            children.append(value)
            return value
        try:
            first = child()
            ready = first.start()
            assert first.request("/settings", key="wrong", expected=401)["error"]["code"] == "UNAUTHORIZED"
            settings = first.request("/settings")["data"]
            assert settings["api"]["apiKeyConfigured"] is True
            assert first.request("/settings/api")["data"]["apiKeyConfigured"] is True
            assert first.request("/settings/api", method="POST", data={"apiKey": ""})["data"]["apiKeyConfigured"] is True
            assert first.request("/settings", method="POST", data={"api": {"apiKey": ""}})["data"]["api"]["apiKeyConfigured"] is True
            state = first.request("/system/state")["data"]
            assert state["active_role_id"] == "shiroha"
            assert state["onboarding"]["backend_ok"] and not state["onboarding"]["provider_ready"]
            channel = first.request("/status")["data"]["stella_service"]["details"]["capabilities"]["groups"]["channel"]
            assert set(channel) == {"normalize", "send_text", "send_sticker", "media_understanding"}
            assert all(item["state"] == "disabled" and item["reason"] == "desktop_local_mode"
                       for item in channel.values())
            assert first.request("/roles/shiroha/persona")["data"]["text"]
            avatar = first.request("/roles/shiroha/assets/avatar")
            assert avatar.startswith(b"\x89PNG")
            illustration = first.request("/roles/shiroha/assets/illustration")
            assert illustration[:4] == b"RIFF" and illustration[8:12] == b"WEBP"
            # 用户指定 baiyu.webp 的原始摘要；不依赖前端保留迁移前素材。
            assert hashlib.sha256(illustration).hexdigest() == "48bed813ea43b5ef7fadfcc110331c825dcb20fa3c33337404209fa6abc6ee7d"
            unsaved_secret = "sidecar-unsaved-secret-" + secrets.token_hex(16)
            before_settings = first.request("/settings")["data"]
            with offline_provider() as (endpoint, observed):
                probe = first.request("/settings/providers/test", method="POST", data={
                    "mode": "models", "type": "openai", "endpoint": endpoint,
                    "apiKey": unsaved_secret, "selected_model": None, "provider_id": None})
            assert probe["data"]["models"] == [{"id": "smoke-model", "name": "smoke-model"}]
            assert observed == [("/v1/models", "Bearer " + unsaved_secret)]
            assert unsaved_secret not in json.dumps(probe)
            assert first.request("/settings")["data"] == before_settings
            world = first.request("/roles/shiroha/world/world")["data"]["content"]
            assert "shiroha" in world
            world_state = first.request("/roles/shiroha/scope/desktop/world-state")["data"]
            assert world_state["role_id"] == "shiroha" and world_state["now"].endswith("+08:00")
            assert "restricted_slots" in world_state and "slot_definition" in world_state
            assert first.request("/roles/shiroha/scope/desktop/companion-mood")["data"]["expression"] is None
            assert first.request("/roles/shiroha/scope/desktop/companion-bonding", expected=404)["error"]["code"] == "BONDING_NOT_AVAILABLE"
            for suffix in ("world-state", "companion-mood", "companion-bonding"):
                assert first.request("/roles/shiroha/scope/unbound/" + suffix, expected=409)["error"]["code"] == "ROLE_SCOPE_UNBOUND"
            for method, suffix in (("GET", ""), ("POST", "/refresh")):
                empty = first.request("/contacts/empty/impression" + suffix + "?role_id=shiroha&scope_id=desktop", method=method)
                assert empty["data"]["impression"] is None and empty["data"]["reason"] == "insufficient_facts"
            duplicate = child()
            duplicate.send({"type": "init", "protocol": 1, "api_key": duplicate.key})
            assert duplicate.frame()["error"]["code"] == "DATA_DIR_IN_USE"
            duplicate.wait(expected=1)
            other = child("other-data")
            assert other.start()["base_url"] != ready["base_url"]
            other.stop(eof=True)
            # Save an offline-only provider; activating it makes no model call.
            provider_secret = "sidecar-provider-secret-" + secrets.token_hex(16)
            first.request("/settings/providers", method="POST", expected=201, data={
                "id": "offline", "name": "Offline", "type": "openai",
                "endpoint": "http://127.0.0.1:1/v1", "apiKey": provider_secret, "selected_model": "offline-model"})
            applied = first.request("/settings/active-provider", method="PUT", data={"provider_id": "offline"})
            assert applied["data"]["applied"] is True
            imported = first.request("/roles/import", method="POST", data=imported_role(avatar),
                                     content_type="application/zip", expected=201)
            assert imported["data"]["role"]["role_id"] == "sidecar-smoke"
            job = first.request("/roles/sidecar-smoke/activate", method="POST", expected=202)["data"]["job_id"]
            end = time.monotonic() + 15
            while True:
                value = first.request("/system/jobs/" + job)["data"]
                if value["status"] in {"succeeded", "failed"}:
                    break
                assert time.monotonic() < end, "role activation deadline exceeded"
                time.sleep(0.05)
            assert value["status"] == "succeeded", value
            assert first.request("/roles/shiroha/scope/desktop/world-state", expected=404)["error"]["code"] == "WORLD_NOT_CONFIGURED"
            assert first.request("/roles/sidecar-smoke/scope/desktop/world-state", expected=404)["error"]["code"] == "WORLD_NOT_CONFIGURED"
            assert first.request("/roles/sidecar-smoke/scope/desktop/companion-bonding", expected=404)["error"]["code"] == "BONDING_NOT_AVAILABLE"
            empty = first.request("/contacts/empty/impression/refresh?role_id=sidecar-smoke&scope_id=desktop", method="POST")
            assert empty["data"]["reason"] == "insufficient_facts"
            first.stop()
            resumed = child()
            resumed.start()
            assert resumed.request("/system/state")["data"]["active_role_id"] == "sidecar-smoke"
            saved = resumed.request("/settings")["data"]
            assert saved["active_provider_id"] == "offline" and saved["active_model"] == "offline-model"
            assert saved["applied"] is True
            assert saved["providers"][0]["apiKey"] == ""
            assert resumed.request("/roles/sidecar-smoke/persona")["data"]["text"] == "我是本地验收角色。"
            resumed.stop(eof=True)
            # A damaged persisted active package must fail; no default fallback.
            (root / "data/roles/sidecar-smoke/persona/prompt.txt").unlink()
            damaged = child()
            damaged.send({"type": "init", "protocol": 1, "api_key": damaged.key})
            assert damaged.frame()["error"]["code"] == "ACTIVE_ROLE_INVALID"
            damaged.wait(expected=1)
            for process in children:
                assert provider_secret.encode() not in process.stdout + process.stderr
                assert unsaved_secret.encode() not in process.stdout + process.stderr
            return {"status": "passed", "mode": "frozen" if command[0].lower().endswith(".exe") and len(command) == 1 else "source",
                    "checks": ["authentication", "real_core_resources", "data_lock", "random_ports",
                               "provider_persistence", "role_switch_persistence", "shutdown", "eof", "active_role_failure", "no_secret_output", "companion_routes", "companion_role_scope_isolation",
                               "bundled_illustration", "unsaved_provider_no_persistence"]}
        finally:
            for process in children:
                process.kill()


def _smoke_avatar(size=256):
    """纯色 PNG，只用标准库生成；发布版没有内置白羽头像可借（N13）。"""
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + bytes((225, 235, 246)) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


SMOKE_AVATAR = _smoke_avatar()


def _activate(process, role_id):
    job = process.request(f"/roles/{role_id}/activate", method="POST", expected=202)["data"]["job_id"]
    end = time.monotonic() + 30
    while True:
        value = process.request("/system/jobs/" + job)["data"]
        if value["status"] in {"succeeded", "failed"}:
            return value
        assert time.monotonic() < end, "role activation deadline exceeded"
        time.sleep(0.05)


def run_release_smoke(command, environment, role_card=None):
    """N13 发布版：没有角色时进待设置，只开放白名单；导入并启用后重启仍是该角色。"""
    children = []
    with tempfile.TemporaryDirectory(prefix="stella-sidecar-release-") as temporary:
        root = Path(temporary)
        cwd = root / "empty-cwd"
        cwd.mkdir()
        def child():
            value = SidecarProcess(command, root / "data", cwd=cwd, env=environment)
            children.append(value)
            return value
        try:
            first = child()
            first.start()
            assert first.request("/settings", key="wrong", expected=401)["error"]["code"] == "UNAUTHORIZED"
            state = first.request("/system/state")["data"]
            assert state["setup_required"] is True and state["active_role_id"] is None, state
            assert first.request("/roles")["data"]["total"] == 0
            assert first.request("/settings")["data"]["api"]["apiKeyConfigured"] is True
            for path in ("/memory/episodes", "/contacts"):
                assert first.request(path, expected=409)["error"]["code"] == "SETUP_REQUIRED", path
            # 发布版不带白羽：编写类接口放行，但角色不存在。
            assert first.request("/roles/shiroha/persona", expected=404)["error"]["code"] == "ROLE_NOT_FOUND"
            assert first.request("/roles/import", method="POST", data=imported_role(SMOKE_AVATAR),
                                 content_type="application/zip", expected=201)["data"]["role"]["role_id"] == "sidecar-smoke"
            checks = ["authentication", "setup_state", "setup_gate", "import_activate", "restart_persistence", "shutdown", "eof"]
            target = "sidecar-smoke"
            if role_card is not None:
                card = first.request("/roles/import", method="POST", data=role_card.read_bytes(),
                                     content_type="application/zip", expected=201)["data"]["role"]["role_id"]
                target = card
                checks.append("role_card")
            value = _activate(first, target)
            assert value["status"] == "succeeded", value
            state = first.request("/system/state")["data"]
            assert state["setup_required"] is False and state["active_role_id"] == target, state
            assert first.request(f"/roles/{target}/persona")["data"]["text"]
            first.stop()
            resumed = child()
            resumed.start()
            state = resumed.request("/system/state")["data"]
            assert state["setup_required"] is False and state["active_role_id"] == target, state
            assert not (root / "data" / ".setup-role").exists()
            resumed.stop(eof=True)
            return {"status": "passed", "flavor": "release", "role": target, "checks": checks}
        finally:
            for process in children:
                process.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--core-root", type=Path)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--flavor", choices=("personal", "release"), default="personal")
    parser.add_argument("--role-card", type=Path, help="发布版：另外导入并启用这张角色卡（如白羽卡）")
    args = parser.parse_args()
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("STELLA_") and key not in {"PYTHONPATH", "PYTHONHOME"}}
    if args.exe:
        command = [str(args.exe.resolve(strict=True))]
    else:
        if args.core_root is None:
            parser.error("source smoke requires --core-root")
        environment["PYTHONPATH"] = os.pathsep.join((str(BACKEND), str(args.core_root.resolve(strict=True))))
        command = [str(args.python.resolve(strict=True)), "-m", "app.sidecar"]
    if args.flavor == "release":
        card = args.role_card.resolve(strict=True) if args.role_card else None
        result = run_release_smoke(command, environment, card)
    else:
        result = run_smoke(command, environment)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
