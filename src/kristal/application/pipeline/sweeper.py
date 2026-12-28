"""巡检（internals/pipeline.md §3.4）：兜底丢失的信号。状态都在 MySQL 里，信号丢了只是晚一点处理。

按用户分片（domain/sharding.py），每个分片用 Redis 租约（查完不释放、到期让出），多个 worker 实例各自抢不同的分片，
没有任何一个实例要扫全量，也没有主节点。每个分片查三样：
- 卡住的原文（segmenting 为 pending / running 且超过阈值没推进）→ 重投 T1（批量车道），并刷新它们的时间；
- 游标落后于最新 revision 的用户 → 重投 T3；
- 超过阈值还没重建的脏单元 → 重投 T4。
每个分片的一次巡检用一个新的 trace_id，这次补投的任务都沿用它（docs/internals/observability.md §1）。
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from kristal.domain import timeutil
from kristal.domain.memory.lens import ASSESS_CONSUMER
from kristal.domain.models import Lane
from kristal.domain.ports import Locker
from kristal.domain.sharding import SHARDS
from kristal.infrastructure.telemetry import trace
from kristal.infrastructure.telemetry.logs import step


class SweepSource(Protocol):
    """巡检要的跨用户查询（只有共享存储实现：都按 shard 列走索引）。"""

    def stuck_items(self, shard: int, before_ms: int, limit: int) -> list: ...
    def touch_items(self, item_ids: list[str]) -> None: ...
    def lagging_users(self, shard: int, consumer: str, limit: int, closed_before: str | None = None) -> list[tuple[str, str]]: ...
    def stale_dirty(self, shard: int, before_ms: int, limit: int) -> list[tuple[str, str, str, str]]: ...


@dataclass(frozen=True)
class SweepConfig:
    stuck_after_seconds: int = 900      # 【初值】
    dirty_after_seconds: int = 900
    lease_seconds: int = 60
    batch: int = 200
    followup_grace_seconds: int = 600   # 后续任务（归事件）的段闭合后超过“正常延迟 + 这么久”还没被处理才补投【初值】


class Sweeper:
    def __init__(self, rt, source: SweepSource, locker: Locker, config: SweepConfig = SweepConfig()):
        self.rt, self.source, self.locker, self.config = rt, source, locker, config

    def sweep_shard(self, shard: int) -> dict[str, int]:
        lease = self.locker.acquire(f"sweep:{shard}", self.config.lease_seconds)
        if lease is None:
            return {}  # 这个分片本周期已经有实例查过（或正在查）
        with trace.bind(trace_id=trace.new_id(), flow="巡检", user="", task=None):
            return self._sweep(shard, lease)

    def _sweep(self, shard: int, lease) -> dict[str, int]:
        tid = trace.trace_id()
        try:
            now_ms = int(time.time() * 1000)
            stuck = self.source.stuck_items(shard, now_ms - self.config.stuck_after_seconds * 1000, self.config.batch)
            # 分不清“便签丢了”和“便签还在排队”，所以误判的代价要有上界：去重键和写入时的那张相同（在排队的不再补，
            # 失败次数也记在同一个键上），补完刷新时间（过一个周期才会再命中），固定走批量车道（不和新写入抢）
            self.rt.dispatcher.submit_many([self.rt.item_task(i, tid, lane=Lane.BULK) for i in stuck])
            if stuck:
                self.source.touch_items([i.item_id for i in stuck])
            found: dict[str, object] = {"stuck_items": [{"item_id": i.item_id, "user_id": i.user_id,
                                                         "version": i.version, "processing": i.processing,
                                                         "updated_at": i.updated_at} for i in stuck]}
            lagging = 0
            if any(m.uses_lens for m in self.rt.models):
                assess_users = self.source.lagging_users(shard, ASSESS_CONSUMER, self.config.batch)
                for d, u in assess_users:
                    self.rt.submit_assess(d, u, Lane.BULK, tid)
                found["lagging_assess"] = assess_users
                lagging += len(assess_users)
            for mt in self.rt.models.types():
                users = self.source.lagging_users(shard, mt, self.config.batch)
                for d, u in users:
                    self.rt.submit_consume(d, u, Lane.BULK, tid, memory_types=[mt])
                found[f"lagging_{mt}"] = users
                lagging += len(users)
                # 记忆类型的后续任务（归事件）有自己的游标。它本来就是延迟投递的（归事件等 30 分钟，攒段、消化改口），
                # 等待期间游标落后是正常的：只有落后的段闭合超过“延迟 + 宽限”还没被处理，才算任务丢了、补投一张
                for name, delay in self.rt.models.get(mt).followups.items():
                    before = timeutil.iso(datetime.fromtimestamp(now_ms / 1000 - delay - self.config.followup_grace_seconds,
                                                                 timezone.utc))
                    users = self.source.lagging_users(shard, name, self.config.batch, before)
                    for d, u in users:
                        self.rt.submit_followup(name, d, u, Lane.BULK, tid)
                    found[f"lagging_{name}"] = users
                    lagging += len(users)
            dirty = self.source.stale_dirty(shard, now_ms - self.config.dirty_after_seconds * 1000, self.config.batch)
            for d, u, mt, unit in dirty:
                self.rt.submit_build(d, u, mt, unit, Lane.BULK, tid)
            out = {"stuck": len(stuck), "lagging": lagging, "dirty": len(dirty)}
            if any(out.values()):
                step("补投", f"分片 {shard}：卡住的原文 {len(stuck)} 条重投 T1，落后的游标 {lagging} 个重投 T3 / 后续任务，"
                     f"超时的脏单元 {len(dirty)} 个重投 T4（都走批量车道）", shard=shard, counts=out,
                     dirty_units=dirty, **found)
            return out  # 查完不释放租约，等它到期：每个分片全集群一个周期只查一次，实例多了不会重复查
        except Exception:
            lease.release()  # 没查成：立即让出，别的实例可以接着查
            raise

    def sweep_all(self) -> dict[str, int]:
        """一轮：随机顺序走一遍分片（多个实例并行时自然错开）。"""
        total = {"stuck": 0, "lagging": 0, "dirty": 0}
        for shard in random.sample(range(SHARDS), SHARDS):
            for k, v in self.sweep_shard(shard).items():
                total[k] += v
        return total
