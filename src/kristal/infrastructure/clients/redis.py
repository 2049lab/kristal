"""Redis 连接层：按地址直连（`redis://`、`rediss://`；集群用 `cluster=True`）。

- 懒加载：构造不触网，第一次用 client 才建连接池。
- key 一律经 key() 构造：{前缀}:{各段}，如 kristal:ticket:tk_1。前缀可配（KRISTAL_REDIS_PREFIX），
  多个部署共用一个 Redis 时靠它隔离。共享实例里所有 key 必须带 TTL，不留常驻键。
"""

from __future__ import annotations

import os
import threading
import weakref

from loguru import logger


def _escape(part: str) -> str:
    """段内转义（先 % 后 :）：段内容来自调用方（user_id 等），不转义时 ("a:b","c") 和 ("a","b:c") 会拼出同一个键。"""
    return part.replace("%", "%25").replace(":", "%3A")


def make_key(prefix: str, *parts: str) -> str:
    if not parts:
        raise ValueError("key 至少要有一段")
    return f"{prefix}:" + ":".join(_escape(str(p)) for p in parts)


class Redis:
    def __init__(self, *, url: str, prefix: str = "kristal", cluster: bool = False, max_connections: int = 128):
        self.url, self.prefix, self.cluster, self.max_connections = url, prefix, cluster, max_connections
        self._client = None
        self._lock = threading.Lock()
        ref = weakref.ref(self)
        os.register_at_fork(after_in_child=lambda: (m := ref()) is not None and m._reset_after_fork())

    def _reset_after_fork(self) -> None:
        """fork 出的子进程不复用父进程的连接池（socket 共用），首次访问时重建。"""
        self._client = None
        self._lock = threading.Lock()

    def key(self, *parts: str) -> str:
        return make_key(self.prefix, *parts)

    @property
    def client(self):
        """redis 客户端单例：进程内共享一个连接池。"""
        if self._client is None:
            with self._lock:
                if self._client is None:
                    import redis as _redis
                    if self.cluster:
                        from redis.cluster import RedisCluster
                        self._client = RedisCluster.from_url(self.url, max_connections=self.max_connections)
                    else:
                        pool = _redis.BlockingConnectionPool.from_url(
                            self.url, max_connections=self.max_connections, timeout=10)
                        self._client = _redis.Redis(connection_pool=pool)
                    logger.info("Redis 连接池已创建 cluster={} prefix={} max_connections={}",
                                self.cluster, self.prefix, self.max_connections)
        return self._client

    def ping(self) -> None:
        if not self.client.ping():
            raise RuntimeError("Redis PING 未返回 PONG")

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
