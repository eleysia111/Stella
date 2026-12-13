"""桌面适配：只使用宿主 runtime 已持有的 store，不建立第二个连接。"""
from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request


def timestamp() -> str:
    return project_timestamp()


def project_timestamp() -> str:
    return datetime.now(timezone(timedelta(hours=8), "Asia/Shanghai")).isoformat(timespec="seconds")


def envelope(request: Request, data: Any, **meta: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None,
            "meta": {"timestamp": timestamp(), "request_id": getattr(request.state, "request_id", ""), **meta}}


def runtime_for(request: Request) -> Any:
    runtime = getattr(request.app.state, "stella_runtime", None)
    if runtime is None:
        raise HTTPException(503, "Stella Core runtime is not connected")
    return runtime


def desktop_for(request: Request) -> "DesktopStore":
    runtime_for(request)
    return request.app.state.desktop


class SecretCipher:
    """Windows 默认使用当前用户 DPAPI；其他平台由宿主注入稳定的 Fernet key。"""
    def __init__(self, key: bytes | None = None):
        self.fernet = None
        if key is not None:
            from cryptography.fernet import Fernet
            self.fernet = Fernet(key)

    def _dpapi(self, value: bytes, *, decrypt: bool) -> bytes:
        if os.name != "nt":
            raise HTTPException(503, "A persistent desktop encryption key must be supplied by the host")
        from ctypes import wintypes

        class Blob(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

        buffer = ctypes.create_string_buffer(value)
        source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        target = Blob()
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        if decrypt:
            operation = crypt.CryptUnprotectData
            operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
            args = (ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target))
        else:
            operation = crypt.CryptProtectData
            operation.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
            args = (ctypes.byref(source), "Stella Desktop", None, None, None, 1, ctypes.byref(target))
        operation.restype = wintypes.BOOL
        if not operation(*args):
            raise HTTPException(503, "Desktop secret protection is unavailable")
        try:
            return ctypes.string_at(target.data, target.size)
        finally:
            kernel.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))

    def encrypt(self, value: str) -> str:
        if self.fernet:
            return "fernet:" + self.fernet.encrypt(value.encode()).decode()
        return "dpapi:" + base64.b64encode(self._dpapi(value.encode(), decrypt=False)).decode()

    def decrypt(self, value: str) -> str:
        try:
            scheme, encoded = value.split(":", 1)
            if scheme == "fernet" and self.fernet:
                return self.fernet.decrypt(encoded.encode()).decode()
            if scheme == "dpapi":
                return self._dpapi(base64.b64decode(encoded, validate=True), decrypt=True).decode()
        except HTTPException:
            raise
        except Exception:
            pass
        raise HTTPException(503, "Desktop secret protection is unavailable")


DEFAULT_SETTINGS = {
    "api": {"baseUrl": "http://localhost:8765/api", "apiKey": "", "timeout": 30000, "retryAttempts": 3},
    "providers": [],
    "active_provider_id": None,
    "active_image_provider_id": None,
    "advanced": {"logLevel": "info", "enableCache": True, "cacheTTL": 3600,
                 "enableMetrics": True, "autoBackup": False},
}


def _settings_error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


PROVIDER_KINDS = ("chat", "image")
# N12 §2: each kind has its own "in use" slot; the two never mix.
ACTIVE_SLOT = {"chat": "active_provider_id", "image": "active_image_provider_id"}


def provider_kind(provider: dict | None) -> str:
    """N12 §2: providers saved before ``kind`` existed are chat providers."""
    return "image" if isinstance(provider, dict) and provider.get("kind") == "image" else "chat"


def provider_is_active(settings: dict, provider: dict) -> bool:
    return bool(provider.get("id")) and settings.get(ACTIVE_SLOT[provider_kind(provider)]) == provider.get("id")


def _active_provider(settings: dict, kind: str = "chat") -> dict | None:
    provider_id = settings.get(ACTIVE_SLOT[kind])
    if not provider_id:
        return None
    return next((item for item in settings.get("providers", []) if item.get("id") == provider_id), None)


def _validate_active_provider(settings: dict) -> None:
    for kind in PROVIDER_KINDS:
        provider = _active_provider(settings, kind)
        if settings.get(ACTIVE_SLOT[kind]) and provider is None:
            raise _settings_error(409, "PROVIDER_IN_USE")
        if provider is not None and provider_kind(provider) != kind:
            raise _settings_error(422, "INVALID_INPUT")
        if provider is not None and provider.get("enabled") is False:
            raise _settings_error(409, "PROVIDER_IN_USE")
        if provider is not None and (not isinstance(provider.get("selected_model"), str)
                                     or not provider["selected_model"].strip()):
            raise _settings_error(422, "MODEL_NOT_SELECTED")


def _active_provider_changed(old: dict, new: dict) -> bool:
    return old.get("active_provider_id") != new.get("active_provider_id") or _active_provider(old) != _active_provider(new)


def _restore_provider_after_failure(callback, old_settings: dict, failure: Exception) -> None:
    try:
        callback(_active_provider(old_settings))
    except Exception as rollback_error:
        failure.add_note("Active provider runtime compensation failed.")
        raise failure from rollback_error


class DesktopStore:
    def __init__(self, runtime: Any, *, encryption_key: bytes | None = None):
        self.runtime = runtime
        self.cipher = SecretCipher(encryption_key)
        self.lock = threading.RLock()
        self._schema_connection = None

    def _schema(self, tx: sqlite3.Connection) -> None:
        # Schema checks are structural setup, not per-request work. A restored
        # or reopened MemoryStore receives a new connection, which invalidates
        # this cache without weakening restore compatibility.
        if self._schema_connection is tx:
            return
        tx.execute("""CREATE TABLE IF NOT EXISTS desktop_documents (
            kind TEXT NOT NULL, scope_id TEXT NOT NULL, role_id TEXT NOT NULL,
            id TEXT NOT NULL, payload_json TEXT NOT NULL,
            PRIMARY KEY(kind, scope_id, role_id, id))""")
        columns = {row[1] for row in tx.execute("PRAGMA table_info(desktop_documents)").fetchall()}
        if "role_id" not in columns:
            default_role = str(getattr(getattr(self.runtime, "config", None), "role_id", "") or "").strip()
            if not default_role:
                raise HTTPException(503, "Core role identity is unavailable")
            tx.execute("ALTER TABLE desktop_documents RENAME TO desktop_documents_legacy_role_scope")
            tx.execute("""CREATE TABLE desktop_documents (
                kind TEXT NOT NULL, scope_id TEXT NOT NULL, role_id TEXT NOT NULL,
                id TEXT NOT NULL, payload_json TEXT NOT NULL,
                PRIMARY KEY(kind, scope_id, role_id, id))""")
            tx.execute(
                """INSERT INTO desktop_documents(kind,scope_id,role_id,id,payload_json)
                   SELECT kind,scope_id,CASE WHEN kind='contact' THEN ? ELSE '' END,id,payload_json
                   FROM desktop_documents_legacy_role_scope""",
                (default_role,),
            )
            tx.execute("DROP TABLE desktop_documents_legacy_role_scope")
        self._schema_connection = tx

    @staticmethod
    def _role_key(role_id: str | None) -> str:
        return role_id.strip() if isinstance(role_id, str) else ""

    def _load(self, tx, kind: str, scope: str, item_id: str, *, role_id: str | None = None):
        row = tx.execute(
            "SELECT payload_json FROM desktop_documents WHERE kind=? AND scope_id=? AND role_id=? AND id=?",
            (kind, scope, self._role_key(role_id), item_id),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, tx, kind: str, scope: str, item_id: str, value: dict, *, role_id: str | None = None):
        tx.execute("""INSERT INTO desktop_documents VALUES(?,?,?,?,?)
            ON CONFLICT(kind,scope_id,role_id,id) DO UPDATE SET payload_json=excluded.payload_json""",
                   (kind, scope, self._role_key(role_id), item_id,
                    json.dumps(value, ensure_ascii=False, allow_nan=False)))

    def list(self, kind: str, scope: str, *, role_id: str | None = None) -> list[dict]:
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            rows = tx.execute(
                "SELECT payload_json FROM desktop_documents WHERE kind=? AND scope_id=? AND role_id=? ORDER BY id",
                (kind, scope, self._role_key(role_id)),
            ).fetchall()
            return [json.loads(row[0]) for row in rows]

    def get(self, kind: str, scope: str, item_id: str, *, role_id: str | None = None) -> dict:
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            value = self._load(tx, kind, scope, item_id, role_id=role_id)
            if value is None:
                if self._role_key(role_id) and tx.execute(
                    "SELECT 1 FROM desktop_documents WHERE kind=? AND scope_id=? AND id=? AND role_id!=?",
                    (kind, scope, item_id, self._role_key(role_id)),
                ).fetchone():
                    raise HTTPException(403, detail={
                        "code": "CROSS_ROLE_ACCESS_DENIED",
                        "message": "Resource belongs to another role",
                    })
                raise HTTPException(404, "Desktop record not found")
            return value

    def write(self, kind: str, scope: str, payload: dict, *, item_id: str | None = None,
              create=False, role_id: str | None = None) -> dict:
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            item_id = item_id or payload.get("id") or str(uuid4())
            old = self._load(tx, kind, scope, item_id, role_id=role_id)
            if create and old is not None:
                raise HTTPException(409, "Desktop record already exists")
            if not create and old is None:
                if self._role_key(role_id) and tx.execute(
                    "SELECT 1 FROM desktop_documents WHERE kind=? AND scope_id=? AND id=? AND role_id!=?",
                    (kind, scope, item_id, self._role_key(role_id)),
                ).fetchone():
                    raise HTTPException(403, detail={
                        "code": "CROSS_ROLE_ACCESS_DENIED",
                        "message": "Resource belongs to another role",
                    })
                raise HTTPException(404, "Desktop record not found")
            value = {**(old or {}), **payload, "id": item_id,
                     "createdAt": (old or {}).get("createdAt", timestamp()), "updatedAt": timestamp()}
            if kind == "contact":
                entity_id = value.get("entity_id") or item_id
                rows = tx.execute(
                    """SELECT id,payload_json FROM desktop_documents
                       WHERE kind=? AND scope_id=? AND role_id=? AND id<>?""",
                    (kind, scope, self._role_key(role_id), item_id),
                ).fetchall()
                for row in rows:
                    existing = json.loads(row["payload_json"])
                    if (existing.get("entity_id") or row["id"]) == entity_id:
                        raise HTTPException(409, "Contact entity_id is already linked in this scope")
            self._save(tx, kind, scope, item_id, value, role_id=role_id)
            return value

    def upsert(self, kind: str, scope: str, payload: dict, *, item_id: str,
               role_id: str | None = None) -> dict:
        """Atomically create or replace one role-scoped document."""
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            old = self._load(tx, kind, scope, item_id, role_id=role_id)
            value = {**(old or {}), **payload, "id": item_id,
                     "createdAt": (old or {}).get("createdAt", timestamp()), "updatedAt": timestamp()}
            self._save(tx, kind, scope, item_id, value, role_id=role_id)
            return value

    def delete(self, kind: str, scope: str, item_id: str, *, role_id: str | None = None) -> dict:
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            cursor = tx.execute(
                "DELETE FROM desktop_documents WHERE kind=? AND scope_id=? AND role_id=? AND id=?",
                (kind, scope, self._role_key(role_id), item_id),
            )
            if cursor.rowcount != 1:
                if self._role_key(role_id) and tx.execute(
                    "SELECT 1 FROM desktop_documents WHERE kind=? AND scope_id=? AND id=? AND role_id!=?",
                    (kind, scope, item_id, self._role_key(role_id)),
                ).fetchone():
                    raise HTTPException(403, detail={
                        "code": "CROSS_ROLE_ACCESS_DENIED",
                        "message": "Resource belongs to another role",
                    })
                raise HTTPException(404, "Desktop record not found")
        return {"id": item_id, "deleted": True}

    def settings(self) -> dict:
        with self.runtime.store.transaction() as tx:
            self._schema(tx)
            value = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            value.setdefault("active_provider_id", None)
            value.setdefault("active_image_provider_id", None)
            return value

    def public_settings(self) -> dict:
        """Read configuration and matching test records from one transaction."""
        with self._provider_snapshot() as tx:
            value = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            return self._public_settings(tx, value)

    @contextmanager
    def _provider_snapshot(self):
        # Core's transaction context serializes its connection, but SELECT alone
        # does not start a SQLite read transaction against other connections.
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            tx.execute("SAVEPOINT desktop_provider_snapshot")
            try:
                yield tx
            except BaseException:
                tx.execute("ROLLBACK TO desktop_provider_snapshot")
                raise
            finally:
                tx.execute("RELEASE desktop_provider_snapshot")

    def public_provider(self, item_id: str) -> dict:
        with self._provider_snapshot() as tx:
            settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            provider = next((item for item in settings["providers"] if item["id"] == item_id), None)
            if provider is None:
                raise _settings_error(404, "PROVIDER_NOT_FOUND")
            result = self.public_config({**provider, "active": provider_is_active(settings, provider)})
            self._attach_provider_tests(tx, provider, result)
            return result

    def _public_settings(self, tx, value: dict) -> dict:
        result = self.public_config(value)
        for provider, public in zip(value["providers"], result["providers"]):
            self._attach_provider_tests(tx, provider, public)
        return result

    PROVIDER_TEST_MODES = ("models", "generation", "image")

    def _attach_provider_tests(self, tx, provider: dict, public: dict) -> None:
        """D10: one entry per test mode; legacy ``last_test`` is the newer one (kept one release)."""
        tests = {mode: view for mode, record in self._provider_tests(tx, provider).items()
                 if (view := self._public_provider_test(record)) is not None}
        public["last_tests"] = tests
        public["last_test"] = max(tests.values(), key=lambda item: item["tested_at"]) if tests else None

    def _stored_provider_tests(self, tx, provider_id: str) -> dict:
        """Stored records by mode. A pre-D10 single record counts for its own mode."""
        value = self._load(tx, "provider_test", "desktop", provider_id)
        if not isinstance(value, dict):
            return {}
        if "tested" in value:
            return {value["tested"]: value} if value.get("tested") in self.PROVIDER_TEST_MODES else {}
        return {mode: value[mode] for mode in self.PROVIDER_TEST_MODES if isinstance(value.get(mode), dict)}

    def _provider_tests(self, tx, provider: dict) -> dict:
        fingerprint = self.provider_test_fingerprint(provider)
        results = {}
        for mode, stored in self._stored_provider_tests(tx, provider["id"]).items():
            result = dict(stored)
            # A changed endpoint, model or key invalidates both entries together.
            if result.get("config_fingerprint") != fingerprint or result.get("tested") != mode:
                continue
            try:
                checked_at = datetime.fromisoformat(result["checked_at"].replace("Z", "+00:00"))
                if checked_at.tzinfo is None:
                    continue
                result["checked_at"] = checked_at.astimezone(timezone(timedelta(hours=8), "Asia/Shanghai")).isoformat(timespec="seconds")
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                continue
            result.pop("config_fingerprint", None)
            results[mode] = result
        return results

    def _provider_test(self, tx, provider: dict) -> dict | None:
        """The newer of the two entries (health and legacy readers)."""
        results = list(self._provider_tests(tx, provider).values())
        return max(results, key=lambda item: item["checked_at"]) if results else None

    @staticmethod
    def _public_provider_test(result: dict | None) -> dict | None:
        if result is None or result.get("tested") not in ("models", "generation", "image"):
            return None
        from app.errors import KNOWN_ERROR_CODES
        image_checks = {name: result.get(name) is True for name in ("generations_ok", "edits_ok", "transparent")}
        if result["tested"] == "image":
            # N12 §2: the test passes only when all three checks pass.
            ok = result.get("reachable") is True and all(image_checks.values())
        else:
            ok = result.get("reachable") is True and (
                result["tested"] != "generation" or result.get("generation_ok") is True
            )
        latency = result.get("latency_ms")
        tested_at = result.get("checked_at")
        if type(latency) is not int or latency < 0 or not isinstance(tested_at, str):
            return None
        public = {"mode": result["tested"], "ok": ok, "latency_ms": latency, "tested_at": tested_at}
        if result["tested"] == "image":
            public.update(image_checks)
        if not ok and isinstance(result.get("code"), str) and result["code"] in KNOWN_ERROR_CODES:
            public["error_code"] = result["code"]
        return public

    def _onboarding_marker_path(self) -> Path | None:
        store_path = Path(self.runtime.store.path)
        if str(store_path) == ":memory:":
            return None
        root = store_path.parent
        if root.is_symlink() or bool(getattr(root, "is_junction", lambda: False)()):
            raise _settings_error(503, "SERVICE_UNAVAILABLE")
        marker = root.resolve() / f".{store_path.name}.onboarding-complete.json"
        if (marker.is_symlink() or bool(getattr(marker, "is_junction", lambda: False)())
                or (marker.exists() and not marker.is_file())):
            raise _settings_error(503, "SERVICE_UNAVAILABLE")
        return marker

    @staticmethod
    def _onboarding_marker_complete(marker: Path | None) -> bool:
        if marker is None or not marker.exists():
            return False
        try:
            with marker.open("rb") as stream:
                raw = stream.read(129)
            if len(raw) > 128:
                return False
            value = json.loads(raw)
            return (isinstance(value, dict) and set(value) == {"version", "complete"}
                    and type(value["version"]) is int and value["version"] == 1 and value["complete"] is True)
        except OSError:
            raise _settings_error(503, "SERVICE_UNAVAILABLE") from None
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _write_onboarding_marker(marker: Path) -> None:
        descriptor, temporary = tempfile.mkstemp(prefix=".onboarding-completion-", dir=marker.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"version": 1, "complete": True}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, marker)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def onboarding_complete(self, ready: bool, *, confirm_ready=None) -> bool:
        """Keep a one-way local receipt that a business-database restore cannot undo."""
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            value = self._load(tx, "onboarding", "desktop", "completion") or {}
            marker = self._onboarding_marker_path()
            file_complete = self._onboarding_marker_complete(marker)
            complete = value.get("complete") is True or file_complete
            if not complete and ready:
                complete = confirm_ready is None or confirm_ready() is True
            if not complete:
                return False
            # Migrate a legacy DB-only receipt before any restore is allowed.
            if marker is not None and not file_complete:
                self._write_onboarding_marker(marker)
            if value.get("complete") is not True:
                self._save(tx, "onboarding", "desktop", "completion", {"complete": True, "completed_at": timestamp()})
            return True

    @staticmethod
    def provider_test_fingerprint(provider: dict) -> str:
        identity = {
            key: provider.get(key)
            for key in ("id", "type", "endpoint", "apiKey", "selected_model", "enabled")
        }
        payload = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _delete_provider_test(tx, provider_id: str) -> None:
        tx.execute(
            "DELETE FROM desktop_documents WHERE kind='provider_test' AND scope_id='desktop' AND role_id='' AND id=?",
            (provider_id,),
        )

    def record_provider_test(self, provider_id: str, config_fingerprint: str, result: dict) -> bool:
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            provider = next((item for item in settings.get("providers", []) if item.get("id") == provider_id), None)
            if provider is None or self.provider_test_fingerprint(provider) != config_fingerprint:
                return False
            mode = result.get("tested")
            if mode not in self.PROVIDER_TEST_MODES:
                raise ValueError("provider test mode must be models, generation or image")
            # D10: each mode keeps its own entry; testing one never rewrites the other.
            stored = {key: value for key, value in self._stored_provider_tests(tx, provider_id).items()
                      if value.get("config_fingerprint") == config_fingerprint}
            stored[mode] = {**result, "config_fingerprint": config_fingerprint}
            self._save(tx, "provider_test", "desktop", provider_id, stored)
            return True

    def active_provider_test(self) -> tuple[str | None, dict | None]:
        with self._provider_snapshot() as tx:
            settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            provider_id = settings.get("active_provider_id")
            if not isinstance(provider_id, str) or not provider_id:
                return None, None
            provider = next((item for item in settings.get("providers", []) if item.get("id") == provider_id), None)
            if provider is None:
                return provider_id, None
            return provider_id, self._provider_test(tx, provider)

    def mark_pending_restart(self, kind: str, role_id: str | None, label: str, *, tx=None) -> dict:
        """Persist a role/configuration change until Core reload succeeds."""
        if not kind.strip() or not label.strip():
            raise ValueError("pending restart fields must be non-empty")
        role_id = self._role_key(role_id)
        value = {
            "id": f"{kind}:{role_id}",
            "kind": kind,
            "label": label,
            "since": project_timestamp(),
            "revision": uuid4().hex,
        }
        if role_id:
            value["role_id"] = role_id
        def write(connection):
            self._schema(connection)
            existing = self._load(connection, "pending_restart", "desktop", value["id"], role_id=role_id)
            if existing:
                value["since"] = existing.get("since", value["since"])
            self._save(connection, "pending_restart", "desktop", value["id"], value, role_id=role_id)
        if tx is not None:
            write(tx)
        else:
            with self.lock, self.runtime.store.transaction() as connection:
                write(connection)
        return value

    def clear_applied_pending_restarts(self, applied: list[dict]) -> list[dict]:
        """Acknowledge only captured revisions that Core explicitly applied."""
        cleared = []
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            for item in applied:
                role_id = self._role_key(item.get("role_id"))
                item_id = item.get("id")
                if not isinstance(item_id, str):
                    continue
                current = self._load(tx, "pending_restart", "desktop", item_id, role_id=role_id)
                if current is None or current != item:
                    continue
                tx.execute("DELETE FROM desktop_documents WHERE kind='pending_restart' AND scope_id='desktop' AND role_id=? AND id=?",
                           (role_id, item_id))
                cleared.append(current)
        return cleared

    def pending_restarts(self) -> list[dict]:
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            rows = tx.execute(
                "SELECT payload_json FROM desktop_documents "
                "WHERE kind='pending_restart' AND scope_id='desktop' ORDER BY id"
            ).fetchall()
            values = [json.loads(row[0]) for row in rows]
        return sorted(values, key=lambda item: (str(item.get("since", "")), str(item.get("id", ""))))

    def clear_pending_restarts(self) -> int:
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            cursor = tx.execute(
                "DELETE FROM desktop_documents WHERE kind='pending_restart' AND scope_id='desktop'"
            )
            return cursor.rowcount

    @staticmethod
    def public_config(value: dict) -> dict:
        result = copy.deepcopy(value)
        configs = [result["api"], *result["providers"]] if "providers" in result else [result]
        for config in configs:
            config["apiKeyConfigured"] = bool(config.get("apiKey"))
            config["apiKey"] = ""
        if "providers" in result:
            result.setdefault("active_provider_id", None)
            result.setdefault("active_image_provider_id", None)
            for config in result["providers"]:
                config.setdefault("selected_model", None)
                config["kind"] = provider_kind(config)
                config["active"] = provider_is_active(result, config)
        elif "id" in result:
            result.setdefault("selected_model", None)
            result["kind"] = provider_kind(result)
            result.setdefault("active", False)
        return result

    def _merge_config(self, old: dict, patch: dict) -> dict:
        patch = dict(patch)
        patch.pop("apiKeyConfigured", None)
        patch.pop("last_test", None)
        patch.pop("last_tests", None)
        secret = patch.pop("apiKey", None)
        merged = {**old, **patch}
        if secret:
            merged["apiKey"] = self.cipher.encrypt(secret)
        return merged

    def _merge_provider(self, old: dict | None, patch: dict) -> dict:
        """N12 §2: ``kind`` is fixed at creation; changing it means creating a new provider."""
        if old and "kind" in patch and patch["kind"] != provider_kind(old):
            raise HTTPException(422, detail={"code": "INVALID_INPUT", "field": "kind"})
        return self._merge_config(old or {}, patch)

    def update_settings(self, patch: dict, *, on_active_provider_change=None) -> dict:
        old_settings = None
        applied_provider_change = False
        try:
            with self.lock, self.runtime.store.transaction() as tx:
                self._schema(tx)
                old_settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
                old_settings.setdefault("active_provider_id", None)
                old_settings.setdefault("active_image_provider_id", None)
                value = copy.deepcopy(old_settings)
                for group in ("api", "advanced"):
                    if group in patch:
                        value[group] = self._merge_config(value[group], patch[group]) if group == "api" else {**value[group], **patch[group]}
                if "providers" in patch:
                    existing = {p["id"]: p for p in value["providers"]}
                    value["providers"] = [self._merge_provider(existing.get(p["id"]), p) for p in patch["providers"]]
                    updated = {p["id"]: p for p in value["providers"]}
                    for provider_id, old_provider in existing.items():
                        new_provider = updated.get(provider_id)
                        if (new_provider is None or
                                self.provider_test_fingerprint(old_provider) != self.provider_test_fingerprint(new_provider)):
                            self._delete_provider_test(tx, provider_id)
                _validate_active_provider(value)
                if _active_provider_changed(old_settings, value) and on_active_provider_change is not None:
                    applied_provider_change = True
                    on_active_provider_change(_active_provider(value))
                self._save(tx, "settings", "desktop", "settings", value)
                result = self._public_settings(tx, value)
        except Exception as failure:
            if applied_provider_change and on_active_provider_change is not None:
                _restore_provider_after_failure(
                    on_active_provider_change, old_settings or DEFAULT_SETTINGS, failure
                )
            raise
        return result

    def set_active_provider(self, item_id: str, *, on_active_provider_change=None) -> dict:
        old_settings = None
        applied_provider_change = False
        try:
            with self.lock, self.runtime.store.transaction() as tx:
                self._schema(tx)
                old_settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
                old_settings.setdefault("active_provider_id", None)
                value = copy.deepcopy(old_settings)
                provider = next((item for item in value["providers"] if item.get("id") == item_id), None)
                if provider is None:
                    raise _settings_error(404, "PROVIDER_NOT_FOUND")
                if provider_kind(provider) != "chat":
                    raise _settings_error(422, "INVALID_INPUT")
                if provider.get("enabled") is False:
                    raise _settings_error(409, "CONFLICT")
                value["active_provider_id"] = item_id
                _validate_active_provider(value)
                if _active_provider_changed(old_settings, value) and on_active_provider_change is not None:
                    applied_provider_change = True
                    on_active_provider_change(provider)
                self._save(tx, "settings", "desktop", "settings", value)
                result = self.public_config({**provider, "active": True})
        except Exception as failure:
            if applied_provider_change and on_active_provider_change is not None:
                _restore_provider_after_failure(
                    on_active_provider_change, old_settings or DEFAULT_SETTINGS, failure
                )
            raise
        return result

    def set_active_image_provider(self, item_id: str) -> dict:
        """N12 §2 + V1.1.3 §2.2 第 8 条: an image provider is put in use only after a test in
        which images/generations worked; edits may have failed (drawing then stays unavailable)."""
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            value = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            provider = next((item for item in value.get("providers", []) if item.get("id") == item_id), None)
            if provider is None:
                raise _settings_error(404, "PROVIDER_NOT_FOUND")
            if provider_kind(provider) != "image":
                raise _settings_error(422, "INVALID_INPUT")
            if provider.get("enabled") is False:
                raise _settings_error(409, "CONFLICT")
            value["active_image_provider_id"] = item_id
            _validate_active_provider(value)
            test = self._provider_tests(tx, provider).get("image")
            if not isinstance(test, dict) or test.get("generations_ok") is not True:
                raise HTTPException(409, detail={"code": "CONFLICT", "reason": "image_test_required"})
            self._save(tx, "settings", "desktop", "settings", value)
            result = self.public_config({**provider, "active": True})
            self._attach_provider_tests(tx, provider, result)
            return result

    def clear_active_image_provider(self) -> None:
        with self.lock, self.runtime.store.transaction() as tx:
            self._schema(tx)
            value = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            value["active_image_provider_id"] = None
            self._save(tx, "settings", "desktop", "settings", value)

    def active_image_provider(self) -> tuple[dict | None, dict | None]:
        """The in-use image provider (stored form, encrypted key) and its current image test."""
        with self._provider_snapshot() as tx:
            settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
            provider = _active_provider(settings, "image")
            if provider is None or provider_kind(provider) != "image" or provider.get("enabled") is False:
                return None, None
            return copy.deepcopy(provider), self._provider_tests(tx, provider).get("image")

    def provider(self, item_id: str, patch: dict | None = None, *, create=False, delete=False, public=False,
                 on_active_provider_change=None) -> dict:
        if public and patch is None and not create and not delete:
            return self.public_provider(item_id)
        old_settings = None
        applied_provider_change = False
        try:
            with self.lock, self.runtime.store.transaction() as tx:
                self._schema(tx)
                old_settings = self._load(tx, "settings", "desktop", "settings") or copy.deepcopy(DEFAULT_SETTINGS)
                old_settings.setdefault("active_provider_id", None)
                old_settings.setdefault("active_image_provider_id", None)
                settings = copy.deepcopy(old_settings)
                old = next((p for p in settings["providers"] if p["id"] == item_id), None)
                if create and old:
                    raise HTTPException(409, "Provider already exists")
                if not create and old is None:
                    raise _settings_error(404, "PROVIDER_NOT_FOUND")
                if patch is None and not delete:
                    return {**old, "kind": provider_kind(old), "active": provider_is_active(settings, old)}
                if delete:
                    if provider_is_active(settings, old):
                        raise _settings_error(409, "PROVIDER_IN_USE")
                    settings["providers"] = [p for p in settings["providers"] if p["id"] != item_id]
                    self._delete_provider_test(tx, item_id)
                    result = {"id": item_id, "deleted": True}
                else:
                    value = self._merge_provider(old, patch or {})
                    value["id"] = item_id
                    settings["providers"] = [value if p["id"] == item_id else p for p in settings["providers"]]
                    if create:
                        settings["providers"].append(value)
                    elif self.provider_test_fingerprint(old) != self.provider_test_fingerprint(value):
                        self._delete_provider_test(tx, item_id)
                    _validate_active_provider(settings)
                    if _active_provider_changed(old_settings, settings) and on_active_provider_change is not None:
                        applied_provider_change = True
                        on_active_provider_change(_active_provider(settings))
                    result = self.public_config({**value, "active": provider_is_active(settings, value)})
                    self._attach_provider_tests(tx, value, result)
                self._save(tx, "settings", "desktop", "settings", settings)
        except Exception as failure:
            if applied_provider_change and on_active_provider_change is not None:
                _restore_provider_after_failure(
                    on_active_provider_change, old_settings or DEFAULT_SETTINGS, failure
                )
            raise
        return result


def page_items(items: list, page: int, page_size: int) -> dict:
    start = (page - 1) * page_size
    return {"items": items[start:start + page_size], "total": len(items), "page": page, "pageSize": page_size}
