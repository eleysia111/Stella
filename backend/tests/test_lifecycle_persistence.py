from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.api.v1.routes.system import RestartJobManager
from app.main import create_app
from test_system_api import CIPHER_KEY, KEY, Service, client_for_app, runtime_factory, wait_for_job


def test_jobs_survive_manager_recreation_and_reserve_shared_lifecycle_lock(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "persistent.sqlite3")
    try:
        app = create_app(stella_service=Service(runtime), api_key=KEY, desktop_encryption_key=CIPHER_KEY)
        first = app.state.restart_jobs
        created = first.create_external(kind="role_activation", result={"target_role_id": "other"})
        second = RestartJobManager(app)
        assert second.current_task()["job_id"] == created["job_id"]
        assert second.snapshot(created["job_id"])["target_role_id"] == "other"
        with pytest.raises(HTTPException) as exc:
            second.create_external(kind="restart")
        assert exc.value.status_code == 409
        first._update(created["job_id"], status="succeeded", stage="completed", stage_label="完成")
        assert second.current_task() is None
        assert second.snapshot(created["job_id"])["status"] == "succeeded"
    finally:
        runtime.store.close()


def test_terminal_retention_does_not_delete_running_tasks(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "retention.sqlite3")
    try:
        app = create_app(stella_service=Service(runtime), api_key=KEY, desktop_encryption_key=CIPHER_KEY)
        manager = app.state.restart_jobs
        old = manager.create_external(kind="restart")["job_id"]
        manager._update(old, status="failed", stage="failed", stage_label="失败")
        running = manager.create_external(kind="role_activation")["job_id"]
        cutoff = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=31)).isoformat(timespec="seconds")
        with runtime.store.transaction() as tx:
            tx.execute("UPDATE desktop_lifecycle_jobs SET terminal_at=? WHERE job_id=?", (cutoff, old))
            tx.execute("UPDATE desktop_lifecycle_jobs SET created_at=?,updated_at=? WHERE job_id=?", (cutoff, cutoff, running))
        assert manager.expire_terminal() == 1
        assert manager.snapshot(old) is None
        assert manager.current_task()["job_id"] == running
    finally:
        runtime.store.close()


def test_pending_receipts_preserve_concurrent_edits_and_other_roles(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "pending.sqlite3")
    try:
        app = create_app(stella_service=Service(runtime), api_key=KEY, desktop_encryption_key=CIPHER_KEY)
        store = app.state.desktop
        global_pending = store.mark_pending_restart("settings", None, "配置已修改")
        old_persona = store.mark_pending_restart("persona", "shiroha", "人设已修改")
        other = store.mark_pending_restart("persona", "other", "人设已修改")
        new_persona = store.mark_pending_restart("persona", "shiroha", "人设已修改")
        assert store.clear_applied_pending_restarts([global_pending, old_persona]) == [global_pending]
        assert store.pending_restarts() == sorted([other, new_persona], key=lambda item: (item["since"], item["id"]))
        assert store.clear_applied_pending_restarts([new_persona]) == [new_persona]
        assert store.pending_restarts() == [other]
    finally:
        runtime.store.close()


def test_restart_only_clears_explicit_core_receipts(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "applied.sqlite3")
    service = Service(runtime)
    app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    global_pending = app.state.desktop.mark_pending_restart("settings", None, "配置已修改")
    role_pending = app.state.desktop.mark_pending_restart("persona", "shiroha", "人设已修改")

    async def reload_with_receipt():
        return {"applied_pending_restart": [global_pending]}

    service.reload = reload_with_receipt
    try:
        with client_for_app(app) as client:
            response = client.post("/api/v1/system/restart")
            result = wait_for_job(client, response.json()["data"]["job_id"]).json()["data"]
            assert result["status"] == "succeeded"
            assert result["applied_pending_restart"] == [global_pending]
            assert result["pending_restart_remaining"] == [role_pending]
    finally:
        runtime.store.close()


def test_role_activation_job_is_recovered_on_api_process_startup(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "startup-recovery.sqlite3")
    service = Service(runtime)
    first_app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(first_app):
        created = first_app.state.restart_jobs.create_external(
            kind="role_activation", stage_label="正在启动新角色", result={"target_role_id": "shiroha"},
        )
        first_app.state.restart_jobs.update_job(
            created["job_id"], status="running", stage="starting", stage_label="正在启动新角色",
        )

    service.recover_role_switch = lambda _job_id: {
        "status": "succeeded", "stage": "completed", "stage_label": "角色切换恢复完成",
        "error": None, "rolled_back": False,
    }
    second_app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    try:
        with client_for_app(second_app) as client:
            assert client.get("/api/v1/system/state").json()["data"]["current_task"] is None
            job = client.get(f"/api/v1/system/jobs/{created['job_id']}")
            assert job.status_code == 200
            assert job.json()["data"]["status"] == "succeeded"
            assert job.json()["data"]["stage_label"] == "角色切换恢复完成"
            assert job.json()["data"]["created_at"].endswith("+08:00")
    finally:
        runtime.store.close()


def test_unresolved_core_recovery_keeps_durable_job_lock(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "unresolved-recovery.sqlite3")
    service = Service(runtime)
    first_app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(first_app):
        created = first_app.state.restart_jobs.create_external(
            kind="role_activation", stage_label="正在恢复", result={"target_role_id": "shiroha"},
        )
        first_app.state.restart_jobs.update_job(
            created["job_id"], status="running", stage="starting", stage_label="正在恢复",
        )

    service.recover_role_switch = lambda _job_id: None
    second_app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    try:
        with client_for_app(second_app) as client:
            current = client.get("/api/v1/system/state").json()["data"]["current_task"]
            assert current["job_id"] == created["job_id"]
            assert current["status"] == "running"
            assert client.get(f"/api/v1/system/jobs/{created['job_id']}").json()["data"]["status"] == "running"
            blocked = client.post("/api/v1/system/restart")
            assert blocked.status_code == 409
            assert blocked.json()["error"]["code"] == "RESTART_IN_PROGRESS"
    finally:
        runtime.store.close()
