"""上下文包：docs/api.md `POST /v1/context:query`，字段见 data-model ContextPackage / Memory。

通用入口，不承载某一种记忆的参数化查询：按层级、按 ID 读某种记忆用它的专属接口（api/memory/types/）。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Protocol

from pydantic import Field, field_validator

from ..common import Access, Caller, Model, Out, TimeRange

# 记忆类型名：内置的 life_timeline，以及部署启用的外部记忆类型（如 mem0）。是不是已启用的类型由服务按注册表判断
MemoryTypeName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class ConversationTurn(Model):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=8000)


class ContextQueryRequest(Model):
    recipe: str | None = None
    memory_types: list[MemoryTypeName] | None = None
    time_range: TimeRange | None = None
    query: str | None = Field(None, max_length=2000)
    conversation: list[ConversationTurn] | None = Field(None, max_length=20,
                                                       description="最近几轮对话，只用来理解 query，合计 8000 字")
    include_segments: bool | None = None
    access: Access | None = None

    @field_validator("conversation")
    @classmethod
    def _total(cls, v):
        if v and sum(len(t.text) for t in v) > 8000:
            raise ValueError("conversation 合计不能超过 8000 字")
        return v


class Mention(Out):
    person_id: str
    name: str | None = None
    confirmed: bool


class MemorySource(Out):
    segment_id: str
    title: str
    time_range: list[str]
    items: list[dict[str, Any]]


class MemoryOut(Out):
    memory_id: str
    memory_type: MemoryTypeName
    version: int
    content: str
    content_template: str
    data: dict[str, Any]
    time_range: list[str]
    mentions: list[Mention]
    identity_confirmed: bool
    sources: list[MemorySource]
    sources_total: int
    visibility: str
    created_at: str
    updated_at: str
    score: float | None = None


class ContextSection(Out):
    memory_type: MemoryTypeName
    memories: list[MemoryOut]
    complete: bool


class ContextQueryResponse(Out):
    recipe: str
    sections: list[ContextSection]
    segments: list[dict[str, Any]] | None = None
    generated_at: str
    complete: bool
    withheld: list[dict[str, Any]]


class ContextService(Protocol):
    def query(self, caller: Caller, req: ContextQueryRequest) -> dict: ...
