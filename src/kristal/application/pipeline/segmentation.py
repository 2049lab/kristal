"""T2 `observation.segment`（internals/pipeline.md §6.3）：把一条素材线上还没进段的素材全部切段、生成、提交。

对所有 kind 通用，具体怎么展开、切、渲染、理解、摘要都由这条 Observation 的 ObservationProfile 决定。
一次 T2 先调完模型，再在一个事务里提交全部新段和被替代的段（事务里不做慢操作）。

两个记号保证每个单元都有确定的去处：Item.received_version（已收进素材线的版本）和 Observation.pending（尾部缓冲的引用）。
"""

from __future__ import annotations

import concurrent.futures
import contextvars
from dataclasses import replace
from datetime import timedelta
from typing import Any, Callable, Sequence, TypeVar

from kristal.domain import timeutil
from kristal.domain.graph.directory import OTHERS
from kristal.domain.graph.reassign import apply_attributions
from kristal.domain.graph.repositories import SegmentPerson
from kristal.domain.models import ItemRecord, Stage, StageStatus
from kristal.domain.observation.kinds.common import describe_material
from kristal.domain.observation.model import Segment, SegmentDraft, TailState, Unit, UnitRef
from kristal.domain.observation.repositories import CommitBatch, ItemProgress
from kristal.domain.observation.strategies import UnderstandContext
from kristal.domain.ports import MediaDescribeInput, MediaDescriber, NoopMediaDescriber, Task
from kristal.infrastructure.telemetry.logs import step

from .tasks import TaskHandler, TaskName

MAX_DRAFTS_PER_RUN = 20  # 一次 T2 最多生成几段【初值】：存量导入时任务时长有上界，其余放回尾部、立即再排一次
MAX_INLINE_DESCRIBE_BYTES = 25 * 1024 * 1024  # 单次送入多模态描述器的媒体体积上限【初值】
MAX_T2_CONCURRENCY = 8   # 单次 T2 内多模态描述与静态文档多段理解的最大并发工作线程数（底层另受模型 endpoint.concurrency 限流）
_T = TypeVar("_T")
_R = TypeVar("_R")


def _parallel_map(fn: Callable[[_T], _R], items: Sequence[_T], max_workers: int = MAX_T2_CONCURRENCY) -> list[_R]:
    """有界并发执行并透传 contextvars（确保子线程日志与 Langfuse 继承同一 trace_id）；单元素直接当前线程执行零开销。"""
    if not items:
        return []
    if len(items) == 1 or max_workers <= 1:
        return [fn(items[0])] if len(items) == 1 else [fn(x) for x in items]
    workers = min(max_workers, len(items))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(contextvars.copy_context().run, fn, item) for item in items]
        return [f.result() for f in futs]


class SegmentObservation(TaskHandler):
    name = TaskName.SEGMENT

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        return f"obs:{task.args['observation_id']}"

    def run(self, task: Task) -> None:
        a, rt = task.args, self.rt
        ctx = rt.ctx
        d, u, oid = a["account_domain"], a["user_id"], a["observation_id"]
        obs = rt.observations.get(d, u, oid)
        if obs is None:
            step("1 收新素材", f"素材线 {oid} 不存在（用户已注销？），结束", observation_id=oid)
            return
        profile = rt.profiles.get(obs.profile)
        now = rt.clock.now()

        # 1. 收新素材：新写入的、被覆盖的、要重新生成的
        # 一并读出还停在 running 的原文：收尾时没在尾部缓冲里的都改成 done（重复的 T1、旧版本留下的状态在这里追平）
        unsettled = ctx.items.unsettled(d, u, oid)
        fresh = [i for i in unsettled if i.received_version < i.version]
        fresh_ids = {i.item_id for i in fresh}
        items: dict[str, ItemRecord] = {i.item_id: i for i in fresh}
        new_units = [x for i in fresh for x in profile.units.extract(i)]
        step("1 收新素材", f"素材线 {oid}（清洗规则包 {obs.profile}）：{len(unsettled)} 条原文还没收尾，其中 {len(fresh)} 条有新版本，"
             f"展开成 {len(new_units)} 个新单元", observation=obs,
             unsettled=[{"item_id": i.item_id, "version": i.version, "received_version": i.received_version,
                         "processing": i.processing} for i in unsettled],
             fresh_items=fresh, new_units=new_units)

        # 2. 被覆盖 / 重新生成的原文：来自它的旧段作废，旧段里别的原文的单元拉回工作集
        superseded: dict[str, Segment] = {s.segment_id: s for s in rt.segments.using_items(d, u, list(fresh_ids))}
        # 3. 新单元挨着的已闭合段要重切（段要接着往下长 / 插到中间）
        if new_units:
            lo = min(x.at for x in new_units) - timedelta(days=1)
            hi = max(x.end for x in new_units) + timedelta(days=1)
            closed = rt.segments.of_observation(d, u, oid, lo, hi)
            for s in profile.segmentation.affected(closed, new_units):
                superseded[s.segment_id] = s

        step("2 找要重切的段", f"{len(superseded)} 段要作废重切（来自被覆盖、重新生成的原文，或挨着新单元）"
             if superseded else "没有要重切的已闭合段", superseded=list(superseded.values()))

        # 4. 工作集 = 尾部缓冲 + 新单元 + 拉回的单元（来自没变的原文，按引用重新展开）
        keep_refs = [r for r in obs.pending if r.item_id not in fresh_ids]
        keep_refs += [r for s in superseded.values() for r in s.unit_refs if r.item_id not in fresh_ids]
        need = {r.item_id for r in keep_refs} - set(items)
        items.update(ctx.items.get_many(d, u, list(need)))
        work: dict[UnitRef, Unit] = {x.ref: x for x in new_units}
        # 按（原文, 位置）找回：这些原文没有新版本，展开的就是它当前的内容；对话续写后保留下来的段，
        # 引用里记的还是续写前的版本号（消息没变，段的身份按内容算，见 Unit.content_rev）
        wanted = {(r.item_id, r.locator, r.seq) for r in keep_refs}
        for iid in {r.item_id for r in keep_refs}:
            it = items.get(iid)
            if it is None:
                continue  # 原文被删了（没进入观察层的才能删），它的单元自然消失
            for x in profile.units.extract(it):
                if (x.item_id, x.ref.locator, x.ref.seq) in wanted:
                    work[x.ref] = x
        # 说话人以归属表为准（唯一事实来源）；用户订正过的单元身份带上新说话人，所在的段才会重写（一次批量查询）。
        # 调用方给的人物代号不存在（不是这个用户的、写错了）时按没有身份处理：写成“其他人”，不让不存在的代号进段
        if work:
            attrs, me_id = ctx.people.speakers_of(d, u, {x.item_id for x in work.values()})
            if attrs:
                work = {x.ref: x for x in apply_attributions(work.values(), attrs, me_id)}
            codes = {x.speaker for x in work.values() if x.speaker and x.speaker.startswith("p_")}
            bogus = {c for c, p in ctx.people.lookup(d, u, codes).items() if p is None} if codes else set()
            if bogus:
                work = {r: replace(x, speaker=OTHERS, speaker_name=None) if x.speaker in bogus else x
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
            # 重切的是中间的段：后面还有没受影响的闭合段时，这一截不是真正的尾部，立即闭合，
            # 否则会先作废旧段、等静默期过了才补上新段（中间缺一段，日叙事还会多写一版）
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
        deferred = drafts[MAX_DRAFTS_PER_RUN:]  # 这次不生成的段：单元放回尾部，下一次 T2 接着切
        drafts = drafts[:MAX_DRAFTS_PER_RUN]
        step("5 切段", f"切出 {len(plan.closed)} 段闭合的：{len(plan.closed) - len(drafts) - len(deferred)} 段和旧段完全一样（不重新生成），"
             f"这次生成 {len(drafts)} 段，{len(deferred)} 段留到下一次；尾部 {len(plan.tail)} 个单元等后续素材",
             closed=plan.closed, drafts=drafts, deferred=deferred, tail=plan.tail,
             still_superseded=sorted(superseded))

        # 6. 渲染、多模态描述与理解（事务外：跨草稿媒体并发描述；静态文档类各章节并发理解，流式对话类串行承接滚动进展）
        kept_segs = [s for s in rt.segments.of_observation(d, u, oid, now - timedelta(days=36500), now + timedelta(days=36500))
                     if s.segment_id not in superseded]
        state = obs.state if not superseded else profile.builder.rebuild(kept_segs)
        material = rt.material_of(items.get(next(iter(items))) if items else None, obs)
        sup_seqs = sorted(s.seq for s in superseded.values())
        base_seq = (max(s.seq for s in kept_segs) + 1) if kept_segs else 0
        describer: MediaDescriber | None = ctx.media_describer
        enriched_drafts = _enrich_drafts_media(ctx, d, u, drafts, describer, task.trace)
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

            understandings = _parallel_map(_understand_one, list(enumerate(rendered_list)))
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
        arrivals = [timeutil.parse(i.updated_at) for i in fresh]
        if arrivals:
            obs.last_arrival_at = max([*arrivals, *([obs.last_arrival_at] if obs.last_arrival_at else [])])
        for x in work.values():
            obs.stretch(x.at, x.end)
        tail_items = {r.item_id for r in obs.pending}
        for i in unsettled:
            items.setdefault(i.item_id, i)
        progress, done_now = [], []
        for iid, it in items.items():
            if iid not in fresh_ids and iid not in tail_items and it.processing.get(Stage.SEGMENTING) is StageStatus.DONE:
                continue
            status = StageStatus.RUNNING if iid in tail_items else StageStatus.DONE
            received = it.version if iid in fresh_ids else it.received_version
            progress.append(ItemProgress(iid, received, status, oid))
            if status is StageStatus.DONE and it.processing.get(Stage.SEGMENTING) is not StageStatus.DONE:
                done_now.append(it)
        changes = rt.segments.commit(CommitBatch(obs, new_segments, list(superseded.values()), progress))
        # 段的人物索引（合并、订正后找要重写的段，画像找某人出现过的叙事都靠它）：提交之后写，重复写幂等
        ctx.people.index_segments(d, u, [SegmentPerson(x.segment_id, code, int(x.start_at.timestamp() * 1000))
                                         for x in new_segments for code in dict.fromkeys(x.persons)
                                         if code.startswith("p_")], superseded)
        for it in done_now:
            ctx.add_change(d, u, {it.owner_app_id}, {"type": "processing.completed", "item_id": it.item_id,
                                                     "version": it.version, "stage": Stage.SEGMENTING}, "items")
        step("7 提交", f"提交：新段 {len(new_segments)}、作废 {len(superseded)}、原文进度 {len(progress)} 条（其中 {len(done_now)} 条完成），"
             f"revision {[c.revision for c in changes]}；尾部 {len(obs.pending)} 个单元",
             new_segment_ids=[x.segment_id for x in new_segments], superseded_ids=sorted(superseded), progress=progress,
             changes=changes, done_items=[(i.item_id, i.version) for i in done_now], pending=obs.pending,
             tail_days=obs.tail_days, last_arrival_at=obs.last_arrival_at, state=state)

        # 8. 下游：有新的 revision 就唤醒每个记忆类型的消费者；尾部非空就过一会儿再来看能不能闭合
        if changes:
            step("8 下游", "有新的 revision：唤醒每种记忆类型的消费（T3）", revisions=[c.revision for c in changes])
            rt.submit_consume(d, u, task.lane, task.trace)
        if deferred:
            step("8 下游", f"还有 {len(deferred)} 段闭合的没生成：立即再排一次 T2")
            rt.submit_segment(d, u, oid, task.lane, task.trace)  # 还有闭合的段没生成：立即再排一次
        elif plan.tail:
            wait = profile.segmentation.wake_after(plan.tail, TailState(obs.last_arrival_at), now)
            step("8 下游", f"尾部还有 {len(plan.tail)} 个单元：{wait:.0f} 秒后再来看能不能闭合", wait_seconds=wait)
            rt.submit_segment(d, u, oid, task.lane, task.trace, delay=wait)

    def on_poison(self, task: Task, error: BaseException) -> None:
        """反复失败的素材线：这条线上还在进行中的原文标记失败，对外可见（processing.segmenting = failed）。"""
        a, ctx = task.args, self.rt.ctx
        failed = ctx.items.unreceived(a["account_domain"], a["user_id"], a["observation_id"])
        step("反复失败", f"素材线 {a['observation_id']} 反复失败：上面还在处理中的 {len(failed)} 条原文标记为 failed", _level="ERROR",
             items=[(i.item_id, i.version) for i in failed], error=f"{type(error).__name__}: {error}")
        for it in failed:
            if ctx.items.set_segmenting(it, StageStatus.FAILED):
                ctx.add_change(it.account_domain, it.user_id, {it.owner_app_id},
                               {"type": "processing.failed", "item_id": it.item_id, "version": it.version,
                                "stage": Stage.SEGMENTING}, "items")


def _resolve_media_for_describe(ctx, domain: str, user: str, blob_id: str,
                                max_bytes: int) -> tuple[bytes | None, str | None, str]:
    """为多模态描述器准备输入（返回 bytes, external_url, mime_type）：
    - 若底层是远端对象存储（如 S3，无本地磁盘路径且非本地 /files mock），对超过内存软上限或视频可直接签发外网只读 URL；
    - 本地/内存文件若超过 max_bytes 软上限，记 WARNING 跳过内存读取，自动退化为占位符。"""
    blob = ctx.blobs.get(blob_id)
    if blob is None or blob.status != "ready" or (blob.account_domain, blob.user_id) != (domain, user):
        return None, None, ""
    is_remote_store = ctx.blob_storage.local_path(blob) is None and not hasattr(ctx.blob_storage, "verify")
    if blob.size > max_bytes:
        if is_remote_store:
            return None, ctx.blob_storage.download_url(blob), blob.mime_type
        step("6 多模态描述", f"媒体文件 {blob_id} 体积 {blob.size} 字节超过单次理解软上限 {max_bytes} 字节，跳过理解并退化为占位符",
             _level="WARNING", blob_id=blob_id, size=blob.size, max_media_bytes=max_bytes, mime_type=blob.mime_type)
        return None, None, blob.mime_type
    data = ctx.blob_storage.read(blob)
    if data is not None:
        return data, None, blob.mime_type
    stream = ctx.blob_storage.open_read(blob)
    if stream is None:
        return (None, ctx.blob_storage.download_url(blob), blob.mime_type) if is_remote_store else (None, None, blob.mime_type)
    try:
        chunks = []
        total = 0
        while True:
            part = stream.read(1 << 20)
            if not part:
                break
            total += len(part)
            if total > max_bytes:
                step("6 多模态描述", f"媒体文件 {blob_id} 读取超过软上限 {max_bytes} 字节，跳过理解并退化为占位符",
                     _level="WARNING", blob_id=blob_id, max_media_bytes=max_bytes)
                return None, None, blob.mime_type
            chunks.append(part)
        return b"".join(chunks), None, blob.mime_type
    finally:
        stream.close()


def _unit_context_window(units: tuple[Unit, ...], idx: int) -> str:
    """提取媒体所在单元及其前后相邻单元的纯文本上下文（含文档标题，最多约 1200 字），辅助多模态模型定位关注点。"""
    lo, hi = max(0, idx - 2), min(len(units), idx + 2)
    lines: list[str] = []
    header = units[idx].context_header.strip()
    if header:
        lines.append(f"[标题] {header[:120]}")
    for pos in range(lo, hi):
        u = units[pos]
        txt = " ".join(b["text"].strip() for b in u.content if b.get("type") == "text" and (b.get("text") or "").strip())
        if not txt:
            continue
        tag = "当前" if pos == idx else ("上文" if pos < idx else "下文")
        role_hint = f"·{u.role}" if u.role else ""
        lines.append(f"[{tag}{role_hint}] {txt[:400]}")
    return "\n".join(lines)[:1200]


def _enrich_drafts_media(ctx, domain: str, user: str, drafts: Sequence[SegmentDraft],
                         describer: MediaDescriber | None, trace: str) -> list[SegmentDraft]:
    """跨整批草稿收集所有缺 description 的唯一媒体块，有界并发调用多模态理解器后回填（未配多模态时零开销直通）。
    注意：Unit.ref 已在展开时固定，补齐 description 不会改变 SegmentDraft.key 与幂等哈希。"""
    if not drafts or describer is None or isinstance(describer, NoopMediaDescriber):
        return list(drafts)

    ordered_per_draft = [
        tuple(sorted(dr.units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator)))
        for dr in drafts
    ]
    # 1. 收集去重后的待理解媒体任务：key -> (btype, bid, url, mime, name, ctx_text)
    pending_jobs: dict[tuple[str, str, str], tuple[str, str | None, str | None, str, str, str]] = {}
    for ordered in ordered_per_draft:
        for idx, u in enumerate(ordered):
            if not any(b.get("type") in ("image", "audio", "video") and not (b.get("description") or "").strip()
                       for b in u.content):
                continue
            ctx_text = _unit_context_window(ordered, idx)
            for b in u.content:
                btype = b.get("type")
                if btype not in ("image", "audio", "video") or (b.get("description") or "").strip():
                    continue
                ref = b.get("ref") or {}
                bid = ref.get("blob_id") if isinstance(ref, dict) else None
                url = ref.get("url") if isinstance(ref, dict) else None
                if not bid and not url:
                    continue
                cache_key = (str(btype), str(bid or url), ctx_text[:200])
                if cache_key not in pending_jobs:
                    pending_jobs[cache_key] = (
                        str(btype), bid, url, str(b.get("mime_type") or ""), str(b.get("name") or ""), ctx_text
                    )

    if not pending_jobs:
        return list(drafts)

    max_bytes = getattr(describer, "max_media_bytes", MAX_INLINE_DESCRIBE_BYTES)

    def _run_job(item: tuple[tuple[str, str, str], tuple[str, str | None, str | None, str, str, str]]) -> tuple[tuple[str, str, str], str | None]:
        ckey, (btype, bid, url, mime, name, ctx_text) = item
        raw_bytes: bytes | None = None
        ext_url: str | None = url
        if bid:
            raw_bytes, signed_url, blob_mime = _resolve_media_for_describe(ctx, domain, user, bid, max_bytes)
            ext_url = signed_url or ext_url
            mime = mime or blob_mime
        if raw_bytes is None and not ext_url:
            return ckey, None
        try:
            desc = describer.describe(
                MediaDescribeInput(
                    media_type=btype,
                    mime_type=mime or "application/octet-stream",
                    data=raw_bytes,
                    url=ext_url if raw_bytes is None else None,
                    context=ctx_text,
                    name=name,
                ),
                trace=trace,
            )
            return ckey, desc
        except Exception as e:  # noqa: BLE001  应理解尽理解：损坏文件/超规格/网关报错统一记 WARNING 并退化为占位符
            step("6 多模态描述", f"媒体块 {bid or ext_url} 理解失败，退化为占位符：{e}", _level="WARNING",
                 blob_id=bid, media_type=btype, error=f"{type(e).__name__}: {e}")
            return ckey, None

    cache = dict(_parallel_map(_run_job, list(pending_jobs.items())))

    # 2. 按原顺序回填结果
    out_drafts: list[SegmentDraft] = []
    for dr, ordered in zip(drafts, ordered_per_draft):
        updated_units: list[Unit] = []
        changed = False
        for idx, u in enumerate(ordered):
            if not any(b.get("type") in ("image", "audio", "video") and not (b.get("description") or "").strip()
                       for b in u.content):
                updated_units.append(u)
                continue
            ctx_text = _unit_context_window(ordered, idx)
            new_blocks: list[dict[str, Any]] = []
            unit_changed = False
            for b in u.content:
                btype = b.get("type")
                if btype not in ("image", "audio", "video") or (b.get("description") or "").strip():
                    new_blocks.append(b)
                    continue
                ref = b.get("ref") or {}
                bid = ref.get("blob_id") if isinstance(ref, dict) else None
                url = ref.get("url") if isinstance(ref, dict) else None
                desc = cache.get((str(btype), str(bid or url or ""), ctx_text[:200]))
                if desc:
                    new_blocks.append({**b, "description": desc})
                    unit_changed = True
                else:
                    new_blocks.append(b)
            if unit_changed:
                changed = True
                updated_units.append(replace(u, content=tuple(new_blocks)))
            else:
                updated_units.append(u)
        out_drafts.append(SegmentDraft(tuple(updated_units)) if changed else dr)
    return out_drafts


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
