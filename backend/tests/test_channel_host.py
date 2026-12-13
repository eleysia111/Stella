import asyncio

import pytest

from app.channel_host import DesktopFullService
from stella.service import StellaService


def test_stop_start_stop_does_not_reuse_previous_completed_stop(monkeypatch):
    calls = []
    async def start(self):
        self._started = True
    async def stop(self):
        calls.append(True)
        self._started = False
    monkeypatch.setattr(StellaService, "start", start)
    monkeypatch.setattr(StellaService, "stop", stop)
    host = object.__new__(DesktopFullService)
    async def run():
        await host.start()
        assert await host.stop_within(1)
        previous = host._desktop_stop_task
        await host.start()
        assert host._started
        assert await host.stop_within(1)
        assert not host._started and host._desktop_stop_task is not previous
    asyncio.run(run())
    assert calls == [True, True]


def test_start_rejects_inflight_stop_and_retry_awaits_same_task(monkeypatch):
    calls = []
    async def run():
        gate = asyncio.Event()
        async def start(self):
            calls.append("start")
        async def stop(self):
            calls.append("stop")
            await gate.wait()
        monkeypatch.setattr(StellaService, "start", start)
        monkeypatch.setattr(StellaService, "stop", stop)
        host = object.__new__(DesktopFullService)
        assert not await host.stop_within(0.01)
        previous = host._desktop_stop_task
        try:
            with pytest.raises(RuntimeError, match="^channel_host_still_stopping$"):
                await host.start()
        finally:
            gate.set()
            assert await host.stop_within(1)
        assert host._desktop_stop_task is previous
        await host.start()
    asyncio.run(run())
    assert calls == ["stop", "start"]
