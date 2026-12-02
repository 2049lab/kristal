"""社交图谱记忆的专属接口协议与模型：docs/api.md §9.5，字段见 data-model SocialGraphData / SocialGraphView。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import Field

from ...common import Access, Caller, Model, Out, Page, PartialRead, TimeRange
from ..context import MemoryOut

TieStrengthName = Literal["core", "close", "familiar", "distant"]
MAX_IDS = 50


class SocialGraphListRequest(Model):
    tie_strengths: list[TieStrengthName] | None = Field(None, min_length=1)
    relation_query: str | None = Field(None, max_length=128)
    time_range: TimeRange | None = None
    order: Literal["recent_desc", "closeness_desc"] | None = None
    limit: int | None = Field(None, ge=1, le=100)
    cursor: str | None = None
    include_segments: bool | None = None
    access: Access | None = None


class SocialGraphGetRequest(Model):
    person_ids: list[str] | None = Field(None, min_length=1, max_length=MAX_IDS)
    memory_ids: list[str] | None = Field(None, min_length=1, max_length=MAX_IDS)
    include_clues: bool | None = None
    include_segments: bool | None = None
    access: Access | None = None


class SocialGraphViewRequest(Model):
    tie_strengths: list[TieStrengthName] | None = Field(None, min_length=1)
    access: Access | None = None


class SocialGraphListResponse(PartialRead, Page):
    memories: list[MemoryOut]
    segments: list[dict[str, Any]] | None = None


class SocialGraphGetResponse(PartialRead):
    memories: list[MemoryOut]
    segments: list[dict[str, Any]] | None = None


class SocialNodeOut(Out):
    person_id: str
    is_user: bool
    name: str | None = None
    aliases: list[str] = Field(default_factory=list)
    relation_to_user: str | None = None
    source: str
    tie_strength: TieStrengthName | None = None
    relation_status: str | None = None
    summary: str | None = None
    memory_id: str | None = None
    updated_at: str


class SocialEdgeOut(Out):
    edge_id: str
    from_person_id: str
    to_person_id: str
    type: str
    description: str | None = None
    tie_strength: TieStrengthName | None = None
    source: str


class SocialGraphViewResponse(PartialRead):
    nodes: list[SocialNodeOut]
    edges: list[SocialEdgeOut]


class SocialGraphService(Protocol):
    def list(self, caller: Caller, req: SocialGraphListRequest) -> dict: ...
    def get(self, caller: Caller, req: SocialGraphGetRequest) -> dict: ...
    def graph(self, caller: Caller, req: SocialGraphViewRequest) -> dict: ...
