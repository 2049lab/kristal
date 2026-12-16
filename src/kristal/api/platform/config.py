"""配置：app 列表、Profile、类型、origin，docs/api.md §9。"""

from __future__ import annotations

from typing import Literal, Protocol

from ..common import Caller, Out
from ..objects import AppProfile, AppSummary, TypeDefinition


class AppsResponse(Out):
    apps: list[AppSummary]


class TypeEntry(Out):
    kind: str
    subtype: str
    version: str


class TypesResponse(Out):
    types: list[TypeEntry]


class OriginEntry(Out):
    origin: str
    name: str
    description: str | None = None


class OriginsResponse(Out):
    origins: list[OriginEntry]


class MemoryTypeEntry(Out):
    memory_type: str
    mode: Literal["builtin", "external"]
    sources: list[str]


class MemoryTypesResponse(Out):
    memory_types: list[MemoryTypeEntry]


class ConfigService(Protocol):
    def apps(self, caller: Caller) -> dict: ...
    def get_profile(self, caller: Caller) -> dict: ...
    def put_profile(self, caller: Caller, profile: AppProfile) -> dict: ...
    def types(self, caller: Caller | None, kind: str | None, subtype: str | None) -> dict: ...
    def origins(self) -> dict: ...
    def memory_types(self) -> dict: ...
    def put_type(self, caller: Caller | None, kind: str, subtype: str, definition: TypeDefinition,
                 platform: bool = False) -> dict: ...
