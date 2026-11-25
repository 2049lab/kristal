"""单机部署（没配 Redis、Milvus）时放进数据库的几样东西：令牌、票据、nonce、单实例租约、记忆向量。

表结构见 schema.sql 末尾“单机部署”一节；SQLite 和 MySQL 都能用。过期的行在写入时顺手清掉（不靠定时任务）。
有 Redis 时令牌、票据、nonce 在 Redis（storage/redis_kv.py）；有 Milvus 时向量在 Milvus。
"""

from __future__ import annotations

import base64
import json
import math
import os
import random
import socket
import struct
import threading
import uuid
from typing import Any

from loguru import logger

from kristal.domain.models import Ticket, TokenRecord
from kristal.domain.ports import VectorDoc, VectorHit

from .common import chunks, deadlock_retry, now_ms, placeholders

_SWEEP_CHANCE = 0.02  # 每次写入有这么大概率顺手删掉过期行【初值】


def _expired_cleanup(db, table: str) -> None:
    if random.random() < _SWEEP_CHANCE:
        db.execute(f"DELETE FROM {table} WHERE expires_ms < %s", (now_ms(),))


class SqlTokenRepo:
    def __init__(self, db):
        self.db, self.t = db, db.table("tokens")

    def save(self, rec: TokenRecord) -> None:
        self.db.execute(f"INSERT INTO {self.t} (token, account_domain, user_id, body, expires_ms) VALUES (%s,%s,%s,%s,%s) "
                        f"ON DUPLICATE KEY UPDATE body=VALUES(body), expires_ms=VALUES(expires_ms)",
                        (rec.token, rec.account_domain, rec.user_id, json.dumps(rec.__dict__), int(rec.expires_at * 1000)))
        _expired_cleanup(self.db, self.t)

    def get(self, token: str) -> TokenRecord | None:
        r = self.db.fetch_one(f"SELECT body FROM {self.t} WHERE token=%s AND expires_ms >= %s", (token, now_ms()))
        return TokenRecord(**json.loads(r["body"])) if r else None

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


class SqlTicketRepo:
    def __init__(self, db):
        self.db, self.t = db, db.table("tickets")

    def save(self, t: Ticket) -> None:
        self.db.execute(f"INSERT INTO {self.t} (ticket_id, read_id, account_domain, user_id, body, expires_ms) "
                        f"VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE body=VALUES(body), "
                        f"expires_ms=VALUES(expires_ms)",
                        (t.ticket_id, t.read_id, t.account_domain, t.user_id,
                         json.dumps(t.to_dict(), ensure_ascii=False), int(t.expires_at * 1000)))
        _expired_cleanup(self.db, self.t)

    def get(self, ticket_id: str) -> Ticket | None:
        r = self.db.fetch_one(f"SELECT body FROM {self.t} WHERE ticket_id=%s AND expires_ms >= %s",
                              (ticket_id, now_ms()))
        return Ticket.from_dict(json.loads(r["body"])) if r else None

    def group(self, read_id: str) -> list[Ticket]:
        rows = self.db.fetch_all(f"SELECT body FROM {self.t} WHERE read_id=%s AND expires_ms >= %s ORDER BY ticket_id",
                                 (read_id, now_ms()))
        return [Ticket.from_dict(json.loads(r["body"])) for r in rows]

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


class SqlNonceRepo:
    def __init__(self, db):
        self.db, self.t = db, db.table("nonces")

    def claim(self, key: str, ttl_seconds: int) -> bool:
        now = now_ms()
        self.db.execute(f"DELETE FROM {self.t} WHERE nonce_key=%s AND expires_ms < %s", (key, now))
        n = self.db.execute(f"INSERT IGNORE INTO {self.t} (nonce_key, expires_ms) VALUES (%s,%s)",
                            (key, now + max(1, ttl_seconds) * 1000))
        _expired_cleanup(self.db, self.t)
        return n == 1


class LeaseLost(RuntimeError):
    pass


class SqlLease:
    """单实例租约：持有者每 ttl/3 续期一次；到期没续的可以被别人接管。acquire 失败说明另一个进程在用这个库。"""

    def __init__(self, db, name: str = "standalone", ttl_seconds: float = 30):
        self.db, self.t, self.name, self.ttl_ms = db, db.table("leases"), name, int(ttl_seconds * 1000)
        self.holder = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def current(self) -> dict[str, Any] | None:
        return self.db.fetch_one(f"SELECT holder, expires_ms FROM {self.t} WHERE name=%s", (self.name,))

    @staticmethod
    def _dead_local(holder: str) -> bool:
        """持有者是本机上已经不存在的进程（被 kill -9、崩溃）：不用等租约到期，马上接管。"""
        host_pid, _, _ = holder.rpartition("-")    # 持有者写的是 主机-进程号-随机串，主机名里也可能有 -
        host, _, pid_text = host_pid.rpartition("-")
        try:
            pid = int(pid_text)
        except ValueError:
            return False
        if host != socket.gethostname():
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:   # 进程在，只是不是本用户的
            return False
        return False

    @deadlock_retry
    def try_acquire(self) -> bool:
        now = now_ms()
        with self.db.transaction() as tx:
            row = tx.fetch_one(f"SELECT holder, expires_ms FROM {self.t} WHERE name=%s FOR UPDATE", (self.name,))
            if row and row["holder"] != self.holder and int(row["expires_ms"]) >= now and not self._dead_local(row["holder"]):
                return False
            if row:
                tx.execute(f"UPDATE {self.t} SET holder=%s, expires_ms=%s WHERE name=%s",
                           (self.holder, now + self.ttl_ms, self.name))
            else:
                tx.execute(f"INSERT INTO {self.t} (name, holder, expires_ms) VALUES (%s,%s,%s)",
                           (self.name, self.holder, now + self.ttl_ms))
        return True

    def renew(self) -> bool:
        return self.db.execute(f"UPDATE {self.t} SET expires_ms=%s WHERE name=%s AND holder=%s",
                               (now_ms() + self.ttl_ms, self.name, self.holder)) == 1

    def start(self) -> None:
        """后台续期。续不上（被接管）只记 error：说明有别的进程接管了这个库，本进程的结果不再可信。"""
        def loop() -> None:
            while not self._stop.wait(self.ttl_ms / 3000):
                try:
                    if not self.renew():   # 已经不是持有者：报一次就停，不再续
                        logger.error("单实例租约被别的进程接管 name={} holder={}", self.name, self.holder)
                        return
                except Exception:  # noqa: BLE001  数据库抖动：下一轮再续
                    logger.exception("租约续期失败 name={}", self.name)
        self._thread = threading.Thread(target=loop, daemon=True, name="lease")
        self._thread.start()

    def release(self) -> None:
        self._stop.set()
        try:
            self.db.execute(f"DELETE FROM {self.t} WHERE name=%s AND holder=%s", (self.name, self.holder))
        except Exception:  # noqa: BLE001
            logger.exception("释放租约失败 name={}", self.name)


def _pack(v: list[float]) -> str:
    return base64.b64encode(struct.pack(f"<{len(v)}f", *v)).decode()


def _unpack(s: str) -> list[float]:
    raw = base64.b64decode(s)
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


def _norm(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else v


class SqlVectorIndex:
    """VectorIndex 存在数据库里：按 (用户, 记忆类型) 取出候选块，在进程里算余弦相似度。单个用户的记忆不多，暴力就够；
    存的是归一化后的向量，相似度就是点积。装了 numpy 就用它算。"""

    enabled = True

    def __init__(self, db):
        self.db, self.t = db, db.table("vectors")

    @deadlock_retry
    def replace(self, doc: VectorDoc, vectors: list[list[float]]) -> None:
        cols = ("chunk_id, account_domain, user_id, memory_type, memory_id, chunk, level, period, start_ms, end_ms, "
                "label_id, version, vector")
        with self.db.transaction() as tx:
            for i, v in enumerate(vectors):
                tx.execute(f"INSERT INTO {self.t} ({cols}) VALUES ({placeholders(13)}) ON DUPLICATE KEY UPDATE "
                           f"level=VALUES(level), period=VALUES(period), start_ms=VALUES(start_ms), "
                           f"end_ms=VALUES(end_ms), label_id=VALUES(label_id), version=VALUES(version), "
                           f"vector=VALUES(vector)",
                           (f"{doc.memory_id}:{i}", doc.account_domain, doc.user_id, doc.memory_type, doc.memory_id,
                            i, doc.level, doc.period, doc.start_ms, doc.end_ms, doc.label_id, doc.version,
                            _pack(_norm(list(v)))))
            tx.execute(f"DELETE FROM {self.t} WHERE memory_id=%s AND chunk >= %s", (doc.memory_id, len(vectors)))

    def delete(self, account_domain: str, user_id: str, memory_type: str, memory_id: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE memory_id=%s AND account_domain=%s AND user_id=%s",
                        (memory_id, account_domain, user_id))

    def search(self, account_domain: str, user_id: str, memory_type: str, vector: list[float],
               label_ids: list[str], levels: list[str], limit: int, lo_ms: int | None = None,
               hi_ms: int | None = None) -> list[VectorHit]:
        if not label_ids:
            return []
        rows: list[dict[str, Any]] = []
        for part in chunks(list(label_ids)):
            where = f"account_domain=%s AND user_id=%s AND memory_type=%s AND label_id IN ({placeholders(len(part))})"
            params: list[Any] = [account_domain, user_id, memory_type, *part]
            if levels:
                where += f" AND level IN ({placeholders(len(levels))})"
                params += list(levels)
            if lo_ms is not None:
                where += " AND end_ms >= %s"
                params.append(lo_ms)
            if hi_ms is not None:
                where += " AND start_ms < %s"
                params.append(hi_ms)
            rows += self.db.fetch_all(f"SELECT memory_id, chunk, vector FROM {self.t} WHERE {where}", tuple(params))
        if not rows:
            return []
        q = _norm(list(vector))
        scores = _scores(q, [r["vector"] for r in rows])
        hits = [VectorHit(r["memory_id"], s, int(r["chunk"])) for r, s in zip(rows, scores)]
        return sorted(hits, key=lambda h: -h.score)[:limit]

    def delete_user(self, account_domain: str, user_id: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (account_domain, user_id))


def _scores(q: list[float], packed: list[str]) -> list[float]:
    try:
        import numpy as np
    except ImportError:
        return [sum(a * b for a, b in zip(q, _unpack(p))) for p in packed]
    m = np.stack([np.frombuffer(base64.b64decode(p), dtype="<f4") for p in packed])
    return (m @ np.asarray(q, dtype="<f4")).astype(float).tolist()
