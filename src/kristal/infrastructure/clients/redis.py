"""Redis 连接层：公司 corvus 集群，经 redinfra（python-infra-framework）服务发现接入。

- 懒加载：构造不触网，第一次用 client 才建连接池（EDS 发现 corvus-<集群名>）。
- 服务身份：redinfra 读平台注入的 XHS_ENV / XHS_SERVICE / XHS_REGION / XHS_ZONE / EDS_HTTP_HOST，
  用的是本服务自己的身份，不是 personos 的。
- key 一律经 key() 构造：{环境}:mem:{各段}，如 sit:mem:ticket:tk_1。环境取 XHS_ENV，本地没设时是 local，
  天然和线上的键隔离。共享集群里所有 key 必须带 TTL，不留常驻键。
- redis-py 必须是 6.x：redinfra 0.1.19 和 8.x 握手不兼容。
- redinfra 在 import 时会 logger.remove() 掉进程里全部 loguru sink、换上它自己的 stdout sink，
  所以建池后调用 on_first_connect 让启动层把文件日志补回来。
"""

from __future__ import annotations

import os
import threading
import weakref
from typing import Callable

from loguru import logger

APP_SEGMENT = "mem"


def _escape(part: str) -> str:
    """段内转义（先 % 后 :）：段内容来自调用方（user_id 等），不转义时 ("a:b","c") 和 ("a","b:c") 会拼出同一个键。"""
    return part.replace("%", "%25").replace(":", "%3A")


def make_key(env: str, *parts: str) -> str:
    if not parts:
        raise ValueError("key 至少要有一段")
    return f"{env}:{APP_SEGMENT}:" + ":".join(_escape(str(p)) for p in parts)


class Redis:
    def __init__(self, *, cluster: str, on_first_connect: Callable[[], None] | None = None):
        self.cluster = cluster
        self._on_first_connect = on_first_connect
        self._client = None
        self._lock = threading.Lock()
        ref = weakref.ref(self)
        os.register_at_fork(after_in_child=lambda: (m := ref()) is not None and m._reset_after_fork())

    def _reset_after_fork(self) -> None:
        """fork 出的子进程不复用父进程的连接池（socket 共用、redinfra 的服务发现线程在子进程里不存在），首次访问时重建。"""
        self._client = None
        self._lock = threading.Lock()

    @property
    def env(self) -> str:
        return os.environ.get("XHS_ENV") or "local"

    def key(self, *parts: str) -> str:
        return make_key(self.env, *parts)

    @property
    def client(self):
        """redis.Redis 客户端单例（进程内共享一个连接池，redinfra 后台线程自动刷新实例列表）。"""
        if self._client is None:
            with self._lock:
                if self._client is None:
                    import redis as _redis
                    from redinfra.redis.pool import DiscoveryBlockingConnectionPool
                    if self._on_first_connect:
                        self._on_first_connect()
                    self._client = _redis.Redis(
                        connection_pool=DiscoveryBlockingConnectionPool(cluster_name=self.cluster))
                    logger.info("Redis 连接池已创建 cluster={} env={} service={}", self.cluster, self.env,
                                os.environ.get("XHS_SERVICE", "-"))
        return self._client

    def ping(self) -> None:
        if not self.client.ping():
            raise RuntimeError("Redis PING 未返回 PONG")

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
