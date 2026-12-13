from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

from app.sidecar import DataDirectoryLock, SidecarError, parse_frame

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
spec = importlib.util.spec_from_file_location("sidecar_smoke", PACKAGING / "smoke_sidecar.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


@pytest.mark.parametrize("raw,code", [
    (b"[]\n", "INVALID_FRAME"), (b"not-json\n", "INVALID_FRAME"),
    (b'{}\n', "PROTOCOL_UNSUPPORTED"),
    (b'{"type":"init","protocol":true,"api_key":"secret"}\n', "PROTOCOL_UNSUPPORTED"),
    (b'{"type":"init","protocol":2,"api_key":"secret"}\n', "PROTOCOL_UNSUPPORTED"),
    (b'{"type":"init","protocol":1,"api_key":"secret"}\n', "API_KEY_INVALID"),
    (b'{"type":"init","protocol":1}\n', "INVALID_FRAME"),
    (b'{"type":"init","protocol":1,"protocol":1,"api_key":"secret"}\n', "INVALID_FRAME"),
    (b"x" * 8193, "FRAME_TOO_LARGE"), (b"{}", "INVALID_FRAME"),
    (b"\xff\n", "INVALID_FRAME"),
], ids=lambda value: value if isinstance(value, str) else None)
def test_protocol_rejects_invalid_frames_without_echo(raw, code):
    with pytest.raises(SidecarError, match=f"^{code}$"):
        parse_frame(raw, init=True)


def test_protocol_accepts_only_bounded_init_and_shutdown():
    key = "x" * 48
    assert parse_frame(json.dumps({"type": "init", "protocol": 1, "api_key": key}).encode() + b"\n", init=True)["api_key"] == key
    assert parse_frame(b'{"type":"shutdown","protocol":1}\n', init=False)["type"] == "shutdown"
    with pytest.raises(SidecarError):
        parse_frame(b'{"type":"shutdown","protocol":1,"api_key":"extra"}\n', init=False)


def test_data_directory_lock_and_paths(tmp_path):
    first = DataDirectoryLock(tmp_path / "data")
    first.acquire()
    try:
        with pytest.raises(SidecarError, match="DATA_DIR_IN_USE"):
            DataDirectoryLock(tmp_path / "data").acquire()
    finally:
        first.release()
    second = DataDirectoryLock(tmp_path / "data")
    second.acquire()
    second.release()
    for path in ("relative", Path(__file__).resolve().parents[1] / "app" / "invalid-data"):
        with pytest.raises(SidecarError, match="DATA_DIR_INVALID"):
            DataDirectoryLock(path).acquire()
    file = tmp_path / "file"
    file.write_text("x")
    with pytest.raises(SidecarError, match="DATA_DIR_INVALID"):
        DataDirectoryLock(file).acquire()


def process_environment():
    import stella
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join((str(PACKAGING.parent), str(Path(stella.__file__).resolve().parents[1])))
    env["STELLA_DATA_DIR"] = "ignored-production-path"
    env["STELLA_API_KEY"] = "invalid-inherited-key"
    env["STELLA_ROLE_PROMPT"] = "ignored-production-prompt"
    return env


def lightweight_host(*, build_delay=0, start_delay=0, stop_delay=0, noise=False):
    """Fault-only processes need stdio/socket supervision, not Core schema setup."""
    return textwrap.dedent(f"""
        import asyncio, os, sys, time
        from types import ModuleType, SimpleNamespace
        from app import sidecar
        class Service:
            runtime = SimpleNamespace(close=lambda: None)
            async def start(self):
                if {noise!r}:
                    os.write(1, b'native-output-secret\\n')
                    os.write(2, b'native-error-secret\\n')
                    sys.__stdout__.write('raw-output-secret\\n'); sys.__stdout__.flush()
                    sys.__stderr__.write('raw-error-secret\\n'); sys.__stderr__.flush()
                    if os.name == 'nt':
                        import ctypes
                        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                        kernel.GetStdHandle.argtypes = [ctypes.c_ulong]
                        kernel.GetStdHandle.restype = ctypes.c_void_p
                        kernel.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
                        message = ctypes.create_string_buffer(b'win32-output-secret\\n')
                        written = ctypes.c_ulong()
                        for number in (-11, -12):
                            kernel.WriteFile(kernel.GetStdHandle(number & 0xffffffff), message,
                                             len(message.value), ctypes.byref(written), None)
                await asyncio.sleep({start_delay!r})
            async def stop(self):
                await asyncio.sleep({stop_delay!r})
        def build_service(path):
            time.sleep({build_delay!r})
            return Service()
        class Server:
            started = False
            should_exit = False
            def __init__(self, config): pass
            async def serve(self, sockets):
                self.started = True
                while not self.should_exit: await asyncio.sleep(.01)
        core = ModuleType('stella'); core.__file__ = sidecar.__file__
        runtime = ModuleType('app.sidecar_runtime')
        runtime.build_service = build_service; runtime.RuntimeStartupError = RuntimeError
        api = ModuleType('app.main'); api.API_PREFIX = '/api/v1'; api.create_app = lambda **kw: None
        http = ModuleType('uvicorn'); http.Server = Server; http.Config = lambda *a, **kw: None
        sys.modules.update({{'stella': core, 'app.sidecar_runtime': runtime, 'app.main': api, 'uvicorn': http}})
    """)


@pytest.mark.parametrize("raw,code", [
    (b"", "INIT_REQUIRED"),
    (b'{"type":"init","protocol":2,"api_key":"never-echo-this"}\n', "PROTOCOL_UNSUPPORTED"),
    (b"x" * 8193, "FRAME_TOO_LARGE"),
    (b"[" * 1500 + b"0" + b"]" * 1500 + b"\n", "INVALID_FRAME"),
], ids=["eof", "protocol", "too-large", "deep-json"])
def test_protocol_process_failure_exit_and_redaction(tmp_path, raw, code):
    result = subprocess.run([sys.executable, "-m", "app.sidecar", "--data-dir", str(tmp_path)],
        input=raw, env=process_environment(), cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"]["code"] == code
    assert b"never-echo-this" not in result.stdout + result.stderr
    assert not result.stderr


def test_init_timeout_is_bounded(tmp_path):
    command = [sys.executable, "-c", "from app import sidecar; sidecar.INIT_TIMEOUT=.1; raise SystemExit(sidecar.main())"]
    process = smoke.SidecarProcess(command, tmp_path / "data", cwd=tmp_path, env=process_environment())
    try:
        assert process.frame(timeout=5)["error"]["code"] == "INIT_TIMEOUT"
        process.wait(expected=1)
    finally:
        process.kill()


@pytest.mark.parametrize("arguments", [[], ["--data-dir", "relative"], ["--api-key", "never-echo"]])
def test_invalid_cli_arguments_are_structured(tmp_path, arguments):
    result = subprocess.run([sys.executable, "-m", "app.sidecar", *arguments],
        env=process_environment(), cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"]["code"] == "INVALID_ARGUMENTS"
    assert b"never-echo" not in result.stdout + result.stderr


def test_startup_timeout_without_eof(tmp_path):
    command = [sys.executable, "-c", lightweight_host(build_delay=30) + "sidecar.STARTUP_TIMEOUT=.2; raise SystemExit(sidecar.main())"]
    process = smoke.SidecarProcess(command, tmp_path / "data", cwd=tmp_path, env=process_environment())
    try:
        process.send({"type": "init", "protocol": 1, "api_key": process.key})
        assert process.frame(timeout=8)["error"]["code"] == "STARTUP_TIMEOUT"
        process.wait(expected=1)
    finally:
        process.kill()


def test_shutdown_timeout_after_ready(tmp_path):
    command = [sys.executable, "-c", lightweight_host(stop_delay=30) + "sidecar.SHUTDOWN_TIMEOUT=.2; raise SystemExit(sidecar.main())"]
    process = smoke.SidecarProcess(command, tmp_path / "data", cwd=tmp_path, env=process_environment())
    try:
        process.start()
        process.send({"type": "shutdown", "protocol": 1})
        assert process.frame(timeout=5)["error"]["code"] == "SHUTDOWN_TIMEOUT"
        process.wait(expected=1)
    finally:
        process.kill()


def test_bind_failure_is_structured_and_releases_lock(tmp_path, monkeypatch):
    from app import sidecar
    async def run():
        def fail(*args):
            raise OSError("do-not-echo")
        monkeypatch.setattr(sidecar.socket, "socket", fail)
        frames = queue.Queue()
        frames.put(b'{"type":"init","protocol":1,"api_key":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}\n')
        deadline = SimpleNamespace(arm=lambda *args: None, cancel=lambda: None)
        with pytest.raises(SidecarError, match="^BIND_FAILED$"):
            await sidecar.supervise(tmp_path, frames, None, deadline)
    asyncio.run(run())
    lock = DataDirectoryLock(tmp_path)
    lock.acquire()
    lock.release()


@pytest.mark.parametrize("server_failure,stop_failure,expected", [(True, True, "SERVER_FAILED"), (False, True, "SHUTDOWN_FAILED")])
def test_server_and_cleanup_errors_preserve_original_code(tmp_path, monkeypatch, server_failure, stop_failure, expected):
    from app import sidecar, sidecar_runtime, main
    import uvicorn
    closed = []
    frames = queue.Queue()
    frames.put(b'{"type":"init","protocol":1,"api_key":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}\n')
    class Service:
        runtime = SimpleNamespace(close=lambda: closed.append(True))
        async def start(self):
            pass
        async def stop(self):
            if stop_failure:
                raise RuntimeError("stop-secret")
    # Ordered by events, not sleeps (K28): with fixed 50 / 100 ms sleeps a loaded machine
    # could deliver the shutdown frame before "ready", or fail the server before the
    # supervisor saw it start, and the error code then changed from run to run.
    events = {}
    class Server:
        started = False
        should_exit = False
        def __init__(self, config):
            pass
        async def serve(self, sockets):
            self.started = True
            if server_failure:
                await events["ready"].wait()
                events["failed"].set()
                raise RuntimeError("server-secret")
            while not self.should_exit:
                await asyncio.sleep(.01)
    monkeypatch.setattr(sidecar_runtime, "build_service", lambda path: Service())
    created = []
    monkeypatch.setattr(main, "create_app", lambda **kwargs: created.append(kwargs) or object())
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(uvicorn, "Config", lambda *args, **kwargs: None)
    async def run():
        events.update(ready=asyncio.Event(), failed=asyncio.Event())
        async def shutdown():
            # The frame comes after the server failed (SERVER_FAILED case) or after the
            # supervisor reported ready (SHUTDOWN_FAILED case), never in between.
            await events["failed" if server_failure else "ready"].wait()
            frames.put(b'{"type":"shutdown","protocol":1}\n')
        request = asyncio.create_task(shutdown())
        deadline = SimpleNamespace(arm=lambda *args: None, cancel=lambda: None)
        writer = SimpleNamespace(send=lambda kind, **kwargs: kind == "ready" and events["ready"].set())
        try:
            with pytest.raises(SidecarError, match=f"^{expected}$"):
                await asyncio.wait_for(sidecar.supervise(tmp_path, frames, writer, deadline), 2)
        finally:
            request.cancel()
    asyncio.run(run())
    assert closed == [True]
    # N7 §4 exception: the sidecar runs the N9 schedule tasks in desktop-local.
    assert [kwargs["schedule_tasks"] for kwargs in created] == [True]


@pytest.mark.parametrize("server_failure", [False, True])
def test_full_shutdown_failure_keeps_runtime_and_data_lock(tmp_path, monkeypatch, server_failure):
    from app import sidecar, sidecar_runtime, main
    import uvicorn
    calls = []
    frames = queue.Queue()
    frames.put(b'{"type":"init","protocol":1,"api_key":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}\n')
    class Lock:
        path = tmp_path
        def __init__(self, path): pass
        def acquire(self): calls.append("lock")
        def release(self): calls.append("unlock")
    class Service:
        host_mode = "desktop-full"
        runtime = SimpleNamespace(close=lambda: calls.append("close"))
        async def start(self): pass
        async def stop(self): calls.append("stop")
    class Manager:
        def capabilities(self): return {"mode": "desktop-full"}
        async def _revoke_sends(self, budget): calls.append("revoke")
        async def shutdown(self, budget):
            calls.append("shutdown")
            return False
    class Server:
        started = False
        should_exit = False
        def __init__(self, config): pass
        async def serve(self, sockets):
            self.started = True
            if server_failure:
                await asyncio.sleep(0.05)
                raise RuntimeError("server-secret")
            while not self.should_exit:
                await asyncio.sleep(0.01)
    def frame(kind, **fields):
        if kind == "ready" and not server_failure:
            frames.put(b'{"type":"shutdown","protocol":1}\n')
    monkeypatch.setattr(sidecar, "DataDirectoryLock", Lock)
    monkeypatch.setattr(sidecar_runtime, "build_service", lambda path: Service())
    monkeypatch.setattr(main, "create_app", lambda **kwargs: SimpleNamespace(state=SimpleNamespace(channel_manager=Manager())))
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(uvicorn, "Config", lambda *args, **kwargs: None)
    async def run():
        deadline = SimpleNamespace(arm=lambda *args: None, cancel=lambda: None)
        expected = "SERVER_FAILED" if server_failure else "SHUTDOWN_FAILED"
        with pytest.raises(SidecarError, match=f"^{expected}$"):
            await asyncio.wait_for(sidecar.supervise(tmp_path, frames, SimpleNamespace(send=frame), deadline), 2)
    asyncio.run(run())
    assert calls == ["lock", "revoke", "shutdown"]


def test_startup_eof_is_bounded_and_does_not_emit_ready(tmp_path):
    command = [sys.executable, "-c", lightweight_host(build_delay=30) + "sidecar.SHUTDOWN_TIMEOUT=.3; raise SystemExit(sidecar.main())"]
    process = smoke.SidecarProcess(command, tmp_path / "data", cwd=tmp_path, env=process_environment())
    try:
        process.send({"type": "init", "protocol": 1, "api_key": process.key})
        process.process.stdin.close()
        assert process.frame(timeout=8)["error"]["code"] == "SHUTDOWN_TIMEOUT"
        process.wait(expected=1)
        assert b'"ready"' not in process.stdout
    finally:
        process.kill()


def test_start_and_stop_share_one_shutdown_deadline(tmp_path):
    command = [sys.executable, "-c", lightweight_host(start_delay=.3, stop_delay=.3) +
               "sidecar.SHUTDOWN_TIMEOUT=.45; raise SystemExit(sidecar.main())"]
    process = smoke.SidecarProcess(command, tmp_path / "data", cwd=tmp_path, env=process_environment())
    try:
        process.send({"type": "init", "protocol": 1, "api_key": process.key})
        process.send({"type": "shutdown", "protocol": 1})
        assert process.frame(timeout=3)["error"]["code"] == "SHUTDOWN_TIMEOUT"
        process.wait(expected=1)
        assert b'"ready"' not in process.stdout and b'"stopped"' not in process.stdout
    finally:
        process.kill()


@pytest.mark.parametrize("block", ["lock", "flush", "pipe"])
def test_watchdog_exits_with_blocked_protocol_output(tmp_path, block):
    code = "from app.sidecar import Deadline,ProtocolWriter; import threading,sys\n"
    if block == "flush":
        code += "class Sink:\n def write(self, value): pass\n def flush(self): threading.Event().wait()\nw=ProtocolWriter(Sink())\n"
    else:
        code += "w=ProtocolWriter(sys.stdout)\n"
    code += "d=Deadline(w); d.arm(.1,'INIT_TIMEOUT')\n"
    if block == "lock":
        code += "w.lock.acquire(); threading.Event().wait()"
    elif block == "flush":
        code += "w.send('ready')"
    else:
        code += "while True: sys.stdout.write('x'*65536); sys.stdout.flush()"
    process = subprocess.Popen([sys.executable, "-c", code], env=process_environment(),
                               cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        # Intentionally do not drain stdout: the child must exit independently.
        assert process.wait(timeout=3) == 1
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        process.stdout.close()
        process.stderr.close()


def test_native_and_original_streams_cannot_contaminate_protocol(tmp_path):
    command = [sys.executable, "-c", lightweight_host(noise=True) + "raise SystemExit(sidecar.main())"]
    process = smoke.SidecarProcess(command, tmp_path / "data", cwd=tmp_path, env=process_environment())
    try:
        process.start()
        process.stop()
        assert b"secret" not in process.stdout + process.stderr
        assert [json.loads(line)["type"] for line in process.stdout.splitlines()] == ["ready", "stopped"]
    finally:
        process.kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction rejection")
def test_windows_data_and_ancestor_junctions_are_rejected_without_touching_target(tmp_path):
    root = tmp_path.resolve()
    target = root / "target"
    target.mkdir()
    (target / "sentinel").write_bytes(b"untouched")
    (target / "child").mkdir()
    for name, suffix in (("directory-link", ""), ("ancestor-link", "child")):
        link = root / name
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                                capture_output=True, timeout=5)
        assert result.returncode == 0
        try:
            assert link.is_junction()
            with pytest.raises(SidecarError, match="^DATA_DIR_INVALID$"):
                DataDirectoryLock(link / suffix).acquire()
            assert (target / "sentinel").read_bytes() == b"untouched"
            assert sorted(p.name for p in target.iterdir()) == ["child", "sentinel"]
            assert not list((target / "child").iterdir())
        finally:
            # Delete only this proven temporary junction, never its target tree.
            assert link.parent.resolve().is_relative_to(root) and link.is_junction()
            os.rmdir(link)


@pytest.mark.skipif(os.name != "nt", reason="Windows file link rejection")
@pytest.mark.parametrize("name", ["stella.sqlite3", ".sidecar.lock"])
def test_linked_database_or_lock_is_rejected_without_touching_target(tmp_path, name):
    root = tmp_path.resolve()
    data = root / "data"
    data.mkdir()
    target = root / "sentinel"
    target.write_bytes(b"original-data")
    link = data / name
    os.symlink(target, link)
    try:
        with pytest.raises(SidecarError, match="^DATA_DIR_INVALID$"):
            DataDirectoryLock(data).acquire()
        assert target.read_bytes() == b"original-data"
        assert list(data.iterdir()) == [link]
    finally:
        assert link.parent.resolve().is_relative_to(root) and link.is_symlink()
        link.unlink()


def test_source_process_real_core_smoke(tmp_path):
    result = smoke.run_smoke([sys.executable, "-m", "app.sidecar"], process_environment())
    assert result["status"] == "passed"


def test_local_service_restart_switch_and_commit_rollback_preserve_inbox(tmp_path, monkeypatch, caplog):
    from app.sidecar_runtime import build_service, DesktopLocalService
    from app.role_registry import RoleRegistryStore
    from stella.history import ConversationHistoryStore
    from stella.role_lifecycle import RoleSwitchError
    from app.api.v1.routes.roles import _decode_registry_archive

    service = build_service(tmp_path)
    registry = RoleRegistryStore(service.runtime)
    avatar = registry.package_files("shiroha")["assets/avatar.png"]
    manifest, files, _warnings = _decode_registry_archive(smoke.imported_role(avatar))
    registry.upsert_import(manifest, files)
    target_path = registry.package_path("sidecar-smoke")
    def forbidden(*args, **kwargs):
        raise AssertionError("desktop-local must not inspect or replay channel inbox")
    monkeypatch.setattr(ConversationHistoryStore, "recover_inbound", forbidden)
    async def run():
        try:
            await service.start()
            assert service.running and not service._accepting
            assert not service.poller.running and service._memory_extractor is None
            assert service.text_provider_snapshot().provider_id is None
            channel = (await asyncio.to_thread(service.status))["capabilities"]["groups"]["channel"]
            assert set(channel) == {"normalize", "send_text", "send_sticker", "media_understanding"}
            assert all(item["state"] == "disabled" and item["reason"] == "desktop_local_mode"
                       for item in channel.values())
            await service.reload()
            assert service.running and not service._accepting
            old_runtime = service.runtime
            calls = []
            async def fail_commit(current):
                calls.append("commit")
                assert current.runtime.config.role_id == "sidecar-smoke"
                raise RuntimeError("failure")
            async def rollback(current, failure):
                calls.append("rollback")
                assert current.runtime is old_runtime
            async def failed_progress(stage):
                if stage == "rolling_back":
                    raise RuntimeError("progress-secret")
            with pytest.raises(RoleSwitchError) as failure:
                await service.switch_role("sidecar-smoke", target_path,
                    job_id="failed-local", commit=fail_commit, rollback=rollback, progress=failed_progress)
            assert failure.value.rolled_back and calls == ["commit", "rollback"]
            assert service.runtime is old_runtime and service.running
            async def commit(current):
                await asyncio.to_thread(registry.activate_after_ready, "sidecar-smoke", ("desktop",))
                registry.runtime = current.runtime
            close_old = old_runtime.close
            def failed_close():
                close_old()
                raise RuntimeError("cleanup-secret")
            monkeypatch.setattr(old_runtime, "close", failed_close)
            await service.switch_role("sidecar-smoke", target_path,
                job_id="success-local", commit=commit)
            assert isinstance(service, DesktopLocalService)
            assert service.runtime.config.role_id == "sidecar-smoke"
            assert not service._accepting and not service.poller.running
            assert await asyncio.to_thread(registry.active_role_id) == "sidecar-smoke"
            assert "local_role_rollback_progress_failed" in caplog.text
            assert "local_role_previous_runtime_close_failed" in caplog.text
            assert "progress-secret" not in caplog.text and "cleanup-secret" not in caplog.text
        finally:
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


def test_local_journal_recovers_real_jobs_and_failed_provider_restore(tmp_path, monkeypatch):
    import httpx
    from app.main import create_app
    from app.sidecar_runtime import build_service
    from app.role_registry import RoleRegistryStore
    from app.api.v1.routes.roles import _decode_registry_archive
    from stella.role_lifecycle import journal
    from stella.providers import OpenAICompatibleProvider

    def no_network(*args, **kwargs):
        raise AssertionError("this test must not call a model")
    monkeypatch.setattr(OpenAICompatibleProvider, "complete", no_network)
    key = "local-journal-" + "x" * 40
    directory_lock = DataDirectoryLock(tmp_path)
    directory_lock.acquire()
    service = build_service(tmp_path)

    async def run():
        nonlocal service
        try:
            await service.start()
            first = create_app(stella_service=service, api_key=key)
            async with first.router.lifespan_context(first):
                registry = first.state.role_registry
                avatar = (await asyncio.to_thread(registry.package_files, "shiroha"))["assets/avatar.png"]
                manifest, files, _ = await asyncio.to_thread(_decode_registry_archive, smoke.imported_role(avatar))
                await asyncio.to_thread(registry.upsert_import, manifest, files)
                old_pending = await asyncio.to_thread(first.state.desktop.mark_pending_restart, "persona", "shiroha", "旧角色待应用")
                target_pending = await asyncio.to_thread(first.state.desktop.mark_pending_restart, "persona", "sidecar-smoke", "目标待应用")
                interrupted = (await asyncio.to_thread(first.state.restart_jobs.create_external, kind="role_activation",
                    result={"target_role_id": "sidecar-smoke"}))["job_id"]
                await asyncio.to_thread(first.state.restart_jobs.update_job, interrupted, status="running", stage="starting")
                await asyncio.to_thread(journal, service, job_id=interrupted, old_role_id="shiroha", target_role_id="sidecar-smoke", stage="starting")
            # Simulate pre-commit interruption: registry still selects shiroha.
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
            directory_lock.release()
            directory_lock.acquire()
            service = await asyncio.to_thread(build_service, tmp_path)
            await service.start()
            second = create_app(stella_service=service, api_key=key)
            async with second.router.lifespan_context(second):
                result = await asyncio.to_thread(second.state.restart_jobs.snapshot, interrupted)
                assert result["status"] == "failed" and result["rolled_back"]
                assert await asyncio.to_thread(second.state.restart_jobs.current_task) is None
                assert service.runtime.config.role_id == await asyncio.to_thread(second.state.role_registry.active_role_id) == "shiroha"
                assert {p["id"] for p in await asyncio.to_thread(second.state.desktop.pending_restarts)} == {old_pending["id"], target_pending["id"]}
                registry = second.state.role_registry
                committed = (await asyncio.to_thread(second.state.restart_jobs.create_external, kind="role_activation",
                    result={"target_role_id": "sidecar-smoke"}))["job_id"]
                await asyncio.to_thread(second.state.restart_jobs.update_job, committed, status="running", stage="starting")
                async def commit(current):
                    await asyncio.to_thread(registry.activate_after_ready, "sidecar-smoke", ("desktop",))
                    registry.runtime = current.runtime
                    second.state.stella_runtime = current.runtime
                    second.state.desktop.runtime = current.runtime
                target_path = await asyncio.to_thread(registry.package_path, "sidecar-smoke")
                await service.switch_role("sidecar-smoke", target_path,
                                          job_id=committed, commit=commit)
                assert (await asyncio.to_thread(second.state.restart_jobs.snapshot, committed))["status"] == "running"
                # Persist a selected provider with a deliberately damaged saved
                # credential; no probe/generation is requested at any point.
                desktop = second.state.desktop
                await asyncio.to_thread(desktop.update_settings, {"providers": [{"id": "broken", "name": "Broken", "type": "openai",
                    "endpoint": "http://127.0.0.1:1/v1", "apiKey": "fixture-secret", "selected_model": "offline"}]})
                await asyncio.to_thread(desktop.set_active_provider, "broken")
                def damage_credential():
                    value = desktop.settings()
                    value["providers"][0]["apiKey"] = "dpapi:damaged"
                    with service.runtime.store.transaction() as tx:
                        desktop._save(tx, "settings", "desktop", "settings", value)
                await asyncio.to_thread(damage_credential)
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
            directory_lock.release()
            directory_lock.acquire()
            service = await asyncio.to_thread(build_service, tmp_path)
            await service.start()
            third = create_app(stella_service=service, api_key=key)
            async with third.router.lifespan_context(third):
                assert service.runtime.config.role_id == await asyncio.to_thread(third.state.role_registry.active_role_id) == "sidecar-smoke"
                assert (await asyncio.to_thread(third.state.restart_jobs.snapshot, committed))["status"] == "succeeded"
                assert await asyncio.to_thread(third.state.restart_jobs.current_task) is None
                assert await asyncio.to_thread(third.state.desktop.pending_restarts) == [old_pending]
                assert service.text_provider_snapshot().provider_id is None
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=third),
                    base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                    settings = (await client.get("/api/v1/settings")).json()["data"]
                    assert settings["active_provider_id"] == "broken" and settings["active_model"] == "offline"
                    assert settings["applied"] is False
                    state = (await client.get("/api/v1/system/state")).json()["data"]
                    assert state["onboarding"]["provider_ready"] is False
                # A new durable lifecycle job proves the recovered lock released.
                next_job = (await asyncio.to_thread(third.state.restart_jobs.create_external, kind="restart"))["job_id"]
                await asyncio.to_thread(third.state.restart_jobs.update_job, next_job, status="failed", stage="failed")
        finally:
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
            directory_lock.release()
    asyncio.run(run())
    directory_lock.acquire()
    directory_lock.release()
