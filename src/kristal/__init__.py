"""Kristal: a multi-faceted memory framework for AI."""

from __future__ import annotations

from typing import Any

__version__ = "0.1.14rc1"
__all__ = ["Kristal", "KristalClient", "KristalError", "__version__"]


def __getattr__(name: str) -> Any:
    """按需导入：import kristal 不拉起运行时和依赖，用到 Kristal 时才导。"""
    if name in ("Kristal", "KristalError"):
        from .starter import sdk
        return getattr(sdk, name)
    if name == "KristalClient":
        from .starter.client import KristalClient
        return KristalClient
    raise AttributeError(f"module 'kristal' has no attribute {name!r}")
