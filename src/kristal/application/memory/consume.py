"""T3 `memory.consume`（internals/pipeline.md §5.5 MemoryConsumeService）：一个记忆类型经认知透镜消费 revision 日志。

经公共切面 `reader.projected_changes` 读取对本记忆类型有效的变化（自动对齐 `memory.assess` 评估水线并剔除 `attention=none` 的新段）
→ 记忆模型算出受影响的工作单元 → 批量标脏 → 推进游标 → 投递 T4（防抖）。
所有记忆类型共用；加一种记忆只是多注册一个 MemoryModel，观察层不知道它的存在。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from kristal.domain.memory.model import UserKey
from kristal.domain.models import Lane
from kristal.domain.observation.model import SegmentChange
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
        proj = rt.reader.projected_changes(UserKey(d, u), model, cursor, BATCH)
        if proj.cursor_to <= cursor:
            step("1 读变化", f"{mt} 的游标 {cursor} 之后暂无已评估的新段变化，结束", memory_type=mt, cursor=cursor)
            return

        relevant = [c for c in proj.changes if c.op == SegmentChange.ADD or model.consumes(c.kind, c.subtype, c.owner_app_id)]
        has_remove = any(c.op == SegmentChange.REMOVE for c in proj.changes)
        units: dict[str, int] = {}
        newest: dict[str, datetime] = {}
        for c in relevant:
            for unit in model.affected_units([c]):
                units[unit] = max(units.get(unit, 0), c.revision)
                newest[unit] = max(newest.get(unit, c.start_at), c.start_at)

        step(
            "1 读变化",
            f"{mt}：游标 {cursor} → {proj.cursor_to}，经切面过滤后有效段变化 {len(relevant)} 条，影响 {len(units)} 个工作单元",
            memory_type=mt,
            cursor=cursor,
            cursor_to=proj.cursor_to,
            relevant_revisions=[c.revision for c in relevant],
            dirty_units=units,
        )
        if units:
            rt.dirty.mark(d, u, mt, units)
        new = proj.cursor_to
        advanced = rt.cursors.advance(d, u, mt, cursor, new)
        step(
            "2 标脏和推进游标",
            f"标脏 {len(units)} 个单元，游标 {cursor} → {new}" + ("" if advanced else "（游标已被别的实例推进过，这次不改）"),
            memory_type=mt,
            dirty_units=sorted(units),
            cursor_from=cursor,
            cursor_to=new,
            advanced=advanced,
        )
        bulk_before = rt.clock.now() - timedelta(hours=rt.config.bulk_after_hours)
        for unit in units:
            lane = Lane.BULK if task.lane is Lane.BULK or newest[unit] < bulk_before else Lane.RT
            step("3 投递生成", f"单元 {unit} 投递 T4（{lane} 车道，防抖 {model.debounce(unit):.0f} 秒）", unit=unit, lane=lane,
                 delay_seconds=model.debounce(unit), revision=units[unit])
            rt.submit_build(d, u, mt, unit, lane, task.trace, delay=model.debounce(unit))

        has_add = any(c.op == SegmentChange.ADD for c in relevant)
        if has_add or has_remove:
            for name, delay in model.followups.items():
                rt.submit_followup(name, d, u, task.lane, task.trace, delay)
        else:
            # 本批新增段全部被 JEV 判为 none（或不在 sources 内）且无作废段：原子 CAS 同步推进追齐的后续游标，省掉下游重模型任务
            for name, delay in model.followups.items():
                if not rt.cursors.advance(d, u, name, cursor, new):
                    rt.submit_followup(name, d, u, task.lane, task.trace, delay)

        if proj.more:
            rt.submit_consume(d, u, task.lane, task.trace, memory_types=[mt])
