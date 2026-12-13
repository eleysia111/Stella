"""Run the backend test suite with a hard wall-clock limit."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path


# F14: 517 tests take up to 212s on the reference Windows host, mostly
# repeated app/schema/package setup. Keep one complete suite and ~40% headroom;
# SSE and sidecar tests retain their own shorter deadlines. See N7 contract §5.
TIMEOUT_SECONDS = 300
# v1.1.2 (user decision 2026-11-24): one pytest run over the whole suite, spread over
# pytest-xdist workers. The same host varies about 2x in speed, which serial runs could
# no longer absorb under 300 s. Explicit -p keeps it working with plugin autoload off.
PARALLEL_ARGS = ("-p", "xdist", "-n", "auto")


def _pytest_args(args: list[str]) -> list[str]:
    """Add the parallel defaults unless the caller already chose a worker count."""
    chosen = any(arg in ("-n", "--numprocesses") or arg.startswith("--numprocesses=")
                 or (arg.startswith("-n") and arg[2:].isalnum()) for arg in args)
    return list(args) if chosen else [*PARALLEL_ARGS, *args]


def main(*, backend_dir: Path | None = None) -> int:
    """默认测试所在工作树；发布验收可显式指定未改动的 master 后端目录。"""
    started = time.perf_counter()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", *_pytest_args(sys.argv[1:])],
            cwd=backend_dir if backend_dir is not None else Path(__file__).resolve().parent,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"pytest exceeded the {TIMEOUT_SECONDS}s wall-clock limit", file=sys.stderr)
        return 124
    elapsed = time.perf_counter() - started
    print(f"pytest wall-clock: {elapsed:.2f}s (limit {TIMEOUT_SECONDS}s)", flush=True)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
