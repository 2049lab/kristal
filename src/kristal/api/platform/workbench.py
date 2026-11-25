"""记忆工作台（api.md §14）：平台排查用的只读接口，每条同时给原始数据和自然语言阐述。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class WorkbenchItem(BaseModel):
    id: str
    title: str
    subtitle: str = ""
    text: str
    raw: dict[str, Any]


class WorkbenchPage(BaseModel):
    items: list[WorkbenchItem]
    next_cursor: str | None = None


class WorkbenchOverview(BaseModel):
    account_domain: str
    memories: dict[str, int]
    events: int
    persons: int
    segments: int
