"""Milvus 连接层：只负责建连和集合命名，集合的字段、索引等用到时按需创建。

- 懒加载：构造不触网，第一次用 client 才建连（pymilvus 也在那时才 import）。
- 集合名一律经 collection() 拼前缀（mem_），和同集群其他业务隔离。
- 用户隔离：之后建集合时以 user 维度做 partition key，检索条件由封装层统一拼上，调用方拿不到裸表达式（参照 personos）。
"""

from __future__ import annotations

import re
import threading

from loguru import logger

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class Milvus:
    def __init__(self, *, uri: str, user: str = "", password: str = "", collection_prefix: str = "kristal_",
                 timeout: float = 5.0):
        self.uri = uri
        self.collection_prefix = collection_prefix
        self._auth = (user, password)
        self._timeout = timeout
        self._client = None
        self._lock = threading.Lock()

    def collection(self, name: str) -> str:
        """业务集合名 → 真实集合名，如 collection("memories") == "mem_memories"。"""
        if not _NAME.match(name):
            raise ValueError(f"集合名只能是小写字母、数字、下划线：{name!r}")
        return f"{self.collection_prefix}{name}"

    @property
    def client(self):
        if self._client is None:
            with self._lock:
                if self._client is None:
                    from pymilvus import MilvusClient
                    user, password = self._auth
                    self._client = MilvusClient(uri=self.uri, user=user, password=password, timeout=self._timeout)
                    logger.info("Milvus 连接已建立 uri={}", self.uri)
        return self._client

    def ping(self) -> list[str]:
        """连通性检查，顺带返回本服务前缀下已有的集合。"""
        return [c for c in self.client.list_collections() if c.startswith(self.collection_prefix)]

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
