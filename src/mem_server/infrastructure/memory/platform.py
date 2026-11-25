"""平台仓储的内存实现。"""

from __future__ import annotations

import copy
import itertools
import threading
from typing import Any, Iterable

from mem_server.domain import timeutil
from mem_server.domain.models import App, KeyRecord


class MemoryAppRepo:
    def __init__(self) -> None:
        self._apps: dict[str, App] = {}
        self._keys: dict[str, KeyRecord] = {}
        self._lock = threading.RLock()

    def get(self, app_id: str) -> App | None:
        with self._lock:
            a = self._apps.get(app_id)
            return copy.deepcopy(a) if a else None

    def list(self) -> list[App]:
        with self._lock:
            return [copy.deepcopy(a) for a in sorted(self._apps.values(), key=lambda a: a.app_id)]

    def save(self, app: App) -> None:
        with self._lock:
            self._apps[app.app_id] = copy.deepcopy(app)

    def get_key(self, ak: str) -> KeyRecord | None:
        with self._lock:
            k = self._keys.get(ak)
            return copy.deepcopy(k) if k else None

    def keys_of(self, app_id: str) -> list[KeyRecord]:
        with self._lock:
            return [copy.deepcopy(k) for k in self._keys.values() if k.app_id == app_id]

    def save_key(self, key: KeyRecord) -> None:
        with self._lock:
            self._keys[key.ak] = copy.deepcopy(key)


class MemoryProfileRepo:
    def __init__(self) -> None:
        self._p: dict[str, dict[str, Any]] = {}

    def get(self, app_id: str) -> dict[str, Any]:
        return copy.deepcopy(self._p.get(app_id, {}))

    def put(self, app_id: str, profile: dict[str, Any]) -> None:
        self._p[app_id] = copy.deepcopy(profile)


class MemoryDefinitionRepo:
    def __init__(self) -> None:
        self._d: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        v = self._d.get(key)
        return copy.deepcopy(v) if v else None

    def list(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for _, v in sorted(self._d.items())]

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._d[key] = copy.deepcopy(value)


class MemoryChangeRepo:
    """每个接收方一条，seq 全局递增（在每个 app 的流里也就递增）。"""

    floor = 10001  # 内存实现从 10001 开始编号，和 mock 数据、样例里的游标一致

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []
        self._seq = itertools.count(10001)
        self._lock = threading.Lock()

    def add(self, domain: str, user: str, app_ids: Iterable[str], change: dict[str, Any], scope: str) -> None:
        at = timeutil.iso(timeutil.now())
        with self._lock:
            seq = next(self._seq)
            for app in sorted(set(app_ids)):
                self._rows.append({"seq": seq, "at": at, "user_id": user, **change, "_domain": domain, "_app": app,
                                   "_scope": scope})

    def read(self, domain: str, app_id: str, start_seq: int, user_id: str | None, scopes: set[str],
             types: list[str] | None, limit: int) -> list[dict[str, Any]]:
        out = []
        with self._lock:
            for c in self._rows:
                if c["seq"] < start_seq or c["_domain"] != domain or c["_app"] != app_id or c["_scope"] not in scopes:
                    continue
                if (user_id and c["user_id"] != user_id) or (types and c["type"] not in types):
                    continue
                out.append({k: v for k, v in c.items() if not k.startswith("_")})
                if len(out) >= limit:
                    break
        return out

    def bounds(self) -> tuple[int, int]:
        with self._lock:
            return (self._rows[0]["seq"], self._rows[-1]["seq"]) if self._rows else (0, 0)


class MemoryAuditRepo:
    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []
        self._seq = itertools.count(1)
        self._lock = threading.Lock()

    def add(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._rows.append({**copy.deepcopy(record), "_seq": next(self._seq)})

    def list(self, domain: str, user: str, before_seq: int | None, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = [r for r in reversed(self._rows) if (r["account_domain"], r["user_id"]) == (domain, user)
                    and (before_seq is None or r["_seq"] < before_seq)]
            return copy.deepcopy(rows[:limit])
