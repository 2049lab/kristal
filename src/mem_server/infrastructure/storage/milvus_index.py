"""VectorIndex 的 Milvus 实现（proposal 2026-11-12 §6.4）：每种记忆类型一个集合，一条记忆切成几块，不存正文。

- 集合名经 `Milvus.collection(memory_type)` 加前缀（mem_life_timeline）；第一次用到时建集合和索引（HNSW + COSINE），
  按哈希(账号域, 用户) 做 partition key：同一用户的块在同一个分区，检索只扫这个分区。
- 过滤表达式只在这里拼：user_key、账号域、用户、层级、配料表、时间；值都是服务生成的 ID / 枚举，仍按 JSON 转义。
- replace：先 upsert 新的块（主键 memory_id#序号，固定），再删序号 ≥ 新块数的旧块；中途失败重试即可（结果相同）。
"""

from __future__ import annotations

import hashlib
import json
import threading

from loguru import logger

from mem_server.domain.ports import VectorDoc, VectorHit
from mem_server.infrastructure.clients.milvus import Milvus

_STR = {"chunk_id": 64, "user_key": 40, "account_domain": 64, "user_id": 128, "memory_id": 40, "facet": 32,
        "period": 16, "label_id": 40}
HNSW = {"M": 16, "efConstruction": 200}   # 【初值】
SEARCH_EF = 64                            # 【初值】


def user_key(account_domain: str, user_id: str) -> str:
    return hashlib.sha1(f"{account_domain}\n{user_id}".encode()).hexdigest()


def _q(v: str) -> str:
    return json.dumps(v, ensure_ascii=False)


def _in(field: str, values: list[str]) -> str:
    return f"{field} in [{', '.join(_q(v) for v in values)}]"


class MilvusVectorIndex:
    enabled = True

    def __init__(self, milvus: Milvus, dim: int, num_partitions: int = 64, namespace: str = ""):
        """namespace：集合名后缀。mock 的向量（维度不同、没有语义）不能和真实向量混在一个集合里，单独放一组。"""
        self.milvus, self.dim, self.num_partitions, self.namespace = milvus, dim, num_partitions, namespace
        self._ready: set[str] = set()
        self._lock = threading.Lock()

    def _collection(self, memory_type: str) -> str:
        name = self.milvus.collection(memory_type + self.namespace)
        if name in self._ready:
            return name
        with self._lock:
            if name in self._ready:
                return name
            from pymilvus import DataType, MilvusClient
            c = self.milvus.client
            if not c.has_collection(name):
                schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
                for f, n in _STR.items():
                    schema.add_field(f, DataType.VARCHAR, max_length=n, is_primary=f == "chunk_id",
                                     is_partition_key=f == "user_key")
                schema.add_field("chunk", DataType.INT32)
                schema.add_field("start_ms", DataType.INT64)
                schema.add_field("end_ms", DataType.INT64)
                schema.add_field("version", DataType.INT32)
                schema.add_field("vector", DataType.FLOAT_VECTOR, dim=self.dim)
                idx = c.prepare_index_params()
                idx.add_index(field_name="vector", index_type="HNSW", metric_type="COSINE", params=HNSW)
                c.create_collection(name, schema=schema, index_params=idx, num_partitions=self.num_partitions)
                logger.info("Milvus 集合已创建 collection={} dim={}", name, self.dim)
            else:
                have = next((f.get("params", {}).get("dim") for f in c.describe_collection(name).get("fields", [])
                             if f.get("name") == "vector"), None)
                if have is not None and int(have) != self.dim:
                    # 维度对不上，写进去一定失败：直接说清楚，不让任务一遍遍重试（换了向量模型要换集合或重建索引）
                    raise RuntimeError(f"Milvus 集合 {name} 的向量是 {have} 维，当前向量模型是 {self.dim} 维")
                c.load_collection(name)
            self._ready.add(name)
            return name

    def _user(self, account_domain: str, user_id: str) -> str:
        return (f"user_key == {_q(user_key(account_domain, user_id))} and account_domain == {_q(account_domain)} "
                f"and user_id == {_q(user_id)}")

    def replace(self, doc: VectorDoc, vectors: list[list[float]]) -> None:
        name = self._collection(doc.memory_type)
        uk = user_key(doc.account_domain, doc.user_id)
        rows = [{"chunk_id": f"{doc.memory_id}#{i}", "user_key": uk, "account_domain": doc.account_domain,
                 "user_id": doc.user_id, "memory_id": doc.memory_id, "facet": doc.facet, "period": doc.period,
                 "label_id": doc.label_id, "chunk": i, "start_ms": doc.start_ms, "end_ms": doc.end_ms,
                 "version": doc.version, "vector": v} for i, v in enumerate(vectors)]
        if rows:
            self.milvus.client.upsert(name, data=rows)
        self.milvus.client.delete(name, filter=f"{self._user(doc.account_domain, doc.user_id)} and "
                                               f"memory_id == {_q(doc.memory_id)} and chunk >= {len(vectors)}")

    def delete(self, account_domain: str, user_id: str, memory_type: str, memory_id: str) -> None:
        self.milvus.client.delete(self._collection(memory_type),
                                  filter=f"{self._user(account_domain, user_id)} and memory_id == {_q(memory_id)}")

    def search(self, account_domain: str, user_id: str, memory_type: str, vector: list[float],
               label_ids: list[str], facets: list[str], limit: int, lo_ms: int | None = None,
               hi_ms: int | None = None) -> list[VectorHit]:
        if not label_ids:
            return []
        expr = f"{self._user(account_domain, user_id)} and {_in('label_id', label_ids)}"
        if facets:
            expr += f" and {_in('facet', list(facets))}"
        if lo_ms is not None:
            expr += f" and end_ms >= {int(lo_ms)}"
        if hi_ms is not None:
            expr += f" and start_ms < {int(hi_ms)}"
        res = self.milvus.client.search(self._collection(memory_type), data=[vector], filter=expr, limit=limit,
                                        output_fields=["memory_id", "chunk"],
                                        search_params={"metric_type": "COSINE", "params": {"ef": max(SEARCH_EF, limit)}})
        return [VectorHit(h["entity"]["memory_id"], float(h["distance"]), int(h["entity"]["chunk"])) for h in res[0]]

    def delete_user(self, account_domain: str, user_id: str) -> None:
        c = self.milvus.client
        for name in c.list_collections():
            if name.startswith(self.milvus.collection_prefix):
                try:
                    c.delete(name, filter=self._user(account_domain, user_id))
                except Exception:  # noqa: BLE001  不是本服务这种结构的集合（没有这些字段）
                    logger.warning("注销时跳过集合 collection={}", name)
