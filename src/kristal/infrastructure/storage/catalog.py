"""平台的标准类型和标准 origin（catalog.json）：新库第一次启动时写进去，之后只补缺的，不覆盖已经改过的。"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

from loguru import logger


def load_catalog() -> dict[str, list[dict[str, Any]]]:
    text = resources.files("kristal.infrastructure.storage").joinpath("catalog.json").read_text(encoding="utf-8")
    return json.loads(text)


def bootstrap_catalog(ctx: Any) -> int:
    """ctx 是 application 的 AppContext（只用 types、origins 两个仓储）。返回补了几条。"""
    cat, n = load_catalog(), 0
    for t in cat["types"]:
        key = f"{t['kind']}/{t['subtype']}"
        if ctx.types.get(key) is None:
            ctx.types.put(key, t)
            n += 1
    for o in cat["origins"]:
        if ctx.origins.get(o["origin"]) is None:
            ctx.origins.put(o["origin"], o)
            n += 1
    if n:
        logger.info("标准类型和 origin 已写入 n={}", n)
    return n
