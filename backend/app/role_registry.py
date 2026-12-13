"""角色包的持久目录；角色上下文仍由 Core 管理。"""
from __future__ import annotations

import ast
import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading
from datetime import datetime, timezone, timedelta
from uuid import uuid4
from contextlib import contextmanager

from fastapi import HTTPException


SHANGHAI = timezone(timedelta(hours=8))
_LOCK = threading.RLock()
PACKAGE_FILE_LOCK = _LOCK
LOCAL_ASSET_FILES = {f"assets/{kind}.{extension}" for kind in ("avatar", "illustration")
                     for extension in ("png", "jpg", "webp")}
# B5 generation session draft: kept with the package directory so commits
# preserve it, but never part of .sor export/import (not in STELLA_* sets).
LOCAL_DRAFT_FILES = {"generation.json", "generation-image.bin"}


_IGNORED_LSTAT_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_IGNORED_LSTAT_WINERRORS = (21, 123, 1921)  # not ready, invalid name, cannot be resolved
_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def _lstat_or_none(path):
    """os.lstat, or None where pathlib treats the path as missing (CPython 3.12)."""
    try:
        return os.lstat(path)
    except ValueError:
        return None
    except OSError as exc:
        if (getattr(exc, "errno", None) in _IGNORED_LSTAT_ERRNOS
                or getattr(exc, "winerror", None) in _IGNORED_LSTAT_WINERRORS):
            return None
        raise


def _status_is_link(status) -> bool:
    return stat.S_ISLNK(status.st_mode) or (
        _MOUNT_POINT_TAG is not None and getattr(status, "st_reparse_tag", None) == _MOUNT_POINT_TAG)


def _link_by_lstat(path) -> bool:
    """Same result as ``Path.is_symlink() or Path.is_junction()`` in one lstat.

    Mirrors CPython 3.12: missing/invalid paths are not links, other OS errors
    propagate as from is_symlink(). Windows stat is slow, and this check runs
    for every package path component on every request.
    """
    status = _lstat_or_none(path)
    return status is not None and _status_is_link(status)


def _is_link(path: Path) -> bool:
    return _link_by_lstat(path)


def _present_entries(root: Path, names) -> set[str] | None:
    """Allowed package names that have a directory entry under ``root``.

    One listing per parent directory replaces an exists()/is_symlink() probe
    for every allowed name (most are absent; Windows stat is slow). An entry
    exists exactly when ``exists() or is_symlink()`` holds, and matching uses
    the platform's case rules. Callers keep every link/escape check on the
    returned names; nothing is cached across calls. Returns None on any
    unexpected listing error so callers fall back to per-name probes.
    """
    by_parent: dict[str, list[str]] = {}
    for name in names:
        parent, _, _ = name.rpartition("/")
        by_parent.setdefault(parent, []).append(name)
    present = set()
    for parent, members in by_parent.items():
        try:
            with os.scandir(root / parent if parent else root) as entries:
                listed = {os.path.normcase(entry.name) for entry in entries}
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return None
        present.update(name for name in members
                       if os.path.normcase(name.rpartition("/")[2]) in listed)
    return present


def runtime_data_dir(runtime) -> Path:
    data_dir = getattr(runtime, "data_dir", None)
    if data_dir is None:
        store_path = getattr(getattr(runtime, "store", None), "path", None)
        if store_path is None or str(store_path) == ":memory:":
            raise role_error(503, "SERVICE_UNAVAILABLE")
        data_dir = Path(store_path).expanduser().resolve().parent
    return Path(data_dir).expanduser().resolve()


def asset_override_directory(runtime, role_id: str, *, create: bool = False) -> Path:
    checked_role_id(role_id)
    root = runtime_data_dir(runtime)
    base = root / "role_assets"
    directory = base / role_id
    for path in (base, directory):
        status = _lstat_or_none(path)
        if status is None:
            # Missing: resolve() is its already-checked parent plus this name,
            # so it stays inside root; skip Windows' per-component fallback.
            continue
        if _status_is_link(status) or not path.resolve().is_relative_to(root):
            raise role_error(422, "INVALID_INPUT")
    if create:
        root.mkdir(parents=True, exist_ok=True)
        base.mkdir(exist_ok=True)
        if _is_link(base) or not base.resolve().is_relative_to(root):
            raise role_error(422, "INVALID_INPUT")
        directory.mkdir(exist_ok=True)
        if _is_link(directory) or not directory.resolve().is_relative_to(root):
            raise role_error(422, "INVALID_INPUT")
    for path in (root / "role_assets", directory):
        if _is_link(path) or not path.resolve().is_relative_to(root):
            raise role_error(422, "INVALID_INPUT")
    return directory


def find_asset(directory: Path, asset_type: str):
    candidates = (("png", "image/png"), ("jpg", "image/jpeg"), ("webp", "image/webp"))
    # is_file() can only hold for a listed entry; probe just those (same order).
    present = _present_entries(directory, [f"{asset_type}.{extension}" for extension, _ in candidates])
    for extension, mime_type in candidates:
        if present is not None and f"{asset_type}.{extension}" not in present:
            continue
        path = directory / f"{asset_type}.{extension}"
        if path.is_file():
            if _is_link(path) or not path.resolve().is_relative_to(directory.resolve()):
                raise role_error(422, "INVALID_INPUT")
            return path, mime_type
    return None


def _voice_schema(root: Path) -> int | None:
    """``voice_schema`` of a data role's persona/voice.yaml: 1 or 2, else None (absent or unreadable)."""
    path = root / "persona" / "voice.yaml"
    if _is_link(path) or not path.is_file():
        return None
    import yaml
    from stella.roles.yaml_support import safe_load
    try:
        value = safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        return None
    schema = value.get("voice_schema") if isinstance(value, dict) else None
    return schema if type(schema) is int and schema in (1, 2) else None


def role_error(status: int, code: str, **details) -> HTTPException:
    return HTTPException(status, detail={"code": code, **details})


def issue(code: str, path: str, message: str, *, line=None, column=None, field=None) -> dict:
    return {"code": code, "path": path, "line": line, "column": column, "field": field, "message": message}


def checked_role_id(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-z0-9_-]{1,64}", value) is None:
        raise role_error(422, "INVALID_INPUT")
    return value


def valid_draft_id(value: str) -> bool:
    reserved = {"con", "prn", "aux", "nul", "list", "contexts", "imports", "import", "studio", "validate-id"}
    reserved.update(f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10))
    return re.fullmatch(r"[a-z0-9_-]{1,64}", value) is not None and value not in reserved


class RoleRegistryStore:
    """共享 runtime.store 的事务和 SQLite；构造本身不访问文件或数据库。

    set_active_role 只能在 Core 已完成角色装入和 service ready 后调用。
    create_job 属于生命周期协调器，不在 registry 中伪造 runtime 激活。
    """

    def __init__(self, runtime, *, bundled_root: Path | None = None):
        self.runtime = runtime
        if bundled_root is None:
            from app.api.v1.routes.roles import ROLE_ROOT
            bundled_root = ROLE_ROOT
        self.bundled_root = Path(bundled_root).resolve()
        self._file_changes = None
        self._file_operation = None
        self._schema_connection = None
        self._migration_connection = None
        self._migration_changes = None
        self._runtime_root = None

    def _data_root(self):
        if self._runtime_root is None:
            self._runtime_root = runtime_data_dir(self.runtime)
        return self._runtime_root

    @contextmanager
    def _transaction(self):
        """把文件补偿延迟到 SQLite 真正 commit 后，失败仍可恢复旧包。"""
        with _LOCK:
            self._recover_file_operation()
            changes = []
            self._file_changes = changes
            try:
                with self.runtime.store.transaction() as tx:
                    yield tx
            except BaseException:
                self._recover_file_operation()
                raise
            else:
                self._recover_file_operation()
            finally:
                self._file_changes = None
                self._file_operation = None

    def _file_journal_path(self):
        return self._data_root() / ".role-file-operation.json"

    def _write_file_operation(self, role_id, before_record, expected_record, changes, cleanup=()):
        journal_path = self._file_journal_path()
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        if _is_link(journal_path):
            raise role_error(503, "ROLE_FILE_RECOVERY_REQUIRED")
        # A transaction may migrate multiple packages. Keep every operation until
        # the single database commit succeeds; never replace an unfinished journal.
        if self._file_operation is None:
            if journal_path.exists():
                raise role_error(503, "ROLE_FILE_RECOVERY_REQUIRED")
            self._file_operation = {"version": 2, "operations": []}
        operation = {
            "role_id": role_id,
            "before_record": before_record,
            "expected_record": expected_record,
            "changes": [{key: str(value) if isinstance(value, Path) else value for key, value in item.items()}
                        for item in changes],
            "cleanup": [str(path) for path in cleanup],
        }
        self._file_operation["operations"].append(operation)
        descriptor, temporary = tempfile.mkstemp(prefix=".role-file-operation-", dir=journal_path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(self._file_operation, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, journal_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _check_tree(path, *, allowed=None):
        """Inspect without following links, including nested Windows junctions."""
        def linked(candidate):
            metadata = candidate.lstat()
            return (stat.S_ISLNK(metadata.st_mode)
                    or bool(getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))

        # Destructive operations inspect actual filesystem metadata independently
        # of the package reader. Invalid supported file content may be deleted;
        # links/reparse points and paths outside the owned tree may not.
        if linked(path) or not path.is_dir():
            raise role_error(422, "ROLE_RECOVERY_UNSAFE")
        pending = [path]
        while pending:
            directory = pending.pop()
            for child in directory.iterdir():
                if linked(child) or not child.resolve().is_relative_to(path.resolve()):
                    raise role_error(422, "ROLE_RECOVERY_UNSAFE")
                relative = child.relative_to(path).as_posix()
                if child.is_dir():
                    if allowed is not None and not any(item.startswith(relative + "/") for item in allowed):
                        raise role_error(422, "ROLE_RECOVERY_UNSAFE")
                    pending.append(child)
                elif not child.is_file() or (allowed is not None and relative not in allowed):
                    raise role_error(422, "ROLE_RECOVERY_UNSAFE")

    def _recover_file_operation(self):
        with _LOCK:
            try:
                self._recover_file_operation_locked()
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, HTTPException):
                # Keep the durable journal and backups. A later request/startup
                # retries the same compensation after a file lock is released.
                raise role_error(503, "ROLE_FILE_RECOVERY_REQUIRED") from None

    @staticmethod
    def _journal_operations(journal):
        if not isinstance(journal, dict) or journal.get("version") not in {None, 1, 2}:
            raise ValueError("journal_invalid")
        operations = journal.get("operations") if journal.get("version") == 2 else [journal]
        if not isinstance(operations, list) or not operations:
            raise ValueError("journal_invalid")
        for operation in operations:
            if (not isinstance(operation, dict) or not isinstance(operation.get("role_id"), str)
                    or not {"before_record", "expected_record", "changes"}.issubset(operation)
                    or not all(operation.get(key) is None or isinstance(operation[key], dict)
                               for key in ("before_record", "expected_record"))
                    or not isinstance(operation.get("changes"), list) or not operation["changes"]
                    or not isinstance(operation.get("cleanup", []), list)
                    or not all(isinstance(path, str) for path in operation.get("cleanup", []))):
                raise ValueError("journal_invalid")
            for change in operation["changes"]:
                if (not isinstance(change, dict) or type(change.get("had_original")) is not bool
                        or not all(isinstance(change.get(key), str) for key in ("destination", "backup"))):
                    raise ValueError("journal_invalid")
        return operations

    def _recover_file_operation_locked(self):
        journal_path = self._file_journal_path()
        # One lstat answers both checks; for a non-link, exists() == lstat ok.
        journal_status = _lstat_or_none(journal_path)
        if journal_status is None:
            return
        if _status_is_link(journal_status):
            raise ValueError("journal_link")
        with journal_path.open("r", encoding="utf-8") as stream:
            journal = json.load(stream)
        operations = self._journal_operations(journal)
        root = self._data_root()

        def safe_path(value, role_id, *, kind):
            path = Path(value)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("journal_path_invalid")
            parent = path.parent
            if parent not in {root / "roles", root / "role_assets", root / "stickers"}:
                raise ValueError("journal_path_invalid")
            if kind == "destination":
                valid = path.name == role_id
            elif kind == "cleanup":
                valid = parent == root / "roles" and path.name.startswith(".role-stage-")
            else:
                valid = ((parent == root / "roles" and re.fullmatch(r"[.]role-(?:backup|delete)-[0-9a-f]{32}", path.name))
                         or (parent in {root / "role_assets", root / "stickers"}
                             and re.fullmatch(re.escape("." + role_id) + r"-delete-[0-9a-f]{32}", path.name)))
            if not valid or any(_is_link(item) for item in (parent, path)) or not path.resolve().is_relative_to(root):
                raise ValueError("journal_path_invalid")
            return path

        def remove_tree(path):
            if path.exists():
                self._check_tree(path)
                shutil.rmtree(path)
                if path.exists():
                    raise OSError("cleanup_incomplete")

        # Validate every path before performing any destructive compensation.
        resolved = []
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            for operation in operations:
                role_id = checked_role_id(operation["role_id"])
                changes = [(safe_path(item["destination"], role_id, kind="destination"),
                            safe_path(item["backup"], role_id, kind="backup"), item["had_original"])
                           for item in operation["changes"]]
                cleanup = [safe_path(value, role_id, kind="cleanup") for value in operation.get("cleanup", [])]
                current = self._read(tx, role_id)
                before, expected = operation.get("before_record"), operation.get("expected_record")
                committed = current == expected if expected is not None else before is not None and current is None
                resolved.append((committed, changes, cleanup))
        for committed, changes, cleanup in reversed(resolved):
            for destination, backup, had_original in reversed(changes):
                if committed:
                    remove_tree(backup)
                elif had_original:
                    if backup.exists():
                        self._check_tree(backup)
                        remove_tree(destination)
                        os.replace(backup, destination)
                else:
                    remove_tree(destination)
            for path in cleanup:
                remove_tree(path)
        journal_path.unlink()

    def _schema(self, tx):
        if self._schema_connection is tx:
            return
        tx.execute("""CREATE TABLE IF NOT EXISTS role_registry (
            role_id TEXT PRIMARY KEY, status TEXT NOT NULL, source TEXT NOT NULL,
            payload_json TEXT NOT NULL)""")
        tx.execute("CREATE UNIQUE INDEX IF NOT EXISTS role_registry_one_active ON role_registry(status) WHERE status='active'")
        tx.execute("CREATE TABLE IF NOT EXISTS role_registry_migrations (migration_key TEXT PRIMARY KEY)")
        self._schema_connection = tx

    @staticmethod
    def _read(tx, role_id):
        row = tx.execute("SELECT payload_json FROM role_registry WHERE role_id=?", (role_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _save(tx, value):
        from app.setup_state import SETUP_ROLE_ID
        if value["role_id"] == SETUP_ROLE_ID:
            # N13 K70b: the internal placeholder is never a registered role.
            raise role_error(422, "INVALID_INPUT")
        tx.execute("""INSERT INTO role_registry(role_id,status,source,payload_json) VALUES(?,?,?,?)
            ON CONFLICT(role_id) DO UPDATE SET status=excluded.status, source=excluded.source,
            payload_json=excluded.payload_json""", (value["role_id"], value["status"], value["source"],
                                                    json.dumps(value, ensure_ascii=False)))

    def _user_path(self, role_id):
        checked_role_id(role_id)
        root = self._data_root()
        candidate = root / "roles" / role_id
        if any(_is_link(path) for path in (root / "roles", candidate)) or not candidate.resolve().is_relative_to(root):
            raise role_error(422, "ROLE_RECOVERY_UNSAFE")
        return candidate

    def _package_path(self, value, *, check_files=True):
        role_id = checked_role_id(value["role_id"])
        path = (self.bundled_root / role_id) if value["source"] == "bundled" else self._user_path(role_id)
        if value["source"] == "bundled":
            override = self._user_path(role_id)
            if (override / "manifest.json").is_file() or (override / "__init__.py").is_file():
                path = override
        if _is_link(path):
            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_PATH_INVALID", "manifest.json", "角色包路径无效")])
        root = path.resolve()
        if not root.is_relative_to(path.parent.resolve()):
            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_PATH_INVALID", "manifest.json", "角色包路径无效")])
        if check_files:
            from app.api.v1.routes.roles import ROLE_FILES, STELLA_REQUIRED_FILES, STELLA_OPTIONAL_FILES
            allowed = set(ROLE_FILES) | STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES | LOCAL_ASSET_FILES | LOCAL_DRAFT_FILES | {"wechat_persona_prompt.override.txt"}
            checked_prefixes = set()
            present = _present_entries(path, allowed)
            for relative in allowed:
                if present is not None and relative not in present:
                    continue
                candidate = path / relative
                if not candidate.exists():
                    continue
                current = path
                for part in Path(relative).parts:
                    current = current / part
                    # Each existing prefix is checked once in this call only. Do not
                    # cache across requests: files may be edited/replaced.
                    if current in checked_prefixes:
                        continue
                    checked_prefixes.add(current)
                    if _is_link(current):
                        raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_PATH_INVALID", relative, "角色包路径无效")])
                # Every existing component was checked above. With links/reparse
                # points rejected, the lexical child path cannot escape root; avoid
                # resolving every file again on Windows.
        return path

    def package_path(self, role_id: str, *, _check_files=True) -> Path:
        # Internal file lookup needs the stored record, not the public asset
        # metadata (which itself resolves the same package). Always validate
        # the selected path below, including after draft materialization.
        value = self._require_record(role_id)
        if value.get("recovery_required"):
            raise role_error(409, "ROLE_RECOVERY_REQUIRED")
        if value["status"] == "draft" and not value["package_available"]:
            self.materialize_draft(role_id)
            value = self._require_record(role_id)
        if value["status"] == "retained":
            raise role_error(409, "ROLE_RETAINED_CANNOT_ACTIVATE")
        path = (self._package_path(value) if _check_files
                else self._package_path(value, check_files=False))
        if not value["package_available"] or not path.is_dir():
            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_MISSING", "manifest.json", "角色包文件缺失")])
        return path

    @staticmethod
    def _value(manifest, source, status, path, *, issues=None, package_available=True):
        return {"role_id": manifest["role_id"], "name": manifest.get("name") or manifest["role_id"],
                "version": manifest.get("version") or "0.0.0", "author": manifest.get("author") if isinstance(manifest.get("author"), str) else "未知作者",
                "description": manifest.get("description") or "", "source": source, "status": status,
                "editable": True, "package_available": package_available,
                "data_state": "retained_locked" if status == "retained" else "available",
                "package_path": str(path) if path else None, "validation_issues": issues or [],
                "pending_restart": False}

    def _inspect_directory(self, path):
        from app.api.v1.routes.roles import _validate_registry_directory
        return _validate_registry_directory(path)

    def ensure_migrated(self):
        self._recover_file_operation()
        connection = self.runtime.store._ensure_open()
        if (self._migration_connection is connection
                and self._migration_changes == connection.total_changes):
            return
        with self._transaction() as tx:
            self._schema(tx)
            if not tx.execute("SELECT 1 FROM role_registry_migrations WHERE migration_key='bundled-v1'").fetchone():
                active_id = str(getattr(getattr(self.runtime, "config", None), "role_id", ""))
                for path in sorted(self.bundled_root.iterdir()) if self.bundled_root.is_dir() else []:
                    if not path.is_dir() or path.is_symlink() or not re.fullmatch(r"[a-z0-9_-]{1,64}", path.name):
                        continue
                    if not ((path / "__init__.py").is_file() or (path / "manifest.json").is_file()):
                        continue
                    manifest, issues = self._inspect_directory(path)
                    manifest["role_id"] = path.name
                    status = "blocked" if issues else ("active" if path.name == active_id else "inactive")
                    if self._read(tx, path.name) is None:
                        self._save(tx, self._value(manifest, "bundled", status, path, issues=issues))
                tx.execute("INSERT INTO role_registry_migrations VALUES('bundled-v1')")
            if not tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_documents'").fetchone():
                self._migration_connection = connection
                self._migration_changes = connection.total_changes
                return
            rows = tx.execute("SELECT kind,id,payload_json FROM desktop_documents WHERE kind IN ('role','role_import') ORDER BY kind,id").fetchall()
            for kind, legacy_id, payload_json in rows:
                key = f"legacy:{kind}:{legacy_id}"
                if tx.execute("SELECT 1 FROM role_registry_migrations WHERE migration_key=?", (key,)).fetchone():
                    continue
                old = json.loads(payload_json)
                role_id = old.get("role_id") or old.get("id") or legacy_id
                if not isinstance(role_id, str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", role_id):
                    role_id = "legacy-" + hashlib.sha256(str(role_id).encode()).hexdigest()[:24]
                current = self._read(tx, role_id)
                if current and current.get("recovery_required"):
                    tx.execute("INSERT INTO role_registry_migrations VALUES(?)", (key,))
                    continue
                if current is not None:
                    role_id = f"{role_id[:38]}-import-{hashlib.sha256(key.encode()).hexdigest()[:12]}"
                path = self._user_path(role_id)
                if self._read(tx, role_id) is None and path.is_dir():
                    # Existing unregistered bytes win over legacy archive import.
                    # Finish the marker so subsequent startups never rename or
                    # repeatedly attempt to materialize over the same directory.
                    self._save(tx, self._orphan_value(role_id, path))
                    tx.execute("INSERT INTO role_registry_migrations VALUES(?)", (key,))
                    continue
                if kind == "role_import":
                    from app.api.v1.routes.roles import _decode_registry_archive
                    try:
                        raw = base64.b64decode(old["archive_base64"], validate=True)
                        if hashlib.sha256(raw).hexdigest() != old.get("sha256"):
                            raise ValueError("integrity")
                        manifest, files, _warnings = _decode_registry_archive(raw)
                        manifest = {**manifest, "role_id": role_id}
                        files = self._with_manifest(files, manifest)
                        value = self._value(manifest, "imported", "inactive", self._user_path(role_id))
                    except (HTTPException, ValueError, KeyError):
                        manifest = {**old.get("manifest", {}), "role_id": role_id, "name": old.get("name", role_id), "version": old.get("role_version", "0.0.0")}
                        problem = issue("LEGACY_PACKAGE_INVALID", "manifest.json", "旧角色包校验失败，请重新导入有效包")
                        self._save(tx, self._value(manifest, "imported", "blocked", None, issues=[problem], package_available=False))
                    else:
                        # Filesystem/commit failures must abort and roll back all
                        # migrations; they are not invalid package diagnostics.
                        self._commit_files(tx, value, files)
                else:
                    manifest = {**old, "role_id": role_id, "version": old.get("version", "0.0.0")}
                    self._save(tx, self._value(manifest, "created", "draft", None, package_available=False))
                tx.execute("INSERT INTO role_registry_migrations VALUES(?)", (key,))
        self._migration_connection = connection
        self._migration_changes = connection.total_changes

    def _pending(self, tx, role_id):
        if not tx.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_documents'").fetchone():
            return False
        rows = tx.execute("SELECT payload_json FROM desktop_documents WHERE kind='pending_restart'").fetchall()
        return any(json.loads(row[0]).get("role_id") == role_id for row in rows)

    def _public(self, tx, value):
        value = dict(value)
        value.pop("file_revision", None)
        value.pop("orphan_recovered", None)
        value.setdefault("recovery_required", False)
        value["pending_restart"] = self._pending(tx, value["role_id"])
        value.pop("package_path", None)
        assets = {"avatar": None, "illustration": None}
        roots = []
        if value["package_available"] and not value["recovery_required"]:
            if getattr(self.runtime, "data_dir", None) is not None:
                try:
                    roots.append(asset_override_directory(self.runtime, value["role_id"]))
                except HTTPException:
                    pass
            try:
                roots.append(self._package_path(value) / "assets")
            except HTTPException:
                pass
            if value["source"] == "bundled":
                bundled = self.bundled_root / value["role_id"]
                if not _is_link(bundled) and bundled.resolve().is_relative_to(self.bundled_root):
                    roots.append(bundled / "assets")
        for asset_type in assets:
            for directory in roots:
                found = find_asset(directory, asset_type)
                if found:
                    path, _mime_type = found
                    assets[asset_type] = {"url": f"/api/v1/roles/{value['role_id']}/assets/{asset_type}",
                                          "updated_at": datetime.fromtimestamp(path.stat().st_mtime, SHANGHAI).isoformat(timespec="milliseconds")}
                if assets[asset_type]:
                    break
        value["assets"] = assets
        return value

    def asset_directories(self, value):
        """Return override-first lookup roots, keeping bundled defaults reachable."""
        if value.get("recovery_required"):
            raise role_error(409, "ROLE_RECOVERY_REQUIRED")
        roots = []
        if getattr(self.runtime, "data_dir", None) is not None:
            roots.append(asset_override_directory(self.runtime, value["role_id"]))
        if value["package_available"]:
            roots.append(self._package_path(value) / "assets")
        if value["source"] == "bundled":
            bundled = self.bundled_root / value["role_id"]
            if _is_link(bundled) or not bundled.resolve().is_relative_to(self.bundled_root):
                raise role_error(422, "ROLE_PACKAGE_INVALID")
            roots.append(bundled / "assets")
        result = []
        seen = set()
        for root in roots:
            key = str(root.resolve())
            if key not in seen:
                seen.add(key)
                result.append(root)
        return result

    def list_roles(self, page=1, page_size=20, search=""):
        self.ensure_migrated()
        with self.runtime.store.transaction() as tx:
            values = [json.loads(row[0]) for row in tx.execute("SELECT payload_json FROM role_registry ORDER BY role_id")]
            values = [value for value in values if search.casefold() in (value["name"] + " " + value["description"]).casefold()]
            return [self._public(tx, value) for value in values[(page - 1) * page_size:page * page_size]], len(values)

    def count(self):
        self.ensure_migrated()
        with self.runtime.store.transaction() as tx:
            return tx.execute("SELECT COUNT(*) FROM role_registry").fetchone()[0]

    def get_role(self, role_id):
        checked_role_id(role_id)
        self.ensure_migrated()
        with self.runtime.store.transaction() as tx:
            value = self._read(tx, role_id)
            return self._public(tx, value) if value else None

    def role_detail(self, role_id):
        """File inspection belongs to the detail endpoint, not role authorization."""
        with PACKAGE_FILE_LOCK:
            result = self.require_role(role_id)
            result["world_files"] = []
            # G40 (D29 §5): the studio shows「升级说话方式」only for a schema 1 data role.
            result["voice_schema"] = None
            if result["status"] != "retained" and result["package_available"] and not result.get("recovery_required"):
                from app.api.v1.routes.roles import WORLD_FILES
                root = self._package_path(result)
                result["world_files"] = sorted(key for key, filename in WORLD_FILES.items()
                                               if (root / "world" / filename).is_file())
                if result.get("source") != "bundled":
                    result["voice_schema"] = _voice_schema(root)
            return result

    def require_role(self, role_id):
        value = self.get_role(role_id)
        if value is None:
            raise role_error(404, "ROLE_NOT_FOUND")
        return value

    def _require_record(self, role_id):
        checked_role_id(role_id)
        self.ensure_migrated()
        with self.runtime.store.transaction() as tx:
            value = self._read(tx, role_id)
        if value is None:
            raise role_error(404, "ROLE_NOT_FOUND")
        return value

    def active_role_id(self):
        self.ensure_migrated()
        with self.runtime.store.transaction() as tx:
            row = tx.execute("SELECT role_id FROM role_registry WHERE status='active'").fetchone()
            return row[0] if row else None

    def list_contexts(self):
        self.ensure_migrated()
        method = getattr(self.runtime.store, "list_role_contexts", None)
        if not callable(method):
            raise role_error(503, "SERVICE_UNAVAILABLE")
        with self.runtime.store.transaction() as tx:
            retained = {row[0] for row in tx.execute("SELECT role_id FROM role_registry WHERE status='retained'")}
        return [value for value in method() if value["role_id"] not in retained]

    @staticmethod
    def _with_manifest(files, manifest):
        result = dict(files)
        old_manifest = json.loads(files["manifest.json"]) if "manifest.json" in files else None
        old_role_id = old_manifest["role_id"] if old_manifest else manifest["role_id"]
        result["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
        if old_role_id != manifest["role_id"]:
            if "__init__.py" in result:
                source = result["__init__.py"].decode()
                tree = ast.parse(source)
                for node in tree.body:
                    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ROLE_ID" for t in node.targets):
                        node.value = ast.Constant(manifest["role_id"])
                result["__init__.py"] = ast.unparse(tree).encode()
            if "world/world.yaml" in result:
                from app.notebook_conversion import splice_yaml
                result["world/world.yaml"] = splice_yaml(result["world/world.yaml"], {"role_id":manifest["role_id"]}, None)
        if "notebook.json" in result:
            from app.role_notebook import read_notebook, source_revision, encode
            notebook = read_notebook(result["notebook.json"], old_role_id)
            matched = notebook["base_source_revision"] == source_revision(files, old_manifest or manifest)
            notebook.update(role_id=manifest["role_id"], origin="imported")
            if matched:
                notebook["base_source_revision"] = source_revision(result, manifest)
            if notebook["last_application"]:
                notebook["last_application"].update(imported_history=True, source_role_id=old_role_id)
            result["notebook.json"] = encode(notebook)
        return result

    def _commit_files(self, tx, value, files):
        """文件提交失败恢复原包；调用方的数据库事务回滚 registry。"""
        path = self._user_path(value["role_id"])
        if value.get("recovery_required"):
            raise role_error(409, "ROLE_RECOVERY_REQUIRED")
        before = self._read(tx, value["role_id"])
        if value.get("orphan_recovered") or (before and before.get("orphan_recovered")):
            if path.exists():
                self._check_tree(path, allowed=self._recoverable_files())
            value = {**value, "orphan_recovered": True}
        if before is None and path.exists():
            raise role_error(409, "ROLE_RECOVERY_REQUIRED")
        # Every real file replacement, even same-value metadata serialization,
        # needs a unique commit identity for SQLite/journal compensation.
        value = {**value, "file_revision": uuid4().hex}
        path.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".role-stage-", dir=path.parent))
        backup = path.with_name(f".role-backup-{uuid4().hex}")
        try:
            self._write_file_operation(value["role_id"], before, value, [
                {"destination": path, "backup": backup, "had_original": path.exists()},
            ], cleanup=[stage])
        except BaseException:
            journal = self._file_journal_path()
            tracked = False
            if journal.exists():
                with journal.open("r", encoding="utf-8") as stream:
                    tracked = any(str(stage) in operation.get("cleanup", [])
                                  for operation in self._journal_operations(json.load(stream)))
            if not tracked:
                # No durable journal owns this stage yet. Do not leave an
                # anonymous directory, and do not swallow a failed cleanup.
                self._check_tree(stage)
                shutil.rmtree(stage)
                if stage.exists():
                    raise OSError("unregistered_stage_cleanup_incomplete")
            raise
        for name, content in files.items():
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        if path.exists():
            os.replace(path, backup)
        if self._file_changes is not None:
            self._file_changes.append((path, backup))
        os.replace(stage, path)
        self._save(tx, value)

    def upsert_import(self, manifest, files, *, on_conflict=None, restore_retained_data=False, confirm_role_id=None):
        self.ensure_migrated()
        role_id = checked_role_id(manifest["role_id"])
        with self._transaction() as tx:
            old = self._read(tx, role_id)
            if old and old.get("recovery_required"):
                raise role_error(409, "ROLE_RECOVERY_REQUIRED")
            if old is None and self._user_path(role_id).exists():
                raise role_error(409, "ROLE_RECOVERY_REQUIRED")
            restored = bool(old and old["status"] == "retained")
            if restored:
                if not restore_retained_data:
                    raise role_error(409, "ROLE_ID_RESERVED")
                if confirm_role_id != role_id:
                    raise role_error(422, "ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED")
            elif restore_retained_data:
                raise role_error(422, "INVALID_INPUT")
            elif old:
                if on_conflict not in {"new_version", "new_role"}:
                    raise role_error(409, "ROLE_ID_CONFLICT", role_id=role_id, existing_version=old["version"])
                if on_conflict == "new_version":
                    if old["version"] == manifest["version"]:
                        raise role_error(409, "ROLE_ID_CONFLICT", role_id=role_id, existing_version=old["version"])
                    if old["status"] == "active" or old["source"] == "bundled":
                        # 活动包/安装包不就地覆盖，新版本获得独立、inactive 的包身份。
                        suffix = re.sub(r"[^a-z0-9_-]", "-", manifest["version"].lower())[:20]
                        role_id = f"{role_id[:40]}-v{suffix}"
                        if self._read(tx, role_id) is not None:
                            raise role_error(409, "ROLE_ID_CONFLICT", role_id=role_id, existing_version=manifest["version"])
                else:
                    role_id = f"{role_id[:48]}-{uuid4().hex[:12]}"
            manifest = {**manifest, "role_id": role_id}
            value = self._value(manifest, "imported", "inactive", self._user_path(role_id))
            self._commit_files(tx, value, self._with_manifest(files, manifest))
        result = self.require_role(role_id)
        if restored:
            result.update(package_restored=True, data_retained=True)
        return result

    @staticmethod
    def _draft_files(payload):
        import yaml
        manifest = {
            "stella_spec_version": "1.0.0", "role_id": payload["role_id"],
            "name": payload["name"], "version": payload.get("version") or "1.0.0", "author": payload.get("author", ""),
            "description": payload.get("description", ""),
            "created_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        }
        # Neutral technical defaults; persona and avatar must come from the user.
        return {
            "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            "persona/prompt.txt": b"",
            "persona/rules.yaml": yaml.safe_dump({"rules": "自然表达；不确定时说明不确定。"}, allow_unicode=True).encode("utf-8"),
            "world/schedule.yaml": yaml.safe_dump({
                "timezone_name": "Asia/Shanghai", "day_boundary_minute": 0,
                "slot_definition": [{"id": "all_day", "start": "00:00", "end": "00:00"}],
                "school": {},
            }, sort_keys=False).encode("utf-8"),
            "world/places.yaml": b"places: []\n",
        }

    @staticmethod
    def _recoverable_files():
        from app.api.v1.routes.roles import ROLE_FILES, STELLA_REQUIRED_FILES, STELLA_OPTIONAL_FILES
        return set(ROLE_FILES) | STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES | LOCAL_ASSET_FILES | LOCAL_DRAFT_FILES | {"wechat_persona_prompt.override.txt"}

    def _orphan_value(self, role_id, path):
        value = self._value({"role_id": role_id}, "created", "blocked", path)
        value.update(recovery_required=True, validation_issues=[
            issue("ROLE_RECOVERY_REQUIRED", "manifest.json", "发现未登记角色目录，请先显式恢复草稿或删除")])
        return value

    def discover_orphans(self):
        """Startup only: register candidates without reading or executing their files."""
        self.ensure_migrated()
        with _LOCK, self.runtime.store.transaction() as tx:
            root = self._data_root() / "roles"
            if _is_link(root):
                raise role_error(422, "ROLE_RECOVERY_UNSAFE")
            if not root.exists():
                return
            for path in sorted(root.iterdir()):
                if not valid_draft_id(path.name) or _is_link(path) or not path.is_dir():
                    continue
                if self._read(tx, path.name) is not None:
                    continue
                self._save(tx, self._orphan_value(path.name, path))

    def recover_orphan(self, role_id):
        self.ensure_migrated()
        with self._transaction() as tx:
            value = self._read(tx, checked_role_id(role_id))
            if value is None:
                raise role_error(404, "ROLE_NOT_FOUND")
            if not value.get("recovery_required"):
                raise role_error(409, "CONFLICT")
            path = self._user_path(role_id)
            if not path.exists():
                raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[
                    issue("PACKAGE_MISSING", "manifest.json", "角色包文件缺失")])
            self._check_tree(path, allowed=self._recoverable_files())
            from app.api.v1.routes.roles import MAX_ROLE_EXPANDED_BYTES, MAX_ROLE_FILES
            files = {}
            total = 0
            for name in sorted(self._recoverable_files()):
                candidate = path / name
                if candidate.is_file():
                    total += candidate.stat().st_size
                    if total > MAX_ROLE_EXPANDED_BYTES or len(files) >= MAX_ROLE_FILES:
                        raise role_error(422, "ROLE_RECOVERY_UNSAFE")
                    files[name] = candidate.read_bytes()
            if "manifest.json" in files:
                try:
                    manifest = json.loads(files["manifest.json"])
                    if not isinstance(manifest, dict) or manifest.get("role_id") != role_id:
                        raise ValueError()
                    from app.api.v1.routes.roles import RegistryMetadataPatch
                    metadata = {key: manifest[key] for key in ("name", "author", "description") if key in manifest}
                    validated = RegistryMetadataPatch.model_validate(metadata, strict=True).model_dump(exclude_unset=True)
                    if any(item is None for item in validated.values()) or ("name" in validated and not validated["name"].strip()):
                        raise ValueError()
                    version = manifest.get("version", value["version"])
                    if not isinstance(version, str) or not version.strip() or len(version) > 4000:
                        raise ValueError()
                    for item in (*validated.values(), version):
                        item.encode("utf-8")
                    value.update(validated, version=version)
                except (ValueError, UnicodeError, RecursionError):
                    raise role_error(422, "ROLE_PACKAGE_INVALID") from None
            if "__init__.py" in files and not {
                "persona/prompt.txt", "persona/rules.yaml", "world/schedule.yaml", "world/places.yaml"
            }.issubset(files):
                from app.api.v1.routes.roles import ROLE_FILES
                missing = set(ROLE_FILES) - files.keys()
                if missing:
                    raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[
                        issue("PACKAGE_REQUIRED_FILE_MISSING", name, "角色包缺少必要文件") for name in sorted(missing)])
                _manifest, problems = self._inspect_directory(path)
                if problems:
                    raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems)
            # Preserve every existing byte. Supply only missing data-only draft
            # documents so an interrupted creation can resume in Studio.
            if "__init__.py" not in files:
                files = {**self._draft_files(value), **files}
            value.update(status="draft", recovery_required=False, orphan_recovered=True,
                         validation_issues=[])
            self._commit_files(tx, value, files)
        return self.require_role(role_id)

    def validate_id(self, role_id):
        self.ensure_migrated()
        with _LOCK, self.runtime.store.transaction() as tx:
            valid_format = valid_draft_id(role_id)
            old = self._read(tx, role_id) if valid_format else None
            if valid_format and old is None and not self._user_path(role_id).exists():
                return {"valid": True}
            orphan = valid_format and (old.get("recovery_required", False) if old else self._user_path(role_id).exists())
            reason = ("须为 1–64 位小写字母、数字、下划线或连字符，且不能使用系统保留名" if not valid_format else
                      "存在未登记的角色目录，请在角色库恢复草稿或删除" if orphan else
                      "该 ID 已为保留数据预留" if old and old["status"] == "retained" else "该 ID 已被占用")
            base = re.sub(r"[^a-z0-9_-]+", "-", role_id.lower()).strip("-_")[:48] or "role"
            if not valid_draft_id(base):
                base = "role-" + base
            suggestion = base
            index = 2
            while self._read(tx, suggestion) is not None or self._user_path(suggestion).exists():
                suggestion = f"{base}-{index}"
                index += 1
            return {"valid": False, "reason": reason, "suggestion": suggestion,
                    "reason_code": "ROLE_RECOVERY_REQUIRED" if orphan else "ROLE_ID_RESERVED" if old and old["status"] == "retained" else "ROLE_ID_CONFLICT" if valid_format else "INVALID_INPUT"}

    def create_draft(self, payload):
        self.ensure_migrated()
        role_id = checked_role_id(payload.get("role_id") or payload.get("id") or ("role-" + uuid4().hex[:16]))
        if not valid_draft_id(role_id):
            raise role_error(422, "INVALID_INPUT", field="role_id")
        with self._transaction() as tx:
            old = self._read(tx, role_id)
            if old:
                raise role_error(409, "ROLE_ID_RESERVED" if old["status"] == "retained" else "ROLE_ID_CONFLICT")
            if self._user_path(role_id).exists():
                raise role_error(409, "ROLE_ID_CONFLICT")
            files = self._draft_files({**payload, "role_id": role_id})
            value = self._value(json.loads(files["manifest.json"]), "created", "draft", self._user_path(role_id))
            self._commit_files(tx, value, files)
        return self.require_role(role_id)

    def materialize_draft(self, role_id):
        with self._transaction() as tx:
            value = self._read(tx, role_id)
            if value is not None and value["status"] == "draft" and not value["package_available"]:
                files = self._draft_files(value)
                value.update(package_available=True, package_path=str(self._user_path(role_id)))
                self._commit_files(tx, value, files)

    def save_documents(self, role_id, files, desktop, kind, label):
        """Commit package, revision and pending together, including commit-failure recovery."""
        with _LOCK, desktop.lock, self._transaction() as tx:
            value = self._read(tx, role_id)
            if value is None:
                raise role_error(404, "ROLE_NOT_FOUND")
            self._commit_files(tx, value, files)
            pending = desktop.mark_pending_restart(kind, role_id, label, tx=tx)
        return pending

    def finalize_draft(self, role_id):
        try:
            return self._finalize_draft(role_id)
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            problems = detail.get("issues") or [issue("PACKAGE_PATH_INVALID", "manifest.json", "角色包路径无效")]
            problems = [{"file": item.get("file", item.get("path", "manifest.json")), "line": item.get("line"),
                         "column": item.get("column"), "severity": "error", "code": item["code"],
                         "message": item["message"]} for item in problems]
            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems) from None

    def _finalize_draft(self, role_id):
        from app.api.v1.routes.roles import (
            STELLA_REQUIRED_FILES, _asset_png, _world_validation,
        )
        from app.role_studio import _validate_document
        with _LOCK:
            record = self.require_role(role_id)
            if record["status"] != "draft":
                raise role_error(409, "CONFLICT")
            if not record["package_available"]:
                # Finalize is validation only until it can commit a complete package.
                # Legacy drafts are materialized by Studio, never by a failing finalize.
                raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[
                    {"file": name, "line": None, "column": None, "severity": "error",
                     "code": "PACKAGE_REQUIRED_FILE_MISSING", "message": "角色包缺少必要文件"}
                    for name in sorted(STELLA_REQUIRED_FILES)
                ])
            files = self.package_files(role_id)
            problems = []
            for asset_type in ("avatar", "illustration"):
                try:
                    asset = _asset_png(self.runtime, role_id, asset_type)
                except HTTPException:
                    problems.append({"file": f"assets/{asset_type}.png", "line": None, "column": None,
                                     "severity": "error", "code": "ROLE_ASSET_INVALID", "message": "角色素材校验失败"})
                else:
                    if asset is not None:
                        files[f"assets/{asset_type}.png"] = asset
            for name in sorted(STELLA_REQUIRED_FILES - files.keys()):
                problems.append({"file": name, "line": None, "column": None, "severity": "error",
                                 "code": "PACKAGE_REQUIRED_FILE_MISSING", "message": "角色包缺少必要文件"})
            for name, kind in (("persona/prompt.txt", "persona"), ("persona/rules.yaml", "speaking-style"),
                               ("world/schedule.yaml", "schedule"), ("world/places.yaml", "places")):
                if name not in files:
                    continue
                try:
                    text = files[name].decode("utf-8")
                    validation = (_validate_document(kind, text) if kind in {"persona", "speaking-style"}
                                  else _world_validation(text, kind, role_id))
                    problems.extend(validation["errors"])
                except UnicodeError:
                    problems.append({"file": name, "line": None, "column": None, "severity": "error",
                                     "code": "PACKAGE_YAML_INVALID", "message": "角色包 YAML 文件无效"})
            if problems:
                raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems)
            try:
                with tempfile.TemporaryDirectory(prefix="stella-finalize-") as temporary:
                    root = Path(temporary) / role_id
                    for name, content in files.items():
                        destination = root / name
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(content)
                    _manifest, problems = self._inspect_directory(root)
                if problems:
                    raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems)
            except HTTPException as exc:
                if exc.status_code == 503:
                    raise
                details = exc.detail if isinstance(exc.detail, dict) else {}
                problems = details.get("issues") or [{"file": "manifest.json", "line": None, "column": None,
                    "severity": "error", "code": "PACKAGE_ARCHIVE_INVALID", "message": "角色包格式无效"}]
                problems = [{"file": item.get("file", item.get("path", "manifest.json")), "line": item.get("line"),
                             "column": item.get("column"), "severity": "error", "code": item["code"],
                             "message": item["message"]} for item in problems]
                raise role_error(422, "ROLE_PACKAGE_INVALID", issues=problems) from None
            with self._transaction() as tx:
                value = self._read(tx, role_id)
                value.update(status="inactive", validation_issues=[])
                self._commit_files(tx, value, files)
            return self.require_role(role_id)

    def package_files(self, role_id):
        from app.api.v1.routes.roles import ROLE_FILES, STELLA_REQUIRED_FILES, STELLA_OPTIONAL_FILES
        with _LOCK:
            root = self.package_path(role_id, _check_files=False)
            allowed = set(ROLE_FILES) | STELLA_REQUIRED_FILES | STELLA_OPTIONAL_FILES | LOCAL_ASSET_FILES | LOCAL_DRAFT_FILES | {"wechat_persona_prompt.override.txt"}
            result = {}
            checked_prefixes = set()
            present = _present_entries(root, allowed)
            for name in sorted(allowed):
                if present is not None and name not in present:
                    continue  # no entry: neither exists() nor is_symlink() nor is_file()
                path = root / name
                if path.exists() or path.is_symlink():
                    current = root
                    for part in Path(name).parts:
                        current = current / part
                        if current in checked_prefixes:
                            continue
                        checked_prefixes.add(current)
                        if _is_link(current):
                            raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_PATH_INVALID", "manifest.json", "角色包路径无效")])
                if path.is_file():
                    result[name] = path.read_bytes()
            return result

    def ensure_editable_package(self, role_id):
        with _LOCK:
            value = self.require_role(role_id)
            root = self.package_path(role_id)
            destination = self._user_path(role_id)
            if root == destination:
                return destination
            files = self.package_files(role_id)
            with self._transaction() as tx:
                stored = self._read(tx, role_id)
                self._commit_files(tx, stored, files)
            return destination

    def patch_metadata(self, role_id, patch):
        with _LOCK:
            before = self.require_role(role_id)
            files = self.package_files(role_id) if before["package_available"] else {}
            with self._transaction() as tx:
                value = self._read(tx, role_id)
                value.update(patch)
                if "manifest.json" in files:
                    manifest = json.loads(files["manifest.json"])
                    manifest.update(patch)
                    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
                    self._commit_files(tx, value, files)
                else:
                    self._save(tx, value)
            return self.require_role(role_id)

    def refresh_validation(self, role_id):
        """Refresh blocked diagnostics after package files have been safely repaired."""
        with _LOCK:
            self.ensure_migrated()
            with self.runtime.store.transaction() as tx:
                value = self._read(tx, role_id)
            if value is None or value["status"] != "blocked" or value.get("recovery_required"):
                return self.require_role(role_id)
            root = self._package_path(value)
            manifest, problems = self._inspect_directory(root)
            with self.runtime.store.transaction() as tx:
                current = self._read(tx, role_id)
                if current is None or current["status"] != "blocked":
                    return self._public(tx, current) if current else None
                current["validation_issues"] = problems
                if not problems:
                    current["status"] = "inactive"
                    current["version"] = manifest.get("version") or current["version"]
                    current["name"] = manifest.get("name") or current["name"]
                    current["author"] = manifest.get("author") or current["author"]
                    current["description"] = manifest.get("description") or current["description"]
                self._save(tx, current)
                return self._public(tx, current)

    def set_active_role(self, role_id):
        self.require_role(role_id)
        with self._transaction() as tx:
            target = self._read(tx, role_id)
            if target["status"] not in {"inactive", "active"}:
                raise role_error(422, "ROLE_PACKAGE_INVALID", issues=target["validation_issues"])
            active_rows = tx.execute("SELECT role_id,payload_json FROM role_registry WHERE status='active'").fetchall()
            if target["status"] == "active":
                return
            scopes = []
            tables = {row[0] for row in tx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "role_context_roles" in tables and "role_scope_bindings" in tables:
                for row in active_rows:
                    scopes.extend(scope[0] for scope in tx.execute(
                        "SELECT scope_id FROM role_scope_bindings WHERE role_id=? ORDER BY scope_id", (row[0],)))
            now = datetime.now(SHANGHAI).isoformat(timespec="seconds")
            if "role_context_roles" in tables:
                tx.execute("INSERT OR IGNORE INTO role_context_roles(role_id,registered_at) VALUES(?,?)", (role_id, now))
            if "role_scope_bindings" in tables:
                for scope_id in dict.fromkeys(scopes):
                    tx.execute("INSERT OR IGNORE INTO role_scope_bindings(role_id,scope_id,bound_at) VALUES(?,?,?)",
                               (role_id, scope_id, now))
            for row in active_rows:
                old = json.loads(row[1])
                old["status"] = "inactive"
                self._save(tx, old)
            target["status"] = "active"
            self._save(tx, target)

    def activate_after_ready(self, role_id, scope_ids=()):
        """Commit registry ownership and empty role/scope bindings after Core is ready."""
        role_id = checked_role_id(role_id)
        scopes = tuple(dict.fromkeys(scope.strip() for scope in scope_ids
                                     if isinstance(scope, str) and scope.strip()))
        self.ensure_migrated()
        with _LOCK, self.runtime.store.transaction() as tx:
            target = self._read(tx, role_id)
            if target is None:
                raise role_error(404, "ROLE_NOT_FOUND")
            if target["status"] not in {"inactive", "active"}:
                raise role_error(422, "ROLE_PACKAGE_INVALID", issues=target["validation_issues"])
            old_rows = tx.execute("SELECT role_id,payload_json FROM role_registry WHERE status='active'").fetchall()
            previous_role_ids = [row[0] for row in old_rows]
            added_scopes = []
            tx.execute("INSERT OR IGNORE INTO role_context_roles(role_id,registered_at) VALUES(?,?)",
                       (role_id, datetime.now(timezone.utc).isoformat(timespec="seconds")))
            for scope_id in scopes:
                existing = tx.execute(
                    "SELECT 1 FROM role_scope_bindings WHERE role_id=? AND scope_id=?", (role_id, scope_id)
                ).fetchone()
                if existing is None:
                    tx.execute("INSERT INTO role_scope_bindings(role_id,scope_id,bound_at) VALUES(?,?,?)",
                               (role_id, scope_id, datetime.now(timezone.utc).isoformat(timespec="seconds")))
                    added_scopes.append(scope_id)
            for row in old_rows:
                value = json.loads(row[1])
                value["status"] = "inactive"
                self._save(tx, value)
            target["status"] = "active"
            self._save(tx, target)
        return {"role_id": role_id, "previous_role_ids": previous_role_ids,
                "added_scope_ids": added_scopes}

    def rollback_activation(self, receipt):
        """Restore the prior active registry marker after a Core switch rollback."""
        if not isinstance(receipt, dict) or not isinstance(receipt.get("role_id"), str):
            return
        role_id = checked_role_id(receipt["role_id"])
        previous_role_ids = [value for value in receipt.get("previous_role_ids", [])
                             if isinstance(value, str) and re.fullmatch(r"[a-z0-9_-]{1,64}", value)]
        with _LOCK, self.runtime.store.transaction() as tx:
            rows = tx.execute("SELECT role_id,payload_json FROM role_registry WHERE status='active'").fetchall()
            for row in rows:
                value = json.loads(row[1])
                value["status"] = "inactive"
                self._save(tx, value)
            for previous_role_id in previous_role_ids:
                value = self._read(tx, previous_role_id)
                if value is not None:
                    value["status"] = "active"
                    self._save(tx, value)
            for scope_id in receipt.get("added_scope_ids", []):
                if isinstance(scope_id, str):
                    tx.execute("DELETE FROM role_scope_bindings WHERE role_id=? AND scope_id=?", (role_id, scope_id))

    def clear_active_role(self):
        with _LOCK, self.runtime.store.transaction() as tx:
            rows = tx.execute("SELECT role_id,payload_json FROM role_registry WHERE status='active'").fetchall()
            for row in rows:
                value = json.loads(row[1])
                value["status"] = "inactive"
                self._save(tx, value)

    def delete_role(self, role_id, data_policy="preserve", confirm_role_id=None):
        self.require_role(role_id)
        with self._transaction() as tx:
            value = self._read(tx, role_id)
            if value["status"] == "active":
                raise role_error(409, "ROLE_ACTIVE")
            if value["source"] == "bundled":
                raise role_error(409, "ROLE_BUNDLED_CANNOT_DELETE")
            tables = {row[0] for row in tx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            has_data_identity = any(table in tables and tx.execute(
                f"SELECT 1 FROM {table} WHERE role_id=? LIMIT 1", (role_id,)).fetchone()
                for table in ("role_context_roles", "role_scope_bindings"))
            draft = (value["status"] == "draft" or bool(value.get("recovery_required"))) and not has_data_identity
            if not draft and data_policy not in {"preserve", "purge"}:
                raise role_error(422, "INVALID_INPUT")
            purge = data_policy == "purge" and not draft
            if purge and confirm_role_id != role_id:
                raise role_error(422, "ROLE_DATA_PURGE_CONFIRMATION_REQUIRED")
            purge_method = getattr(self.runtime, "purge_role_data", None)
            purge_tx = getattr(self.runtime.store, "purge_role_data_tx", None)
            if purge and not callable(purge_method) and not callable(purge_tx):
                raise role_error(503, "SERVICE_UNAVAILABLE")
            path = self._user_path(role_id)
            if path.exists():
                self._check_tree(path, allowed=self._recoverable_files())
            backup = path.with_name(f".role-delete-{uuid4().hex}")
            asset_path = asset_override_directory(self.runtime, role_id)
            if asset_path.exists() and (value.get("recovery_required") or value.get("orphan_recovered")):
                self._check_tree(asset_path, allowed={Path(name).name for name in LOCAL_ASSET_FILES})
            asset_backup = asset_path.with_name(f".{asset_path.name}-delete-{uuid4().hex}")
            from app.stickers import role_directory as sticker_directory
            sticker_path = sticker_directory(self.runtime, role_id)  # N11: the role's own library
            sticker_backup = sticker_path.with_name(f".{sticker_path.name}-delete-{uuid4().hex}")
            retained = not (draft or purge)
            if retained:
                value.update(status="retained", package_available=False, data_state="retained_locked",
                             package_path=None, pending_restart=False, validation_issues=[], recovery_required=False)
            changes = [{"destination": path, "backup": backup, "had_original": path.exists()}]
            if purge or draft:
                changes.append({"destination": asset_path, "backup": asset_backup,
                                "had_original": asset_path.exists()})
                changes.append({"destination": sticker_path, "backup": sticker_backup,
                                "had_original": sticker_path.exists()})
            self._write_file_operation(role_id, self._read(tx, role_id), value if retained else None, changes)
            if path.exists():
                os.replace(path, backup)
            if (purge or draft) and asset_path.exists():
                os.replace(asset_path, asset_backup)
            if (purge or draft) and sticker_path.exists():
                os.replace(sticker_path, sticker_backup)
            if purge:
                if callable(purge_tx):
                    purge_tx(tx, role_id)
                else:
                    purge_method(role_id)
            if draft or purge:
                tx.execute("DELETE FROM role_registry WHERE role_id=?", (role_id,))
                if tx.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_documents'").fetchone():
                    tx.execute("DELETE FROM desktop_documents WHERE kind='pending_restart' AND scope_id='desktop' AND role_id=?", (role_id,))
            else:
                tx.execute("DELETE FROM desktop_documents WHERE kind='pending_restart' AND scope_id='desktop' AND role_id=?", (role_id,))
                self._save(tx, value)
        result = {"role_id": role_id, "package_deleted": True, "data_retained": not (draft or purge), "role_id_reserved": not (draft or purge)}
        if purge:
            result["data_purged"] = True
        return result
