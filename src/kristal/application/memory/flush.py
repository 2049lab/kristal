"""记忆强制追平刷新服务与协调任务（POST /v1/memories:flush、GET /v1/memories/flushes/{flush_id}）。

行为保证：
1. 若当前用户的素材线已全部闭合、指定 memory_types 及其上游消费者的游标均已追平 latest_revision、且无待重建脏单元，
   直接同步返回 status="done", already_up_to_date=True（0 次队列投递、0 次大模型调用）；
2. 若存在未闭合尾部或滞后进度，投递用户级串行任务 `memory.flush`（共用各处理器的分布式对象锁，与队列中残留延迟任务天然互斥幂等）：
   Step 1（segmenting）：推进未入素材线的原文，并强制闭合所有 open Observation 的尾部缓冲生成 Segment；
   Step 2（extracting）：推进指定记忆类型的 T3 消费游标及前置提取/归档游标（social_graph.extract / life_timeline.assign）；
   Step 3（building & indexing）：自底向上消费指定记忆类型的全部脏单元（event -> day -> month -> year / person），并同步完成向量索引更新；
   （用户本人心理画像 person.profile 保持原有的 10 分钟延迟后台异步更新，不阻塞记忆追平。）
3. 同一用户对同一组 memory_types 若已有运行中的刷新单，幂等复用返回该单，防止连点重复刷模型。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from kristal.api.common import Caller
from kristal.api.memory.flush import MemoryFlushRequest
from kristal.domain import timeutil
from kristal.domain.errors import conflict, invalid_request, not_found
from kristal.domain.memory.lens import ASSESS_CONSUMER
from kristal.domain.models import Lane, Pool, Stage, StageStatus
from kristal.domain.ports import RateLimited, Task
from kristal.infrastructure.telemetry import trace as tracing
from kristal.infrastructure.telemetry.logs import step

from ..pipeline.media_prep import parallel_map
from ..pipeline.tasks import LockBusy, TaskHandler, TaskName
from ..support import AppContext, audit, now_iso, require_scope, require_user
from .assess import align_legacy_assess_cursor

ACTIVE_STALE_SECONDS = 1800  # 运行中刷新单超过 30 分钟视为过期，允许重新发起【初值】
SYNC_LOCK_WAIT_SECONDS = 660.0  # 真实强模型单单元生成（style + write + revise 含重试）可达 1~3 分钟，锁等待需覆盖单次模型超时窗口


def _active_ptr_id(domain: str, user: str, mts: list[str]) -> str:
    raw = "\x1f".join([domain, user, *sorted(mts)]).encode()
    return "flp_" + hashlib.sha1(raw).hexdigest()[:32]


def _unit_priority(unit: str) -> tuple[int, str]:
    if unit.startswith("event:"):
        return (0, unit)
    if unit.startswith("day:"):
        return (1, unit)
    if unit.startswith("month:"):
        return (2, unit)
    if unit.startswith("year:"):
        return (3, unit)
    if unit.startswith("story:"):
        return (4, unit)
    return (1, unit)


def _public(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k != "deletion_id" and not k.startswith("_")}


class MemoryFlushAppService:
    def __init__(self, ctx: AppContext, models: Any):
        self.ctx = ctx
        self.models = models

    def _resolve_types(self, requested: list[str] | None) -> list[str]:
        enabled = list(self.models.types())
        if not requested:
            return enabled
        out = list(dict.fromkeys(requested))
        bad = [m for m in out if m not in enabled]
        if bad:
            raise invalid_request(
                f"未知或未启用的 memory_types：{bad}；当前可用：{enabled}",
                invalid=bad,
                available=enabled,
            )
        return out

    def _needs_flush(self, rt: Any, domain: str, user: str, mts: list[str]) -> tuple[bool, int]:
        latest_rev = rt.segments.latest_revision(domain, user)
        if rt.observations.open_of_user(domain, user) or self.ctx.items.unsettled_of_user(domain, user):
            return True, latest_rev
        for mt in mts:
            model = rt.models.get(mt)
            if model is None:
                continue
            if model.uses_lens and align_legacy_assess_cursor(rt, domain, user) < latest_rev:
                return True, latest_rev
            if rt.cursors.get(domain, user, mt) < latest_rev:
                return True, latest_rev
            for fname in getattr(model, "followups", {}) or {}:
                if rt.cursors.get(domain, user, fname) < latest_rev:
                    return True, latest_rev
            for wname in getattr(model, "wait_for_consumers", ()) or ():
                owner = wname.split(".", 1)[0]
                if "." in wname and rt.models.get(owner) is None:
                    continue
                if wname in rt.dispatcher.handlers and rt.cursors.get(domain, user, wname) < latest_rev:
                    return True, latest_rev
            if rt.dirty.of_user(domain, user, mt):
                return True, latest_rev
        return False, latest_rev

    def flush(self, caller: Caller, req: MemoryFlushRequest) -> dict:
        require_scope(caller, "items:write", "memories:read")
        domain, user = require_user(caller)
        rt = self.ctx.pipeline
        if rt is None:
            raise conflict("当前服务未开启记忆生产流水线（pipeline=off），无法执行强制刷新")
        mts = self._resolve_types(req.memory_types)

        # 1. 若同用户同范围已有运行中且未过期的刷新单，幂等复用
        ptr_id = _active_ptr_id(domain, user, mts)
        ptr = self.ctx.deletions.get(ptr_id)
        if ptr and ptr.get("_kind") == "flush_ptr" and ptr.get("flush_id"):
            cur = self.ctx.deletions.get(ptr["flush_id"])
            if cur and cur.get("_kind") == "flush" and cur.get("status") == "running":
                age = time.time() - float(cur.get("_created_ts", 0))
                if age < ACTIVE_STALE_SECONDS:
                    audit(self.ctx, caller, "memories.flush", "allow", [cur["flush_id"]])
                    return _public(cur)

        need, latest_rev = self._needs_flush(rt, domain, user, mts)
        ts = now_iso()
        fid = self.ctx.ids.next("fls")
        base_progress = {
            "target_revision": latest_rev,
            "closed_segments": 0,
            "built_units": {mt: [] for mt in mts},
        }
        if not need:
            done_rec = {
                "deletion_id": fid,
                "_kind": "flush",
                "_domain": domain,
                "_user": user,
                "_app_id": caller.app_id,
                "_created_ts": time.time(),
                "flush_id": fid,
                "status": "done",
                "already_up_to_date": True,
                "memory_types": mts,
                "stage": "done",
                "progress": base_progress,
                "error": None,
                "created_at": ts,
                "updated_at": ts,
            }
            self.ctx.deletions.save(done_rec)
            step("强制刷新记忆", f"记忆已是最新进度（revision={latest_rev}），无需重复生产",
                 flush_id=fid, memory_types=mts, latest_revision=latest_rev)
            audit(self.ctx, caller, "memories.flush", "allow", [fid])
            return _public(done_rec)

        rec = {
            "deletion_id": fid,
            "_kind": "flush",
            "_domain": domain,
            "_user": user,
            "_app_id": caller.app_id,
            "_created_ts": time.time(),
            "flush_id": fid,
            "status": "running",
            "already_up_to_date": False,
            "memory_types": mts,
            "stage": "queued",
            "progress": base_progress,
            "error": None,
            "created_at": ts,
            "updated_at": ts,
        }
        self.ctx.deletions.save(rec)
        self.ctx.deletions.save({"deletion_id": ptr_id, "_kind": "flush_ptr", "flush_id": fid})
        tid = tracing.trace_id()
        rt.dispatcher.submit(Task(
            TaskName.FLUSH,
            {"account_domain": domain, "user_id": user, "flush_id": fid, "memory_types": mts},
            f"flush:{domain}:{user}:{fid}",
            lane=Lane.RT,
            trace=tid,
        ))
        audit(self.ctx, caller, "memories.flush", "allow", [fid])
        return _public(rec)

    def get_flush(self, caller: Caller, flush_id: str) -> dict:
        require_scope(caller, "items:write", "memories:read")
        domain, user = require_user(caller)
        rec = self.ctx.deletions.get(flush_id)
        if rec is None or rec.get("_kind") != "flush" or rec.get("_domain") != domain or rec.get("_user") != user:
            raise not_found("刷新任务不存在")
        return _public(rec)


class FlushMemories(TaskHandler):
    name = TaskName.FLUSH
    pool = Pool.HEAVY

    def __init__(self, rt: Any):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"flush:{a['account_domain']}:{a['user_id']}"

    def _save_state(self, fid: str, **updates: Any) -> dict[str, Any] | None:
        cur = self.rt.ctx.deletions.get(fid)
        if cur is None or cur.get("_kind") != "flush":
            return None
        cur.update(updates)
        cur["updated_at"] = timeutil.iso(self.rt.clock.now())
        self.rt.ctx.deletions.save(cur)
        return cur

    def _exec_sync(self, subtask: Task, wait_seconds: float | None = None) -> None:
        disp = self.rt.dispatcher
        limit = SYNC_LOCK_WAIT_SECONDS if wait_seconds is None else wait_seconds
        deadline = time.monotonic() + limit
        while True:
            try:
                disp.run_inline(subtask)
                return
            except LockBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    def run(self, task: Task) -> None:
        rt = self.rt
        ctx = rt.ctx
        a = task.args
        d, u, fid, mts = a["account_domain"], a["user_id"], a["flush_id"], list(a["memory_types"])
        ptr_id = _active_ptr_id(d, u, mts)
        built_units: dict[str, list[str]] = {mt: [] for mt in mts}

        try:
            # Step 1: 推进未入素材线的原文，并强制闭合所有未收尾的 Observation 切段
            rev_before = rt.segments.latest_revision(d, u)
            self._save_state(fid, stage="segmenting")
            for it in ctx.items.unsettled_of_user(d, u):
                if not it.observation_id or it.processing.get(Stage.SEGMENTING) == StageStatus.PENDING:
                    self._exec_sync(Task(
                        TaskName.ITEM,
                        {"account_domain": d, "user_id": u, "item_id": it.item_id, "version": it.version},
                        f"flush-item:{it.item_id}:{it.version}",
                        lane=Lane.RT,
                        trace=task.trace,
                    ))

            open_oids = sorted({
                *(o.observation_id for o in rt.observations.open_of_user(d, u)),
                *(i.observation_id for i in ctx.items.unsettled_of_user(d, u) if i.observation_id),
            })
            for oid in open_oids:
                for _ in range(25):
                    # 先通过同一把 obs:{oid} 锁推进一次强制闭合：即使首个 T2 仍在途中尚未提交 pending，拿锁后读取的也是它刚提交的最新状态
                    self._exec_sync(Task(
                        TaskName.SEGMENT,
                        {"account_domain": d, "user_id": u, "observation_id": oid, "force_close": True},
                        f"flush-obs:{oid}:{time.time_ns()}",
                        lane=Lane.RT,
                        trace=task.trace,
                    ))
                    obs = rt.observations.get(d, u, oid)
                    if (obs is None or not obs.pending) and not ctx.items.unsettled(d, u, oid):
                        break

            target_rev = rt.segments.latest_revision(d, u)
            closed_segs = max(0, target_rev - rev_before)
            self._save_state(fid, stage="extracting", progress={
                "target_revision": target_rev,
                "closed_segments": closed_segs,
                "built_units": built_units,
            })

            # Step 2: 先追平认知透镜评估游标（memory.assess），再追平 T3 游标与前置提取/归档消费者
            if any(rt.models.get(mt) is not None and rt.models.get(mt).uses_lens for mt in mts):
                for _ in range(50):
                    acur = rt.cursors.get(d, u, ASSESS_CONSUMER)
                    if acur >= target_rev:
                        break
                    self._exec_sync(Task(
                        TaskName.ASSESS,
                        {"account_domain": d, "user_id": u, "allow_degrade": True},
                        f"flush-assess:{d}:{u}:{acur}",
                        lane=Lane.RT,
                        trace=task.trace,
                    ))
                    if rt.cursors.get(d, u, ASSESS_CONSUMER) <= acur:
                        break

            followups_to_run: list[str] = []
            for mt in mts:
                model = rt.models.get(mt)
                if model is None:
                    continue
                for _ in range(50):
                    cur = rt.cursors.get(d, u, mt)
                    if cur >= target_rev:
                        break
                    self._exec_sync(Task(
                        TaskName.CONSUME,
                        {"account_domain": d, "user_id": u, "memory_type": mt},
                        f"flush-consume:{d}:{u}:{mt}:{cur}",
                        lane=Lane.RT,
                        trace=task.trace,
                    ))
                    if rt.cursors.get(d, u, mt) <= cur:
                        break
                for fn in [*(getattr(model, "followups", {}) or {}), *(getattr(model, "wait_for_consumers", ()) or ())]:
                    if fn in rt.dispatcher.handlers and fn not in followups_to_run:
                        followups_to_run.append(fn)

            for fn in followups_to_run:
                for _ in range(100):
                    cur = rt.cursors.get(d, u, fn)
                    if cur >= target_rev:
                        break
                    self._exec_sync(Task(
                        fn,
                        {"account_domain": d, "user_id": u},
                        f"flush-fu:{fn}:{d}:{u}:{cur}",
                        lane=Lane.RT,
                        trace=task.trace,
                    ))
                    if rt.cursors.get(d, u, fn) <= cur:
                        break

            # Step 3: 自底向上按依赖层级（event -> day/person -> month -> year -> story）生成全部脏单元，同层级无依赖单元有界并行执行
            self._save_state(fid, stage="building")
            indexed_ids: list[tuple[str, str]] = []
            for mt in mts:
                for _ in range(6):
                    dirty_map = rt.dirty.of_user(d, u, mt)
                    if not dirty_map:
                        break
                    by_tier: dict[int, list[str]] = {}
                    for u_name in dirty_map:
                        pr, _ = _unit_priority(u_name)
                        by_tier.setdefault(pr, []).append(u_name)
                    progressed = False
                    for tier in sorted(by_tier):
                        tier_units = sorted(by_tier[tier])

                        def _build_one(unit: str) -> tuple[str, Any, Any, bool]:
                            before_mem = rt.memories.get(d, u, mt, unit)
                            before_ver = before_mem.version if before_mem else 0
                            self._exec_sync(Task(
                                TaskName.BUILD,
                                {"account_domain": d, "user_id": u, "memory_type": mt, "unit": unit},
                                f"flush-build:{d}:{u}:{mt}:{unit}:{dirty_map[unit]}",
                                lane=Lane.RT,
                                trace=task.trace,
                            ))
                            after_mem = rt.memories.get(d, u, mt, unit)
                            cleared = rt.dirty.get(d, u, mt, unit) is None
                            return unit, before_mem if before_ver else None, after_mem, cleared

                        outcomes = parallel_map(_build_one, tier_units, max_workers=4)
                        for unit, before_mem, after_mem, cleared in outcomes:
                            if after_mem is not None and (before_mem is None or after_mem.version != before_mem.version):
                                if unit not in built_units[mt]:
                                    built_units[mt].append(unit)
                                indexed_ids.append((mt, after_mem.memory_id))
                                progressed = True
                            elif before_mem is not None and after_mem is None:
                                indexed_ids.append((mt, before_mem.memory_id))
                                progressed = True
                            elif cleared:
                                progressed = True
                    self._save_state(fid, progress={
                        "target_revision": target_rev,
                        "closed_segments": closed_segs,
                        "built_units": built_units,
                    })
                    if not progressed:
                        break

            if indexed_ids:
                self._save_state(fid, stage="indexing")
                uniq_idx = list(dict.fromkeys(indexed_ids))
                parallel_map(
                    lambda pair: self._exec_sync(Task(
                        TaskName.INDEX,
                        {"account_domain": d, "user_id": u, "memory_type": pair[0], "memory_id": pair[1]},
                        f"flush-index:{pair[1]}:{time.time_ns()}",
                        lane=Lane.RT,
                        trace=task.trace,
                    )),
                    uniq_idx,
                    max_workers=4,
                )

            self._save_state(fid, status="done", stage="done", progress={
                "target_revision": target_rev,
                "closed_segments": closed_segs,
                "built_units": built_units,
            })
            ctx.deletions.save({"deletion_id": ptr_id, "_kind": "flush_ptr", "flush_id": ""})
            ctx.add_change(d, u, set(), {"type": "memory.flushed", "flush_id": fid, "memory_types": mts}, "memories")
            step("强制刷新完成", f"刷新单 {fid} 已追平至 revision={target_rev}，新闭合 {closed_segs} 段，构建单元 {built_units}",
                 flush_id=fid, target_revision=target_rev, closed_segments=closed_segs, built_units=built_units)
        except (RateLimited, LockBusy):
            raise
        except Exception as e:
            self._save_state(fid, status="failed", stage="failed", error=f"{type(e).__name__}: {e}")
            ctx.deletions.save({"deletion_id": ptr_id, "_kind": "flush_ptr", "flush_id": ""})
            raise

    def on_poison(self, task: Task, error: BaseException) -> None:
        fid = task.args.get("flush_id")
        if fid:
            self._save_state(fid, status="failed", stage="failed", error=f"{type(error).__name__}: {error}")
