"""授权：票据、数据目录、权限设置，docs/api.md §8。"""

from __future__ import annotations

from typing import Literal, Protocol

from pydantic import Field

from ..common import Access, Caller, Level, Model, Out, Page
from ..objects import PermissionOut, PermissionTarget


class TicketGrant(Model):
    ticket: str
    item_ids: list[str] | None = None
    all: bool | None = None


class ApproveRequest(Model):
    level: Literal["once", "session", "app", "domain"]
    session_id: str | None = None
    grants: list[TicketGrant] = Field(min_length=1)


class ApproveResult(Out):
    ticket: str
    status: Literal["approved", "rejected"]
    permission_id: str | None = None
    error: dict | None = None


class ApproveResponse(Out):
    results: list[ApproveResult]


class TicketReadRequest(Model):
    access: Access | None = None
    limit: int = Field(50, ge=1, le=200)
    cursor: str | None = None


class CatalogEntry(Out):
    owner_app_id: str
    owner_app_name: str
    kind: str
    subtype: str
    count: int
    by_visibility: dict[str, int]
    time_range: list[str]


class CatalogResponse(Page):
    entries: list[CatalogEntry]


class PermissionPutRequest(Model):
    owner_app_id: str
    target: PermissionTarget
    grantee_app_id: str
    level: Level
    reason: str | None = None


class PermissionListResponse(Page):
    permissions: list[PermissionOut]


class AuthorizationService(Protocol):
    def approve(self, caller: Caller, req: ApproveRequest) -> dict: ...
    def ticket_items(self, caller: Caller, ticket_id: str, limit: int, cursor: str | None) -> dict: ...
    def ticket_read(self, caller: Caller, ticket_id: str, req: TicketReadRequest) -> dict: ...
    def catalog(self, caller: Caller, owner_app_id: str | None, scope: str | None, limit: int,
                cursor: str | None) -> dict: ...
    def list_permissions(self, caller: Caller, owner_app_id: str | None, grantee_app_id: str | None,
                         scope: str | None, item_id: str | None, limit: int, cursor: str | None) -> dict: ...
    def put_permission(self, caller: Caller, req: PermissionPutRequest) -> dict: ...
    def delete_permission(self, caller: Caller, permission_id: str) -> None: ...
