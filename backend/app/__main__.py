from __future__ import annotations

import os

import uvicorn


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("STELLA_API_HOST", "127.0.0.1"),
        port=int(os.environ.get("STELLA_API_PORT", "8765")),
        reload=os.environ.get("STELLA_API_RELOAD", "0").casefold() in {"1", "true", "yes"},
    )
