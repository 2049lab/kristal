"""管理接口：docs/api.md §11，平台管理凭证调用。"""

from __future__ import annotations

from typing import Literal, Protocol

from ..common import Caller, Model, Out, Page
from ..objects import AppIn, AppOut, TypeDefinition


class AppPatchRequest(Model):
    name: str | None = None
    owner: str | None = None
    read_scopes: list[str] | None = None
    trust: Literal["first_party", "third_party"] | None = None
    status: Literal["active", "disabled"] | None = None


class AppWithSecret(AppOut):
    ak: str
    sk: str


class KeyInfo(Out):
    ak: str
    status: str
    created_at: str


class AppDetail(AppOut):
    keys: list[KeyInfo]


class AppListResponse(Page):
    apps: list[AppOut]


class KeyPair(Out):
    ak: str
    sk: str


class UserDeleteRequest(Model):
    account_domain: str
    user_id: str


class OriginPutRequest(Model):
    name: str
    description: str | None = None


class AdminService(Protocol):
    def register_app(self, req: AppIn) -> dict: ...
    def patch_app(self, app_id: str, req: AppPatchRequest) -> dict: ...
    def list_apps(self, account_domain: str | None, status: str | None, limit: int, cursor: str | None) -> dict: ...
    def get_app(self, app_id: str) -> dict: ...
    def add_key(self, app_id: str) -> dict: ...
    def disable_key(self, app_id: str, ak: str) -> None: ...
    def delete_user(self, req: UserDeleteRequest, by: Caller | None = None) -> dict: ...
    def put_type(self, kind: str, subtype: str, definition: TypeDefinition) -> dict: ...
    def put_origin(self, origin: str, req: OriginPutRequest) -> dict: ...
