"""权限仓储的内存实现。票据、令牌、nonce 按过期时间惰性清理（共享部署时用 Redis，见 storage/redis_kv.py）。"""

from __future__ import annotations

import copy
import threading
import time

from mem_server.domain.models import PermissionRecord, Ticket, TokenRecord


class MemoryPermissionRepo:
    def __init__(self) -> None:
        self._p: dict[str, PermissionRecord] = {}
        self._lock = threading.RLock()

    def of_user(self, domain: str, user: str) -> list[PermissionRecord]:
        with self._lock:
            return [copy.deepcopy(p) for p in self._p.values() if (p.account_domain, p.user_id) == (domain, user)]

    def get(self, permission_id: str) -> PermissionRecord | None:
        with self._lock:
            p = self._p.get(permission_id)
            return copy.deepcopy(p) if p else None

    def save(self, rec: PermissionRecord) -> None:
        with self._lock:
            self._p[rec.permission_id] = copy.deepcopy(rec)

    def delete(self, permission_id: str) -> None:
        with self._lock:
            self._p.pop(permission_id, None)

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for pid in [k for k, p in self._p.items() if (p.account_domain, p.user_id) == (domain, user)]:
                del self._p[pid]


class MemoryTicketRepo:
    def __init__(self) -> None:
        self._t: dict[str, Ticket] = {}
        self._lock = threading.RLock()

    def save(self, ticket: Ticket) -> None:
        with self._lock:
            self._t[ticket.ticket_id] = copy.deepcopy(ticket)

    def get(self, ticket_id: str) -> Ticket | None:
        with self._lock:
            t = self._t.get(ticket_id)
            return copy.deepcopy(t) if t and t.expires_at >= time.time() else None

    def group(self, read_id: str) -> list[Ticket]:
        with self._lock:
            return [copy.deepcopy(t) for t in self._t.values() if t.read_id == read_id and t.expires_at >= time.time()]

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for k in [k for k, t in self._t.items() if (t.account_domain, t.user_id) == (domain, user)]:
                del self._t[k]


class MemoryTokenRepo:
    def __init__(self) -> None:
        self._t: dict[str, TokenRecord] = {}
        self._lock = threading.RLock()

    def save(self, rec: TokenRecord) -> None:
        with self._lock:
            self._t[rec.token] = copy.deepcopy(rec)

    def get(self, token: str) -> TokenRecord | None:
        with self._lock:
            t = self._t.get(token)
            return copy.deepcopy(t) if t else None

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for k in [k for k, t in self._t.items() if (t.account_domain, t.user_id) == (domain, user)]:
                del self._t[k]


class MemoryNonceRepo:
    def __init__(self) -> None:
        self._n: dict[str, float] = {}
        self._lock = threading.Lock()

    def claim(self, key: str, ttl_seconds: int) -> bool:
        now = time.time()
        with self._lock:
            self._n = {k: t for k, t in self._n.items() if t > now}
            if key in self._n:
                return False
            self._n[key] = now + ttl_seconds
            return True
