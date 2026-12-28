"""生产链路运行时：持有观察层、记忆层的仓储和端口，注册四个任务，向写入侧提供入口。

写入侧（web）只调这里的 items_written / reprocess / visibility_changed / delete_user；
worker 进程用同一个运行时消费任务（dispatcher.handle）。两边共用同一套仓储（MySQL）和队列（消息队列）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Sequence

from kristal.domain import timeutil
from kristal.domain.access.labels import Label, PermissionGroup
from kristal.domain.capture.timing import latest_at
from kristal.domain.errors import rate_limited
from kristal.domain.graph.directory import NoPersonDirectory, PersonCard, PersonDirectory
from kristal.domain.memory.model import UserKey
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.models import Lane, ItemRecord, Stage, StageStatus
from kristal.domain.observation.profiles import ProfileRegistry
from kristal.domain.ports import Clock, Generator, Task
from kristal.infrastructure.telemetry.logs import step

from ..memory.build import BuildUnit
from ..memory.index import IndexMemory
from ..memory.consume import ConsumeRevisions
from ..memory.reader import RepoMemoryReader
from ..support import AppContext
from .item_flow import ItemProcess
from .segmentation import SegmentObservation
from .tasks import Dispatcher, TaskName


@dataclass(frozen=True)
class PipelineConfig:
    bulk_after_hours: float = 24  # 最新内容的发生时间距今超过它的原文走批量车道（KRISTAL_PIPELINE_BULK_AFTER_HOURS）【初值】
    ready_max_wait_hours: float = 3  # 记忆等素材收完最多等多久，超过照常生成（素材线卡住时不无限推迟）【初值】
    # 写入背压（concepts §6.9、internals/pipeline.md §4.2）：同一用户每分钟写入条数；0 表示不启用这一档【初值】
    write_soft_per_minute: int = 200   # 超过：照常保存，后续处理走批量车道
    write_hard_per_minute: int = 5000  # 超过：整批返回 rate_limited
    correction_debounce_seconds: float = 120  # 人物订正后的回刷按原文防抖：这段时间内的多次订正只重新生成一次【初值】
    profile_delay_seconds: float = 600  # 日叙事写完多久再补写画像：同一天的多次重写只补写一次【初值】
    interpret_delay_seconds: float = 1800  # 画像写成多久再写解读：这段时间里画像的多次更新只解读一次【初值】
    erase_recheck_seconds: float = 600  # 注销后多久复查一遍，清理在途任务写回的派生数据【初值】


@dataclass
class PipelineRuntime:
    ctx: AppContext
    observations: Any
    segments: Any
    labels: Any
    cursors: Any
    dirty: Any
    memories: Any
    dispatcher: Dispatcher
    clock: Clock
    profiles: ProfileRegistry
    models: MemoryModelRegistry
    generator: Generator
    directory: PersonDirectory = field(default_factory=NoPersonDirectory)
    config: PipelineConfig = field(default_factory=PipelineConfig)
    life_events: Any = None  # 人生事件仓储（LifeEventRepo）；不维护事件线时也装上（读接口要用），只是不归事件
    social_graph: Any = None  # 社交图谱记忆仓储（SocialGraphRepo）
    attentions: Any = None   # 认知透镜关注档位仓储（SegmentAttentionRepo）

    def __post_init__(self) -> None:
        if self.attentions is None:
            from kristal.infrastructure.memory.pipeline import MemorySegmentAttentionRepo
            self.attentions = MemorySegmentAttentionRepo()
        self.reader = RepoMemoryReader(self)
        # 生产链路自己的分段 + 评估 + 消费 + 构建 + 向量索引；别的子域（人物）的任务由组合根经 register_handlers 挂进来
        from ..memory.assess import AssessSegments
        from ..memory.flush import FlushMemories
        from ..memory.types.life_timeline.assign import AssignEvents
        from ..memory.types.life_timeline.tidy import TidyEvents
        from ..memory.types.social_graph.extract import ExtractSocialGraph
        from ..memory.types.social_graph.tidy import TidySocialGraph
        for h in (ItemProcess(self), SegmentObservation(self), AssessSegments(self), ConsumeRevisions(self),
                  BuildUnit(self), IndexMemory(self), AssignEvents(self), TidyEvents(self),
                  ExtractSocialGraph(self), TidySocialGraph(self), FlushMemories(self)):
            self.dispatcher.register(h)
        if self.social_graph is not None and getattr(self.ctx, "people", None) is not None:
            self.ctx.people.on_person_merged(self._on_person_merged)
            self.ctx.people.on_person_deleted(self._on_person_deleted)
            self.ctx.people.on_person_named(self._on_person_named)
        self.ctx.pipeline = self

    def _on_person_merged(self, d: str, u: str, src_id: str, dst_id: str, trace: str) -> None:
        if self.social_graph is None or self.models.get("social_graph") is None:
            return
        from kristal.domain.memory.types.social_graph.clues import person_unit
        dst = self.ctx.people.lookup(d, u, [dst_id]).get(dst_id)
        rev = self.segments.latest_revision(d, u)
        if dst is not None and dst.person_type == "user":
            # 误建的外部角色并回用户本人：删除其外部社交线索，只标脏旧单元让 T4 自动清掉旧卡片与向量
            self.social_graph.delete_person(d, u, src_id)
            src_unit = person_unit(src_id)
            self.dirty.mark(d, u, "social_graph", {src_unit: rev})
            self.submit_build(d, u, "social_graph", src_unit, Lane.BULK, trace, reason="regenerated")
            return
        self.social_graph.merge_person(d, u, src_id, dst_id)
        units = {person_unit(src_id): rev, person_unit(dst_id): rev}
        self.dirty.mark(d, u, "social_graph", units)
        for unit in units:
            self.submit_build(d, u, "social_graph", unit, Lane.BULK, trace, reason="regenerated")

    def _on_person_deleted(self, d: str, u: str, person_id: str, trace: str) -> None:
        if self.social_graph is None or self.models.get("social_graph") is None:
            return
        from kristal.domain.memory.types.social_graph.clues import person_unit
        self.social_graph.delete_person(d, u, person_id)
        rev = self.segments.latest_revision(d, u)
        unit = person_unit(person_id)
        self.dirty.mark(d, u, "social_graph", {unit: rev})
        self.submit_build(d, u, "social_graph", unit, Lane.BULK, trace, reason="regenerated")

    def _on_person_named(self, d: str, u: str, person_id: str, trace: str) -> None:
        model = self.models.get("social_graph")
        if self.social_graph is None or model is None:
            return
        target = self.ctx.people.lookup(d, u, [person_id]).get(person_id)
        if target is None or not target.visible or not target.all_names:
            return
        humans = self.ctx.people.visible_humans(d, u)
        if any(o.person_id != target.person_id and (
                any(o.matches_name(n) or o.sounds_like(n) for n in target.all_names)
                or any(target.matches_name(n) or target.sounds_like(n) for n in o.all_names))
               for o in humans):
            delay = min(15.0, max(1.0, float(model.extract_delay)))
            self.submit_followup(TaskName.SOCIAL_TIDY, d, u, Lane.RT, trace, delay=delay)

    def register_handlers(self, handlers) -> None:
        """组合根挂上别的子域的任务（同一个分发器、同一套去重、锁、失败计数）。"""
        for h in handlers:
            self.dispatcher.register(h)

    def reader_for(self, model: Any, *, read_only: bool = False):
        """给指定 MemoryModel 绑定的受限读取器（自动执行 memory.assess 水线隔离与认知透镜裁剪）。"""
        return self.reader.scoped(model, read_only=read_only)

    # ---------------- 投递 ----------------
    def _lane(self, item: ItemRecord) -> Lane:
        # 看最新内容的发生时间：几个月前开始的会话今天接着聊，新消息仍走实时车道
        age = self.clock.now() - latest_at(item.kind, item.payload, item.occurred_at)
        return Lane.BULK if age > timedelta(hours=self.config.bulk_after_hours) else Lane.RT

    def item_task(self, item: ItemRecord, trace: str, salt: str = "", lane: Lane | None = None) -> Task:
        args = {"account_domain": item.account_domain, "user_id": item.user_id, "item_id": item.item_id,
                "version": item.version}
        return Task(TaskName.ITEM, args, f"item:{item.item_id}:{item.version}{salt}", lane or self._lane(item), trace)

    def submit_item(self, item: ItemRecord, trace: str, salt: str = "") -> None:
        self.dispatcher.submit(self.item_task(item, trace, salt))

    def submit_segment(self, d: str, u: str, oid: str, lane: Lane, trace: str, delay: float = 0) -> None:
        # 尾部的延迟检查用单独的去重键：不挡住新写入立即触发的 T2
        dedup = f"obs:{oid}:tail" if delay else f"obs:{oid}"
        self.dispatcher.submit(Task(TaskName.SEGMENT, {"account_domain": d, "user_id": u, "observation_id": oid},
                                    dedup, lane, trace), delay)

    def submit_assess(self, d: str, u: str, lane: Lane, trace: str) -> None:
        self.dispatcher.submit(
            Task(TaskName.ASSESS, {"account_domain": d, "user_id": u}, f"assess:{d}:{u}", lane, trace)
        )

    def submit_consume(self, d: str, u: str, lane: Lane, trace: str, memory_types: Sequence[str] | None = None) -> None:
        self.dispatcher.submit_many([Task(TaskName.CONSUME, {"account_domain": d, "user_id": u, "memory_type": mt},
                                          f"consume:{d}:{u}:{mt}", lane, trace)
                                     for mt in memory_types or self.models.types()])

    def submit_build(self, d: str, u: str, mt: str, unit: str, lane: Lane, trace: str, delay: float = 0,
                     reason: str | None = None, extra: dict | None = None) -> None:
        # 防抖：延迟投递 + 去重，同一单元短时间内多次变化只重建一次；reason 写进版本历史。
        # 重新生成用单独的去重键：这个单元已有一条 T4 在排队时也要投出去，否则会被合并掉、再被“已是最新”跳过
        args = {"account_domain": d, "user_id": u, "memory_type": mt, "unit": unit, **({"reason": reason} if reason else {}),
                **(extra or {})}
        dedup = f"build:{d}:{u}:{mt}:{unit}" + (":regen" if reason == "regenerated" else "")
        self.dispatcher.submit(Task(TaskName.BUILD, args, dedup, lane, trace), delay)

    def submit_followup(self, name: str, d: str, u: str, lane: Lane, trace: str, delay: float = 0) -> bool:
        """记忆类型声明的后续任务（MemoryModel.followups，如归事件）：按用户去重，延迟期间只有一张在途，
        执行时才读日志，期间新到的变化一次处理完。"""
        return self.dispatcher.submit(Task(name, {"account_domain": d, "user_id": u}, f"{name}:{d}:{u}", lane, trace),
                                      delay)

    def submit_index(self, d: str, u: str, mt: str, memory_ids: Sequence[str], lane: Lane, trace: str) -> None:
        """记忆写入、更新、删除、改配料表后同步到向量索引：只传 ID，按 memory_id 去重，执行时读最新状态。"""
        r = self.ctx.retrieval
        if r is None or not r.vectors.enabled or not memory_ids:
            return
        self.dispatcher.submit_many([Task(TaskName.INDEX, {"account_domain": d, "user_id": u, "memory_type": mt,
                                                           "memory_id": mid}, f"index:{mid}", lane, trace)
                                     for mid in dict.fromkeys(memory_ids)])

    # ---------------- 写入侧入口 ----------------
    def regenerate(self, d: str, u: str, memory_type: str, units: Sequence[str], trace: str) -> int:
        """重新生成指定单元（如提示词、模型升级后）：按当前 revision 标脏并投递 T4。相同 revision 的结果可以覆盖，
        更旧的不行；内容变了照常往上标脏，月、年随之重建。返回投递了几个。"""
        rev = self.segments.latest_revision(d, u)
        self.dirty.mark(d, u, memory_type, {unit: rev for unit in units})
        lane = Lane.BULK
        for unit in units:
            self.submit_build(d, u, memory_type, unit, lane, trace, reason="regenerated")
        step("重新生成", f"{memory_type} 的 {len(units)} 个单元按 revision {rev} 标脏并投递 T4（批量车道）", memory_type=memory_type,
             units=list(units), revision=rev)
        return len(units)

    def admit_write(self, d: str, u: str, n: int) -> Lane | None:
        """写入背压：给这个用户这一分钟的计数加上本批条数。超过硬上限抛 rate_limited（整批不保存）；
        超过软上限返回批量车道（照常保存，这批的后续处理不挤占实时车道）；否则返回 None（按原文时间选车道）。"""
        cfg = self.config
        if n <= 0 or not (cfg.write_soft_per_minute or cfg.write_hard_per_minute):
            return None
        now = self.clock.now().timestamp()
        minute = int(now // 60)
        total = self.dispatcher.counter.incr(f"write:{d}:{u}:{minute}", 120, n)
        if cfg.write_hard_per_minute and total > cfg.write_hard_per_minute:
            step("写入背压", f"这一分钟已写 {total} 条，超过硬上限 {cfg.write_hard_per_minute}：整批拒绝（429）", _level="WARNING",
                 user_id=u, minute_total=total, batch=n, hard_limit=cfg.write_hard_per_minute)
            raise rate_limited(f"这个用户每分钟最多写入 {cfg.write_hard_per_minute} 条，请稍后重试",
                               retry_after=math.ceil((minute + 1) * 60 - now), limit=cfg.write_hard_per_minute)
        if cfg.write_soft_per_minute and total > cfg.write_soft_per_minute:
            step("写入背压", f"这一分钟已写 {total} 条，超过软上限 {cfg.write_soft_per_minute}：照常保存，后续处理走批量车道",
                 user_id=u, minute_total=total, batch=n, soft_limit=cfg.write_soft_per_minute)
            return Lane.BULK
        return None

    def items_written(self, items: Sequence[ItemRecord], trace: str, lane: Lane | None = None) -> None:
        """一次写入请求里的全部原文一起投递（一批一次 RPC），请求线程里不逐条同步发消息。lane 为空时按原文时间选。"""
        step("交给生产链路", f"{len(items)} 条原文一起投递 T1" + (f"（{lane} 车道）" if lane else "（按原文时间选车道）"),
             items=[(i.item_id, i.version) for i in items], lane=lane)
        self.dispatcher.submit_many([self.item_task(i, trace, lane=lane) for i in items])

    def _regenerate(self, item: ItemRecord, trace: str, reason: str) -> None:
        """让 T2 把这条原文当作新到的重新收一遍：来自它的段作废重切（覆盖、密级变化、重新处理同一条路径）。"""
        for _ in range(3):
            cur = self.ctx.items.get(item.account_domain, item.user_id, item.item_id)
            if cur is None:
                return
            cur.received_version = 0
            if cur.processing.get(Stage.SEGMENTING) is not StageStatus.SKIPPED:
                cur.processing[Stage.SEGMENTING] = StageStatus.PENDING
            if self.ctx.items.update(cur, cur.version):
                step("原文重新生成", f"原文 {cur.item_id} 当作新到的重新收进素材线（原因 {reason}），来自它的段会作废重切",
                     item_id=cur.item_id, version=cur.version, reason=reason, processing=cur.processing)
                self.submit_item(cur, trace, salt=f":{reason}:{timeutil.iso(self.clock.now())}")
                return

    def regenerate_items(self, d: str, u: str, item_ids: Sequence[str], trace: str, reason: str = "correction",
                         delay: float | None = None) -> int:
        """人物订正后的回刷（concepts §8.5）：这些原文重新收进素材线，T2 只重写
        说话人真正变了的段（段的身份带订正过的说话人），叙事经 T3 → T4 逐级更新。走批量车道；
        按原文防抖：同一原文 delay 秒内的多次订正只重新生成一次（去重键不带时间）。返回投递了几条。"""
        n, skipped = 0, []
        delay = self.config.correction_debounce_seconds if delay is None else delay
        items = self.ctx.items.get_many(d, u, list(dict.fromkeys(item_ids)))
        for iid, item in items.items():
            for _ in range(3):
                cur = self.ctx.items.get(d, u, iid)
                if cur is None or not cur.in_observation:
                    break
                cur.received_version = 0
                if cur.processing.get(Stage.SEGMENTING) is not StageStatus.SKIPPED:
                    cur.processing[Stage.SEGMENTING] = StageStatus.PENDING
                if self.ctx.items.update(cur, cur.version):
                    task = self.item_task(cur, trace, salt=f":{reason}", lane=Lane.BULK)
                    if self.dispatcher.submit(task, delay):
                        n += 1
                    else:  # 同一原文的回刷还没开始执行：它执行时读最新的归属，这次合进去
                        skipped.append(task.dedup)
                    break
        step("订正回刷", f"{len(items)} 条原文重新生成：新投递 {n} 条，{len(skipped)} 条已有在排队的回刷、合并进去（防抖 {delay:.0f} 秒）",
             item_ids=list(items), submitted=n, merged_into_pending=skipped, reason=reason, delay_seconds=delay)
        return n

    def reprocess(self, item: ItemRecord, stages: Sequence[Stage], trace: str) -> None:
        self._regenerate(item, trace, "reprocess")

    def item_deleted(self, tomb: ItemRecord, trace: str, before: ItemRecord | None = None) -> None:
        self.items_deleted([(tomb, before or tomb)], trace)

    def items_deleted(self, deleted: Sequence[tuple[ItemRecord, ItemRecord]], trace: str) -> None:
        """已归入素材线的原文被删除（打了墓碑，concepts §6.7）：按素材线合并唤醒 T2（车道按删除前的内容时间选，
        同一条素材线里有实时车道的就走实时车道），作废它们参与的段、重切其余内容。
        便签丢了，巡检按“pending 太久”补发 T1，T1 见到墓碑同样只唤醒 T2。"""
        if not deleted:
            return
        by_obs: dict[tuple[str, str, str], Lane] = {}
        for tomb, before in deleted:
            if not tomb.observation_id:
                continue
            key = (tomb.account_domain, tomb.user_id, tomb.observation_id)
            lane = self._lane(before)
            if by_obs.get(key) is not Lane.RT:
                by_obs[key] = lane
        tasks = [Task(TaskName.SEGMENT, {"account_domain": d, "user_id": u, "observation_id": oid},
                      f"obs:{oid}", lane, trace) for (d, u, oid), lane in by_obs.items()]
        step("原文删除", f"{len(deleted)} 条已入素材线的原文删除：合并唤醒 {len(tasks)} 条素材线的 T2 作废重切",
             tombstones=[(t.item_id, t.version, t.observation_id) for t, _ in deleted],
             observations=[oid for _, _, oid in by_obs])
        if tasks:
            self.dispatcher.submit_many(tasks)

    def visibility_changed(self, item: ItemRecord, tightened: bool, trace: str = "-") -> None:
        """变严：立即沿血缘把新的组并进下游配料表（只改配料表），保证不多给任何人；然后异步重新生成恢复可读性。
        变宽：配料表暂时还是严的，最多少给一些人，重新生成后再放宽（concepts §6.7）。"""
        d, u = item.account_domain, item.user_id
        if tightened:
            group = PermissionGroup.of(item)
            segs = self.segments.using_items(d, u, [item.item_id])
            seg_labels = {s.segment_id: s.label.union(Label.of([group])) for s in segs}
            mems = self.memories.using_segments(d, u, list(seg_labels))
            # 按配料表划分单元的记忆类型（外部记忆框架的账本）不记来源段：按段原来的配料表找到它的单元，一并收紧
            old_labels = sorted({s.label_id for s in segs})
            for model in self.models:
                units = model.units_of_labels(old_labels)
                if units:
                    mems += [m for m in self.memories.of_units(d, u, model.memory_type, units)
                             if m.memory_id not in {x.memory_id for x in mems}]
            mem_labels = {m.memory_id: m.label.union(Label.of([group])) for m in mems}
            all_labels = list(seg_labels.values()) + list(mem_labels.values())
            if all_labels:
                self.labels.ensure(d, u, all_labels)
                moved = self.segments.relabel(d, u, {k: (v.label_id(d, u), v) for k, v in seg_labels.items()})
                self.memories.relabel(d, u, {k: (v.label_id(d, u), v) for k, v in mem_labels.items()})
                if moved:   # 段换了配料表：经 T2.5 推进评估水线后再通知按配料表划分单元的记忆类型迁移内容
                    self.submit_assess(d, u, Lane.RT, trace)
                for mt in {m.memory_type for m in mems}:  # 向量索引里的配料表随之更新（读取时仍按 MySQL 重新判定）
                    self.submit_index(d, u, mt, [m.memory_id for m in mems if m.memory_type == mt], Lane.RT, trace)
            step("密级变化", f"原文 {item.item_id} 密级变严：下游 {len(segs)} 段、{len(mems)} 条记忆的配料表已立即收紧",
                 item_id=item.item_id, visibility=item.visibility, segment_labels=seg_labels, memory_labels=mem_labels)
        if not tightened:
            step("密级变化", f"原文 {item.item_id} 密级变宽：配料表暂时保持严的，重新生成后再放宽", item_id=item.item_id,
                 visibility=item.visibility)
        if item.in_observation:
            self._regenerate(item, trace, "visibility")

    def delete_user(self, d: str, u: str) -> None:
        step("注销", f"删除用户 {d}:{u} 的全部派生数据（记忆、脏标记、游标、配料表、段、素材线、事件、比对单、向量）")
        label_ids = list(self.labels.all_of(d, u)) if self.labels is not None else []
        for model in self.models:   # 记忆类型在外部存的东西（外部记忆框架的命名空间）先清
            model.on_user_deleted(UserKey(d, u), label_ids)
        for repo in (self.memories, self.dirty, self.cursors, self.attentions, self.labels, self.segments,
                     self.observations, self.life_events, self.social_graph):
            if repo is not None:
                repo.delete_user(d, u)
        if self.ctx.recognition is not None:
            self.ctx.recognition.ids_repo.delete_user(d, u)
        if self.ctx.retrieval is not None:
            self.ctx.retrieval.vectors.delete_user(d, u)

    # ---------------- 给策略用的上下文 ----------------
    def material_of(self, item: ItemRecord | None, obj: Any) -> str:
        """“这是什么素材”：kind/subtype + app、类型、Profile 类型配置、单条及会话标题/环境的说明（concepts §7）。"""
        from .segmentation import material_text
        scope = f"{obj.kind}/{obj.subtype}"
        profile = self.ctx.profiles.get(obj.owner_app_id)
        type_def = self.ctx.types.get(scope) or {}
        type_cfg = (profile.get("types") or {}).get(scope) or {}
        return material_text(item, obj.kind, obj.subtype, [
            profile.get("context"), type_def.get("context"), type_cfg.get("context")
        ])

    def user_offset(self, d: str, u: str) -> str:
        """用户现在在哪个时区（concepts · 时间和时区）：最近一段素材的时区；还没有素材时 UTC。
        “今天”“昨天”这类按用户当地日期算的地方用它，不写死某个时区。"""
        return self.segments.latest_offset(d, u, self.clock.now()) or timeutil.DEFAULT_OFFSET

    def persons(self, d: str, u: str, codes: Sequence[str]) -> dict[str, PersonCard]:
        try:
            return self.directory.cards(d, u, codes)
        except Exception:  # noqa: BLE001  人物表只是线索，查不到不影响生成
            step("人物表", "人物表查询失败，按代号继续", _level="WARNING", _exc=True, codes=list(codes))
            return {}

    def request_profiles(self, d: str, u: str, memory_type: str, requests, trace: str) -> None:
        """一种记忆的某个单元写成后投画像任务（要更新谁由记忆类型自己说）。画像只是附带的，投递失败不影响记忆本身。"""
        if not requests or self.ctx.person_profiles is None:
            return
        try:
            n = self.ctx.person_profiles.request(d, u, memory_type, requests, trace)
            step("画像供料", f"{memory_type} 请求更新 {sum(len(r.codes) for r in requests)} 个人的画像，投递 {n} 张画像任务",
                 memory_type=memory_type, requests=requests, submitted=n)
        except Exception as e:  # noqa: BLE001
            step("画像供料", "画像任务投递失败（不影响记忆本身）", _level="WARNING", _exc=True, requests=requests,
                 error=f"{type(e).__name__}: {e}")

    def person_profiles(self, d: str, u: str, codes: Sequence[str], as_of, dims=None) -> dict[str, dict[str, Any]]:
        try:
            return self.directory.profiles(d, u, codes, as_of, dims)
        except Exception:  # noqa: BLE001  画像只是背景，查不到照样生成
            step("画像", "画像查询失败，按没有画像继续", _level="WARNING", _exc=True, codes=list(codes), dims=dims)
            return {}
