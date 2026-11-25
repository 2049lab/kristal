"""标的物归组 thread_id（docs/concepts.md §6.2）：没传时的默认值，以及同一 thread 的一致性规则。

一个 thread 对应一条 Observation，作用域是（账号域, 用户, 写入方）。默认值按 kind 定，写入时就补上，之后不变；
观察层的 ThreadResolver 策略只在这个默认值之上做细分（domain/observation/strategies.py）。
"""

from __future__ import annotations

from typing import Any

from ..errors import DomainError, conflict
from ..models import Kind

MAX_THREAD_ID = 128
AUTO_PREFIX = "auto:"


def default_thread_id(kind: str, subtype: str, external_id: str, payload: dict[str, Any]) -> str:
    """conversation / document / custom / 音视频 media：一条 Item 就是一个标的物；event、图片 media：按 subtype 成线。"""
    if kind == Kind.EVENT or (kind == Kind.MEDIA and payload.get("media_type") == "image"):
        return f"{AUTO_PREFIX}{subtype}"
    return external_id


def check_thread_id(thread_id: str | None) -> None:
    if thread_id is not None and (not thread_id or len(thread_id) > MAX_THREAD_ID):
        raise DomainError(422, "schema_invalid", f"thread_id 长度应为 1–{MAX_THREAD_ID}", {"path": "$.thread_id"})


def check_thread_consistent(thread_id: str, kind: str, subtype: str, sibling: tuple[str, str] | None,
                            existing_thread: str | None) -> None:
    """同一 thread 内 kind、subtype 必须相同；同一 external_id 再次写入时 thread_id 不能变（api.md §4 错误表）。

    sibling 是这个 thread 里已有的任意一条的 (kind, subtype)；existing_thread 是同一 external_id 原来的 thread。
    """
    if existing_thread is not None and existing_thread != thread_id:
        raise conflict("同一 external_id 再次写入时 thread_id 不能改", path="$.thread_id")
    if sibling is not None and sibling != (kind, subtype):
        raise conflict(f"thread {thread_id} 里已有 {sibling[0]}/{sibling[1]} 的数据，kind 和 subtype 必须相同",
                       path="$.thread_id")
