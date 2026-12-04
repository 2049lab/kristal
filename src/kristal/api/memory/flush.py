"""记忆强制追平刷新接口契约（docs/api.md §7）：触发指定记忆类型立即消费未闭合与滞后素材，并查询异步进度与产出单元。"""

from __future__ import annotations

from typing import Literal, Protocol

from pydantic import Field

from ..common import Caller, Model, Out

FlushStatus = Literal["running", "done", "failed"]
FlushStage = Literal["queued", "segmenting", "extracting", "building", "indexing", "done", "failed"]


class MemoryFlushRequest(Model):
    memory_types: list[str] | None = Field(
        None,
        max_length=20,
        description="要强制追平刷新的记忆类型枚举列表（如 ['social_graph']、['life_timeline']）；不传或为空默认刷新全部已启用记忆类型",
    )


class MemoryFlushProgress(Out):
    target_revision: int = 0
    closed_segments: int = 0
    built_units: dict[str, list[str]] = Field(default_factory=dict)


class MemoryFlushOut(Out):
    flush_id: str
    status: FlushStatus
    already_up_to_date: bool
    memory_types: list[str]
    stage: FlushStage
    progress: MemoryFlushProgress
    error: str | None = None
    created_at: str
    updated_at: str


class MemoryFlushService(Protocol):
    def flush(self, caller: Caller, req: MemoryFlushRequest) -> dict: ...
    def get_flush(self, caller: Caller, flush_id: str) -> dict: ...
