"""记忆工作台契约（docs/api.md §14）：只读浏览与排查接口，同时返回结构化元数据、自然语言阐述与原始存储数据。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class WorkbenchAppItem(BaseModel):
    app_id: str
    name: str
    account_domain: str
    trust: str


class WorkbenchAppsResponse(BaseModel):
    apps: list[WorkbenchAppItem]


class WorkbenchConsumerCursor(BaseModel):
    consumer: str
    cursor: int


class WorkbenchPipelineStatus(BaseModel):
    latest_revision: int = 0
    consumers: list[WorkbenchConsumerCursor] = Field(default_factory=list)


class WorkbenchOverview(BaseModel):
    account_domain: str
    memory_types: list[str]
    by_memory_type: dict[str, int]
    memories: dict[str, int]
    events: int
    social_clues: int
    persons: int
    segments: int
    pipeline: WorkbenchPipelineStatus = Field(default_factory=WorkbenchPipelineStatus)


class WorkbenchItem(BaseModel):
    id: str
    title: str
    subtitle: str = ""
    text: str
    meta: dict[str, Any] = Field(default_factory=dict)
    raw: dict[str, Any]


class WorkbenchPage(BaseModel):
    items: list[WorkbenchItem]
    next_cursor: str | None = None


class WorkbenchSocialGraph(BaseModel):
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    items: list[WorkbenchItem]
