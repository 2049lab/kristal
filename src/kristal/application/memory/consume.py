"""T3 `memory.consume`（internals/pipeline.md §5.5 MemoryConsumeService）：一个记忆类型消费 revision 日志。

读 revision > 游标 的变化 → 记忆模型算出受影响的工作单元 → 批量标脏 → 推进游标 → 投递 T4（防抖）。
所有记忆类型共用；加一种记忆只是多注册一个 MemoryModel，观察层不知道它的存在。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from kristal.domain.models import Lane
from kristal.domain.ports import Task
from kristal.infrastructure.telemetry.logs import step

from ..pipeline.tasks import TaskHandler, TaskName

BATCH = 1000  # 一次最多读多少条 revision【初值】；读满了马上再排一次


class ConsumeRevisions(TaskHandler):
    name = TaskName.CONSUME

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"consume:{a['account_domain']}:{a['user_id']}:{a['memory_type']}"

    def run(self, task: Task) -> None:
        a, rt = task.args, self.rt
        d, u, mt = a["account_domain"], a["user_id"], a["memory_type"]
        model = rt.models.get(mt)
        if model is None:
            step("1 读变化", f"记忆类型 {mt} 没有注册（滚动发布时的旧实例？），结束", memory_type=mt)
            return
        cursor = rt.cursors.get(d, u, mt)
        changes = rt.segments.log_after(d, u, cursor, BATCH)
        if not changes:
            step("1 读变化", f"{mt} 的游标 {cursor} 之后没有新的段变化，结束", memory_type=mt, cursor=cursor)
            return
        # 只看这种记忆读的素材（model.sources）；作废事件（REMOVE）也交给后续任务做清理，其余不读的变化直接跳过
        relevant = [c for c in changes if model.consumes(c.kind, c.subtype, c.owner_app_id)]
        has_remove = any(c.op == c.REMOVE for c in changes)
        units: dict[str, int] = {}
        newest: dict[str, datetime] = {}  # 每个单元里最新的段变化：决定它的 T4 走哪条车道
        for c in relevant:
            for unit in model.affected_units([c]):
                units[unit] = max(units.get(unit, 0), c.revision)
                newest[unit] = max(newest.get(unit, c.start_at), c.start_at)
        step("1 读变化", f"{mt}：游标 {cursor} 之后 {len(changes)} 条段变化（revision {changes[0].revision}..{changes[-1].revision}），"
             f"其中 {len(relevant)} 条是这种记忆读的素材，影响 {len(units)} 个工作单元", memory_type=mt, cursor=cursor,
             changes=changes, relevant_revisions=[c.revision for c in relevant], dirty_units=units, newest_by_unit=newest)
        rt.dirty.mark(d, u, mt, units)
        new = changes[-1].revision
        advanced = rt.cursors.advance(d, u, mt, cursor, new)
        step("2 标脏和推进游标", f"标脏 {len(units)} 个单元，游标 {cursor} → {new}" +
             ("" if advanced else "（游标已被别的实例推进过，这次不改）"), memory_type=mt, dirty_units=sorted(units),
             cursor_from=cursor, cursor_to=new, advanced=advanced)
        # 车道按单元自己的素材新旧定：实时车道的 T3 也可能读到大量历史变化（新记忆类型上线补历史、长时间积压），
        # 很久以前的单元走批量车道，不挤占实时车道
        bulk_before = rt.clock.now() - timedelta(hours=rt.config.bulk_after_hours)
        for unit in units:
            lane = Lane.BULK if task.lane is Lane.BULK or newest[unit] < bulk_before else Lane.RT
            step("3 投递生成", f"单元 {unit} 投递 T4（{lane} 车道，防抖 {model.debounce(unit):.0f} 秒）", unit=unit, lane=lane,
                 delay_seconds=model.debounce(unit), revision=units[unit])
            rt.submit_build(d, u, mt, unit, lane, task.trace, delay=model.debounce(unit))
        if relevant or has_remove:  # 记忆类型声明的后续任务（归事件、提取社交线索），延迟投递、按用户去重
            for name, delay in model.followups.items():
                rt.submit_followup(name, d, u, task.lane, task.trace, delay)
        else:
            # 本批变化全都不属于该记忆类型的消费范围且无段作废：原子 CAS 同步推进追齐的后续游标；若后续任务正在后台跑则补投一次空扫追平
            for name, delay in model.followups.items():
                if not rt.cursors.advance(d, u, name, cursor, new):
                    rt.submit_followup(name, d, u, task.lane, task.trace, delay)
        if len(changes) >= BATCH:
            rt.submit_consume(d, u, task.lane, task.trace, memory_types=[mt])
