from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def test_checked_in_routes_match_actual_app_without_database_access(monkeypatch):
    from stella.memory.store import MemoryStore

    def forbidden(*args, **kwargs):
        raise AssertionError("route export must not open a database")

    monkeypatch.setattr(MemoryStore, "open", forbidden)
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("export_routes", root / "backend/tools/export_routes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    exported = module.route_manifest()
    assert exported == json.loads((root / "docs/API-ROUTES.json").read_text(encoding="utf-8"))
    assert exported == module.route_manifest()
    assert len({(row["method"], row["path"]) for row in exported["routes"]}) == len(exported["routes"])
    assert all(row["path"].startswith("/v1/") for row in exported["routes"])
