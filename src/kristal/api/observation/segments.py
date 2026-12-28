"""观察段（Segment）查询与批量读取：docs/api.md §5。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import Field

from ..common import Access, Caller, Kind, Model, Out, PartialRead, TimeRange, Visibility
from ..memory.context import Mention


class SegmentOut(Out):
    segment_id: str
    observation_id: str
    seq: int
    owner_app_id: str
    owner_app_name: str | None = None
    kind: Kind
    subtype: str
    time_range: list[str]
    utc_offset: str
    entries: list[dict[str, Any]] | None = None
    text: str | None = None
    source_context: dict[str, Any]
    title: str
    summary: str
    points: list[str]
    tags: list[str]
    mentions: list[Mention]
    sources: list[dict[str, Any]]
    visibility: Visibility
    created_at: str


class SegmentsListRequest(Model):
    kinds: list[Kind] | None = None
    subtypes: list[str] | None = None
    owner_app_ids: list[str] | None = None
    thread_ids: list[str] | None = None
    observation_ids: list[str] | None = None
    person_ids: list[str] | None = None
    time_range: TimeRange | None = None
    include_entries: bool = True
    order: Literal["desc", "asc"] = "desc"
    page: int = Field(1, ge=1)
    page_size: int = Field(20, ge=1, le=100)
    access: Access | None = None


class SegmentsListResponse(PartialRead):
    segments: list[SegmentOut]
    page: int
    page_size: int
    total: int
    has_more: bool


class SegmentsGetRequest(Model):
    segment_ids: list[str] = Field(min_length=1)
    access: Access | None = None


class SegmentsGetResponse(PartialRead):
    segments: list[SegmentOut]
    not_found: list[str]


class SegmentService(Protocol):
    def list(self, caller: Caller, req: SegmentsListRequest) -> dict: ...
    def get_many(self, caller: Caller, req: SegmentsGetRequest) -> dict: ...
