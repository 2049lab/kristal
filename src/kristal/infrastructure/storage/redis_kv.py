"""Redis 上的短期状态：令牌、nonce、票据（仓储），以及任务去重、对象锁、计数器（端口）。

所有 key 经 Redis.key() 加 `{环境}:mem:` 前缀、都带 TTL（共享集群不留常驻键，docs/internals/infrastructure.md §3）。
丢了只影响一次登录 / 一次读取 / 多投一次任务，不影响正确性。
"""

from __future__ import annotations

import json
import secrets
import time

from loguru import logger

from kristal.domain.graph.bindings import SpeakerBinding
from kristal.domain.graph.repositories import BindingCache
from kristal.domain.models import Ticket, TokenRecord
from kristal.domain.ports import NOOP_CIPHER, FieldCipher
from kristal.infrastructure.clients.redis import Redis

# 比对 token 再删 / 再续期：只动自己持有的锁
_RELEASE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
_RENEW = ("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) "
          "else return 0 end")


def _ttl(expires_at: float) -> int:
    return max(1, int(expires_at - time.time()) + 1)


class RedisTokenRepo:
    def __init__(self, r: Redis):
        self.r = r

    def save(self, rec: TokenRecord) -> None:
        c, ttl = self.r.client, _ttl(rec.expires_at)
        c.set(self.r.key("token", rec.token), json.dumps(rec.__dict__), ex=ttl)
        idx = self.r.key("user_tokens", rec.account_domain, rec.user_id)
        c.sadd(idx, rec.token)
        c.expire(idx, 24 * 3600 + 60)  # 令牌最长 24 小时

    def get(self, token: str) -> TokenRecord | None:
        raw = self.r.client.get(self.r.key("token", token))
        return TokenRecord(**json.loads(raw)) if raw else None

    def delete_user(self, domain: str, user: str) -> None:
        c = self.r.client
        idx = self.r.key("user_tokens", domain, user)
        for t in c.smembers(idx) or []:
            c.delete(self.r.key("token", t.decode() if isinstance(t, bytes) else t))
        c.delete(idx)


class RedisNonceRepo:
    def __init__(self, r: Redis):
        self.r = r

    def claim(self, key: str, ttl_seconds: int) -> bool:
        return bool(self.r.client.set(self.r.key("nonce", key), "1", nx=True, ex=max(1, ttl_seconds)))


class RedisTicketRepo:
    """票据 10 分钟过期；一次读取的票据是一组，用 read_id 的集合串起来（取回时要整组看）。"""

    def __init__(self, r: Redis):
        self.r = r

    def save(self, t: Ticket) -> None:
        c, ttl = self.r.client, _ttl(t.expires_at)
        c.set(self.r.key("ticket", t.ticket_id), json.dumps(t.to_dict(), ensure_ascii=False), ex=ttl)
        grp = self.r.key("ticket_read", t.read_id)
        c.sadd(grp, t.ticket_id)
        c.expire(grp, ttl)
        usr = self.r.key("user_tickets", t.account_domain, t.user_id)
        c.sadd(usr, t.ticket_id)
        c.expire(usr, ttl)

    def get(self, ticket_id: str) -> Ticket | None:
        raw = self.r.client.get(self.r.key("ticket", ticket_id))
        return Ticket.from_dict(json.loads(raw)) if raw else None

    def group(self, read_id: str) -> list[Ticket]:
        ids = sorted(x.decode() if isinstance(x, bytes) else x
                     for x in (self.r.client.smembers(self.r.key("ticket_read", read_id)) or []))
        out = []
        for tid in ids:
            t = self.get(tid)
            if t is not None:
                out.append(t)
        return out

    def delete_user(self, domain: str, user: str) -> None:
        c = self.r.client
        usr = self.r.key("user_tickets", domain, user)
        for t in c.smembers(usr) or []:
            c.delete(self.r.key("ticket", t.decode() if isinstance(t, bytes) else t))
        c.delete(usr)


class RedisDedup:
    def __init__(self, r: Redis):
        self.r = r

    def claim(self, key: str, ttl_seconds: int, holder: str = "") -> bool:
        return bool(self.r.client.set(self.r.key("task", key), holder or "1", nx=True, ex=max(1, ttl_seconds)))

    def holder(self, key: str) -> str | None:
        v = self.r.client.get(self.r.key("task", key))
        v = v.decode() if isinstance(v, bytes) else v
        return v if v and v != "1" else None  # 升级前写的标记值是 "1"

    def release(self, key: str) -> None:
        self.r.client.delete(self.r.key("task", key))

    def done(self, key: str) -> bool:
        return bool(self.r.client.exists(self.r.key("done", key)))

    def mark_done(self, key: str, ttl_seconds: int) -> None:
        self.r.client.set(self.r.key("done", key), "1", ex=max(1, ttl_seconds))


class _RedisLock:
    def __init__(self, r: Redis, key: str, token: str, ttl: int):
        self.r, self.key, self.token, self.ttl = r, key, token, ttl

    def renew(self) -> bool:
        return bool(self.r.client.eval(_RENEW, 1, self.key, self.token, self.ttl))

    def release(self) -> None:
        try:
            self.r.client.eval(_RELEASE, 1, self.key, self.token)
        except Exception:  # noqa: BLE001  释放失败靠 TTL 兜底
            logger.warning("释放锁失败，等 TTL 过期 key={}", self.key)


class RedisLocker:
    def __init__(self, r: Redis):
        self.r = r

    def acquire(self, key: str, ttl_seconds: int) -> _RedisLock | None:
        token = secrets.token_hex(12)
        k = self.r.key("lock", key)
        if self.r.client.set(k, token, nx=True, ex=ttl_seconds):
            return _RedisLock(self.r, k, token, ttl_seconds)
        return None


class RedisCounter:
    def __init__(self, r: Redis):
        self.r = r

    def incr(self, key: str, ttl_seconds: int, amount: int = 1) -> int:
        # 不用 pipeline：经 Redis 集群代理时 pipeline 里的命令不保证路由到同一个 key 所在的节点（实测）
        k = self.r.key("count", key)
        n = self.r.client.incrby(k, amount)
        self.r.client.expire(k, ttl_seconds)
        return int(n)

    def reset(self, key: str) -> None:
        self.r.client.delete(self.r.key("count", key))


class RedisIdentificationRepo:
    """身份比对单：临时状态，存 Redis（internals/storage.md §2）。按用户的集合用于注销时删。"""

    def __init__(self, r: Redis, cipher: FieldCipher = NOOP_CIPHER):
        self.r = r
        self.cipher = cipher

    def save(self, x, ttl_seconds: int) -> None:
        c = self.r.client
        payload = json.dumps(x.to_dict(), ensure_ascii=False)
        stored = self.cipher.encrypt(x.account_domain, x.user_id, "identifications", payload)
        c.set(self.r.key("identify", x.identification_id), stored, ex=ttl_seconds)
        usr = self.r.key("user_identify", x.account_domain, x.user_id)
        c.sadd(usr, x.identification_id)
        c.expire(usr, ttl_seconds)

    def get(self, d: str, u: str, identification_id: str):
        from kristal.domain.graph.identify import Identification
        raw = self.r.client.get(self.r.key("identify", identification_id))
        if not raw:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        try:
            plain = self.cipher.decrypt(d, u, "identifications", text)
        except Exception:  # noqa: BLE001  跨用户读取时 AAD 或用户密钥不匹配，视作不存在
            return None
        if not plain:
            return None
        x = Identification.from_dict(json.loads(plain))
        return x if (x.account_domain, x.user_id) == (d, u) else None

    def delete_user(self, d: str, u: str) -> None:
        usr = self.r.key("user_identify", d, u)
        for i in self.r.client.smembers(usr) or []:
            self.r.client.delete(self.r.key("identify", i.decode() if isinstance(i, bytes) else i))
        self.r.client.delete(usr)
        scenes = self.r.key("user_scenes", d, u)
        for t in self.r.client.smembers(scenes) or []:
            self.r.client.delete(self.r.key("scene", d, u, t.decode() if isinstance(t, bytes) else t))
        self.r.client.delete(scenes)

    def scene_get(self, d: str, u: str, thread_id: str) -> dict:
        raw = self.r.client.hgetall(self.r.key("scene", d, u, thread_id)) or {}
        return {(k.decode() if isinstance(k, bytes) else k): json.loads(v) for k, v in raw.items()}

    def scene_put(self, d: str, u: str, thread_id: str, entries: dict, ttl_seconds: int) -> None:
        if not entries:
            return
        c, key = self.r.client, self.r.key("scene", d, u, thread_id)
        c.hset(key, mapping={k: json.dumps(v, ensure_ascii=False) for k, v in entries.items()})
        c.expire(key, ttl_seconds)
        scenes = self.r.key("user_scenes", d, u)   # 注销时按它删
        c.sadd(scenes, thread_id)
        c.expire(scenes, ttl_seconds)


class RedisBindingCache(BindingCache):
    """说话人映射缓存：一条素材线一个键，值是 JSON；读到就续期（EXPIRE），写入时整份覆盖并设过期。"""

    TTL = 7 * 24 * 3600  # 【初值】

    def __init__(self, r: Redis):
        self.r = r

    def _k(self, d: str, u: str, app: str, thread: str) -> str:
        return self.r.key("bindings", d, u, app, thread)

    def get(self, d, u, app, thread):
        k = self._k(d, u, app, thread)
        raw = self.r.client.get(k)
        if raw is None:
            return None
        self.r.client.expire(k, self.TTL)
        return {c: SpeakerBinding(**v) for c, v in json.loads(raw).items()}

    def put(self, d, u, app, thread, bindings):
        self.r.client.set(self._k(d, u, app, thread),
                          json.dumps({c: b.__dict__ for c, b in bindings.items()}, ensure_ascii=False), ex=self.TTL)

