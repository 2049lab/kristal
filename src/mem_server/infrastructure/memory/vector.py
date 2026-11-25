"""VectorIndex 的内存实现（单测、本地联调；只能单副本）：余弦相似度暴力检索，语义同 Milvus 实现。"""

from __future__ import annotations

import math
import threading

from mem_server.domain.ports import VectorDoc, VectorHit


def _cos(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


class MemoryVectorIndex:
    enabled = True

    def __init__(self) -> None:
        self._chunks: dict[tuple[str, int], tuple[VectorDoc, list[float]]] = {}
        self._lock = threading.Lock()

    def replace(self, doc: VectorDoc, vectors: list[list[float]]) -> None:
        with self._lock:
            for i, v in enumerate(vectors):
                self._chunks[(doc.memory_id, i)] = (doc, list(v))
            for k in [k for k in self._chunks if k[0] == doc.memory_id and k[1] >= len(vectors)]:
                del self._chunks[k]

    def delete(self, account_domain: str, user_id: str, memory_type: str, memory_id: str) -> None:
        with self._lock:
            for k in [k for k, (d, _) in self._chunks.items() if k[0] == memory_id
                      and (d.account_domain, d.user_id) == (account_domain, user_id)]:
                del self._chunks[k]

    def search(self, account_domain: str, user_id: str, memory_type: str, vector: list[float],
               label_ids: list[str], facets: list[str], limit: int, lo_ms: int | None = None,
               hi_ms: int | None = None) -> list[VectorHit]:
        if not label_ids:
            return []
        labels, fs = set(label_ids), set(facets)
        with self._lock:
            hits = [VectorHit(d.memory_id, _cos(vector, v), i) for (_, i), (d, v) in self._chunks.items()
                    if (d.account_domain, d.user_id, d.memory_type) == (account_domain, user_id, memory_type)
                    and d.label_id in labels and (not fs or d.facet in fs)
                    and (lo_ms is None or d.end_ms >= lo_ms) and (hi_ms is None or d.start_ms < hi_ms)]
        return sorted(hits, key=lambda h: -h.score)[:limit]

    def delete_user(self, account_domain: str, user_id: str) -> None:
        with self._lock:
            for k in [k for k, (d, _) in self._chunks.items() if (d.account_domain, d.user_id) == (account_domain, user_id)]:
                del self._chunks[k]

    def count(self, memory_id: str) -> int:
        """单测用：这条记忆现在有几块。"""
        with self._lock:
            return sum(1 for k in self._chunks if k[0] == memory_id)
