"""Small dependency-free process telemetry for operators and future UIs."""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _rss_bytes() -> tuple[int | None, str]:
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("page_fault_count", wintypes.DWORD),
                    ("peak_working_set_size", ctypes.c_size_t),
                    ("working_set_size", ctypes.c_size_t),
                    ("quota_peak_paged_pool_usage", ctypes.c_size_t),
                    ("quota_paged_pool_usage", ctypes.c_size_t),
                    ("quota_peak_non_paged_pool_usage", ctypes.c_size_t),
                    ("quota_non_paged_pool_usage", ctypes.c_size_t),
                    ("pagefile_usage", ctypes.c_size_t),
                    ("peak_pagefile_usage", ctypes.c_size_t),
                ]

            counters = ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(ProcessMemoryCounters)
            get_current_process = ctypes.windll.kernel32.GetCurrentProcess
            get_current_process.argtypes = []
            get_current_process.restype = wintypes.HANDLE
            process = get_current_process()
            get_memory_info = ctypes.windll.psapi.GetProcessMemoryInfo
            get_memory_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
            get_memory_info.restype = wintypes.BOOL
            ok = get_memory_info(process, ctypes.byref(counters), counters.cb)
            if ok:
                return int(counters.working_set_size), "windows_working_set"
        except (AttributeError, OSError, TypeError, ValueError):
            pass
        return None, "unavailable"

    try:
        import resource

        value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if sys.platform != "darwin":
            value *= 1024
        return value, "getrusage_maxrss"
    except (ImportError, OSError, ValueError):
        return None, "unavailable"


def process_resource_snapshot() -> dict[str, Any]:
    """Return safe process telemetry without optional monitoring dependencies."""

    rss_bytes, rss_source = _rss_bytes()
    return {
        "pid": os.getpid(),
        "sampled_at": _utc_now(),
        "cpu_time_seconds": round(time.process_time(), 6),
        "rss_bytes": rss_bytes,
        "rss_source": rss_source,
    }


__all__ = ["process_resource_snapshot"]
