"""app 级路由（concepts · 记忆类型的路由）：写入方 app 在自己的 App Profile 里用 memory_types 指定数据交给哪些记忆类型。

不写 memory_types 的 app 交给全部启用的类型（和部署级的 sources 取交集，在 MemoryModel.consumes 里做）。
App Profile 改了要在各实例上生效：只做几秒的短缓存，过期重读，不在进程里长期保存业务状态。
"""

from __future__ import annotations

import threading
import time
from typing import Any

PROFILE_TTL_SECONDS = 10   # App Profile 改了最多这么久在各实例上生效【初值】


class AppProfileRouting:
    def __init__(self, profiles: Any, ttl: float = PROFILE_TTL_SECONDS):
        self.profiles = profiles
        self.ttl = ttl
        self._cache: dict[str, tuple[float, frozenset[str] | None]] = {}
        self._lock = threading.Lock()

    def allowed(self, owner_app_id: str) -> frozenset[str] | None:
        """这个 app 允许的记忆类型；None 表示没限制。"""
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(owner_app_id)
        if hit and hit[0] > now:
            return hit[1]
        types = (self.profiles.get(owner_app_id) or {}).get("memory_types")
        value = None if types is None else frozenset(types)
        with self._lock:
            self._cache[owner_app_id] = (now + self.ttl, value)
        return value

    def invalidate(self, owner_app_id: str) -> None:
        with self._lock:
            self._cache.pop(owner_app_id, None)

    def allows(self, memory_type: str, owner_app_id: str) -> bool:
        allowed = self.allowed(owner_app_id)
        return allowed is None or memory_type in allowed
