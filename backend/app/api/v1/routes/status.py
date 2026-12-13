from __future__ import annotations

import logging
import time
from importlib import metadata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from app.desktop import envelope, runtime_for, timestamp

router = APIRouter(tags=["status"])
logger = logging.getLogger("stella_desktop_api.status")


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@router.get("/status")
async def get_status(request: Request) -> dict[str, Any]:
    service = getattr(request.app.state, "stella_service", None)
    service_status: dict[str, Any] | None = None
    service_state = "unavailable"
    system_state = "degraded"

    if service is not None:
        try:
            raw_status = await run_in_threadpool(service.status)
            if not isinstance(raw_status, dict):
                raise TypeError("StellaService.status() must return a dictionary")
            service_status = raw_status
            service_state = "running" if raw_status.get("running") else "stopped"
            capabilities = raw_status.get("capabilities")
            system_state = (
                "ok"
                if service_state == "running"
                and isinstance(capabilities, dict)
                and capabilities.get("overall") == "ready"
                else "degraded"
            )
        except Exception as exc:
            logger.error("stella_service_status_failed error_type=%s", type(exc).__name__)
            service_state = "unavailable"

    timestamp = _timestamp()
    return {
        "success": True,
        "data": {
            "status": system_state,
            "version": request.app.version,
            "timestamp": timestamp,
            "stella_service": {
                "state": service_state,
                "details": service_status,
            },
        },
        "error": None,
        "meta": {
            "timestamp": timestamp,
            "request_id": getattr(request.state, "request_id", ""),
        },
    }


def database_health(runtime) -> str:
    try:
        with runtime.store.transaction() as tx:
            tx.execute("SELECT 1").fetchone()
        return "ok"
    except Exception:
        return "error"


def llm_health(store) -> dict[str, str | None]:
    try:
        provider_id, result = store.active_provider_test()
        result = store._public_provider_test(result)
    except Exception as exc:
        logger.error("provider_health_read_failed error_type=%s", type(exc).__name__)
        return {"status": "unknown", "message": "无法读取活动供应商测试记录", "checked_at": None}

    if provider_id is None:
        return {"status": "unknown", "message": "未配置使用中的供应商，无法验证 Core 启动配置", "checked_at": None}
    if result is None:
        return {"status": "unknown", "message": "使用中的供应商尚无当前配置的测试记录", "checked_at": None}
    mode = "生成测试" if result["mode"] == "generation" else "模型探测"
    if result["ok"]:
        return {"status": "ok", "message": f"最近一次供应商{mode}成功", "checked_at": result["tested_at"]}

    code = result.get("error_code")
    message = f"最近一次供应商{mode}失败"
    if isinstance(code, str) and code.startswith("UPSTREAM_"):
        message = f"{message}：{code}"
    return {"status": "error", "message": message, "checked_at": result["tested_at"]}


@router.get("/status/health")
async def health(request: Request):
    runtime = runtime_for(request)
    database = await run_in_threadpool(database_health, runtime)
    checked_at = timestamp()
    return envelope(request, {
        "api": {"status": "ok", "message": "API 正常响应", "checked_at": checked_at},
        "database": {
            "status": database,
            "message": "SQLite 查询正常" if database == "ok" else "SQLite 查询失败",
            "checked_at": checked_at,
        },
        "llm": await run_in_threadpool(llm_health, request.app.state.desktop),
    })


def core_version() -> str | None:
    try:
        import stella
        import tomllib
        loaded = Path(stella.__file__).resolve()
        source = loaded.parent.parent / "pyproject.toml"
        if source.exists():
            project = tomllib.loads(source.read_text(encoding="utf-8")).get("project")
            if not isinstance(project, dict) or project.get("name") != "stella-core":
                return None
            version = project.get("version")
        else:
            distribution = metadata.distribution("stella-core")
            if Path(distribution.locate_file("stella/__init__.py")).resolve() != loaded:
                return None
            version = distribution.version
        return version if isinstance(version, str) and version.strip() else None
    except (metadata.PackageNotFoundError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


@router.get("/status/system-info")
async def system_info(request: Request):
    runtime = runtime_for(request)
    config = getattr(runtime, "config", None)
    path = getattr(runtime.store, "path", None)
    return envelope(request, {"apiVersion": request.app.version, "coreConnected": True,
                              "coreVersion": await run_in_threadpool(core_version),
                              "databasePath": str(path) if path is not None else None,
                              "roleId": getattr(config, "role_id", None),
                              "database": "sqlite", "apiHost": "loopback"})


def system_statistics(request: Request, runtime) -> dict[str, int | float]:
    store = runtime.store
    with store.transaction() as tx:
        tables = {row[0] for row in tx.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        memories = int(tx.execute("SELECT COUNT(*) FROM memories WHERE lifecycle != 'tombstoned' AND invalid_at IS NULL AND (expires_at IS NULL OR expires_at > ?)",
                                  (timestamp(),)).fetchone()[0])
        docs = (lambda kind: int(tx.execute("SELECT COUNT(*) FROM desktop_documents WHERE kind=?",
                                            (kind,)).fetchone()[0])) if "desktop_documents" in tables else lambda _kind: 0
        contacts = docs("contact")
    # 注册表要先拿注册表锁再拿 store 锁；在上面的 store 事务里调用就是锁顺序倒置，
    # 与工作室读文档（先注册表锁后 store 锁）并发时两边互等，API 永久卡死（F13 B1）
    from app.api.v1.routes.roles import registry_for
    roles = registry_for(runtime).count()
    return {"memories": memories, "contacts": contacts, "roles": roles,
            "uptime": max(0, int(time.monotonic() - request.app.state.started_monotonic))}


@router.get("/status/stats")
async def stats(request: Request):
    value = await run_in_threadpool(system_statistics, request, runtime_for(request))
    return envelope(request, value)
