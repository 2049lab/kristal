"""T1 `item.process`（internals/pipeline.md §6.1）：一条原文的一个版本 → 判定密级 → 选清洗规则包 → 挂到素材线 → 投递 T2。

只改原文的状态字段（set_segmenting，不整行写回），不改内容、不复制；对所有 kind 通用，具体怎么清洗由 ObservationProfile 决定。
重复的便签不重做：这一版已完成 / 已失败 → 结束；已归入素材线还在处理中、或是删除墓碑 → 只唤醒 T2。
没有配置生产链路时，process_item 做同步的最小处理（只判定密级，segmenting = skipped）。
"""

from __future__ import annotations

from kristal.domain.graph.bindings import declared_speakers
from kristal.domain.models import STAGES, ItemRecord, Stage, StageStatus
from kristal.domain.observation.model import Observation
from kristal.domain.ports import NoopFileUnpacker, Task
from kristal.infrastructure.telemetry.logs import step

from ..support import AppContext
from .tasks import LockBusy, TaskHandler, TaskName, acquire_short

BIND_LOCK_TTL = 60  # 秒：比对和回填只读写表，远小于这个时间


def _completed(ctx: AppContext, item: ItemRecord, stage: Stage) -> None:
    ctx.add_change(item.account_domain, item.user_id, {item.owner_app_id},
                   {"type": "processing.completed", "item_id": item.item_id, "version": item.version, "stage": stage},
                   "items")


def process_item(ctx: AppContext, item: ItemRecord, stages: tuple[Stage, ...] = STAGES) -> None:
    if Stage.SEGMENTING in stages:
        item.processing[Stage.SEGMENTING] = StageStatus.SKIPPED
    ok = ctx.items.update(item, item.version)
    step("同步处理", f"没有配置生产链路：原文 {item.item_id} 不进入观察层，segmenting 记为 skipped", item_id=item.item_id,
         version=item.version, stages=stages, processing=item.processing, saved=ok)


class ItemProcess(TaskHandler):
    name = TaskName.ITEM

    def __init__(self, rt):
        self.rt = rt  # PipelineRuntime

    def run(self, task: Task) -> None:
        a, rt = task.args, self.rt
        ctx = rt.ctx
        item = ctx.items.get(a["account_domain"], a["user_id"], a["item_id"], with_deleted=True)
        if item is None or item.version != a["version"]:
            step("1 读原文", "便签上的版本已过期或原文已删除，结束（新版本有自己的便签）", args=a,
                 current_version=item.version if item else None)
            return
        if item.deleted:
            self._tombstone(item, task)
            return
        step("1 读原文", f"读到原文 {item.item_id} 第 {item.version} 版（{item.kind}/{item.subtype}）", item=item)
        # 同版本的重复便签（巡检补发、消息重投）：这一版已经处理过就不重做。版本号只挡得住旧版本的便签
        status = item.processing.get(Stage.SEGMENTING)
        if status in (StageStatus.DONE, StageStatus.FAILED):
            step("1 读原文", f"这一版已有结论（segmenting={status}），重复的便签直接结束", item_id=item.item_id,
                 version=item.version, processing=item.processing)
            return
        if status is StageStatus.RUNNING and item.observation_id:
            step("1 读原文", f"已归入素材线 {item.observation_id}，只唤醒 T2", item_id=item.item_id,
                 observation_id=item.observation_id)
            rt.submit_segment(item.account_domain, item.user_id, item.observation_id, task.lane, task.trace)
            return
        profile = rt.profiles.select(item)
        units = profile.units.extract(item) if profile else []
        need_files = profile.units.pending_files(item) if (profile and not units) else []
        unpacker = ctx.file_unpacker
        can_unpack = bool(need_files and unpacker is not None and not isinstance(unpacker, NoopFileUnpacker))
        need_media = profile.units.pending_media(item) if (profile and not units and not can_unpack) else []
        analyzer = ctx.media_analyzer
        can_analyze = bool(need_media and analyzer is not None
                           and any(analyzer.enabled_for(m["media_type"]) for m in need_media))
        if not units and not can_unpack and not can_analyze:
            reason = "没有匹配的清洗规则包" if profile is None else "没有可进入观察层的内容（且未启用对应解包/分析器）"
            ctx.items.set_segmenting(item, StageStatus.SKIPPED)
            step("2 选清洗规则包", f"不进入观察层：{reason}，segmenting 记为 skipped", item_id=item.item_id, scope=item.scope,
                 profile=profile.name if profile else None, reason=reason)
            return
        detail = (
            f"展开成 {len(units)} 个单元"
            if units
            else (f"含 {len(need_files)} 个待前置解包文件，交由 T2 解析" if can_unpack
                  else f"含 {len(need_media)} 个待多模态分析块，交由 T2 解析")
        )
        step("2 选清洗规则包", f"用清洗规则包 {profile.name}，{detail}",
             item_id=item.item_id, profile=profile.name, units=units,
             pending_files_count=len(need_files), pending_media_count=len(need_media))
        thread = profile.threads.thread_of(item)
        oid = Observation.id_of(item.account_domain, item.user_id, item.owner_app_id, thread)
        if declared_speakers(str(item.kind), item.payload):
            # 说话人标签 → 人物（concepts §8.3）：同一条素材线的比对串行；锁被占着就退避重投（这时还没挂到素材线，重投会重新比对）
            lock = acquire_short(rt.dispatcher.locker, f"bind:{item.account_domain}:{item.user_id}:{oid}", BIND_LOCK_TTL)
            if lock is None:
                raise LockBusy(f"bind:{oid}")
            try:
                ctx.people.bind_speakers(item, lambda: ctx.items.of_observation(item.account_domain, item.user_id, oid),
                                         task.trace)
            finally:
                lock.release()
        obs = rt.observations.upsert(Observation(
            Observation.id_of(item.account_domain, item.user_id, item.owner_app_id, thread), item.account_domain,
            item.user_id, item.owner_app_id, item.kind, item.subtype, thread, profile.name))
        if not ctx.items.set_segmenting(item, StageStatus.RUNNING, obs.observation_id):
            step("3 挂到素材线", "原文在处理期间被覆盖，或已被另一张便签推进，结束", item_id=item.item_id,
                 version=item.version, observation_id=obs.observation_id)
            return
        step("3 挂到素材线", f"归入素材线 {obs.observation_id}（thread {thread}），segmenting 记为 running，唤醒 T2",
             item_id=item.item_id, version=item.version, thread=thread, observation=obs, lane=task.lane)
        rt.submit_segment(item.account_domain, item.user_id, obs.observation_id, task.lane, task.trace)

    def _tombstone(self, item: ItemRecord, task: Task) -> None:
        """删除墓碑（巡检补发的便签）：只唤醒它所在素材线的 T2，由 T2 作废它参与的段、重切后物理删除（concepts §6.7）。
        墓碑只打在已归入素材线的原文上，所以一定有 observation_id。"""
        step("1 读原文", f"原文 {item.item_id} 已删除（墓碑第 {item.version} 版）：唤醒素材线 {item.observation_id} 的 T2 撤回",
             item_id=item.item_id, version=item.version, observation_id=item.observation_id)
        self.rt.submit_segment(item.account_domain, item.user_id, item.observation_id, task.lane, task.trace)

    def on_poison(self, task: Task, error: BaseException) -> None:
        a, ctx = task.args, self.rt.ctx
        item = ctx.items.get(a["account_domain"], a["user_id"], a["item_id"])
        if item is None or item.version != a["version"]:
            return
        if ctx.items.set_segmenting(item, StageStatus.FAILED):
            ctx.add_change(item.account_domain, item.user_id, {item.owner_app_id},
                           {"type": "processing.failed", "item_id": item.item_id, "version": item.version,
                            "stage": Stage.SEGMENTING}, "items")
            step("反复失败", f"原文 {item.item_id} 第 {item.version} 版标记为 failed，发 processing.failed", _level="ERROR",
                 item_id=item.item_id, version=item.version, error=f"{type(error).__name__}: {error}")
