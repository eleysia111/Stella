"""本地管理生命周期：真实临时Core、线程边界和取消收尾。"""
from __future__ import annotations

import asyncio
import threading

import httpx
import pytest

from app.main import create_app
from app.role_registry import RoleRegistryStore
from app.sidecar_runtime import build_service
from app.api.v1.routes.roles import _decode_registry_archive
from test_sidecar import smoke


async def wait_set(event):
    async def wait():
        while not event.is_set():
            await asyncio.sleep(0.002)
    await asyncio.wait_for(wait(), timeout=3)


async def wait_job(client, job_id):
    async def wait():
        while True:
            response = await client.get("/api/v1/system/jobs/" + job_id)
            if response.status_code == 200 and response.json()["data"]["status"] in {"succeeded", "failed"}:
                return response.json()["data"]
            await asyncio.sleep(0.005)
    return await asyncio.wait_for(wait(), timeout=5)


def import_target(service):
    registry = RoleRegistryStore(service.runtime)
    avatar = registry.package_files("shiroha")["assets/avatar.png"]
    manifest, files, _ = _decode_registry_archive(smoke.imported_role(avatar))
    registry.upsert_import(manifest, files)


def test_local_lifecycle_does_not_block_health_or_release_cancelled_workers(tmp_path, monkeypatch):
    service = build_service(tmp_path)
    registry = RoleRegistryStore(service.runtime)
    avatar = registry.package_files("shiroha")["assets/avatar.png"]
    manifest, files, _ = _decode_registry_archive(smoke.imported_role(avatar))
    registry.upsert_import(manifest, files)
    target = registry.package_path("sidecar-smoke")
    app = create_app(stella_service=service, api_key="threads-" + "x" * 40)

    async def run():
        loop_thread = threading.get_ident()
        releases = []
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1") as client:
                async def responsive():
                    assert (await asyncio.wait_for(client.get("/healthz"), 1)).status_code == 200
                    await asyncio.sleep(0)

                # start必须等待诊断持久化；取消时不能把仍写库的线程遗留在后台。
                entered, release = threading.Event(), threading.Event()
                releases.append(release)
                original_start = service._prepare_local_start
                def blocked_start():
                    assert threading.get_ident() != loop_thread
                    entered.set()
                    assert release.wait(3)
                    original_start()
                with monkeypatch.context() as patch:
                    patch.setattr(service, "_prepare_local_start", blocked_start)
                    task = asyncio.create_task(service.start())
                    await wait_set(entered)
                    await responsive()
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done() and not service.running
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert not service.running and not service._tasks
                await service.start()

                # reload取消先等当前重开结束，再补偿重开；期间生命周期锁不释放。
                entered, release = threading.Event(), threading.Event()
                releases.append(release)
                original_reopen = service._reopen_databases
                calls = []
                def blocked_reopen():
                    assert threading.get_ident() != loop_thread
                    calls.append(1)
                    original_reopen()
                    if len(calls) == 1:
                        entered.set()
                        assert release.wait(3)
                with monkeypatch.context() as patch:
                    patch.setattr(service, "_reopen_databases", blocked_reopen)
                    task = asyncio.create_task(service.reload())
                    await wait_set(entered)
                    await responsive()
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done() and service._lifecycle_lock.locked()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert len(calls) == 2 and service.running and not service._lifecycle_lock.locked()

                # 候选构造完成但调用方取消：关闭返回的真实runtime，原图继续运行。
                entered, release = threading.Event(), threading.Event()
                releases.append(release)
                original_candidate = service._candidate
                candidates, closed = [], []
                def blocked_candidate(*args):
                    assert threading.get_ident() != loop_thread
                    candidate = original_candidate(*args)
                    candidates.append(candidate)
                    close = candidate.runtime.close
                    def observed_close():
                        assert threading.get_ident() != loop_thread
                        close()
                        closed.append(candidate)
                    candidate.runtime.close = observed_close
                    entered.set()
                    assert release.wait(3)
                    return candidate
                with monkeypatch.context() as patch:
                    patch.setattr(service, "_candidate", blocked_candidate)
                    task = asyncio.create_task(service.switch_role("sidecar-smoke", target,
                        job_id="cancel-candidate", commit=lambda _service: pytest.fail("must not commit")))
                    await wait_set(entered)
                    await responsive()
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done() and service._lifecycle_lock.locked()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert candidates and closed == candidates
                assert service.runtime.config.role_id == "shiroha" and service.running
                assert not service._lifecycle_lock.locked() and not service._tasks
        finally:
            for release in releases:
                release.set()
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


def test_local_http_backup_restore_preserves_f13_metadata_and_real_data(tmp_path, monkeypatch):
    service = build_service(tmp_path)
    key = "restore-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)

    async def run():
        try:
            await service.start()
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                    desktop = app.state.desktop
                    await asyncio.to_thread(desktop.write, "restore-test", "desktop", {"id": "before"}, create=True)
                    backup = (await client.post("/api/v1/config/backup/create")).json()["data"]
                    assert backup["kind"] == "manual" and backup["timestamp"].endswith("+08:00")
                    await asyncio.to_thread(desktop.write, "restore-test", "desktop", {"id": "after"}, create=True)
                    # The API-owned notebook table differs between backup and live
                    # DB (pre-B4 backups lack it); Core schema checks stay strict.
                    def drop_notebook_operations():
                        with service.runtime.store.transaction() as tx:
                            tx.execute("DROP TABLE notebook_operations")
                    await asyncio.to_thread(drop_notebook_operations)
                    result = await client.post(f"/api/v1/config/backup/{backup['backup_id']}/restore")
                    assert result.status_code == 200, result.text
                    data = result.json()["data"]
                    assert data["restored"] is True and data["rollback_backup_id"]
                    assert [item["id"] for item in await asyncio.to_thread(desktop.list, "restore-test", "desktop")] == ["before"]
                    listing = (await client.get("/api/v1/config/backup/list")).json()["data"]["backups"]
                    rollback = next(item for item in listing if item["backup_id"] == data["rollback_backup_id"])
                    assert rollback["kind"] == "rollback" and rollback["timestamp"].endswith("+08:00")
                    assert service.running and not service._lifecycle_lock.locked()
                    assert not service._tasks and not service.poller.running
                    assert (await client.get("/healthz")).status_code == 200

                    # 替换已经发生之后失败，也必须恢复调用前数据与运行态。
                    await asyncio.to_thread(desktop.write, "restore-test", "desktop", {"id": "current"}, create=True)
                    restore = service._restore_snapshot
                    def fail_after_replace(path):
                        restore(path)
                        if path.name.endswith(".restore.sqlite3"):
                            raise RuntimeError("synthetic restore failure")
                    with monkeypatch.context() as patch:
                        patch.setattr(service, "_restore_snapshot", fail_after_replace)
                        failed = await client.post(f"/api/v1/config/backup/{backup['backup_id']}/restore")
                    assert failed.status_code == 500 and failed.json()["success"] is False
                    assert {item["id"] for item in await asyncio.to_thread(desktop.list, "restore-test", "desktop")} == {"before", "current"}
                    assert service.running and not service._lifecycle_lock.locked()

                    # 直接取消协调器也不能越过尚未结束的恢复线程释放生命周期锁。
                    entered, release = threading.Event(), threading.Event()
                    def blocked_restore(path):
                        restore(path)
                        if path.name.endswith(".restore.sqlite3"):
                            entered.set()
                            assert release.wait(3)
                    with monkeypatch.context() as patch:
                        patch.setattr(service, "_restore_snapshot", blocked_restore)
                        task = asyncio.create_task(service.restore_database_backup(backup["backup_path"]))
                        try:
                            await wait_set(entered)
                            assert (await asyncio.wait_for(client.get("/healthz"), 1)).status_code == 200
                            task.cancel()
                            await asyncio.sleep(0)
                            task.cancel()
                            await asyncio.sleep(0)
                            assert not task.done() and service._lifecycle_lock.locked()
                        finally:
                            release.set()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    assert {item["id"] for item in await asyncio.to_thread(desktop.list, "restore-test", "desktop")} == {"before", "current"}
                    assert service.running and not service._lifecycle_lock.locked()
                    assert not list((tmp_path / "backups").glob(".*.restore.sqlite3"))

                    # 准备阶段已生成两份文件但尚未交给协程：取消必须清理返回资源。
                    entered, release = threading.Event(), threading.Event()
                    prepare = service._prepare_restore
                    produced = []
                    def blocked_prepare(path):
                        value = prepare(path)
                        produced.append(value)
                        entered.set()
                        assert release.wait(3)
                        return value
                    with monkeypatch.context() as patch:
                        patch.setattr(service, "_prepare_restore", blocked_prepare)
                        task = asyncio.create_task(service.restore_database_backup(backup["backup_path"]))
                        try:
                            await wait_set(entered)
                            assert produced[0]["staged"].is_file() and produced[0]["rollback"].is_file()
                            task.cancel()
                            await asyncio.sleep(0)
                            task.cancel()
                            await asyncio.sleep(0)
                            assert not task.done() and service._lifecycle_lock.locked()
                        finally:
                            release.set()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    assert not produced[0]["staged"].exists() and not produced[0]["rollback"].exists()
                    assert {item["id"] for item in await asyncio.to_thread(desktop.list, "restore-test", "desktop")} == {"before", "current"}
                    assert service.running and not service._lifecycle_lock.locked()
        finally:
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


def test_cancelled_real_activation_keeps_commit_receipt_until_rollback(tmp_path, monkeypatch):
    service = build_service(tmp_path)
    import_target(service)
    key = "commit-cancel-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)
    entered, release = threading.Event(), threading.Event()

    async def run():
        try:
            await service.start()
            async with app.router.lifespan_context(app):
                registry = app.state.role_registry
                desktop = app.state.desktop
                old_runtime = service.runtime
                old_pending = await asyncio.to_thread(desktop.mark_pending_restart, "persona", "shiroha", "原角色")
                new_pending = await asyncio.to_thread(desktop.mark_pending_restart, "persona", "sidecar-smoke", "目标")
                activate = registry.activate_after_ready
                def blocked_commit(*args):
                    receipt = activate(*args)
                    entered.set()
                    assert release.wait(3)
                    return receipt
                monkeypatch.setattr(registry, "activate_after_ready", blocked_commit)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                    response = await client.post("/api/v1/roles/sidecar-smoke/activate")
                    assert response.status_code == 202, response.text
                    job_id = response.json()["data"]["job_id"]
                    await wait_set(entered)
                    task = app.state.role_switch_coordinator._tasks[job_id]
                    task.cancel()
                    await asyncio.sleep(0)
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done() and service._lifecycle_lock.locked()
                    release.set()
                    await asyncio.wait_for(task, 5)
                    result = await wait_job(client, job_id)
                    assert result["status"] == "failed" and result["rolled_back"] is True
                    assert result["error"]["code"] == "ROLE_SWITCH_FAILED"
                    assert service.runtime is old_runtime and service.running
                    assert app.state.stella_runtime is desktop.runtime is registry.runtime is old_runtime
                    assert await asyncio.to_thread(registry.active_role_id) == "shiroha"
                    assert {item["id"] for item in await asyncio.to_thread(desktop.pending_restarts)} == {old_pending["id"], new_pending["id"]}
                    assert await asyncio.to_thread(app.state.restart_jobs.current_task) is None
                    assert not service._lifecycle_lock.locked()
        finally:
            release.set()
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


def test_reload_only_blocks_database_window_and_keeps_health_and_job_polling(tmp_path, monkeypatch):
    service = build_service(tmp_path)
    key = "reload-window-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)
    opened, allow_open = threading.Event(), threading.Event()
    starting, allow_start = threading.Event(), threading.Event()

    async def run():
        try:
            await service.start()
            async with app.router.lifespan_context(app):
                open_databases = service._open_database_connections
                prepare_start = service._prepare_local_start
                def blocked_open():
                    opened.set()  # _reopen_databases已经真实close，尚未open。
                    assert allow_open.wait(3)
                    open_databases()
                def blocked_start():
                    starting.set()
                    assert allow_start.wait(3)
                    prepare_start()
                monkeypatch.setattr(service, "_open_database_connections", blocked_open)
                monkeypatch.setattr(service, "_prepare_local_start", blocked_start)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                    response = await client.post("/api/v1/system/restart")
                    assert response.status_code == 202, response.text
                    job_id = response.json()["data"]["job_id"]
                    await wait_set(opened)
                    for path in ("/api/v1/settings", "/api/v1/system/jobs/" + job_id):
                        blocked = await asyncio.wait_for(client.get(path), 1)
                        assert blocked.status_code == 503
                        assert blocked.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
                        assert blocked.json()["meta"]["request_id"]
                    assert (await asyncio.wait_for(client.get("/healthz"), 1)).status_code == 200
                    allow_open.set()
                    await wait_set(starting)
                    # DB已重开、启动诊断仍在进行时恢复任务查询，屏障不能覆盖整个任务。
                    state = (await client.get("/api/v1/system/state")).json()["data"]
                    assert state["current_task"]["job_id"] == job_id
                    assert (await client.get("/api/v1/system/jobs/" + job_id)).json()["data"]["status"] == "running"
                    assert (await client.get("/api/v1/settings")).status_code == 200
                    allow_start.set()
                    assert (await wait_job(client, job_id))["status"] == "succeeded"
                    assert service.running and not service._lifecycle_lock.locked()
        finally:
            allow_open.set()
            allow_start.set()
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


def test_cancelled_maintenance_entry_preserves_running_service_and_clears_barrier(tmp_path):
    service = build_service(tmp_path)
    key = "entry-cancel-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)

    async def run():
        inbound, release, entering = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def slow_read():
            inbound.set()
            await release.wait()
            return {"ok": True}
        app.add_api_route("/api/v1/reload-barrier-test", slow_read)
        enter, exit = service._database_maintenance_hooks
        async def observed_enter():
            entering.set()
            await enter()
        service.bind_database_maintenance(observed_enter, exit)
        try:
            await service.start()
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                    request = asyncio.create_task(client.get("/api/v1/reload-barrier-test"))
                    await asyncio.wait_for(inbound.wait(), 1)
                    reload = asyncio.create_task(service.reload())
                    await asyncio.wait_for(entering.wait(), 1)
                    assert service.running and service._lifecycle_lock.locked()
                    reload.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await reload
                    assert service.running and not service._lifecycle_lock.locked()
                    release.set()
                    assert (await request).status_code == 200
                    assert (await client.get("/api/v1/settings")).status_code == 200
                    assert (await client.get("/healthz")).status_code == 200
        finally:
            release.set()
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


@pytest.mark.parametrize("recovery_fails", [False, True])
def test_reload_failures_keep_exact_receipt_and_real_g3_job_state(tmp_path, monkeypatch, recovery_fails):
    service = build_service(tmp_path)
    key = "reload-failure-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)
    reopen = service._reopen_databases
    calls = []
    def fail_reopen():
        reopen()  # 真实关闭/重开后注入失败，失败任务仍有可持久化的数据库。
        calls.append(1)
        if len(calls) == 1 or recovery_fails:
            raise OSError("synthetic reopen failure")

    async def run():
        try:
            await service.start()
            async with app.router.lifespan_context(app):
                expected = "service_reload_and_recovery_failed" if recovery_fails else "service_reload_failed"
                with monkeypatch.context() as patch:
                    patch.setattr(service, "_reopen_databases", fail_reopen)
                    with pytest.raises(RuntimeError, match="^" + expected + "$"):
                        await service.reload()
                assert len(calls) == 2 and service.running is (not recovery_fails)
                assert not service._lifecycle_lock.locked()
                await service.start()
                pending = await asyncio.to_thread(app.state.desktop.mark_pending_restart, "persona", "shiroha", "仍待应用")
                calls.clear()
                with monkeypatch.context() as patch:
                    patch.setattr(service, "_reopen_databases", fail_reopen)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                        response = await client.post("/api/v1/system/restart")
                        assert response.status_code == 202, response.text
                        result = await wait_job(client, response.json()["data"]["job_id"])
                        assert result["status"] == "failed" and result["error"]["code"] == "RESTART_FAILED"
                        assert result["rolled_back"] is (not recovery_fails)
                assert len(calls) == 2 and service.running is (not recovery_fails)
                assert await asyncio.to_thread(app.state.desktop.pending_restarts) == [pending]
                assert not service._lifecycle_lock.locked()
        finally:
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())


def test_failed_role_rollback_and_cleanup_preserve_failure_code_and_clear_active(tmp_path, monkeypatch, caplog):
    from stella import role_lifecycle

    service = build_service(tmp_path)
    import_target(service)
    key = "rollback-cleanup-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)
    candidate_factory = service._candidate
    journal = role_lifecycle.journal
    cleaned = []
    def candidate_with_bad_close(*args):
        value = candidate_factory(*args)
        close = value.runtime.close
        def bad_close():
            close()
            cleaned.append(value.runtime)
            raise OSError("cleanup-private-text")
        value.runtime.close = bad_close
        return value
    def fail_commit_journal(*args, **kwargs):
        if kwargs["stage"] == "committed":
            raise RuntimeError("commit-private-text")
        return journal(*args, **kwargs)
    def fail_rollback(*_args):
        raise RuntimeError("rollback-private-text")
    monkeypatch.setattr(service, "_candidate", candidate_with_bad_close)
    monkeypatch.setattr(role_lifecycle, "journal", fail_commit_journal)
    monkeypatch.setattr(app.state.role_registry, "rollback_activation", fail_rollback)

    async def run():
        try:
            await service.start()
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
                    response = await client.post("/api/v1/roles/sidecar-smoke/activate")
                    assert response.status_code == 202, response.text
                    result = await wait_job(client, response.json()["data"]["job_id"])
                    assert result["status"] == "failed" and result["rolled_back"] is False
                    assert result["error"]["code"] == "ROLE_SWITCH_ROLLBACK_FAILED"
                    assert await asyncio.to_thread(app.state.role_registry.active_role_id) is None
                    assert cleaned and service._role_unavailable and not service.running
                    assert not service._lifecycle_lock.locked()
                    assert "local_role_rollback_cleanup_failed" in caplog.text
                    assert "private-text" not in caplog.text
        finally:
            await service.stop()
            await asyncio.to_thread(service.runtime.close)
    asyncio.run(run())
