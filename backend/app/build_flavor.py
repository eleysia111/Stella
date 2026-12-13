"""构建 flavor（N13 K70）：个人版带内置角色，发布版不带任何角色。

发布版构建把 ``stella_build_flavor`` 模块冻结进 sidecar（``build_sidecar.py --flavor release``）；
源码运行和个人版构建都没有这个模块，按个人版处理。不读环境变量，免得被外部改掉。
"""
from __future__ import annotations

FLAVORS = ("personal", "release")


def _frozen_flavor() -> str:
    try:
        from stella_build_flavor import FLAVOR  # type: ignore[import-not-found]
    except ImportError:
        return "personal"
    if FLAVOR not in FLAVORS:
        raise RuntimeError(f"invalid build flavor: {FLAVOR!r}")
    return FLAVOR


FLAVOR = _frozen_flavor()


def is_release() -> bool:
    """调用时读模块属性，测试可以 monkeypatch ``app.build_flavor.FLAVOR``。"""
    return FLAVOR == "release"
