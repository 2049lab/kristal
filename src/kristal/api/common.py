"""通用契约：调用方身份、读取上下文、部分返回、分页、错误。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from kristal.domain import timeutil

Kind = Literal["conversation", "document", "media", "event", "custom"]
Visibility = Literal["once", "session", "app", "domain"]
Level = Literal["deny", "once", "session", "app", "domain"]
Stage = Literal["segmenting"]

SCOPES = ("items:write", "items:read", "segments:read", "memories:read", "blobs:write", "blobs:read",
          "tickets:approve", "permissions:manage", "persons:read", "persons:write")


@dataclass(frozen=True)
class Caller:
    """认证后的调用方。scopes 为 None 表示 AK/SK 调用，不受 scope 限制。"""

    app_id: str
    account_domain: str
    user_id: str | None
    scopes: frozenset[str] | None
    auth: Literal["aksk", "token", "admin"]

    @property
    def is_aksk(self) -> bool:
        return self.auth == "aksk"

    def has_scope(self, scope: str) -> bool:
        return self.scopes is None or scope in self.scopes


class Model(BaseModel):
    """请求类：拒绝未定义字段，避免调用方拼错字段名却静默生效。"""

    model_config = ConfigDict(extra="forbid")


class Out(BaseModel):
    """响应类：只用于生成 OpenAPI 文档，允许附加字段。"""

    model_config = ConfigDict(extra="allow")


class Access(Model):
    session_id: str | None = Field(None, description="读取方当前会话的 external_id")
    purpose: str | None = Field(None, description="本次读取的用途，写入审计")


class TimeRange(Model):
    """两端都是时刻（data-model `time`）：必须带时区，`Z` 也可以；不带时区的、from 不早于 to 的拒收（400）。
    只比较先后，和用户在哪个时区无关（concepts · 时间和时区）。"""

    from_: str | None = Field(None, alias="from", description="起始时间（含），带时区")
    to: str | None = Field(None, description="结束时间（不含），带时区")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @field_validator("from_", "to")
    @classmethod
    def _instant(cls, v: str | None) -> str | None:
        if v is not None and not timeutil.is_instant(v):
            raise ValueError(timeutil.INSTANT_HINT)
        return v

    @model_validator(mode="after")
    def _ordered(self) -> TimeRange:
        lo, hi = self.bounds()
        if lo and hi and lo >= hi:
            raise ValueError("from 要早于 to")
        return self

    def bounds(self) -> tuple[datetime | None, datetime | None]:
        return (timeutil.parse(self.from_) if self.from_ else None, timeutil.parse(self.to) if self.to else None)


def bounds_of(tr: TimeRange | None) -> tuple[datetime | None, datetime | None]:
    return tr.bounds() if tr is not None else (None, None)


class ErrorResponse(Out):
    """错误时的 data（docs/api.md §1.7）；外层的 code、msg、trace_id 在信封里。"""
    error: str
    details: dict[str, Any] | None = None


class WithheldItem(Out):
    item_id: str
    occurred_at: str


class Withheld(Out):
    kind: Kind
    subtype: str
    owner_app_id: str
    owner_app_name: str
    count: int
    by_visibility: dict[str, int]
    time_range: list[str]
    items: list[WithheldItem]
    ticket: str


class PartialRead(Out):
    complete: bool
    withheld: list[Withheld]


class Page(Out):
    next_cursor: str | None


class Empty(Out):
    """204 / 202 无响应体的接口。"""
