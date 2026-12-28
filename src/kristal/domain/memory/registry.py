"""记忆类型注册表：加一种记忆 = 注册一个 MemoryModel；观察层、编排、context:query 都不用改。"""

from __future__ import annotations

from typing import Any, Mapping

from .base import ConsumptionPolicy, MemoryModel
from .lens import FacetSpec


class MemoryModelRegistry:
    def __init__(self, models: list[MemoryModel] | None = None):
        self._models: dict[str, MemoryModel] = {}
        for m in models or []:
            self.register(m)

    def register(self, model: MemoryModel) -> None:
        if model.memory_type in self._models:
            raise ValueError(f"记忆类型重复注册：{model.memory_type}")
        self._models[model.memory_type] = model

    def get(self, memory_type: str) -> MemoryModel | None:
        return self._models.get(memory_type)

    def types(self) -> list[str]:
        """全部记忆类型，按注册顺序：没指定类型的读取按这个顺序组装（concepts §6.8）。"""
        return list(self._models)

    def stages(self) -> set[str]:
        """所有记忆类型声明的模型阶段：启动时据此校验模型配置。"""
        return {s for m in self._models.values() for s in m.stages}

    def __iter__(self):
        return iter(self._models.values())

    def configured(self, overrides: Mapping[str, Mapping[str, Any]] | None) -> "MemoryModelRegistry":
        """部署级配置（kristal.toml 的 [memory_types.<名字>]）：enabled = false 的不注册（没写时按类型的 default_enabled）；
        sources 覆盖类型自己的默认值；options 交给类型自己校验（configure）。
        写了不认识的类型、配置项不对、一个都没启用时报错（ValueError，组合根转成启动错误）。"""
        overrides = overrides or {}
        unknown = sorted(set(overrides) - set(self._models))
        if unknown:
            raise ValueError(f"memory_types 里有不认识的记忆类型：{unknown}；可用的有 {self.types()}")
        out = MemoryModelRegistry()
        for name, model in self._models.items():
            cfg = overrides.get(name) or {}
            enabled = cfg.get("enabled")
            if not (model.default_enabled if enabled is None else enabled):
                continue
            if cfg.get("sources") is not None:
                model.sources = tuple(cfg["sources"])
            if cfg.get("lens_enabled") is not None:
                model.lens_enabled = bool(cfg["lens_enabled"])
            if model.facet is not None:
                model.facet = model.facet.with_overrides(cfg)
            elif any(cfg.get(k) is not None for k in ("what", "focus", "criteria_full", "criteria_index", "criteria_none")):
                model.facet = FacetSpec.from_config(name, cfg)
            model.configure(cfg.get("options") or {})
            out.register(model)
        if not out.types():
            raise ValueError("memory_types 把全部记忆类型都关掉了：至少启用一种")
        return out

    def bind_policy(self, policy: ConsumptionPolicy | None) -> None:
        """绑定 app 级路由：之后每个类型的 consumes 都会按写入方 app 判断。"""
        for model in self._models.values():
            model.policy = policy
