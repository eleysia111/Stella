from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from stella.runtime import StellaConfig, StellaRuntime
from stella.roles import load_role_package
from stella.service import StellaService, StellaServiceConfig


class Poller:
    def __init__(self):
        self.config = SimpleNamespace(enabled=False)
        self.generator = None
        self.running = False
        self.starts = 0
        self.stops = 0

    async def start(self, _provider_snapshot):
        self.starts += 1
        self.running = True

    async def stop(self):
        self.stops += 1
        self.running = False


class Provider:
    def complete(self, _request):
        return "ok"

    def capability_status(self):
        return {}


def make_service(data_dir: Path):
    runtime = StellaRuntime(StellaConfig(data_dir=data_dir, role_id="shiroha", world_role_id="shiroha"))
    poller = Poller()
    service = StellaService(
        runtime,
        Provider(),
        object(),
        config=StellaServiceConfig(
            model="test-model",
            role_package=load_role_package("shiroha"),
            memory_extraction_enabled=False,
            belief_extraction_enabled=False,
            consolidation_enabled=False,
            retention_enabled=False,
            promotion_enabled=False,
            embedding_index_enabled=False,
        ),
        poller=poller,
    )
    return service, runtime, poller


def create_probe_table(runtime):
    with runtime.store.transaction() as tx:
        tx.execute("CREATE TABLE reload_probe (value TEXT NOT NULL)")
        tx.execute("INSERT INTO reload_probe(value) VALUES ('persisted')")


def assert_probe_table(runtime):
    with runtime.store.transaction() as tx:
        row = tx.execute("SELECT value FROM reload_probe").fetchone()
    assert row[0] == "persisted"


def test_reload_reopens_connections_and_preserves_running_service(tmp_path):
    service, runtime, poller = make_service(tmp_path / "running")
    create_probe_table(runtime)
    old_store_connection = runtime.store._conn
    old_history_connection = runtime.history._conn

    async def exercise():
        await service.start()
        await service.reload()
        assert service.running is True
        assert runtime.store._conn is not old_store_connection
        assert runtime.history._conn is not old_history_connection
        assert_probe_table(runtime)
        assert poller.starts == 2 and poller.stops == 1
        await service.stop()

    try:
        asyncio.run(exercise())
    finally:
        runtime.close()


def test_reload_keeps_a_stopped_service_stopped(tmp_path):
    service, runtime, poller = make_service(tmp_path / "stopped")
    create_probe_table(runtime)

    async def exercise():
        await service.start()
        await service.stop()
        store_connection = runtime.store._conn
        history_connection = runtime.history._conn
        await service.reload()
        assert service.running is False
        assert runtime.store._conn is not store_connection
        assert runtime.history._conn is not history_connection
        assert_probe_table(runtime)
        assert poller.starts == 1 and poller.stops == 1

    try:
        asyncio.run(exercise())
    finally:
        runtime.close()


def test_reload_recovers_connections_and_service_after_reopen_failure(tmp_path, monkeypatch):
    service, runtime, poller = make_service(tmp_path / "recovery")
    original_open = runtime.history.open
    failures_remaining = 1

    def fail_once():
        nonlocal failures_remaining
        if failures_remaining:
            failures_remaining -= 1
            raise OSError("simulated history reopen failure")
        return original_open()

    async def exercise():
        await service.start()
        monkeypatch.setattr(runtime.history, "open", fail_once)
        with pytest.raises(RuntimeError, match="service_reload_failed") as exc:
            await service.reload()
        assert isinstance(exc.value.__cause__, OSError)
        assert service.running is True
        assert runtime.store._conn is not None and runtime.history._conn is not None
        assert poller.starts == 2 and poller.stops == 1
        await service.stop()

    try:
        asyncio.run(exercise())
    finally:
        runtime.close()
