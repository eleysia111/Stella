"""全局测试守卫（F13 联调 B1：并发请求下 API 整体卡死）。

两条规则，违反即测试失败：

1. API 代码不许在事件循环线程上进入 Core 的 store.transaction()。
   它持有线程锁；在 async 路由里直接调用时，锁一被别的请求占着，整个事件循环被挂住，
   所有请求（包括 /healthz）一起卡死。

2. 三把锁只能按固定顺序获取：角色注册表锁（role_registry._LOCK）→ 桌面存储锁（DesktopStore.lock）
   → Core store 锁（store.transaction()）。已经持有后面的锁时再去拿前面的锁（且此前没持有它）就是
   锁顺序倒置：两个线程各拿一把、互等对方，永久死锁。

TestClient 一次只发一个请求，这两类问题平时测不出来，所以在这里直接判定。
"""
from __future__ import annotations

import asyncio
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from stella.memory.store import MemoryStore

import app
from app import desktop as desktop_module
from app import role_registry, role_studio

APP_DIR = str(Path(app.__file__).resolve().parent)

REGISTRY, DESKTOP, STORE = 1, 2, 3
LOCK_NAMES = {REGISTRY: "role registry lock", DESKTOP: "desktop store lock", STORE: "Core store lock"}
_held = threading.local()


def _counts() -> dict[int, int]:
    if not hasattr(_held, "counts"):
        _held.counts = {REGISTRY: 0, DESKTOP: 0, STORE: 0}
    return _held.counts


def _check_order(rank: int) -> None:
    counts = _counts()
    if counts[rank]:
        return  # 可重入的再次获取
    later = [LOCK_NAMES[other] for other, count in counts.items() if other > rank and count]
    if later:
        raise AssertionError(
            f"lock order inversion: acquiring the {LOCK_NAMES[rank]} while holding the {', '.join(later)}; "
            "the order must be registry -> desktop -> store"
        )


class RankedLock:
    """包住真实的 RLock，获取前检查锁顺序，并按线程记录持有次数。"""

    def __init__(self, inner, rank: int) -> None:
        self._inner = inner
        self._rank = rank

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        _check_order(self._rank)
        acquired = self._inner.acquire(blocking, timeout)
        if acquired:
            _counts()[self._rank] += 1
        return acquired

    def release(self) -> None:
        _counts()[self._rank] -= 1
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _api_caller() -> str | None:
    """调用链里最外层的 app/ 代码位置（通常就是那个 async 路由）；没有则为 None（Core 自己的调用不在本守卫范围内）。"""
    frame = sys._getframe(2)
    outermost = None
    while frame is not None:
        filename = str(Path(frame.f_code.co_filename).resolve())
        if filename.startswith(APP_DIR):
            outermost = f"{filename}:{frame.f_lineno} in {frame.f_code.co_name}"
        frame = frame.f_back
    return outermost


@pytest.fixture(autouse=True)
def lock_discipline(monkeypatch):
    original_transaction = MemoryStore.transaction

    @contextmanager
    def guarded(self):
        if _on_event_loop():
            caller = _api_caller()
            if caller is not None:
                raise AssertionError(
                    f"API code entered MemoryStore.transaction() on the event loop thread ({caller}); "
                    "run it with run_in_threadpool"
                )
        _check_order(STORE)
        with original_transaction(self) as tx:
            _counts()[STORE] += 1
            try:
                yield tx
            finally:
                _counts()[STORE] -= 1

    monkeypatch.setattr(MemoryStore, "transaction", guarded)

    # 注册表锁：同一个对象在三个名字下被引用，全部换成同一个带顺序检查的包装
    registry_lock = RankedLock(role_registry._LOCK, REGISTRY)
    monkeypatch.setattr(role_registry, "_LOCK", registry_lock)
    monkeypatch.setattr(role_registry, "PACKAGE_FILE_LOCK", registry_lock)
    monkeypatch.setattr(role_studio, "_DOCUMENT_LOCK", registry_lock)
    from app import role_notebook, notebook_ai, notebook_apply, notebook_operations, role_generation
    for module in (role_notebook, notebook_ai, notebook_apply, notebook_operations, role_generation):
        monkeypatch.setattr(module, "PACKAGE_FILE_LOCK", registry_lock)

    original_init = desktop_module.DesktopStore.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.lock = RankedLock(self.lock, DESKTOP)

    monkeypatch.setattr(desktop_module.DesktopStore, "__init__", init)
    yield
    _counts().update({REGISTRY: 0, DESKTOP: 0, STORE: 0})


@pytest.fixture(autouse=True)
def no_real_wechat_bridge(monkeypatch):
    """K4：测试只用假桥接。真实桥接一旦被调用（导入 wechatauto、探测微信进程）即判失败。"""
    from app import wechat_channel

    def forbidden(self):
        raise AssertionError("the real wechatauto bridge must not run in tests; inject app.state.wechat_bridge")

    monkeypatch.setattr(wechat_channel.RealWeChatBridge, "_modules", forbidden)
    yield
    assert "wechatauto" not in sys.modules, "a test imported the real wechatauto package in-process"


# 显式复用只读测试基线；业务数据仍由每个用例独立创建（codex/backend-f13-gaps）

@pytest.fixture(scope="session")
def migrated_memory_database(tmp_path_factory):
    """投影、检索与模拟管理服务共享空 schema/bundled 目录，必须复制后打开。

    不用于角色迁移、sidecar 冷启动或真实 Core 生命周期恢复测试。
    """
    from types import SimpleNamespace

    from app.role_registry import RoleRegistryStore
    from stella.memory.store import MemoryStore

    templates = {}

    def template(role_id):
        if role_id not in templates:
            path = tmp_path_factory.mktemp("memory-catalog") / "empty.sqlite3"
            store = MemoryStore(path, default_role_id=role_id).open()
            try:
                runtime = SimpleNamespace(store=store, config=SimpleNamespace(role_id=role_id))
                RoleRegistryStore(runtime).ensure_migrated()
            finally:
                store.close()
            templates[role_id] = path
        return templates[role_id]

    return template


@pytest.fixture(scope="session")
def empty_memory_database(tmp_path_factory):
    """复制一份「刚新建」的空 schema 库到指定路径（K5 测试提速）。

    模板只执行 MemoryStore.open() 建表，不做 registry 迁移、不登记角色目录，
    与在新路径上直接 open() 的初始状态相同；每个用例拿到独立副本。
    需要验证建表或迁移本身的用例不要用它。
    """
    import shutil
    from pathlib import Path

    from stella.memory.store import MemoryStore

    templates = {}

    def copy_to(destination, role_id):
        if role_id not in templates:
            path = tmp_path_factory.mktemp("empty-schema") / "empty.sqlite3"
            MemoryStore(path, default_role_id=role_id).open().close()
            templates[role_id] = path
        destination = Path(destination)
        shutil.copyfile(templates[role_id], destination)
        return destination

    return copy_to


@pytest.fixture(autouse=True)
def _fresh_model_cooldown():
    """K41: Core's 429 cooldown is process-wide; one test's fake 429 must not hold the next test."""
    from stella.rate_limit import SHARED_COOLDOWN

    SHARED_COOLDOWN.reset()
    yield
    SHARED_COOLDOWN.reset()
