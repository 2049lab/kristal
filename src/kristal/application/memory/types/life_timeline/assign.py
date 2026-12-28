"""归事件 `life_timeline.assign`（internals/life-events.md）：消费 revision 日志，把新闭合的段归到人生事件上。

由 T3 消费完日志后延迟投递（MemoryModel.followups，按用户去重：延迟期间只有一张在途，执行时才读日志）；
同一用户串行（锁 lt-assign:{域}:{用户}，整理也用这把锁）；进耗时池。一次：
1. 读游标（mem_consumer_cursors，consumer = life_timeline.assign）之后的变化，最多 MAX_BATCH_SEGMENTS 段新段；
2. remove：作废段的记录、候补、它发现的关系删掉，碰到的事件标脏；
3. add：跳过已经归过的段（重跑幂等：崩在写入和推进游标之间时，不会重复建事件）→ 候选事件 + 这批段的话题清单 → 调一次模型；
4. 一个事务写入；推进游标；标脏碰到的 event:<id>、投 T4；读满了立即再投一张。
"""

from __future__ import annotations

from kristal.domain.graph.directory import PersonCodec
from kristal.domain.memory.model import UserKey
from kristal.domain.memory.types.life_timeline.event_prompts import ASSIGN
from kristal.domain.memory.types.life_timeline.events import (CONSUMER, MAX_BATCH_SEGMENTS, MAX_CANDIDATES,
                                                                 AssignResult, EventEntry, EventLink, add_link,
                                                                 apply_link_op, apply_status, assign_payload, drop_evidence,
                                                                 candidate_window, event_of_unit, event_unit, ms,
                                                                 refresh, resolve, revivable, tidy_due)
from kristal.domain.models import Lane, MemoryType, Pool
from kristal.domain.observation.model import SegmentChange
from kristal.domain.ports import Task
from kristal.infrastructure.telemetry.logs import step

from ...retrieval import within
from ....pipeline.tasks import TaskHandler, TaskName

LOG_BATCH = 500        # 一次最多读多少条日志【初值】
SEMANTIC_CANDIDATES = 10  # 按话题语义检索补进候选的事件数（含已结束、沉寂的）【初值】
MT = MemoryType.LIFE_TIMELINE


class AssignEvents(TaskHandler):
    name = TaskName.ASSIGN
    pool = Pool.HEAVY  # 调一次模型（几秒到几十秒），和 T4 同一组 worker

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"lt-assign:{a['account_domain']}:{a['user_id']}"

    def run(self, task: Task) -> None:
        rt = self.rt
        d, u = task.args["account_domain"], task.args["user_id"]
        model, repo = rt.models.get(MT), rt.life_events
        if model is None or repo is None:
            step("1 读变化", "人生叙事没有注册或没有事件仓储，结束", registered=model is not None, repo=repo is not None)
            return
        cursor = rt.cursors.get(d, u, CONSUMER)
        key = UserKey(d, u)
        proj = rt.reader.projected_changes(key, model, cursor, LOG_BATCH)
        if proj.cursor_to <= cursor:
            step("1 读变化", f"游标 {cursor} 之后暂无已评估的新段变化，结束", cursor=cursor)
            return
        changes = list(proj.changes)
        if not changes:
            rt.cursors.advance(d, u, CONSUMER, cursor, proj.cursor_to)
            step("1 读变化", f"游标 {cursor} → {proj.cursor_to}：本批全部新段经认知透镜判为 none，0 模型调用推进游标",
                 cursor=cursor, cursor_to=proj.cursor_to)
            if proj.more:
                rt.submit_followup(self.name, d, u, task.lane, task.trace, 0)
            return
        taken: list[SegmentChange] = []
        adds = 0
        for c in changes:
            if c.op == SegmentChange.ADD:
                if adds >= MAX_BATCH_SEGMENTS:
                    break
                adds += 1
            taken.append(c)
        hit_all = len(taken) == len(changes)
        more = (not hit_all) or proj.more
        new_rev = proj.cursor_to if hit_all else taken[-1].revision
        removed = list(dict.fromkeys(c.segment_id for c in taken if c.op == SegmentChange.REMOVE))
        add_ids = list(dict.fromkeys(c.segment_id for c in taken if c.op == SegmentChange.ADD))
        done = repo.processed(d, u, add_ids) if add_ids else set()
        todo_ids = [sid for sid in add_ids if sid not in done]
        projected = rt.reader.projected_by_ids(key, model, todo_ids, need_text=False) if todo_ids else []
        # 仅当存量历史旧段无 points 需要回退读 FALLBACK_TEXT 原文时，按需补拉那几段的全文
        legacy_ids = [ps.segment_id for ps in projected if not ps.segment.points]
        if legacy_ids:
            full_map = {s.segment_id: s for s in rt.segments.get_many(d, u, legacy_ids, light=False)}
            segs = [full_map.get(ps.segment_id, ps.segment) for ps in projected]
        else:
            segs = [ps.segment for ps in projected]
        now_ms = ms(rt.clock.now())
        affected = {x.event_id for x in repo.entries_of_segments(d, u, removed)} if removed else set()
        step("1 读变化", f"游标 {cursor} → {new_rev}：有效变化 {len(taken)} 条，新段 {len(segs)} 段要归"
             f"（{len(done)} 段已归过、跳过），作废 {len(removed)} 段（碰到 {len(affected)} 个事件）" + ("；还有更多，做完立即再来" if more else ""),
             cursor=cursor, changes=taken, segments=segs, already_processed=sorted(done), removed=removed,
             affected_events=sorted(affected))
        result, calls, cand_links = AssignResult(), 0, []
        if segs:
            result, cand_links = self._assign(d, u, segs, now_ms, task.trace)
            calls = 1
        self._links(d, u, result, cand_links, removed, affected, now_ms)
        touched = affected | result.touched
        new = {e.event_id: e for e in result.new_events}
        rows = {**repo.get_many(d, u, sorted(touched - set(new))), **new}
        for eid, ch in result.status:
            apply_status(rows[eid], ch)
        for eid, title in result.renames:  # 标题只有一份（事件表），梗概跟着它写
            rows[eid].title = title
        gone = set(removed)
        entries: dict[str, dict[tuple[str, str], EventEntry]] = {}
        for x in repo.entries_of(d, u, sorted(set(rows) - set(new))):
            if x.segment_id not in gone:
                entries.setdefault(x.event_id, {})[(x.segment_id, x.event_id)] = x
        for x in result.entries:
            entries.setdefault(x.event_id, {})[(x.segment_id, x.event_id)] = x
        for eid, e in rows.items():
            if eid not in new:
                e.version += 1
            refresh(e, list(entries.get(eid, {}).values()), now_ms)
        step("4 写入", f"新事件 {len(new)}、归属 {len(result.entries)} 条、未归的话题 {len(result.loose)}、关系写 {len(result.links)} / 删 "
             f"{len(result.links_delete)}、状态变化 {len(result.status)}、改名 {len(result.renames)}，共碰到 {len(rows)} 个事件",
             result=result, events=list(rows.values()), removed=removed)
        repo.apply(d, u, removed, result, list(rows.values()))
        if not rt.cursors.advance(d, u, CONSUMER, cursor, new_rev):
            step("4 写入", "归事件的游标已被推进过（不该发生：同一用户有锁）", _level="WARNING", cursor=cursor, new_revision=new_rev)
        units = {event_unit(eid): new_rev for eid in rows}
        if units:
            rt.dirty.mark(d, u, MT, units)
            for unit in units:
                rt.submit_build(d, u, MT, unit, task.lane, task.trace, delay=model.debounce(unit))
        step("5 下游", f"游标推进到 {new_rev}；{len(units)} 个事件单元标脏、投 T4；调用模型 {calls} 次；"
             f"被拒的状态变化 {result.rejected_status}", units=sorted(units), calls=calls,
             rejected_status=result.rejected_status, more=more)
        if more:
            rt.submit_followup(self.name, d, u, task.lane, task.trace, 0)
            return
        tidied, _ = repo.tidy_state(d, u)  # 整理不是定时任务：归事件跑完顺带检查（§6）
        if tidy_due(tidied, now_ms, *repo.count_since(d, u, tidied)):
            rt.submit_followup(TaskName.TIDY, d, u, Lane.BULK, task.trace)

    def _links(self, d: str, u: str, result: AssignResult, cand_links: list, removed: list[str], affected: set[str],
               now_ms: int) -> None:
        """关系合成整行再写（internals/life-events.md §3.1）：作废段只去掉它的证据（全没了才删）；新增的和已有的合并（证据累加、
        失效后有新证据就恢复、撤销过的同样证据不再建）；对已有关系的 end / reopen / change。"""
        repo = self.rt.life_events
        existing = {l.link_key: l for l in cand_links}
        upserts: dict[str, EventLink] = {}
        deletes: list[str] = []
        if removed:
            hit = repo.links_by_origin(d, u, [f"assign:{s}" for s in removed]) + repo.links_of(d, u, sorted(affected))
            hit = list({l.link_key: existing.get(l.link_key, l) for l in hit}.values())
            keep, gone = drop_evidence(hit, set(removed), now_ms)
            upserts.update({l.link_key: l for l in keep})
            deletes += gone
            for k in gone:
                existing.pop(k, None)
        for l in result.links:
            merged = add_link(existing, l, now_ms)
            if merged is not None:
                upserts[merged.link_key] = merged
        for x in result.link_updates:
            rows, dels = apply_link_op(existing, x["link"], x["op"], x["day"], x["reason"], x["origin"], x["evidence"],
                                       x["kind"], now_ms)
            upserts.update({l.link_key: l for l in rows})
            deletes += dels
        result.links = list(upserts.values())
        result.links_delete = [k for k in dict.fromkeys(deletes) if k not in upserts]

    def _assign(self, d: str, u: str, segs, now_ms: int, trace: str):
        rt, repo, key = self.rt, self.rt.life_events, UserKey(d, u)
        model = rt.models.get(MT)
        directives: dict[str, str] = {}
        thread_contexts: dict[str, str] = {}
        if model is not None:
            proj = rt.reader.project_segments(key, model, segs)
            # 保留调用方已补齐的存量无 points 段原文，防止 project_segments 在 index 档位下清空 fallback text
            orig_by_id = {s.segment_id: s for s in segs if not s.points and s.text}
            groups = rt.reader.group_observations(key, proj, model=model)
            ordered_ps = [ps for g in groups for ps in g.segments]
            segs = [orig_by_id.get(ps.segment_id, ps.segment) for ps in ordered_ps]
            directives = {ps.segment_id: ps.directive for ps in ordered_ps if ps.directive}
            thread_contexts = {g.segments[0].segment_id: g.thread_context for g in groups if g.thread_context}
        cands = [e for e in repo.candidates(d, u, candidate_window(segs), MAX_CANDIDATES * 2)
                 if revivable(e, now_ms)][:MAX_CANDIDATES]
        extra = [x for x in self._semantic(d, u, segs, trace) if x not in {e.event_id for e in cands}]
        if extra:
            cands += [e for e in repo.get_many(d, u, extra).values() if not e.deleted and not e.merged_into]
        ids = [e.event_id for e in cands]
        cards = {event_of_unit(m.unit): m.data for m in rt.memories.of_units(d, u, MT, [event_unit(i) for i in ids])}
        recent: dict[str, list] = {}
        for x in repo.entries_of(d, u, ids):
            recent.setdefault(x.event_id, []).append(x)
        links = repo.links_of(d, u, ids)
        ctx_codes = [c for tc in thread_contexts.values() for c in PersonCodec.codes_in(tc)]
        persons = rt.persons(d, u, list(dict.fromkeys([*(c for s in segs for c in s.person_codes(False)), *ctx_codes])))
        inp = assign_payload(segs, cands, cards, recent, links, persons, lambda s: rt.material_of(None, s),
                             rt.reader.lines(key, segs), directives=directives, thread_contexts=thread_contexts)
        step("2 候选事件", f"候选事件 {len(cands)} 个（最近活跃的 + 语义检索补进 {len(extra)} 个），连同 {len(segs)} 段交给模型",
             candidates=cands, semantic_extra=extra, cards=cards, recent_entries=recent, links=links, persons=persons,
             payload=inp.payload)
        out = rt.generator.run(ASSIGN, inp.payload, trace=trace)
        result = resolve(inp, out, d, u, now_ms, lambda: rt.ctx.ids.next("evt"))
        step("3 解析", f"模型的归属落成：新事件 {len(result.new_events)}、归属 {len(result.entries)} 条、未归 {len(result.loose)}",
             model_output=out, result=result)
        return result, links

    def _semantic(self, d: str, u: str, segs, trace: str) -> list[str]:
        """按这批段的话题语义检索最像的事件（含已结束、沉寂的、不在最近活跃里的），补进候选：不重。检索不可用时跳过。"""
        r = self.rt.ctx.retrieval
        if r is None or not r.semantic_ready:
            return []
        text = "；".join(p for s in segs for p in s.points)[:2000] or "；".join(s.title for s in segs)
        labels = list(self.rt.labels.all_of(d, u))

        def go():
            [vec] = r.embedder.embed([text], query=True, instruct="")
            return r.vectors.search(d, u, MT, vec, labels, ["event"], SEMANTIC_CANDIDATES)
        hits, _ = within("事件语义候选", r.embed_timeout * 2, go, trace)
        out = []
        for h in hits or []:
            m = self.rt.memories.get_many(d, u, [h.memory_id])
            eid = event_of_unit(m[0].unit) if m else None
            if eid and eid not in out:
                out.append(eid)
        return out
