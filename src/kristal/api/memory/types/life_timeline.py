"""人生叙事的专属接口：docs/api.md §9，字段见 data-model Memory / LifeTimelineData / LifeTimelineStatus。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import Field

from ...common import Access, Caller, Model, Out, Page, PartialRead, TimeRange
from ..context import MemoryOut

LifeLevelName = Literal["day", "month", "year"]
MAX_IDS = 50


class LifeTimelineListRequest(Model):
    time_range: TimeRange | None = None
    levels: list[LifeLevelName] | None = Field(None, min_length=1, description="要哪几级，默认 [\"day\"]")
    order: Literal["desc", "asc"] | None = Field(None, description="按开始时间排序，默认 desc（最近的在前）")
    limit: int | None = Field(None, ge=1, le=100, description="每页条数，默认 20")
    cursor: str | None = None
    include_segments: bool | None = None
    access: Access | None = None


class LifeTimelineGetRequest(Model):
    memory_ids: list[str] | None = Field(None, min_length=1, max_length=MAX_IDS)
    periods: list[str] | None = Field(None, min_length=1, max_length=MAX_IDS,
                                      description="2026 / 2026-11 / 2026-11-09，格式决定层级")
    include_segments: bool | None = None
    access: Access | None = None


class LifeTimelineStatusRequest(Model):
    periods: list[str] = Field(min_length=1, max_length=MAX_IDS)


class LifeTimelineListResponse(PartialRead, Page):
    memories: list[MemoryOut]
    segments: list[dict[str, Any]] | None = None


class LifeTimelineGetResponse(PartialRead):
    memories: list[MemoryOut]
    segments: list[dict[str, Any]] | None = None


class LifeTimelineStatus(Out):
    period: str
    level: LifeLevelName
    state: Literal["none", "pending", "ready"]
    waiting_material: bool | None = None
    waiting_events: bool | None = None
    memory_id: str | None = None
    version: int | None = None
    updated_at: str | None = None


class LifeTimelineStatusResponse(Out):
    units: list[LifeTimelineStatus]


class LifeTimelineService(Protocol):
    def list(self, caller: Caller, req: LifeTimelineListRequest) -> dict: ...
    def get(self, caller: Caller, req: LifeTimelineGetRequest) -> dict: ...
    def status(self, caller: Caller, req: LifeTimelineStatusRequest) -> dict: ...


# ---------------- 人生事件（api.md §9.4；data-model LifeEvent） ----------------
EventStatusName = Literal["brewing", "active", "paused", "ended", "dormant"]
EventNatureName = Literal["pursuit", "happening", "routine"]
EventCategoryName = Literal["work", "growth", "health", "family", "relationship", "affairs", "leisure", "inner", "other"]
EventLinkKindName = Literal["causes", "enables", "continues", "part_of", "conflicts"]
EventIncludeName = Literal["entries", "links", "story", "chapters"]
MAX_EVENT_IDS = 20


class LifeEventsListRequest(Model):
    status: list[EventStatusName] | None = Field(None, min_length=1, description="默认全部；沉寂按读取时的时间算")
    nature: list[EventNatureName] | None = Field(None, min_length=1)
    category: list[EventCategoryName] | None = Field(None, min_length=1)
    min_importance: float | None = Field(None, ge=0, le=1, description="重要程度下限，默认 0")
    time_range: TimeRange | None = Field(None, description="活跃区间（第一条到最近一条记录）和它有交集的")
    order: Literal["last_active_desc", "first_active_asc"] | None = Field(None, description="默认 last_active_desc")
    limit: int | None = Field(None, ge=1, le=100, description="每页条数，默认 20")
    cursor: str | None = None
    access: Access | None = None


class LifeEventsGetRequest(Model):
    event_ids: list[str] = Field(min_length=1, max_length=MAX_EVENT_IDS)
    include: list[EventIncludeName] | None = Field(None, description="默认全带")
    include_segments: bool | None = None
    access: Access | None = None


class LifeEventOut(Out):
    event_id: str
    requested_id: str | None = None
    title: str
    nature: EventNatureName
    category: EventCategoryName
    status: EventStatusName
    outcome: str | None = None
    importance: float
    attention: float
    impact: float
    time_range: list[str]
    days: int
    summary: str
    milestones: list[dict[str, Any]]
    themes: list[str]
    cast: list[dict[str, Any]]
    version: int
    updated_at: str
    entries: list[dict[str, Any]] | None = None
    links: list[dict[str, Any]] | None = None
    story: dict[str, Any] | None = None
    chapters: list[dict[str, Any]] | None = None


class LifeEventsListResponse(PartialRead, Page):
    events: list[LifeEventOut]


class LifeEventsGetResponse(PartialRead):
    events: list[LifeEventOut]
    segments: list[dict[str, Any]] | None = None


class LifeEventsService(Protocol):
    def list(self, caller: Caller, req: LifeEventsListRequest) -> dict: ...
    def get(self, caller: Caller, req: LifeEventsGetRequest) -> dict: ...
