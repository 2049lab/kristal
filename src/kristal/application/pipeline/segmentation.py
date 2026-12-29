"""T2 `observation.segment`（internals/pipeline.md §6.3）：把一条素材线上还没进段的素材全部切段、生成、提交。

对所有 kind 通用，具体怎么展开、切、渲染、理解、摘要都由这条 Observation 的 ObservationProfile 决定。
一次 T2 先调完模型（前置文件解包与多模态充实委托给 `media_prep.py`），再在一个事务里提交全部新段和被替代的段。

两个记号保证每个单元都有确定的去处：Item.received_version（已收进素材线的版本）和 Observation.pending（尾部缓冲的引用）。
删除墓碑按“覆盖成空”收进来：不展开单元，它参与的段作废、其余单元重切，提交时同一事务物理删除（concepts §6.7）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Sequence

from kristal.domain import timeutil
from kristal.domain.graph.directory import OTHERS
from kristal.domain.graph.persons import TOKEN
from kristal.domain.graph.reassign import apply_attributions
from kristal.domain.graph.repositories import SegmentPerson
from kristal.domain.models import ItemRecord, Pool, Stage, StageStatus
from kristal.domain.observation.background import background_of, section_paths, source_context_of, source_lines
from kristal.domain.observation.kinds.common import describe_material
from kristal.domain.observation.model import (Observation, RenderedSegment, Segment, SegmentDraft, TailState, Unit,
                                              UnitRef)
from kristal.domain.observation.profiles import ObservationProfile
from kristal.domain.observation.repositories import CommitBatch, ItemProgress
from kristal.domain.observation.strategies import UnderstandContext
from kristal.domain.ports import FileUnpacker, MediaAnalyzer, MediaDescriber, NoopFileUnpacker, NoopMediaAnalyzer, Task
from kristal.infrastructure.telemetry.logs import brief, step

from .media_prep import analyze_items_media, enrich_drafts_media, parallel_map, unpack_items_files
from .tasks import TaskHandler, TaskName

MAX_DRAFTS_PER_RUN = 20  # 一次 T2 最多生成几段【初值】：存量导入时任务时长有上界，其余放回尾部、立即再排一次


class SegmentObservation(TaskHandler):
    name = TaskName.SEGMENT
    pool = Pool.HEAVY  # 逐段理解需调用生成模型（单次最多 MAX_DRAFTS_PER_RUN 段）：进耗时池，不阻塞 T1/T3 与写索引

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str:
        return f"obs:{task.args['observation_id']}"  # 同一条素材线串行

    def run(self, task: Task) -> None:
        a = task.args
        d, u, oid = a["account_domain"], a["user_id"], a["observation_id"]
        ctx, rt = self.rt.ctx, self.rt
        obs = rt.observations.get(d, u, oid)
        if obs is None:
            step("0 读素材线", f"素材线 {oid} 已不存在，跳过")
            return
        profile = rt.profiles.find(obs.profile)
        now = rt.clock.now()
        if profile is None:
            unsettled = ctx.items.unsettled(d, u, oid)
            tombstones = [i for i in unsettled if i.deleted and i.received_version < i.version]
            superseded = {s.segment_id: s for s in rt.segments.using_items(d, u, [i.item_id for i in tombstones])} if tombstones else {}
            progress = [ItemProgress(i.item_id, i.version, StageStatus.SKIPPED, oid) for i in unsettled if not i.deleted]
            obs.pending, obs.tail_days = [], []
            changes = rt.segments.commit(CommitBatch(obs, [], list(superseded.values()), progress, tombstones))
            if superseded:
                ctx.people.index_segments(d, u, [], superseded)
            step("0 读素材线", f"素材线 {oid} 的规则包 {obs.profile!r} 已下线：清理墓碑 {len(tombstones)} 条、作废 {len(superseded)} 段、其余 {len(progress)} 条记为 skipped",
                 _level="WARNING", observation_id=oid, profile=obs.profile, changes=changes)
            if changes:
                rt.submit_assess(d, u, task.lane, task.trace)
            return

        # 1. 收新素材：前置文件解包 + 块级多模态充实（删除墓碑不解包、不展开单元，只用来找要作废的段并收尾物理清理）
        # 一并读出还停在 running 的原文：收尾时没在尾部缓冲里的都改成 done（重复的 T1、旧版本留下的状态在这里追平）
        unsettled = ctx.items.unsettled(d, u, oid)
        fresh = [i for i in unsettled if i.received_version < i.version]
        fresh_ids = {i.item_id for i in fresh}
        tombstones = [i for i in fresh if i.deleted]
        items: dict[str, ItemRecord] = {i.item_id: i for i in fresh if not i.deleted}
        unpacker: FileUnpacker | None = ctx.file_unpacker
        analyzer: MediaAnalyzer | None = ctx.media_analyzer
        unpacked_map = unpack_items_files(ctx, d, u, obs, profile, items, unpacker, task.trace)
        analyzed_map = analyze_items_media(ctx, d, u, obs, profile, items, analyzer, task.trace, unpacked_map)
        new_units: list[Unit] = []
        failed_empty_ids: set[str] = set()
        skipped_empty_ids: set[str] = set()
        for i in items.values():
            i_unpacked = unpacked_map.get(i.item_id)
            extracted = profile.units.extract_with_media(i, analyzed_map.get(i.item_id), i_unpacked)
            if extracted:
                new_units.extend(extracted)
                continue
            pend_f = profile.units.pending_files(i)
            unpacker_active = unpacker is not None and not isinstance(unpacker, NoopFileUnpacker)
            if pend_f and unpacker_active and not i_unpacked:
                failed_empty_ids.add(i.item_id)
                step("1 文件前置解包", f"原文 {i.item_id} 文件解包未能提取出任何可读结构，拒绝生成空壳段，标记为 failed",
                     _level="WARNING", item_id=i.item_id, version=i.version, kind=i.kind, subtype=i.subtype)
                continue
            pend_m = profile.units.pending_media(i, i_unpacked)
            if pend_m and analyzer is not None and not isinstance(analyzer, NoopMediaAnalyzer) \
                    and any(analyzer.enabled_for(m["media_type"]) for m in pend_m):
                failed_empty_ids.add(i.item_id)
                step("1 独立媒体理解", f"原文 {i.item_id} 未能提取出任何有效文本内容，拒绝生成空壳段，标记为 failed",
                     _level="WARNING", item_id=i.item_id, version=i.version, kind=i.kind, subtype=i.subtype)
            else:
                skipped_empty_ids.add(i.item_id)
        step("1 收新素材", f"素材线 {oid}（清洗规则包 {obs.profile}）：{len(unsettled)} 条原文还没收尾，其中 {len(fresh)} 条有新版本"
             f"（{len(tombstones)} 条是删除墓碑），展开成 {len(new_units)} 个新单元", observation=obs,
             unsettled=[{"item_id": i.item_id, "version": i.version, "received_version": i.received_version,
                         "processing": i.processing, "deleted": i.deleted} for i in unsettled],
             fresh_items=fresh, tombstones=[(i.item_id, i.version) for i in tombstones], new_units=new_units,
             failed_empty=sorted(failed_empty_ids))

        # 2. 被覆盖 / 重新生成 / 删除的原文：来自它的旧段作废，旧段里别的原文的单元拉回工作集
        superseded: dict[str, Segment] = {s.segment_id: s for s in rt.segments.using_items(d, u, list(fresh_ids))}
        # 3. 新单元挨着的已闭合段要重切（段要接着往下长 / 插到中间）
        if new_units:
            lo = min(x.at for x in new_units) - timedelta(days=1)
            hi = max(x.end for x in new_units) + timedelta(days=1)
            closed = rt.segments.of_observation(d, u, oid, lo, hi)
            for s in profile.segmentation.affected(closed, new_units):
                superseded[s.segment_id] = s

        step("2 找要重切的段", f"{len(superseded)} 段要作废重切（来自被覆盖、重新生成、删除的原文，或挨着新单元）"
             if superseded else "没有要重切的已闭合段", superseded=list(superseded.values()))

        # 4. 工作集 = 尾部缓冲 + 新单元 + 拉回的单元（来自没变的原文，按引用重新展开）
        keep_refs = [r for r in obs.pending if r.item_id not in fresh_ids]
        keep_refs += [r for s in superseded.values() for r in s.unit_refs if r.item_id not in fresh_ids]
        need = {r.item_id for r in keep_refs} - set(items)
        if need:
            fetched = ctx.items.get_many(d, u, list(need))
            items.update(fetched)
            more_unpacked = unpack_items_files(ctx, d, u, obs, profile, fetched, unpacker, task.trace)
            unpacked_map.update(more_unpacked)
            analyzed_map.update(analyze_items_media(ctx, d, u, obs, profile, fetched, analyzer, task.trace, unpacked_map))
        work: dict[UnitRef, Unit] = {x.ref: x for x in new_units}
        wanted = {(r.item_id, r.locator, r.seq) for r in keep_refs}
        for iid in {r.item_id for r in keep_refs}:
            it = items.get(iid)
            if it is None:
                continue  # 原文被删了：它的单元自然消失
            for x in profile.units.extract_with_media(it, analyzed_map.get(iid), unpacked_map.get(iid)):
                if (x.item_id, x.ref.locator, x.ref.seq) in wanted:
                    work[x.ref] = x
        if work:
            attrs, me_id = ctx.people.speakers_of(d, u, {x.item_id for x in work.values()})
            if attrs:
                work = {x.ref: x for x in apply_attributions(work.values(), attrs, me_id)}
            codes = {x.speaker for x in work.values() if x.speaker and x.speaker.startswith("p_")}
            bogus = {c for c, p in ctx.people.lookup(d, u, codes).items() if p is None} if codes else set()
            if bogus:
                work = {r: replace(x, speaker=(x.speaker_tag or OTHERS), speaker_name=None) if x.speaker in bogus else x
                        for r, x in work.items()}
            step("4 工作集", f"工作集 {len(work)} 个单元：尾部缓冲和被拉回的引用 {len(keep_refs)} 个、新单元 {len(new_units)} 个；"
                 f"说话人按归属表改写 {len(attrs) if attrs else 0} 条，不存在的人物代号 {sorted(bogus)} 写成“其他人”",
                 pending_refs=obs.pending, keep_refs=keep_refs, attributions=attrs, me_id=me_id, bogus_codes=bogus,
                 work=list(work.values()))

        # 5. 切段；和被替代的段完全一样的草稿不重新生成（重切了但没变：省一次模型调用，段保持不变）
        force_close = bool(a.get("force_close"))
        if force_close and work:
            horizon = max((now, *(x.end for x in work.values()))) + timedelta(days=30)
            plan = profile.segmentation.plan(list(work.values()), TailState(None), horizon)
        else:
            plan = profile.segmentation.plan(list(work.values()), TailState(obs.last_arrival_at), now)
        if plan.tail and superseded:
            tail_end = max(x.end for x in plan.tail)
            later = [s for s in rt.segments.of_observation(d, u, oid, tail_end, tail_end + timedelta(days=2))
                     if not s.superseded and s.segment_id not in superseded and s.start_at >= tail_end]
            if later:
                step("5 切段", f"重切的是中间的段：后面还有 {len(later)} 段没受影响，这一截尾部立即闭合", observation_id=oid,
                     tail_units=plan.tail, later_segments=[x.segment_id for x in later])
                plan = profile.segmentation.plan(list(work.values()), TailState(None), tail_end + timedelta(days=30))
        old_by_key = {s.segment_key: s for s in superseded.values()}
        drafts: list[SegmentDraft] = []
        for dr in plan.closed:
            key = dr.key(oid)
            if key in old_by_key:
                superseded.pop(old_by_key[key].segment_id, None)
            else:
                drafts.append(dr)
        drafts.sort(key=lambda x: (x.start, min(u.seq for u in x.units)))
        deferred = drafts[MAX_DRAFTS_PER_RUN:]
        drafts = drafts[:MAX_DRAFTS_PER_RUN]
        step("5 切段", f"切出 {len(plan.closed)} 段闭合的：{len(plan.closed) - len(drafts) - len(deferred)} 段和旧段完全一样（不重新生成），"
             f"这次生成 {len(drafts)} 段，{len(deferred)} 段留到下一次；尾部 {len(plan.tail)} 个单元等后续素材",
             closed=plan.closed, drafts=drafts, deferred=deferred, tail=plan.tail,
             still_superseded=sorted(superseded))

        # 6. 渲染、对话内嵌媒体描述与理解（统一块级管线已在步骤 1 完成多模态充实，仅轮次管线在此补齐内嵌描述）
        kept_segs = sorted((s for s in rt.segments.query_user(d, u, observation_ids=[oid], light=True)
                            if s.segment_id not in superseded), key=lambda s: (s.start_at, s.seq, s.segment_id))
        sup_seqs = sorted(s.seq for s in superseded.values())
        base_seq = (max(s.seq for s in kept_segs) + 1) if kept_segs else 0
        seqs = sup_seqs if len(sup_seqs) == len(drafts) else range(base_seq, base_seq + len(drafts))
        describer: MediaDescriber | None = ctx.media_describer
        enriched_drafts = (
            list(drafts) if hasattr(profile.units, "raw_blocks")
            else enrich_drafts_media(ctx, d, u, drafts, describer, task.trace)
        )
        rendered = [profile.renderer.render(edr) for edr in enriched_drafts]
        new_segments = self._understand(obs, profile, items, drafts, rendered, seqs, kept_segs, sorted(superseded), now,
                                        task.trace)
        if new_segments:
            rt.labels.ensure(d, u, [s.label for s in new_segments])

        # 7. 记号：尾部缓冲、原文进度
        waiting = [u for d in deferred for u in d.units] + list(plan.tail)
        obs.pending = [u.ref for u in waiting]
        obs.tail_days = sorted({timeutil.local_day(u.at, u.utc_offset).isoformat() for u in waiting})
        arrivals = [timeutil.parse(i.updated_at) for i in fresh if not i.deleted]  # 删除不算新到达
        if arrivals:
            obs.last_arrival_at = max([*arrivals, *([obs.last_arrival_at] if obs.last_arrival_at else [])])
        for x in work.values():
            obs.stretch(x.at, x.end)
        tail_items = {r.item_id for r in obs.pending}
        for i in unsettled:
            if not i.deleted:
                items.setdefault(i.item_id, i)
        progress, done_now, failed_now = [], [], []
        for iid, it in items.items():
            if iid in failed_empty_ids:
                progress.append(ItemProgress(iid, it.version, StageStatus.FAILED, oid))
                if it.processing.get(Stage.SEGMENTING) is not StageStatus.FAILED:
                    failed_now.append(it)
                continue
            if iid in skipped_empty_ids:
                progress.append(ItemProgress(iid, it.version, StageStatus.SKIPPED, oid))
                continue
            if iid not in fresh_ids and iid not in tail_items and it.processing.get(Stage.SEGMENTING) is StageStatus.DONE:
                continue
            status = StageStatus.RUNNING if iid in tail_items else StageStatus.DONE
            received = it.version if iid in fresh_ids else it.received_version
            progress.append(ItemProgress(iid, received, status, oid))
            if status is StageStatus.DONE and it.processing.get(Stage.SEGMENTING) is not StageStatus.DONE:
                done_now.append(it)
        changes = rt.segments.commit(CommitBatch(obs, new_segments, list(superseded.values()), progress, tombstones))
        # 段的人物索引（合并、订正后找要重写的段，画像找某人出现过的叙事都靠它）：提交之后写，重复写幂等
        ctx.people.index_segments(d, u, [SegmentPerson(x.segment_id, code, int(x.start_at.timestamp() * 1000))
                                         for x in new_segments for code in dict.fromkeys(x.persons)
                                         if code.startswith("p_")], superseded)
        for it in done_now:
            ctx.add_change(d, u, {it.owner_app_id}, {"type": "processing.completed", "item_id": it.item_id,
                                                     "version": it.version, "stage": Stage.SEGMENTING}, "items")
        for it in failed_now:
            ctx.add_change(d, u, {it.owner_app_id}, {"type": "processing.failed", "item_id": it.item_id,
                                                     "version": it.version, "stage": Stage.SEGMENTING}, "items")
        step("7 提交", f"提交：新段 {len(new_segments)}、作废 {len(superseded)}、原文进度 {len(progress)} 条（其中 {len(done_now)} 条完成），"
             f"物理删除墓碑 {len(tombstones)} 条，revision {[c.revision for c in changes]}；尾部 {len(obs.pending)} 个单元",
             new_segment_ids=[x.segment_id for x in new_segments], superseded_ids=sorted(superseded), progress=progress,
             purged=[(i.item_id, i.version) for i in tombstones],
             changes=changes, done_items=[(i.item_id, i.version) for i in done_now], pending=obs.pending,
             tail_days=obs.tail_days, last_arrival_at=obs.last_arrival_at, state=obs.state)

        # 8. 下游：有新的 revision 就唤醒认知评估（T2.5）进而唤醒各记忆消费者；尾部非空就过一会儿再来看能不能闭合
        if changes:
            step("8 下游", "有新的 revision：唤醒认知切面评估（T2.5）", revisions=[c.revision for c in changes])
            rt.submit_assess(d, u, task.lane, task.trace)
        if deferred:
            step("8 下游", f"还有 {len(deferred)} 段闭合的没生成：立即再排一次 T2")
            rt.submit_segment(d, u, oid, task.lane, task.trace)
        elif plan.tail:
            wait = profile.segmentation.wake_after(plan.tail, TailState(obs.last_arrival_at), now)
            step("8 下游", f"尾部还有 {len(plan.tail)} 个单元：{wait:.0f} 秒后再来看能不能闭合", wait_seconds=wait)
            rt.submit_segment(d, u, oid, task.lane, task.trace, delay=wait)

    def _understand(self, obs: Observation, profile: ObservationProfile, items: dict[str, ItemRecord],
                    drafts: Sequence[SegmentDraft], rendered: Sequence[RenderedSegment], seqs: Sequence[int],
                    kept: Sequence[Segment], superseded_ids: list[str], now: datetime, trace: str) -> list[Segment]:
        """逐段理解成 Segment。默认一段一段来，后一段的前情里有前一段；规则包声明 parallel_understand 的（文档）各段并发，
        前情只有这次之前的段，另给每一段它所在的章节。"""
        d, u, rt = obs.account_domain, obs.user_id, self.rt
        codes = dict.fromkeys([*(c for r in rendered for c in r.persons),
                               *(c for s in kept for c in s.person_codes(False))])
        cards = rt.persons(d, u, list(codes)) if codes else {}
        parallel = profile.parallel_understand and len(drafts) > 1
        sections = section_paths([r.text for r in rendered]) if parallel else [""] * len(drafts)

        def one(n: int, earlier_pool: Sequence[Segment]) -> Segment:
            draft, r, seq = drafts[n], rendered[n], seqs[n]
            own = [items[s["item_id"]] for s in r.sources if s["item_id"] in items]
            source_context = source_context_of(own, (e.get("role") for e in r.entries))
            position = f"共 {len(drafts)} 段，这是第 {n + 1} 段" + (f"，接在“{sections[n]}”下面" if sections[n] else "") if parallel else ""
            earlier = sorted(
                (s for s in earlier_pool if (s.start_at, s.seq) < (r.start, seq)),
                key=lambda s: (s.start_at, s.seq, s.segment_id),
            )
            context = UnderstandContext(
                rt.material_of(own[0] if own else None, obs),
                source_lines(source_context, rt.ctx.app_name(obs.owner_app_id), own[0].metadata if own else None, position),
                background_of(earlier, r.label.visibility), cards, trace)
            step("6 渲染", f"第 {n + 1}/{len(drafts)} 段渲染完成：{timeutil.iso(r.start)} ~ {timeutil.iso(r.end)}，"
                 f"{len(r.entries)} 条，{len(r.text)} 字，前情 {len(context.background)} 字", draft=draft, rendered=r, context=context)
            und = profile.understander.understand(r, context)
            seg_persons = list(dict.fromkeys([
                *r.persons,
                *(c for t in (und.title, und.summary, *und.points) for c in TOKEN.findall(t or "")),
            ]))
            key = draft.key(obs.observation_id)
            seg = Segment(Segment.segment_id_of(key), key, d, u, obs.observation_id, obs.owner_app_id, obs.kind, obs.subtype,
                          r.start, r.end, r.utc_offset, r.entries, r.text, und.title, und.summary, list(und.tags),
                          r.sources, seg_persons, r.label.label_id(d, u), r.label, draft.refs, r.person_hints,
                          supersedes=superseded_ids, created_at=timeutil.iso(now), points=list(und.points),
                          source_context=source_context, seq=seq)
            step("6 理解", f"第 {n + 1}/{len(drafts)} 段理解完成：{seg.segment_id}「{brief(und.title)}」，{len(und.points)} 条要点",
                 understanding=und, segment=seg)
            return seg

        if parallel:
            return parallel_map(lambda n: one(n, kept), range(len(drafts)))
        out: list[Segment] = []
        for n in range(len(drafts)):
            out.append(one(n, [*kept, *out]))
        return out

    def on_poison(self, task: Task, error: BaseException) -> None:
        """反复失败的素材线：这条线上还在进行中的原文标记失败，对外可见（processing.segmenting = failed）。
        删除墓碑不标 failed（对外已删除，标 failed 会让巡检和 flush 不再重试撤回）：保持 pending 等下次恢复。"""
        a, ctx = task.args, self.rt.ctx
        failed = [i for i in ctx.items.unreceived(a["account_domain"], a["user_id"], a["observation_id"])
                  if not i.deleted]
        step("反复失败", f"素材线 {a['observation_id']} 反复失败：上面还在处理中的 {len(failed)} 条原文标记为 failed", _level="ERROR",
             items=[(i.item_id, i.version) for i in failed], error=f"{type(error).__name__}: {error}")
        for it in failed:
            if ctx.items.set_segmenting(it, StageStatus.FAILED):
                ctx.add_change(it.account_domain, it.user_id, {it.owner_app_id},
                               {"type": "processing.failed", "item_id": it.item_id, "version": it.version,
                                "stage": Stage.SEGMENTING}, "items")


def material_text(item: ItemRecord | None, kind: str, subtype: str, contexts: list[dict[str, Any] | None]) -> str:
    return describe_material(kind, subtype, [*contexts, item.context if item else None])
