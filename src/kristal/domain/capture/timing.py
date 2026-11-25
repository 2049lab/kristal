"""一条 Item 最新内容的发生时间（internals/pipeline.md 车道）：决定它走实时车道还是批量车道。

只看 `occurred_at` 不够：会话、持续编辑的文档会在同一条 Item 上不断追加内容，几个月前开始的会话今天接着聊，
新内容应该和刚发生的数据一样走实时车道。按 kind 取“最新的那部分内容”是什么时候发生的。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .. import timeutil
from ..models import Kind


def _parse(value: Any) -> datetime | None:
    try:
        return timeutil.parse(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


def latest_at(kind: str, payload: dict[str, Any], occurred_at: str) -> datetime:
    """会话：最后一条消息的 `at`；音视频：开始时间 + 时长；持续型事件：`ended_at`；其他：`occurred_at`。
    取不到或格式不对时退回 `occurred_at`，并且不会早于它。"""
    base = timeutil.parse(occurred_at)
    if kind == Kind.CONVERSATION:
        times = [t for m in payload.get("messages") or [] if isinstance(m, dict) and (t := _parse(m.get("at")))]
        return max([base, *times])
    if kind == Kind.MEDIA:
        ms = payload.get("duration_ms")
        return base + timedelta(milliseconds=ms) if isinstance(ms, (int, float)) and ms > 0 else base
    if kind == Kind.EVENT:
        end = _parse(payload.get("ended_at"))
        return max(base, end) if end else base
    return base
