"""上下文包的组合规则（data-model ContextRecipe、concepts §6.8）。

用哪些类型：请求的 memory_types → 规则的 memory_types → 注册表里的全部类型，取第一个有值的；
每种类型的条数和参数取规则 types 里的配置，没配用该类型的默认值，按 params_model 校验。组合规则只决定要什么，不影响权限。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from ..errors import DomainError, invalid_request, schema_invalid
from .base import MemoryModel
from .registry import MemoryModelRegistry

MAX_LIMIT = 100
MAX_HITS_CAP = 200
DEFAULT_RECIPE = "default"
_NAME = re.compile(r"^[a-z0-9_]+$")
_RECIPE_KEYS = {"description", "memory_types", "types", "include_segments", "dedup", "max_hits"}


@dataclass(frozen=True)
class TypeChoice:
    model: MemoryModel
    limit: int
    params: BaseModel


@dataclass(frozen=True)
class ResolvedRecipe:
    name: str
    types: tuple[TypeChoice, ...]
    include_segments: bool
    dedup: bool = False
    conflict_segments: bool = False
    max_hits: int | None = None


def _choice(model: MemoryModel, cfg: dict[str, Any], path: str) -> TypeChoice:
    limit = cfg.get("limit", model.default_limit)
    if not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise schema_invalid(f"limit 应为 1–{MAX_LIMIT}", f"{path}.limit")
    try:
        params = model.params_model.model_validate(cfg.get("params") or {})
    except ValidationError as e:
        raise schema_invalid(f"params 不符合 {model.memory_type} 的定义：{e.errors()[0].get('msg')}", f"{path}.params")
    return TypeChoice(model, limit, params)


def _validate_fusion_opts(r: dict[str, Any], path: str) -> tuple[bool, bool, int | None]:
    dedup = r.get("dedup", False)
    if not isinstance(dedup, bool):
        raise schema_invalid("dedup 应为布尔值", f"{path}.dedup")
    conflict_segments = r.get("conflict_segments", False)
    if not isinstance(conflict_segments, bool):
        raise schema_invalid("conflict_segments 应为布尔值", f"{path}.conflict_segments")
    max_hits = r.get("max_hits")
    if max_hits is not None and (isinstance(max_hits, bool) or not isinstance(max_hits, int)
                                 or not 1 <= max_hits <= MAX_HITS_CAP):
        raise schema_invalid(f"max_hits 应为 1–{MAX_HITS_CAP} 的整数", f"{path}.max_hits")
    return dedup, conflict_segments, max_hits


def validate_recipes(recipes: dict[str, Any], registry: MemoryModelRegistry) -> None:
    """写 App Profile 时校验（api.md PUT /v1/apps/me/profile 的错误表）。"""
    for name, r in (recipes or {}).items():
        path = f"$.context_recipes.{name}"
        if not _NAME.match(name):
            raise schema_invalid("规则名只能是小写字母、数字、下划线", path)
        _validate_fusion_opts(r or {}, path)
        for t in r.get("memory_types") or []:
            if registry.get(t) is None:
                raise schema_invalid(f"不认识的记忆类型 {t}", f"{path}.memory_types")
        for t, cfg in (r.get("types") or {}).items():
            model = registry.get(t)
            if model is None:
                raise schema_invalid(f"不认识的记忆类型 {t}", f"{path}.types.{t}")
            _choice(model, cfg or {}, f"{path}.types.{t}")


def resolve(recipe_name: str | None, request_types: list[str] | None, recipes: dict[str, Any],
            registry: MemoryModelRegistry, include_segments: bool | None = None) -> ResolvedRecipe:
    """请求 → 规则 → 全部类型；每种类型的 limit / params 只来自组合规则（请求里不按类型覆盖）。"""
    name = recipe_name or DEFAULT_RECIPE
    recipe = recipes.get(name)
    if recipe is None:
        if name != DEFAULT_RECIPE:
            raise invalid_request(f"组合规则 {name} 不存在")
        recipe = {}  # 平台默认规则：全部记忆类型、各用默认值
    try:
        dedup, conflict_segments, max_hits = _validate_fusion_opts(recipe, f"$.context_recipes.{name}")
    except DomainError as e:
        raise invalid_request(f"组合规则 {name} 配置有误：{e.message}")
    for t in request_types or []:
        if registry.get(t) is None:
            raise invalid_request(f"不认识的记忆类型 {t}")
    types = request_types or recipe.get("memory_types") or registry.types()
    choices = []
    for t in dict.fromkeys(types):
        model = registry.get(t)
        if model is None:  # 规则里写了后来下线的类型：跳过，不让整个读取失败
            continue
        try:
            choices.append(_choice(model, (recipe.get("types") or {}).get(t) or {}, f"$.context_recipes.{name}"))
        except DomainError as e:
            raise invalid_request(f"组合规则 {name} 配置有误：{e.message}")
    segs = bool(recipe.get("include_segments")) if include_segments is None else include_segments
    return ResolvedRecipe(name, tuple(choices), segs, dedup=dedup, conflict_segments=conflict_segments,
                          max_hits=max_hits)
