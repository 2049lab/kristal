"""配置：app 列表、App Profile（含上下文包的组合规则）、类型、origin，docs/api.md §11。"""

from __future__ import annotations

from kristal.api.common import Caller
from kristal.api.objects import AppProfile, TypeDefinition
from kristal.domain.errors import DomainError, conflict, forbidden, too_large
from kristal.domain.memory.external import ExternalMemoryModel
from kristal.domain.memory.recipes import validate_recipes
from kristal.domain.models import KINDS
from kristal.domain.scopes import custom_prefix_owner, subtype_matches, valid_name

from ..support import AppContext, reader_app

MAX_PROFILE_BYTES = 64 * 1024


def _require_aksk(caller: Caller) -> None:
    if not caller.is_aksk:
        raise forbidden("只接受 AK/SK 调用")


class ConfigAppService:
    def __init__(self, ctx: AppContext, memory_models=None):
        self.ctx = ctx
        self.memory_models = memory_models  # MemoryModelRegistry：校验组合规则里的记忆类型和参数

    def apps(self, caller: Caller) -> dict:
        me = reader_app(self.ctx, caller)
        return {"apps": [a.summary() for a in self.ctx.domain_apps(me.account_domain)]}

    def get_profile(self, caller: Caller) -> dict:
        _require_aksk(caller)
        return self.ctx.profiles.get(caller.app_id)

    def put_profile(self, caller: Caller, profile: AppProfile) -> dict:
        _require_aksk(caller)
        data = profile.model_dump(exclude_none=True)
        if len(profile.model_dump_json(exclude_none=True).encode()) > MAX_PROFILE_BYTES:
            raise too_large("App Profile 超过 64 KiB")
        for key in (data.get("types") or {}):
            kind, _, sub = key.partition("/")
            owner = custom_prefix_owner(sub)
            if kind not in KINDS or not valid_name(sub) or (owner is not None and owner != caller.app_id):
                raise DomainError(422, "schema_invalid", f"types 的键 {key} 不合法", {"path": f"$.types.{key}"})
        if self.memory_models is not None:
            validate_recipes(data.get("context_recipes") or {}, self.memory_models)
            enabled = set(self.memory_models.types())
            for i, name in enumerate(data.get("memory_types") or []):
                if name not in enabled:
                    raise DomainError(422, "schema_invalid", f"记忆类型 {name} 没有启用；启用的有 {sorted(enabled)}",
                                      {"path": f"$.memory_types[{i}]"})
        self.ctx.profiles.put(caller.app_id, data)  # 整体覆盖
        if self.ctx.routing is not None:
            self.ctx.routing.invalidate(caller.app_id)   # 本实例立即生效；别的实例在短缓存过期后生效
        return data

    def types(self, caller: Caller | None, kind: str | None, subtype: str | None) -> dict:
        app_id = caller.app_id if caller is not None else None
        explicit_owner = custom_prefix_owner(subtype.rstrip("*").rstrip(".")) if subtype else None
        out = []
        for t in sorted(self.ctx.types.list(), key=lambda t: (t["kind"], t["subtype"])):
            owner = custom_prefix_owner(t["subtype"])
            if owner is not None and owner != app_id and owner != explicit_owner:
                continue
            if kind and t["kind"] != kind:
                continue
            if subtype and not subtype_matches(subtype, t["subtype"]):
                continue
            out.append({k: v for k, v in t.items() if k != "owner_app_id"})
        return {"types": out}

    def origins(self) -> dict:
        return {"origins": sorted(self.ctx.origins.list(), key=lambda o: o["origin"])}

    def memory_types(self) -> dict:
        if self.memory_models is None:
            return {"memory_types": []}
        out = []
        for model in self.memory_models:
            mode = "external" if isinstance(model, ExternalMemoryModel) else "builtin"
            entry: dict = {
                "memory_type": model.memory_type,
                "mode": mode,
                "sources": list(model.sources),
                "lens_enabled": model.uses_lens,
            }
            if model.facet is not None:
                entry["facet"] = model.facet.to_public()
            out.append(entry)
        return {"memory_types": out}

    def put_type(self, caller: Caller | None, kind: str, subtype: str, definition: TypeDefinition,
                 platform: bool = False) -> dict:
        if kind not in KINDS or not valid_name(subtype):
            raise DomainError(400, "invalid_request", "kind 或 subtype 写法不对")
        owner = custom_prefix_owner(subtype)
        if platform:
            if owner is not None:
                raise forbidden("管理接口只注册标准类型")
        else:
            _require_aksk(caller)
            if owner != caller.app_id:
                raise forbidden("只能注册本 app 的自定义类型 x.<app_id>.*")
        key = f"{kind}/{subtype}"
        data = definition.model_dump(exclude_none=True, by_alias=True)
        old = self.ctx.types.get(key)
        if old and old.get("version") == data["version"]:
            same = {k: v for k, v in old.items() if k not in ("kind", "subtype", "owner_app_id")} == data
            if not same:
                raise conflict("version 和已注册的相同但内容不同：内容改了必须换新的 version")
        self.ctx.types.put(key, {"kind": kind, "subtype": subtype, **data,
                                 **({"owner_app_id": caller.app_id} if owner else {})})
        return data
