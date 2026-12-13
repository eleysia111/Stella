"""Export actual API routes without entering lifespan or opening a database."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def route_manifest():
    from fastapi.routing import APIRoute
    from app.main import create_app

    app = create_app()
    routes = sorted(
        ({"method": method, "path": route.path.removeprefix("/api")}
         for route in app.routes if isinstance(route, APIRoute)
         and route.path.startswith("/api/")
         for method in route.methods),
        key=lambda row: (row["path"], row["method"]),
    )
    return {"schema_version": 1, "api_prefix": "/api", "routes": routes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=BACKEND.parent / "docs/API-ROUTES.json")
    args = parser.parse_args()
    args.output.write_text(json.dumps(route_manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
