"""读取时用的模型和向量索引（proposal 2026-11-12 §6）：规划用的生成模型、向量模型、向量索引、精排模型。

都可以没有（没配置）：没有就退回更简单的做法（不规划、不走语义路、不精排）。每一步都带超时，超时在调用线程里放弃等待，
后台那次调用由客户端自己的超时结束；所以客户端的超时也按读路径配（阶段的 timeout_seconds、rerank 的超时）。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from kristal.domain.ports import Embedder, Generator, NoVectorIndex, Reranker, VectorIndex
from kristal.infrastructure.telemetry import trace as tracing
from kristal.infrastructure.telemetry.logs import step

T = TypeVar("T")
# 每进程一个池：等模型、等向量库都是网络等待，不占 CPU；大小按“每实例同时在途的读取 × 每次读取的调用数”估【初值】
_CALLS = ThreadPoolExecutor(max_workers=32, thread_name_prefix="read-call")


@dataclass
class Retrieval:
    generator: Generator | None = None
    embedder: Embedder | None = None
    vectors: VectorIndex = field(default_factory=NoVectorIndex)
    reranker: Reranker | None = None
    plan_timeout: float = 6.0     # 规划最容易慢（deepseek-flash 平时 0.5–4.8 秒，慢时十几秒）；要低于网关的 10 秒，退回后整个请求仍能返回【初值】
    embed_timeout: float = 2.0    # 问题向量化 + 检索【初值】
    rerank_timeout: float = 2.0   # 【初值】

    @property
    def semantic_ready(self) -> bool:
        return self.embedder is not None and self.vectors.enabled


def within(what: str, timeout: float, fn: Callable[[], T], trace: str = "-") -> tuple[T | None, float]:
    """在超时内跑完 fn：返回 (结果, 耗时毫秒)；超时或出错返回 (None, 耗时)，只记日志，不抛出。
    fn 在线程池里跑：带上提交方的链路 ID（telemetry.trace.carry）。"""
    t0 = time.perf_counter()
    fut = _CALLS.submit(tracing.carry(fn))
    try:
        out = fut.result(timeout=timeout)
        return out, (time.perf_counter() - t0) * 1000
    except FutureTimeout:
        step(what, f"超过 {timeout:.1f} 秒没返回，放弃等待、退回更简单的做法", _level="WARNING", timeout_seconds=timeout)
    except Exception as e:  # noqa: BLE001  读路径上任何一步失败都降级，不让整个读取失败
        step(what, "失败，退回更简单的做法", _level="WARNING", _exc=True, error=f"{type(e).__name__}: {e}")
    return None, (time.perf_counter() - t0) * 1000


def parallel_within(what: str, timeout: float, fns: list[Callable[[], T]]) -> list[T | None]:
    """几个调用并行跑（带链路 ID），整体等到 timeout；超时或出错的那个返回 None，只记日志，不抛出。"""
    t0 = time.perf_counter()
    futs = [_CALLS.submit(tracing.carry(f)) for f in fns]
    out: list[T | None] = []
    for i, fut in enumerate(futs):
        try:
            out.append(fut.result(timeout=max(0.0, timeout - (time.perf_counter() - t0))))
        except FutureTimeout:
            step(what, f"第 {i + 1}/{len(futs)} 个超过 {timeout:.1f} 秒没返回，跳过", _level="WARNING", timeout_seconds=timeout)
            out.append(None)
        except Exception as e:  # noqa: BLE001  读路径上一个失败不让整个读取失败
            step(what, f"第 {i + 1}/{len(futs)} 个失败，跳过", _level="WARNING", _exc=True, error=f"{type(e).__name__}: {e}")
            out.append(None)
    return out


def parallel(fns: list[Callable[[], Any]]) -> list[Any]:
    """几种记忆类型并行召回（各自内部的模型调用自带超时）。用单独的池，避免和 within 的池互相等待。"""
    if len(fns) <= 1:
        return [f() for f in fns]
    return list(_TYPES.map(lambda f: f(), [tracing.carry(f) for f in fns]))


_TYPES = ThreadPoolExecutor(max_workers=16, thread_name_prefix="read-type")
