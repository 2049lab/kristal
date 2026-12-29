"""T2.5 `memory.assess`（internals/pipeline.md §2.1、decisions/0002）：观察段闭合后的统一认知切面判别。

职责：
1. 消费 `kristal_segment_log`（游标 `consumer_cursors.consumer = "memory.assess"`），每次最多读一批变化；
2. `REMOVE` 作废事件无需判别，直接放过；`ADD` 新增事件批量轻读段索引（不读长原文 `text`），筛出至少被一个启用了认知透镜的记忆切面允许（`consumes`）的未作废段；
3. 对每条待评段发起 **单次 JEV 请求**（并行判别所有待评切面的 `none / index / full` 档位与命中维度），幂等写入 `kristal_segment_attention`；
   已存在有效（非 degraded 且同 `spec_hash`）记录的切面自动跳过，支持增量补评新切面；
4. 可靠性：JEV 客户端内含指数退避重试；若任务级前 2 次仍失败则抛异常交队列重试，第 3 次（或 `allow_degrade=True` / `on_poison`）自动写入 `level="index", degraded=1` 安全降级结果并推进游标，绝不卡死下游记忆生产；
5. 游标推进后立即唤醒各记忆切面的 T3（`memory.consume`）。
"""

from __future__ import annotations

from typing import Any, Sequence

from kristal.domain.memory.base import MemoryModel
from kristal.domain.memory.lens import (
    ASSESS_CONSUMER,
    SegmentAttention,
    build_questions,
    degraded_attentions,
    parse_assessment_answers,
    render_segment_state,
)
from kristal.domain.observation.model import Segment, SegmentChange
from kristal.domain.ports import DecisionModel, RateLimited, Task
from kristal.infrastructure.llm.jev import MockDecisionModel
from kristal.infrastructure.telemetry.logs import step

from ..pipeline.media_prep import parallel_map
from ..pipeline.tasks import TaskHandler, TaskName

ASSESS_BATCH = 200              # 单次最多扫描多少条 revision 日志【初值】
ASSESS_CONCURRENCY = 8          # 单批多段并行调 JEV 的最大并发线程数【初值】
DEGRADE_AFTER_FAILURES = 2      # 前 2 次任务失败交队列重试，第 3 次起安全降级为 index 保活【初值】


def align_legacy_assess_cursor(
    rt: Any,
    domain: str,
    user: str,
    *,
    fallback_consumers: Sequence[str] = (),
    persist: bool = True,
) -> int:
    """向前兼容存量老用户与滚动发布时间窗：当 `memory.assess` 落后于 `latest_revision`，且下游记忆切面已存在更高消费水位
    （`max_downstream > cap`，如预执行 DML 后到新代码上线间隙、或滚动发布期间旧版副本推进了下游游标）时，
    将 `memory.assess` 原子追平至既有下游已消费水位，避免重跑已消费段或水线阻断在途构建。"""
    cap = rt.cursors.get(domain, user, ASSESS_CONSUMER)
    latest = rt.segments.latest_revision(domain, user)
    if latest <= 0 or cap >= latest:
        return cap
    models = getattr(rt, "models", None)
    if models is not None:
        names = list(dict.fromkeys([
            *(m.memory_type for m in models if m.uses_lens),
            *(fn for m in models if m.uses_lens for fn in m.followups),
            *fallback_consumers,
        ]))
    else:
        names = list(dict.fromkeys(fallback_consumers))
    if not names:
        return cap
    legacy_rev = max((rt.cursors.get(domain, user, c) for c in names), default=0)
    target = min(legacy_rev, latest)
    if target <= cap:
        return cap
    if not persist:
        return target
    if rt.cursors.advance(domain, user, ASSESS_CONSUMER, cap, target):
        step(
            "游标对齐",
            f"存量或发布窗口游标对齐：memory.assess 游标 {cap} → {target}（承接既有下游消费水位）",
            cursor_from=cap,
            cursor_to=target,
        )
    return rt.cursors.get(domain, user, ASSESS_CONSUMER)


def assess_segments_for_models(
    rt: Any,
    d: str,
    u: str,
    segments: Sequence[Segment],
    target_models: Sequence[MemoryModel],
    *,
    allow_degrade: bool = False,
    trace: str = "-",
) -> tuple[int, int]:
    """对一批未作废的 Segment 补齐指定记忆切面的认知关注档位并持久化。
    返回 (实际发起 JEV 请求的段数, 降级段数)。"""
    live = [s for s in segments if not s.superseded]
    lens_models = [m for m in target_models if m.uses_lens and m.facet is not None]
    if not live or not lens_models or rt.attentions is None:
        return 0, 0

    all_roster = [(m.memory_type, m.facet) for m in rt.models if m.uses_lens and m.facet is not None]
    existing = rt.attentions.get_for_segments(d, u, [s.segment_id for s in live])

    jobs: list[tuple[Segment, list[tuple[str, Any]]]] = []
    for s in live:
        needed: list[tuple[str, Any]] = []
        for m in lens_models:
            if not m.consumes(s.kind, s.subtype, s.owner_app_id):
                continue
            assert m.facet is not None
            cur = existing.get((m.memory_type, s.segment_id))
            if cur is not None and not cur.degraded and cur.spec_hash == m.facet.spec_hash:
                continue
            needed.append((m.memory_type, m.facet))
        if needed:
            jobs.append((s, needed))

    if not jobs:
        return 0, 0

    all_codes = list(dict.fromkeys(c for s, _ in jobs for c in s.person_codes(False)))
    cards = rt.persons(d, u, all_codes) if all_codes else {}
    decision: DecisionModel = rt.ctx.decision or MockDecisionModel()
    now_ms = int(rt.clock.now().timestamp() * 1000)

    def _eval_one(job: tuple[Segment, list[tuple[str, Any]]]) -> tuple[list[SegmentAttention], bool]:
        seg, targets = job
        state = render_segment_state(
            seg,
            all_roster or targets,
            app_name=rt.ctx.app_name(seg.owner_app_id),
            cards=cards,
        )
        questions = build_questions(targets)
        try:
            answers = decision.ask(state, questions, trace=trace)
            return parse_assessment_answers(seg, targets, answers, now_ms), False
        except RateLimited:
            raise
        except Exception as exc:
            if not allow_degrade:
                raise
            step(
                "认知降级",
                f"段 {seg.segment_id} 的 JEV 判别失败（{type(exc).__name__}），安全降级为 index 放行",
                _level="WARNING",
                segment_id=seg.segment_id,
                targets=[mt for mt, _ in targets],
                error=f"{type(exc).__name__}: {exc}",
            )
            return degraded_attentions(seg, targets, now_ms), True

    results = parallel_map(_eval_one, jobs, max_workers=ASSESS_CONCURRENCY)
    rows: list[SegmentAttention] = []
    degraded_count = 0
    for seg_rows, is_deg in results:
        rows.extend(seg_rows)
        if is_deg:
            degraded_count += 1
    if rows:
        rt.attentions.put_many(rows)
    return len(jobs), degraded_count


class AssessSegments(TaskHandler):
    name = TaskName.ASSESS

    def __init__(self, rt: Any):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"assess:{a['account_domain']}:{a['user_id']}"

    def run(self, task: Task, *, force_degrade: bool = False) -> None:
        a, rt = task.args, self.rt
        d, u = a["account_domain"], a["user_id"]
        cursor = align_legacy_assess_cursor(rt, d, u)
        changes = rt.segments.log_after(d, u, cursor, ASSESS_BATCH)
        if not changes:
            step("1 读变化", f"认知评估游标 {cursor} 之后没有新的段变化，结束", cursor=cursor)
            return

        lens_models = [m for m in rt.models if m.uses_lens and m.facet is not None]
        add_ids = list(dict.fromkeys(c.segment_id for c in changes if c.op == SegmentChange.ADD))
        try_key = f"assess_fail:{d}:{u}:{cursor}"
        allow_degrade = force_degrade or bool(a.get("allow_degrade"))

        evaluated, degraded = 0, 0
        if add_ids and lens_models:
            segs = rt.segments.get_many(d, u, add_ids, light=True)
            try:
                evaluated, degraded = assess_segments_for_models(
                    rt, d, u, segs, lens_models, allow_degrade=allow_degrade, trace=task.trace
                )
                rt.dispatcher.counter.reset(try_key)
            except RateLimited:
                raise
            except Exception:
                fails = rt.dispatcher.counter.incr(try_key, 3600)
                if fails <= DEGRADE_AFTER_FAILURES:
                    raise
                rt.dispatcher.counter.reset(try_key)
                evaluated, degraded = assess_segments_for_models(
                    rt, d, u, segs, lens_models, allow_degrade=True, trace=task.trace
                )

        new_rev = changes[-1].revision
        advanced = rt.cursors.advance(d, u, ASSESS_CONSUMER, cursor, new_rev)
        step(
            "2 写入与推进游标",
            f"扫描 {len(changes)} 条段变化（revision {changes[0].revision}..{new_rev}），"
            f"JEV 评估 {evaluated} 段（降级 {degraded} 段），游标 {cursor} → {new_rev}",
            cursor_from=cursor,
            cursor_to=new_rev,
            evaluated=evaluated,
            degraded=degraded,
            advanced=advanced,
        )
        rt.submit_consume(d, u, task.lane, task.trace)
        if len(changes) >= ASSESS_BATCH:
            rt.submit_assess(d, u, task.lane, task.trace)

    def on_poison(self, task: Task, error: BaseException) -> None:
        """兜底防线：达到最大失败次数时强制以降级模式跑通推进游标，绝不卡住下游记忆消费。"""
        step("毒丸降级保活", f"认知评估连续失败，执行强制 index 降级推进：{type(error).__name__}: {error}", _level="WARNING")
        self.run(task, force_degrade=True)
