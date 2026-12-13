"""把 Core 里的内置角色导出成一张角色卡（N13 K70c）。

    python backend/packaging/export_role_card.py --role shiroha --core-root D:/stella --out D:/stella-releases/<版本>

导出走 API 自己的 ``GET /v1/roles/{role_id}/export``，数据目录是一个全新的临时目录，所以卡里只有角色文件，
不会带上任何人的记忆、表情库、形象卡、联系人或设置。导出后在另一个全新的发布版（待设置状态）里用
``POST /v1/roles/import`` 导入并激活一次自检，任何一步不通过就以非 0 退出。

用户自己建的角色（不在 Core 里）用 ``--from-data-dir`` 指定一个数据目录（只读）：先把数据库和角色文件
复制到临时目录，再从副本导出；全程禁止连本机以外的地址，不启动渠道与日程，原数据目录不会被写。
表情库默认不进角色卡；加 ``--with-stickers``（D30，只能和 ``--from-data-dir`` 一起用）时只复制这个角色自己的
``stickers/<角色>/``，卡里带上 ``stickers/``，自检时核对导入的张数。输出 ``<角色>-<版本>.sor``。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile
import time
import zipfile

BACKEND = Path(__file__).resolve().parents[1]
KEY = "export-role-card-" + "x" * 40
# 角色卡里只能有角色自己的文件（N13 §3）。
ALLOWED = re.compile(r"(manifest\.json|notebook\.json|persona/[a-z_]+\.(txt|yaml)|world/[a-z_]+\.yaml"
                     r"|assets/(avatar|illustration)\.(png|webp|jpg)"
                     r"|sticker_style/(style\.json|[A-Za-z0-9_-]+\.png))")
# D30：只在 --with-stickers 时允许，文件名由内容 md5 决定，不含用户文字。
STICKERS_ALLOWED = re.compile(r"stickers/(library\.json|s-[0-9a-f]{12}\.(gif|png|jpg|webp))")
# 从已有数据目录导出时只复制这些：数据库与角色、素材、形象卡；记忆以外的聊天媒体、渠道、备份一律不碰。
COPY_FILES = ("stella.sqlite3", "stella.sqlite3-wal", "stella.sqlite3-shm")
COPY_DIRS = ("roles", "role_assets", "sticker_style")


class ExportError(RuntimeError):
    pass


def _client(service):
    from fastapi.testclient import TestClient
    from app.main import create_app
    app = create_app(stella_service=service, api_key=KEY,
                     desktop_encryption_key=base64.urlsafe_b64encode(b"E" * 32))
    client = TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY})
    client.__enter__()
    client.portal.call(service.start)
    return client


def _close(service, client):
    client.portal.call(service.stop)
    client.__exit__(None, None, None)
    service.runtime.close()


class _LoopbackOnly:
    """导出期间只允许连本机：真实数据副本里有供应商配置，不能让任何后台任务出网。"""

    def __enter__(self):
        self.original = socket.socket.connect

        def connect(sock, address, *args):
            host = address[0] if isinstance(address, tuple) else address
            if host not in {"127.0.0.1", "::1", "localhost"}:
                raise ExportError("NETWORK_BLOCKED")
            return self.original(sock, address, *args)
        socket.socket.connect = connect
        return self

    def __exit__(self, *exc):
        socket.socket.connect = self.original


def _copy_data(source: Path, target: Path, sticker_role: str | None = None) -> None:
    for name in COPY_FILES:
        if (source / name).is_file():
            shutil.copy2(source / name, target / name)
    if not (target / "stella.sqlite3").is_file():
        raise ExportError("DATA_DIR_INVALID")
    for name in COPY_DIRS:
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name)
    if sticker_role is not None and (source / "stickers" / sticker_role).is_dir():
        # 只复制这个角色的表情库，别的角色的不碰。
        shutil.copytree(source / "stickers" / sticker_role, target / "stickers" / sticker_role)


def export_card(role_id: str, data_dir: Path | None = None, with_stickers: bool = False) -> bytes:
    from app.sidecar_runtime import build_service
    with tempfile.TemporaryDirectory(prefix="stella-export-") as folder:
        if data_dir is not None:
            _copy_data(data_dir, Path(folder), role_id if with_stickers else None)
        service = build_service(Path(folder))  # personal flavor: the bundled roles are registered
        client = _client(service)
        try:
            response = client.get(f"/api/v1/roles/{role_id}/export",
                                  params={"include_stickers": "true"} if with_stickers else None)
            if response.status_code != 200:
                raise ExportError(f"EXPORT_FAILED:{response.status_code}")
            if with_stickers and response.headers.get("X-Stella-Stickers-Skipped", "0") != "0":
                raise ExportError(f"STICKERS_SKIPPED:{response.headers['X-Stella-Stickers-Skipped']}")
            return response.content
        finally:
            _close(service, client)


def check_contents(raw: bytes, role_id: str, with_stickers: bool = False) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
    unexpected = [name for name in names if not ALLOWED.fullmatch(name)
                  and not (with_stickers and STICKERS_ALLOWED.fullmatch(name))]
    if unexpected:
        raise ExportError(f"UNEXPECTED_FILE:{unexpected[0]}")
    if manifest.get("role_id") != role_id:
        raise ExportError("ROLE_ID_MISMATCH")
    return names


def _sticker_count(raw: bytes) -> int:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if "stickers/library.json" not in archive.namelist():
            return 0
        return len(json.loads(archive.read("stickers/library.json"))["stickers"])


def self_check(raw: bytes, role_id: str) -> None:
    """在一个没有任何内置角色的发布版里导入、激活这张卡。"""
    from app import build_flavor
    from app.api.v1.routes import roles as role_routes
    from app.sidecar_runtime import build_service
    saved = build_flavor.FLAVOR, role_routes.ROLE_ROOT
    with tempfile.TemporaryDirectory(prefix="stella-card-check-") as folder:
        empty = Path(folder) / "no-bundled-roles"
        empty.mkdir()
        build_flavor.FLAVOR, role_routes.ROLE_ROOT = "release", empty
        try:
            service = build_service(Path(folder) / "data")
            client = _client(service)
            try:
                if client.get("/api/v1/system/state").json()["data"].get("setup_required") is not True:
                    raise ExportError("CHECK_NOT_IN_SETUP")
                imported = client.post("/api/v1/roles/import", content=raw,
                                       headers={"Content-Type": "application/zip"})
                if imported.status_code != 201:
                    raise ExportError(f"IMPORT_FAILED:{imported.json().get('error', {}).get('code')}")
                expected = _sticker_count(raw)
                got = (imported.json()["data"].get("stickers") or {}).get("imported", 0)
                if got != expected:
                    raise ExportError(f"STICKERS_IMPORT_MISMATCH:{got}/{expected}")
                job = client.post(f"/api/v1/roles/{role_id}/activate")
                if job.status_code != 202:
                    raise ExportError(f"ACTIVATE_FAILED:{job.status_code}")
                job_id = job.json()["data"]["job_id"]
                for _ in range(1000):
                    status = client.get(f"/api/v1/system/jobs/{job_id}").json()["data"]
                    if status["status"] in {"succeeded", "failed"}:
                        break
                    time.sleep(0.02)
                if status["status"] != "succeeded":
                    raise ExportError(f"ACTIVATE_FAILED:{(status.get('error') or {}).get('code')}")
                if client.get("/api/v1/system/state").json()["data"]["active_role_id"] != role_id:
                    raise ExportError("ACTIVATE_FAILED:not_active")
            finally:
                _close(service, client)
        finally:
            build_flavor.FLAVOR, role_routes.ROLE_ROOT = saved


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--role", required=True)
    parser.add_argument("--core-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--from-data-dir", type=Path, default=None,
                        help="从这个数据目录的副本导出用户自己建的角色（只读，不改原目录）")
    parser.add_argument("--with-stickers", action="store_true",
                        help="D30：带上这个角色的表情库（需要 --from-data-dir）")
    args = parser.parse_args(argv)
    if args.with_stickers and args.from_data_dir is None:
        print(json.dumps({"status": "error", "code": "STICKERS_NEED_DATA_DIR"}), file=sys.stderr)
        return 1
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", args.role):
        print(json.dumps({"status": "error", "code": "ROLE_ID_INVALID"}), file=sys.stderr)
        return 1
    for path in (BACKEND, args.core_root.resolve()):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    try:
        import stella
        if Path(stella.__file__).resolve().parents[1] != args.core_root.resolve():
            raise ExportError("CORE_IMPORT_MISMATCH")
        source = args.from_data_dir.resolve(strict=True) if args.from_data_dir else None
        with _LoopbackOnly():
            raw = export_card(args.role, source, args.with_stickers)
            names = check_contents(raw, args.role, args.with_stickers)
            self_check(raw, args.role)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            version = json.loads(archive.read("manifest.json")).get("version", "0")
        args.out.mkdir(parents=True, exist_ok=True)
        target = args.out / f"{args.role}-{version}{'.sor' if source else '.zip'}"
        target.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        (args.out / (target.name + ".sha256")).write_text(f"{digest}  {target.name}\n", encoding="utf-8")
    except ExportError as error:
        print(json.dumps({"status": "error", "code": str(error)}), file=sys.stderr)
        return 1
    sticker_files = [name for name in names if name.startswith("stickers/s-")]
    names = [name for name in names if not name.startswith("stickers/s-")]
    print(json.dumps({"status": "exported", "file": str(target), "sha256": digest, "bytes": len(raw),
                      "files": names, "stickers": len(sticker_files)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
