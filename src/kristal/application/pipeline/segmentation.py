"""T2 `observation.segment`（internals/pipeline.md §6.3）：把一条素材线上还没进段的素材全部切段、生成、提交。

对所有 kind 通用，具体怎么展开、切、渲染、理解、摘要都由这条 Observation 的 ObservationProfile 决定。
一次 T2 先调完模型（前置文件解包与多模态充实委托给 `media_prep.py`），再在一个事务里提交全部新段和被替代的段。

两个记号保证每个单元都有确定的去处：Item.received_version（已收进素材线的版本）和 Observation.pending（尾部缓冲的引用）。
删除墓碑按“覆盖成空”收进来：不展开单元，它参与的段作废、其余单元重切，提交时同一事务物理删除（concepts §6.7）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

from kristal.domain import timeutil
from kristal.domain.graph.directory import OTHERS
from kristal.domain.graph.reassign import apply_attributions
from kristal.domain.graph.repositories import SegmentPerson
from kristal.domain.models import ItemRecord, Pool, Stage, StageStatus
from kristal.domain.observation.kinds.common import describe_material
from kristal.domain.observation.model import Segment, SegmentDraft, TailState, Unit, UnitRef
from kristal.domain.observation.repositories import CommitBatch, ItemProgress
from kristal.domain.observation.strategies import UnderstandContext
from kristal.domain.ports import FileUnpacker, MediaAnalyzer, MediaDescriber, NoopFileUnpacker, NoopMediaAnalyzer, Task
from kristal.infrastructure.telemetry.logs import step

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
        profile = rt.profiles.get(obs.profile)
        now = rt.clock.now()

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
        kept_segs = [s for s in rt.segments.of_observation(d, u, oid, now - timedelta(days=36500), now + timedelta(days=36500))
                     if s.segment_id not in superseded]
        if not superseded:
            state = obs.state
        else:
            state = profile.builder.rebuild(kept_segs)
            state.media_cache = dict(obs.state.media_cache)
        material = rt.material_of(items.get(next(iter(items))) if items else None, obs)
        sup_seqs = sorted(s.seq for s in superseded.values())
        base_seq = (max(s.seq for s in kept_segs) + 1) if kept_segs else 0
        describer: MediaDescriber | None = ctx.media_describer
        enriched_drafts = (
            list(drafts) if hasattr(profile.units, "raw_blocks")
            else enrich_drafts_media(ctx, d, u, drafts, describer, task.trace)
        )
        rendered_list = [profile.renderer.render(edr) for edr in enriched_drafts]
        all_person_codes = list(dict.fromkeys(c for r in rendered_list for c in r.persons))
        shared_cards = rt.persons(d, u, all_person_codes) if all_person_codes else {}

        new_segments: list[Segment] = []
        if profile.parallel_understand and len(drafts) > 1:
            base_progress_by_vis = {r.label.visibility: profile.builder.context_for(state, r.label.visibility)
                                    for r in rendered_list}
            for n, (dr, r) in enumerate(zip(drafts, rendered_list), 1):
                step("6 渲染", f"第 {n}/{len(drafts)} 段渲染完成：{timeutil.iso(r.start)} ~ {timeutil.iso(r.end)}，"
                     f"{len(r.entries)} 条，{len(r.text)} 字", draft=dr, rendered=r, material=material,
                     progress=base_progress_by_vis[r.label.visibility])

            def _understand_one(pair: tuple[int, Any]) -> Any:
                _, r_item = pair
                cards = {c: shared_cards[c] for c in r_item.persons if c in shared_cards}
                return profile.understander.understand(
                    r_item, UnderstandContext(material, base_progress_by_vis[r_item.label.visibility], cards, task.trace)
                )

            understandings = parallel_map(_understand_one, list(enumerate(rendered_list)))
            for n, (dr, r, und) in enumerate(zip(drafts, rendered_list, understandings), 1):
                key = dr.key(oid)
                seq = sup_seqs[n - 1] if sup_seqs and len(sup_seqs) == len(drafts) else base_seq + n - 1
                seg = Segment(Segment.segment_id_of(key), key, d, u, oid, obs.owner_app_id, obs.kind, obs.subtype,
                              r.start, r.end, r.utc_offset, r.entries, r.text, und.title, und.summary, list(und.tags),
                              r.sources, r.persons, r.label.label_id(d, u), r.label, dr.refs,
                              r.person_hints, supersedes=sorted(superseded), created_at=timeutil.iso(now),
                              understanding=und.extra(), seq=seq)
                new_segments.append(seg)
                state = profile.builder.absorb(state, seg)
                step("6 理解", f"第 {n}/{len(drafts)} 段理解完成：{seg.segment_id}「{und.title}」", understanding=und, segment=seg)
        else:
            for n, (dr, r) in enumerate(zip(drafts, rendered_list), 1):
                progress = profile.builder.context_for(state, r.label.visibility)
                step("6 渲染", f"第 {n}/{len(drafts)} 段渲染完成：{timeutil.iso(r.start)} ~ {timeutil.iso(r.end)}，"
                     f"{len(r.entries)} 条，{len(r.text)} 字", draft=dr, rendered=r, material=material, progress=progress)
                cards = {c: shared_cards[c] for c in r.persons if c in shared_cards}
                und = profile.understander.understand(r, UnderstandContext(material, progress, cards, task.trace))
                key = dr.key(oid)
                seq = sup_seqs[n - 1] if sup_seqs and len(sup_seqs) == len(drafts) else base_seq + n - 1
                seg = Segment(Segment.segment_id_of(key), key, d, u, oid, obs.owner_app_id, obs.kind, obs.subtype,
                              r.start, r.end, r.utc_offset, r.entries, r.text, und.title, und.summary, list(und.tags),
                              r.sources, r.persons, r.label.label_id(d, u), r.label, dr.refs,
                              r.person_hints, supersedes=sorted(superseded), created_at=timeutil.iso(now),
                              understanding=und.extra(), seq=seq)
                new_segments.append(seg)
                state = profile.builder.absorb(state, seg)
                step("6 理解", f"第 {n}/{len(drafts)} 段理解完成：{seg.segment_id}「{und.title}」", understanding=und, segment=seg)
        if new_segments:
            rt.labels.ensure(d, u, [s.label for s in new_segments])

        # 7. 记号：尾部缓冲、原文进度
        obs.state = state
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
             tail_days=obs.tail_days, last_arrival_at=obs.last_arrival_at, state=state)

        # 8. 下游：有新的 revision 就唤醒每个记忆类型的消费者；尾部非空就过一会儿再来看能不能闭合
        if changes:
            step("8 下游", "有新的 revision：唤醒每种记忆类型的消费（T3）", revisions=[c.revision for c in changes])
            rt.submit_consume(d, u, task.lane, task.trace)
        if deferred:
            step("8 下游", f"还有 {len(deferred)} 段闭合的没生成：立即再排一次 T2")
            rt.submit_segment(d, u, oid, task.lane, task.trace)
        elif plan.tail:
            wait = profile.segmentation.wake_after(plan.tail, TailState(obs.last_arrival_at), now)
            step("8 下游", f"尾部还有 {len(plan.tail)} 个单元：{wait:.0f} 秒后再来看能不能闭合", wait_seconds=wait)
            rt.submit_segment(d, u, oid, task.lane, task.trace, delay=wait)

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


def _payload_meta_context(item: ItemRecord | None) -> dict[str, Any] | None:
    if item is None or not isinstance(item.payload, dict):
        return None
    bits: list[str] = []
    title = item.payload.get("title")
    if isinstance(title, str) and title.strip():
        bits.append(f"标题：{title.strip()[:120]}")
    author = item.payload.get("author")
    if isinstance(author, str) and author.strip():
        bits.append(f"作者：{author.strip()[:80]}")
    url = item.payload.get("url")
    if isinstance(url, str) and url.strip():
        bits.append(f"链接：{url.strip()[:160]}")
    ci = item.payload.get("context_info")
    if isinstance(ci, dict):
        env_bits = [f"{k}={str(ci[k]).strip()[:120]}" for k in ("cwd", "git_branch", "location", "project")
                    if isinstance(ci.get(k), str) and str(ci[k]).strip()]
        if env_bits:
            bits.append("环境：" + "，".join(env_bits))
    return {"description": "；".join(bits)} if bits else None


def material_text(item: ItemRecord | None, kind: str, subtype: str, contexts: list[dict[str, Any] | None]) -> str:
    extra = [item.context, _payload_meta_context(item)] if item else []
    return describe_material(kind, subtype, contexts + extra)
