"""写入、溯源、删除：docs/api.md §4–§6。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import Field

from ..common import Access, Caller, Kind, Model, Out, PartialRead, Stage, TimeRange, Visibility
from ..objects import ItemOut


class ItemsBatchRequest(Model):
    # 逐条在应用层校验（ItemIn），一条不合格不影响同批其他条目，所以这里不用强类型
    items: list[dict[str, Any]] = Field(min_length=1)
    defaults: dict[str, Any] | None = None


class MessageCounts(Out):
    added: int
    updated: int
    unchanged: int


class WriteResult(Out):
    external_id: str
    status: Literal["accepted", "updated", "duplicate", "rejected"]
    item_id: str | None = None
    version: int | None = None
    visibility: Visibility | None = None
    visibility_source: str | None = None
    messages: MessageCounts | None = None
    error: dict[str, Any] | None = None


class ItemsBatchResponse(Out):
    results: list[WriteResult]


class SetVisibilityRequest(Model):
    visibility: Visibility
    reason: str | None = None
    apply_to_messages: bool = False


class SetVisibilityResponse(Out):
    item_id: str
    visibility: Visibility
    visibility_source: str


class ReprocessRequest(Model):
    stages: list[Stage] = Field(min_length=1)


class LookupResponse(Out):
    item_id: str
    kind: Kind
    subtype: str
    external_id: str
    version: int


class ItemGetResponse(PartialRead):
    item: ItemOut | None


class ItemsGetRequest(Model):
    item_ids: list[str] = Field(min_length=1)
    access: Access | None = None


class ItemsGetResponse(PartialRead):
    items: list[ItemOut]
    not_found: list[str]


class ItemsListRequest(Model):
    kinds: list[Kind] | None = None
    subtypes: list[str] | None = None
    owner_app_ids: list[str] | None = None
    origins: list[str] | None = None
    device_ids: list[str] | None = None
    thread_ids: list[str] | None = None
    external_ids: list[str] | None = None
    time_range: TimeRange | None = None
    include_payload: bool = True
    order: Literal["desc", "asc"] = "desc"
    page: int = Field(1, ge=1)
    page_size: int = Field(20, ge=1, le=100)
    access: Access | None = None


class ItemsListResponse(PartialRead):
    items: list[ItemOut]
    page: int
    page_size: int
    total: int
    has_more: bool


class Filter(Model):
    kinds: list[Kind] | None = None
    subtypes: list[str] | None = None
    origins: list[str] | None = None
    external_ids: list[str] | None = None
    occurred_at: TimeRange | None = None
    metadata: dict[str, Any] | None = None


class DataDeleteRequest(Model):
    filter: Filter | None = None


class DeletionResponse(Out):
    deletion_id: str


class DeletionStatus(Out):
    deletion_id: str
    status: Literal["running", "done", "failed"]
    deleted: int
    skipped: int


class ItemService(Protocol):
    def write_batch(self, caller: Caller, req: ItemsBatchRequest) -> dict: ...
    def set_visibility(self, caller: Caller, item_id: str, req: SetVisibilityRequest) -> dict: ...
    def reprocess(self, caller: Caller, item_id: str, req: ReprocessRequest) -> None: ...
    def lookup(self, caller: Caller, kind: str, external_id: str) -> dict: ...
    def get(self, caller: Caller, item_id: str, access: Access) -> dict: ...
    def get_many(self, caller: Caller, req: ItemsGetRequest) -> dict: ...
    def list(self, caller: Caller, req: ItemsListRequest) -> dict: ...
    def delete(self, caller: Caller, item_id: str, trace: str = "-") -> None: ...
    def delete_by_filter(self, caller: Caller, req: DataDeleteRequest, trace: str = "-") -> dict: ...
    def deletion_status(self, caller: Caller | None, deletion_id: str) -> dict: ...
