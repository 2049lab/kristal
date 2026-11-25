"""检索用的模型：向量（`/v1/embeddings`）和精排（`/v1/rerank`），docs/internals/llm.md §5。

配置在模型配置的 `embedding`、`rerank` 两段（kristal.toml 的 [embedding]、[rerank]）：连接（地址、密钥引用的环境变量名、认证方式）、
模型名、维度 / instruct、超时、重试、并发。`provider: mock` 用进程内的确定性实现（单测、本地联调）。
日志记完整的输入文本（向量化的每段、精排的问题和候选）、状态码、耗时和结果（精排的分数；向量只记条数和维度），
同时上报 langfuse（docs/internals/observability.md）。
"""

from __future__ import annotations

import hashlib
import math
import random
import threading
import time
from typing import Any, Callable

import httpx
from kristal.domain.ports import GenerationError, RateLimited
from kristal.infrastructure.telemetry import langfuse
from kristal.infrastructure.telemetry.logs import step

from .openai_compat import Endpoint, Rejected, auth_headers, header_pairs

_KEYS = {"provider", "base_url", "api_key_env", "auth_header", "extra_headers", "model", "timeout_seconds",
         "query_timeout_seconds", "max_retries", "concurrency", "dimensions", "query_instruct", "instruct", "format"}
_ENDPOINT_KEYS = ("base_url", "auth_header", "timeout_seconds", "max_retries", "concurrency")
RERANK_FORMATS = ("strings", "objects")


class RetrievalConfigError(ValueError):
    """检索模型配置不合法：启动即失败。"""


class _Http:
    """一个 HTTP 接口：超时、退避重试（5xx、网络错误、429）、每进程并发上限。"""

    def __init__(self, ep: Endpoint, path: str, client: httpx.Client | None = None):
        self.ep, self.url = ep, ep.base_url.rstrip("/") + path
        self._client = client or httpx.Client(timeout=httpx.Timeout(ep.timeout_seconds, connect=5), trust_env=False)
        self._slots = threading.BoundedSemaphore(max(1, ep.concurrency))

    def post(self, body: dict[str, Any], *, what: str, size: int, timeout: float | None = None,
             max_retries: int | None = None) -> dict[str, Any]:
        retries = self.ep.max_retries if max_retries is None else max_retries
        last: Exception | None = None
        step(what, f"调用 {what}（{body.get('model')}），{size} 条", url=self.url, request=body,
             timeout_seconds=timeout or self.ep.timeout_seconds, max_retries=retries)
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            status: Any = "-"
            text_body = ""
            try:
                with self._slots:
                    resp = self._client.post(self.url, headers=auth_headers(self.ep), json=body,
                                             **({"timeout": timeout} if timeout else {}))
                status = resp.status_code
                if resp.status_code >= 400:
                    text_body = resp.text
                if resp.status_code == 429:
                    raise RateLimited(f"{what} 限速")
                if resp.status_code >= 500:
                    raise GenerationError(f"{what} 服务 {resp.status_code}")
                if resp.status_code >= 400:
                    step(what, f"被服务拒绝（{resp.status_code}），配置或请求有误，不重试", _level="ERROR", status=status,
                         attempt=attempt, response=text_body)
                    raise Rejected(f"{what} 拒绝请求 {resp.status_code}")
                data = resp.json()
                step(what, f"返回：{status}，{(time.perf_counter() - t0) * 1000:.0f}ms，第 {attempt + 1} 次", status=status,
                     attempt=attempt, cost_ms=round((time.perf_counter() - t0) * 1000), response=_summary(data))
                return data
            except Rejected:
                raise
            except (httpx.TimeoutException, httpx.TransportError, GenerationError, KeyError, ValueError) as e:
                last = e
                step(what, f"第 {attempt + 1} 次失败（{type(e).__name__}）" + ("，退避后重试" if attempt < retries else "，不再重试"),
                     _level="WARNING", status=status, attempt=attempt, error=f"{type(e).__name__}: {e}",
                     response=text_body or None)
                if attempt < retries:
                    time.sleep(min(5.0, 0.5 * (2 ** attempt) + random.random() * 0.2))
        if isinstance(last, RateLimited):
            raise last
        raise GenerationError(f"{what} 调用失败：{type(last).__name__}")


def _summary(data: dict[str, Any]) -> dict[str, Any]:
    """响应原样记，只有向量换成条数和维度（几千个浮点数对排查没有用）。"""
    if isinstance(data.get("data"), list):
        rows = data["data"]
        return {**{k: v for k, v in data.items() if k != "data"},
                "data": {"n": len(rows), "dims": sorted({len(r.get("embedding") or []) for r in rows})}}
    return data


class OpenAIEmbedder:
    """OpenAI 兼容的 `/v1/embeddings`：批量、按 dimensions 截维（支持的模型如 text-embedding-3、qwen3-embedding）；
    配了 query_instruct 时问题按 Qwen3-Embedding 推荐的 instruct 写法（问题带任务说明，文档不带）。"""

    BATCH = 16  # 一次请求最多几段【初值】

    def __init__(self, ep: Endpoint, model: str, dim: int, query_instruct: str = "", query_timeout: float = 2.0,
                 client: httpx.Client | None = None):
        self.http, self.model, self.dim = _Http(ep, "/embeddings", client), model, dim
        self.query_instruct, self.query_timeout = query_instruct, query_timeout

    def embed(self, texts: list[str], *, query: bool = False, instruct: str = "") -> list[list[float]]:
        task = instruct or self.query_instruct
        if query and task:  # Qwen3-Embedding 的非对称检索写法：问题带任务说明，文档不带
            texts = [f"Instruct: {task}\nQuery: {t}" for t in texts]
        out: list[list[float]] = []
        with langfuse.observe("embedding.query" if query else "embedding.document", as_type="embedding", model=self.model,
                              input=texts,
                              metadata={"query": query, "dimensions": self.dim}) as obs:
            for i in range(0, len(texts), self.BATCH):
                part = texts[i:i + self.BATCH]
                data = self.http.post({"model": self.model, "input": part, "encoding_format": "float",
                                       "dimensions": self.dim}, what="向量化", size=len(part),
                                      timeout=self.query_timeout if query else None, max_retries=0 if query else None)
                rows = sorted(data["data"], key=lambda r: r.get("index", 0))
                if len(rows) != len(part) or any(len(r["embedding"]) != self.dim for r in rows):
                    raise GenerationError("embedding 返回的条数或维度不对")
                out += [r["embedding"] for r in rows]
            obs.update(output={"n": len(out), "dimensions": self.dim})
        return out


class HttpReranker:
    """`/v1/rerank`（Jina、Cohere、SiliconFlow、Qwen 等通用的写法）：返回每个文档的 relevance_score（0–1），顺序同输入。
    format：strings（文档是字符串数组，多数服务商）/ objects（文档是 {id, text}，带 return_documents，Qwen 网关的写法）。"""

    def __init__(self, ep: Endpoint, model: str, instruct: str = "", client: httpx.Client | None = None,
                 format: str = "strings"):
        self.http, self.model, self.instruct, self.format = _Http(ep, "/rerank", client), model, instruct, format

    def score(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        body: dict[str, Any] = {"model": self.model, "query": query, "top_n": len(documents)}
        if self.format == "objects":
            body.update(return_documents=False, documents=[{"id": str(i), "text": d} for i, d in enumerate(documents)])
        else:
            body["documents"] = list(documents)
        if self.instruct:
            body["instruct"] = self.instruct
        with langfuse.observe("rerank", as_type="span", model=self.model,
                              input={"query": query, "documents": documents}) as obs:
            data = self.http.post(body, what="精排", size=len(documents))
            scores = [0.0] * len(documents)
            for r in data["results"]:
                scores[int(r["index"])] = max(0.0, min(1.0, float(r["relevance_score"])))
            obs.update(output=scores)
        return scores


# ---------------- mock：确定性，同样的字词相似 ----------------

def _grams(text: str) -> list[str]:
    s = "".join(ch for ch in text.lower() if not ch.isspace())
    return [s[i:i + 2] for i in range(max(0, len(s) - 1))] or ([s] if s else [])


class MockEmbedder:
    """按字的二元组哈希成向量：共享的字词越多越相似，单测里语义检索可以真的命中。"""

    def __init__(self, dim: int = 64):
        self.dim = dim

    def embed(self, texts: list[str], *, query: bool = False, instruct: str = "") -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for g in _grams(t):
                v[int(hashlib.md5(g.encode()).hexdigest(), 16) % self.dim] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


class MockReranker:
    """问题的二元组在文档里出现的比例。"""

    def score(self, query: str, documents: list[str]) -> list[float]:
        q = set(_grams(query))
        return [round(len(q & set(_grams(d))) / len(q), 4) if q else 0.0 for d in documents]


# ---------------- 配置 ----------------

def _endpoint(cfg: dict[str, Any], where: str, secret: Callable[[str], str | None], timeout: float) -> Endpoint:
    if not cfg.get("base_url") or not cfg.get("api_key_env") or not cfg.get("model"):
        raise RetrievalConfigError(f"{where} 需要 base_url、api_key_env、model")
    key = secret(cfg["api_key_env"])
    if not key:
        raise RetrievalConfigError(f"{where} 的密钥环境变量 {cfg['api_key_env']} 为空")
    try:
        headers = header_pairs(cfg.get("extra_headers"), where)
    except ValueError as e:
        raise RetrievalConfigError(str(e)) from None
    return Endpoint(**{k: cfg[k] for k in _ENDPOINT_KEYS if k in cfg},
                    **({} if "timeout_seconds" in cfg else {"timeout_seconds": timeout}), api_key=key,
                    extra_headers=headers)


def _section(raw: dict[str, Any], name: str) -> dict[str, Any] | None:
    cfg = raw.get(name)
    if cfg is None:
        return None
    if not isinstance(cfg, dict):
        raise RetrievalConfigError(f"{name} 必须是对象（TOML 的表 / JSON 对象）")
    unknown = set(cfg) - _KEYS
    if unknown:
        raise RetrievalConfigError(f"{name} 有不认识的字段：{sorted(unknown)}，可用 {sorted(_KEYS)}")
    return cfg


def build_embedder(raw: dict[str, Any], secret: Callable[[str], str | None]):
    cfg = _section(raw, "embedding")
    if cfg is None:
        return None
    if cfg.get("provider") == "mock":
        return MockEmbedder(int(cfg.get("dimensions", 64)))
    dim = cfg.get("dimensions")
    if not isinstance(dim, int) or dim <= 0:
        raise RetrievalConfigError("embedding.dimensions 必须是正整数（集合按它建，改了要重建索引）")
    return OpenAIEmbedder(_endpoint(cfg, "embedding", secret, 10), cfg["model"], dim, cfg.get("query_instruct", ""),
                        float(cfg.get("query_timeout_seconds", 2)))


def build_reranker(raw: dict[str, Any], secret: Callable[[str], str | None]):
    cfg = _section(raw, "rerank")
    if cfg is None:
        return None
    if cfg.get("provider") == "mock":
        return MockReranker()
    fmt = cfg.get("format", "strings")
    if fmt not in RERANK_FORMATS:
        raise RetrievalConfigError(f"rerank.format 只能是 {RERANK_FORMATS}：{fmt!r}")
    return HttpReranker(_endpoint(cfg, "rerank", secret, 2), cfg["model"], cfg.get("instruct", ""), format=fmt)
