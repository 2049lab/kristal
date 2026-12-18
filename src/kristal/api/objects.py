"""对象契约：docs/data-model.md 里的对象。In 结尾是调用方提供的，其余是服务返回的。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ConfigDict, Field

from .common import Kind, Level, Model, Out, Visibility


class Source(Model):
    origin: str | None = None
    device_id: str | None = None


class Context(Model):
    background: str | None = None
    description: str | None = None
    focus: list[str] | None = None
    ignore: list[str] | None = None
    glossary: dict[str, str] | None = None
    fields: dict[str, Any] | None = None
    language: str | None = None


class ItemIn(Model):
    """写入时调用方提供的 Item。payload 结构按 kind 在应用层校验。"""

    schema_version: str
    kind: Kind
    kind_version: str
    subtype: str
    type_version: str | None = None
    external_id: str = Field(min_length=1)
    thread_id: str | None = None
    source: Source | None = None
    occurred_at: str = Field(description="发生时间（local_time），所有 kind 必填：带用户当地的时区偏移，如 "
                                         "2026-11-17T20:00:00+08:00；Z、不带偏移的拒收")
    visibility: Visibility | None = None
    context: Context | None = None
    metadata: dict[str, Any] | None = None
    payload: dict[str, Any]


class Processing(Out):
    segmenting: str


class ItemOut(Out):
    item_id: str
    owner_app_id: str
    owner_app_name: str
    version: int
    schema_version: str
    kind: Kind
    kind_version: str
    subtype: str
    external_id: str
    occurred_at: str
    payload: dict[str, Any] | None = None
    visibility: Visibility
    visibility_source: Literal["declared", "adjusted", "default"]
    created_at: str
    updated_at: str
    thread_id: str
    observation_id: str | None = None
    processing: Processing
    attributions: list[dict[str, Any]] | None = None


class Locator(Out):
    message_id: str | None = None
    message_ids: list[str] | None = None
    time_ms: list[int] | None = None
    page: int | None = None
    pages: list[int] | None = None
    file_index: int | None = None
    chars: list[int] | None = None
    field: str | None = None


class PermissionTarget(Model):
    scope: str | None = None
    item_ids: list[str] | None = None


class PermissionOut(Out):
    permission_id: str
    owner_app_id: str
    owner_app_name: str
    target: dict[str, Any]
    grantee_app_id: str
    grantee_app_name: str | None = None
    level: Level
    session_id: str | None = None
    set_by: Literal["ticket", "settings", "owner"]
    updated_at: str


class BlobOut(Out):
    blob_id: str
    status: Literal["pending", "ready"]
    sha256: str | None = None   # 登记的外部对象没有
    size: int
    mime_type: str
    name: str | None = None


class TypeConfig(Model):
    context: Context | None = None
    default_visibility: Visibility | None = None


class AppProfile(Model):
    context: Context | None = None
    types: dict[str, TypeConfig] | None = None
    # 结构按记忆类型各自的 params_model 在应用层校验（data-model ContextRecipe）
    context_recipes: dict[str, dict[str, Any]] | None = None
    # 这个 app 的数据交给哪些记忆类型（concepts · 记忆类型的路由）；不写交给全部启用的类型，[] 表示都不交
    memory_types: list[str] | None = None


class TypeDefinition(Model):
    version: str
    schema_: dict[str, Any] | None = Field(None, alias="schema")
    memory_fields: list[str] | None = None
    context: Context | None = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class AppIn(Model):
    app_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    owner: str
    account_domain: str | None = None
    read_scopes: list[str] = Field(default_factory=list)
    trust: Literal["first_party", "third_party"] = "third_party"
    status: Literal["active", "disabled"] = "active"


class AppOut(Out):
    app_id: str
    name: str
    owner: str
    account_domain: str
    read_scopes: list[str]
    trust: str
    status: str


class AppSummary(Out):
    app_id: str
    name: str
    trust: str
    read_scopes: list[str]
    status: str


class ChangeOut(Out):
    seq: int
    type: str
    at: str
    user_id: str
    item_id: str | None = None
    version: int | None = None
    stage: str | None = None
    memory_id: str | None = None
    permission_id: str | None = None


class AuditRecordOut(Out):
    audit_id: str
    at: str
    account_domain: str
    user_id: str
    actor_app_id: str
    actor_app_name: str
    action: str
    purpose: str | None = None
    session_id: str | None = None
    decision: Literal["allow", "partial", "deny"]
    permission_ids: list[str] | None = None
    resources: list[str]
    withheld: list[dict[str, Any]] | None = None
