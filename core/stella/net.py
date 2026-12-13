"""Desktop K52 (Q28): every HTTP request Stella makes leaves directly (TUN or no proxy).

``urllib`` reads ``HTTP(S)_PROXY`` and the Windows system proxy by default; a dead port
proxy there broke sticker downloads (v1.2.1 §1.2). Use these instead of ``urllib.request``'s
own ``urlopen`` / ``build_opener``; ``tests/test_k52_no_proxy.py`` fails on any other use.
"""
from __future__ import annotations

import urllib.request
from typing import Any


def build_opener(*handlers: Any) -> urllib.request.OpenerDirector:
    """``urllib.request.build_opener`` with an empty ``ProxyHandler``: no proxy, ever."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)


def urlopen(request: Any, timeout: float | None = None, **kwargs: Any):
    """``urllib.request.urlopen`` without any proxy."""
    if timeout is None:
        return build_opener().open(request, **kwargs)
    return build_opener().open(request, timeout=timeout, **kwargs)


__all__ = ["build_opener", "urlopen"]
