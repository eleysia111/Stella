"""Bounded JSONL v1 process supervisor for the desktop backend sidecar."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import queue
import socket
import sys
import tempfile
import threading
import time

PROTOCOL = 1
MAX_FRAME_BYTES = 8192
INIT_TIMEOUT = 15.0
STARTUP_TIMEOUT = 60.0
SHUTDOWN_TIMEOUT = 10.0
ERROR_MESSAGES = {
    "INVALID_ARGUMENTS": "启动参数无效，必须提供绝对数据目录",
    "INIT_TIMEOUT": "等待宿主初始化超时", "INIT_REQUIRED": "宿主尚未提供初始化信息",
    "INVALID_FRAME": "宿主协议帧无效", "FRAME_TOO_LARGE": "宿主协议帧超过大小限制",
    "PROTOCOL_UNSUPPORTED": "宿主协议版本不受支持", "API_KEY_INVALID": "宿主密钥格式无效",
    "DATA_DIR_INVALID": "数据目录无效或不可写", "DATA_DIR_IN_USE": "数据目录已被另一个后端占用",
    "BIND_FAILED": "无法绑定本机服务端口", "ACTIVE_ROLE_INVALID": "已保存的活动角色丢失或损坏",
    "RUNTIME_INIT_FAILED": "本地运行时初始化失败", "STARTUP_FAILED": "本地服务启动失败",
    "STARTUP_TIMEOUT": "本地服务启动超时", "SHUTDOWN_TIMEOUT": "本地服务退出超时",
    "SHUTDOWN_FAILED": "本地服务清理失败", "SERVER_FAILED": "本地 HTTP 服务意外退出",
}


class SidecarError(RuntimeError):
    pass


def parse_frame(raw: bytes, *, init: bool) -> dict:
    if len(raw) > MAX_FRAME_BYTES:
        raise SidecarError("FRAME_TOO_LARGE")
    if not raw.endswith(b"\n"):
        raise SidecarError("INVALID_FRAME")
    try:
        def unique(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError("duplicate")
                value[key] = item
            return value
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise SidecarError("INVALID_FRAME") from None
    if not isinstance(value, dict):
        raise SidecarError("INVALID_FRAME")
    if type(value.get("protocol")) is not int or value["protocol"] != PROTOCOL:
        raise SidecarError("PROTOCOL_UNSUPPORTED")
    expected = {"type", "protocol", "api_key"} if init else {"type", "protocol"}
    if set(value) != expected or value.get("type") != ("init" if init else "shutdown"):
        raise SidecarError("INVALID_FRAME")
    if init:
        key = value["api_key"]
        if not isinstance(key, str) or not 32 <= len(key) <= 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise SidecarError("API_KEY_INVALID")
    return value


class ProtocolWriter:
    def __init__(self, stream):
        self.stream, self.lock = stream, threading.Lock()

    def send(self, kind, **fields):
        with self.lock:
            self.stream.write(json.dumps({"type": kind, "protocol": PROTOCOL, **fields}, ensure_ascii=True) + "\n")
            self.stream.flush()

    def error(self, code):
        code = code if code in ERROR_MESSAGES else "STARTUP_FAILED"
        self.send("error", error={"code": code, "message": ERROR_MESSAGES[code]})


class Deadline:
    """A process-level deadline also bounds blocked native/runtime startup calls."""
    def __init__(self, writer):
        self.writer, self.timer = writer, None

    def arm(self, seconds, code):
        self.cancel()
        def expire():
            def notify():
                try:
                    self.writer.error(code)
                except BaseException:
                    pass
            # A full stdout pipe or held writer lock must not disable the hard
            # process deadline. The final frame is best effort, bounded to 50ms.
            notice = threading.Thread(target=notify, daemon=True)
            notice.start()
            notice.join(timeout=0.05)
            os._exit(1)
        self.timer = threading.Timer(seconds, expire)
        self.timer.daemon = True
        self.timer.start()

    def cancel(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


class DataDirectoryLock:
    def __init__(self, path):
        self.path, self.file = Path(path), None

    def acquire(self):
        import stella
        path = self.path
        roots = [Path(__file__).resolve().parents[1], Path(stella.__file__).resolve().parents[1]]
        if getattr(sys, "frozen", False):
            roots.extend([Path(sys.executable).resolve().parent, Path(sys._MEIPASS).resolve()])
        if (not path.is_absolute() or ".." in path.parts or
                any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (path, *path.parents)) or
                any(path.resolve().is_relative_to(root) for root in roots)):
            raise SidecarError("DATA_DIR_INVALID")
        self.path = path.resolve()
        try:
            self.path.mkdir(parents=True, exist_ok=True)
            for name in ("stella.sqlite3", "stella.sqlite3-wal", "stella.sqlite3-shm", ".sidecar.lock"):
                entry = self.path / name
                if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                    raise OSError("unsafe")
            with tempfile.TemporaryFile(dir=self.path):
                pass
            self.file = (self.path / ".sidecar.lock").open("a+b")
            self.file.seek(0, 2)
            if self.file.tell() == 0:
                self.file.write(b"0")
                self.file.flush()
            self.file.seek(0)
        except OSError:
            self.release()
            raise SidecarError("DATA_DIR_INVALID") from None
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.release()
            raise SidecarError("DATA_DIR_IN_USE") from None

    def release(self):
        if self.file is not None:
            self.file.close()
            self.file = None


def _reader(stream, frames):
    try:
        while True:
            raw = bytearray()
            while len(raw) <= MAX_FRAME_BYTES:
                byte = os.read(stream.fileno(), 1)
                if not byte:
                    break
                raw.extend(byte)
                if byte == b"\n":
                    break
            frames.put(bytes(raw))
            if not raw or len(raw) > MAX_FRAME_BYTES:
                return
    except (OSError, ValueError):
        frames.put(b"")


async def next_frame(frames):
    while True:
        try:
            return frames.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.02)


async def supervise(data_dir, frames, writer, deadline):
    raw = await next_frame(frames)
    if not raw:
        raise SidecarError("INIT_REQUIRED")
    key = parse_frame(raw, init=True)["api_key"]
    deadline.arm(STARTUP_TIMEOUT, "STARTUP_TIMEOUT")
    lock, service, listener, server, serving, launching = DataDirectoryLock(data_dir), None, None, None, None, None
    application = None
    shutdown = asyncio.create_task(next_frame(frames))
    shutdown_deadline = None

    def begin_shutdown():
        nonlocal shutdown_deadline
        if shutdown_deadline is None:
            shutdown_deadline = time.monotonic() + SHUTDOWN_TIMEOUT
            deadline.arm(max(0, shutdown_deadline - time.monotonic()), "SHUTDOWN_TIMEOUT")

    try:
        lock.acquire()
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name == "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
            listener.setblocking(False)
        except OSError:
            raise SidecarError("BIND_FAILED") from None
        from app.sidecar_runtime import build_service, RuntimeStartupError
        from app.main import create_app, API_PREFIX
        import uvicorn
        async def launch():
            nonlocal service, server, serving, application
            try:
                service = await asyncio.to_thread(build_service, lock.path)
            except RuntimeStartupError as exc:
                raise SidecarError(str(exc)) from None
            await service.start()
            app = application = create_app(stella_service=service, api_key=key, schedule_tasks=True,
                                           channel_autostart=True)
            server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False,
                host="127.0.0.1", port=0, lifespan="on", timeout_graceful_shutdown=5))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            while not server.started:
                if serving.done():
                    try:
                        await serving
                    except BaseException:
                        raise SidecarError("STARTUP_FAILED") from None
                    raise SidecarError("STARTUP_FAILED")
                await asyncio.sleep(0.02)
        launching = asyncio.create_task(launch())
        done, _ = await asyncio.wait({launching, shutdown}, return_when=asyncio.FIRST_COMPLETED)
        if shutdown in done:
            begin_shutdown()
            raw = shutdown.result()
            if raw:
                parse_frame(raw, init=False)
            # Do not cancel a thread that may still be opening a runtime. Wait for
            # ownership to transfer, then close it; the hard deadline bounds this.
            await launching
        else:
            await launching
            # The lifespan has applied saved channel settings; capabilities describe
            # the host actually running (desktop-local unless the listener is ready).
            manager = getattr(getattr(application, "state", None), "channel_manager", None)
            capabilities = manager.capabilities() if manager is not None else {
                "mode": "desktop-local", "scope_id": "desktop", "management": True,
                "channels": False, "background_model_tasks": False}
            writer.send("ready", pid=os.getpid(), base_url=f"http://127.0.0.1:{listener.getsockname()[1]}",
                api_prefix=API_PREFIX, capabilities=capabilities)
            deadline.cancel()
            done, _ = await asyncio.wait({serving, shutdown}, return_when=asyncio.FIRST_COMPLETED)
            if serving in done:
                try:
                    await serving
                except BaseException:
                    raise SidecarError("SERVER_FAILED") from None
                raise SidecarError("SERVER_FAILED")
            raw = shutdown.result()
            begin_shutdown()
            if raw:
                parse_frame(raw, init=False)
        return 0
    finally:
        original_error = sys.exception()
        cleanup_failed = False
        begin_shutdown()
        try:
            shutdown.cancel()
            if launching is not None and not launching.done():
                try:
                    await launching
                except BaseException:
                    pass
            if server is not None:
                server.should_exit = True
            # Revoke GUI work before HTTP requests/background jobs can delay exit.
            manager = getattr(getattr(application, "state", None), "channel_manager", None)
            if manager is not None:
                try:
                    await manager._revoke_sends(max(0.0, shutdown_deadline - time.monotonic()))
                except BaseException:
                    cleanup_failed = True
            if serving is not None:
                try:
                    await serving
                except BaseException:
                    cleanup_failed = True
            if service is not None:
                safe_to_close = getattr(service, "host_mode", "desktop-local") != "desktop-full"
                try:
                    jobs = [task for task in asyncio.all_tasks()
                            if task.get_name().startswith(("stella-role-activation-", "stella-restart-", "stella-schedule-"))]
                    for task in jobs:
                        # The schedule loop never ends on its own; its commit
                        # step is shielded, an uncommitted model call is failed.
                        if task.get_name().startswith("stella-schedule-"):
                            task.cancel()
                    if jobs:
                        await asyncio.gather(*jobs, return_exceptions=True)
                    manager = getattr(getattr(application, "state", None), "channel_manager", None)
                    if manager is not None:
                        # Stop the listener and drain sends within the shared budget,
                        # keeping time for the database close below.
                        if await manager.shutdown(max(0.0, shutdown_deadline - time.monotonic() - 1.5)) is False:
                            raise SidecarError("SHUTDOWN_FAILED")
                    await service.stop()
                    safe_to_close = True
                except BaseException:
                    cleanup_failed = True
                finally:
                    try:
                        # Activation replaces runtime; close the current DB.
                        if safe_to_close:
                            service.runtime.close()
                    except BaseException:
                        cleanup_failed = True
        finally:
            if listener is not None:
                listener.close()
            if service is None or locals().get("safe_to_close", False):
                lock.release()
        if cleanup_failed and original_error is None:
            raise SidecarError("SHUTDOWN_FAILED")


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise SidecarError("INVALID_ARGUMENTS")


def main(argv=None):
    # Keep exactly one private copy of the original output pipe. Redirect the
    # descriptors too: native writes and sys.__stdout__ must not leak to it.
    output = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null_fd, 1)
        os.dup2(null_fd, 2)
    finally:
        os.close(null_fd)
    if os.name == "nt":
        import ctypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetStdHandle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
        kernel.SetStdHandle(-11 & 0xffffffff, msvcrt.get_osfhandle(1))
        kernel.SetStdHandle(-12 & 0xffffffff, msvcrt.get_osfhandle(2))
    writer = ProtocolWriter(output)
    # Python/Core diagnostics cannot contaminate JSONL or expose raw exception text.
    sys.stdout = sys.__stdout__ = open(os.devnull, "w")
    sys.stderr = sys.__stderr__ = open(os.devnull, "w")
    for name in list(os.environ):
        if name.startswith("STELLA_"):
            os.environ.pop(name, None)
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)
    logging.lastResort = logging.NullHandler()
    deadline = Deadline(writer)
    exit_code = 1
    try:
        parser = _ArgumentParser(add_help=False)
        parser.add_argument("--data-dir", required=True)
        args = parser.parse_args(argv)
        if not Path(args.data_dir).is_absolute():
            raise SidecarError("INVALID_ARGUMENTS")
        frames = queue.Queue(maxsize=2)
        threading.Thread(target=_reader, args=(sys.stdin.buffer, frames), daemon=True).start()
        deadline.arm(INIT_TIMEOUT, "INIT_TIMEOUT")
        exit_code = asyncio.run(supervise(args.data_dir, frames, writer, deadline))
        writer.send("stopped", reason="host_shutdown")
    except SidecarError as exc:
        writer.error(str(exc))
    except BaseException:
        writer.error("STARTUP_FAILED")
    finally:
        deadline.cancel()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
