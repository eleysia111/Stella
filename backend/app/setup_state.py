"""N13 K70b：发布版没有任何角色时的「待设置」状态。

做法（用户 2026-12-13 裁决「占位运行时」）：没有角色时用一个内部的空白占位角色
``stella-setup`` 启动 Core，让设置、供应商、诊断、导入角色卡、新建向导这些本来就依赖运行时的
接口照常可用；它没有人设和世界内容，不登记进角色表，角色列表里看不到，微信、日程、冲浪都不启动。
导入或新建后走现有的「切换伴侣」流程换成真角色；切换失败时回到占位，也就是回到待设置。
其余要用到角色的接口返回 409 ``SETUP_REQUIRED``。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from typing import Any

SETUP_ROLE_ID = "stella-setup"
SETUP_DIRECTORY = ".setup-role"
API_PREFIX = "/api/v1"

# 占位角色的最小数据包：Core 加载数据角色要有人设与世界文件，内容都是空的。
_FILES = {
    "manifest.json": json.dumps({
        "stella_spec_version": "1.0.0", "role_id": SETUP_ROLE_ID, "name": "待设置",
        "description": "还没有角色时的内部占位，不对用户显示", "version": "1.0.0",
        "author": "Stella", "created_at": "2026-12-13T00:00:00+08:00",
    }, ensure_ascii=False, indent=2) + "\n",
    "persona/prompt.txt": "Stella 还没有角色。\n",
    "persona/rules.yaml": "rules: []\n",
    "world/world.yaml": (f"role_id: {SETUP_ROLE_ID}\nworld_version: 1.0.0\ntimezone_name: Asia/Shanghai\n"
                         "day_boundary_minute: 0\nslot_definition: []\nplaces: []\n"),
    "world/activities.yaml": "activities: []\n",
    "world/festivals.yaml": "festivals: []\n",
    "world/culture_festival.yaml": "activities: []\n",
    "world/mates.yaml": "mates: []\n",
}

# 待设置状态下放行的接口（N13 §2.1）。其余一律 409 SETUP_REQUIRED。
_ALLOWED_PREFIXES = (
    "/status", "/system/", "/settings", "/diagnostics/", "/events/stream",
)
_ALLOWED_ROLE_ROUTES = (
    ("GET", r"/roles"), ("POST", r"/roles"), ("GET", r"/roles/list"), ("GET", r"/roles/contexts"),
    ("GET", r"/roles/validate-id"), ("POST", r"/roles/import"), ("GET", r"/roles/imports"),
    ("POST", r"/roles/studio/ai-complete"),
)
# 针对某个（非占位）角色的编写类接口：新建向导、角色工作室、激活。运行中角色才有的数据都不放行。
_ROLE_AUTHORING = re.compile(
    r"/roles/(?P<role>[a-z0-9_-]{1,64})(?:"
    r"|/activate|/finalize|/recover|/export|/assets/[^/]+|/assets/upload"
    r"|/generation(?:/apply|/assemble|/steps/[^/]+/(?:accept|generate|keep))?"
    r"|/notebook(?:/accept-reverse|/apply|/reverse)?"
    r"|/persona(?:/update|/validate)?|/persona-prompt(?:/update|/validate)?"
    r"|/speaking-style(?:/update|/validate)?"
    r"|/world/validate-strict|/world/[^/]+(?:/update|/validate)?"
    r")"
)


def is_setup_runtime(runtime: Any) -> bool:
    return getattr(getattr(runtime, "config", None), "role_id", None) == SETUP_ROLE_ID


def setup_required(app: Any) -> bool:
    return is_setup_runtime(getattr(app.state, "stella_runtime", None))


def materialize(data_dir: Path) -> Path:
    """每次进入待设置都重新写一份占位角色，不复用可能被改过的旧文件。"""
    root = Path(data_dir) / SETUP_DIRECTORY
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise RuntimeError("setup role directory is not a plain directory")
    shutil.rmtree(root, ignore_errors=True)
    for name, content in _FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def discard(data_dir: Path) -> None:
    """有了真角色后，占位角色的文件不再需要。"""
    root = Path(data_dir) / SETUP_DIRECTORY
    if root.is_dir() and not root.is_symlink():
        shutil.rmtree(root, ignore_errors=True)


def allowed(method: str, path: str) -> bool:
    """``path`` 是去掉 ``/api/v1`` 前缀之后的路径。"""
    method = method.upper()
    if method == "OPTIONS":
        return True
    if any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in _ALLOWED_PREFIXES):
        return True
    if (method, path.rstrip("/") or "/") in {(m, p) for m, p in _ALLOWED_ROLE_ROUTES}:
        return True
    match = _ROLE_AUTHORING.fullmatch(path.rstrip("/"))
    return bool(match) and match.group("role") != SETUP_ROLE_ID


def install(app: Any) -> None:
    """加在鉴权之内：没带对 API 密钥的请求仍先得到 401。"""
    from app.errors import error_response

    @app.middleware("http")
    async def setup_gate(request, call_next):
        path = request.url.path
        if (path.startswith(API_PREFIX + "/") and setup_required(request.app)
                and not allowed(request.method, path[len(API_PREFIX):])):
            return error_response(request, 409, code="SETUP_REQUIRED")
        return await call_next(request)
