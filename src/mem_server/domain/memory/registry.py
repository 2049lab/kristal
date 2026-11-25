"""记忆类型注册表：加一种记忆 = 注册一个 MemoryModel；观察层、编排、context:query 都不用改。"""

from __future__ import annotations

from .base import MemoryModel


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
