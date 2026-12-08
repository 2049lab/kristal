"""上下文包 `POST /v1/context:query`（docs/api.md §7、internals/pipeline.md §8）：通用入口，读取时现组装。

组合规则决定要哪些类型、每类多少条；每种类型经自己的 `MemoryModel.recall` 召回（统一入参，类型自己决定怎么查）。
带问题时：各类型并行 plan（模型把问题拆成参数）→ recall，所有候选一起精排，各类型取前 limit 条、组内按相关度；
任何一步超时或失败都退回更简单的做法（proposal 2026-11-12 §6）。
权限先算成“可读的配料表 / 需要确认的配料表”（MemoryReadService.scope），下推到召回里，不查全量再过滤；
被挡住的记忆用同样的召回在“需要确认”的配料表里再跑一遍，进 withheld。票据取回按 ID 读，不重跑查询。
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Sequence

from kristal.api.common import Caller, bounds_of
from kristal.api.memory.context import ContextQueryRequest
from kristal.domain import timeutil
from kristal.domain.memory.base import RecallQuery
from kristal.domain.memory.dedup import fuse_external_sections
from kristal.domain.memory.model import Candidate, MemoryRecord
from kristal.domain.memory.recipes import TypeChoice, resolve
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.infrastructure.telemetry.logs import step

from ..support import AppContext, now_iso, partial, require_scope
from .read import MAX_SOURCES, WITHHELD_SCAN, Held, MemoryReadService, ReadScope
from .retrieval import parallel, within

SOURCE = "context"
RERANK_POOL = 50  # 带问题时每种类型最多拿几条候选去精排【初值】


class ContextAppService:
    def __init__(self, ctx: AppContext, models: MemoryModelRegistry, reader: MemoryReadService):
        self.ctx = ctx
        self.models = models
        self.read = reader
        reader.handlers[SOURCE] = self._released

    def query(self, caller: Caller, req: ContextQueryRequest) -> dict:
        require_scope(caller, "memories:read")
        scope = self.read.scope(caller, req.access)
        lo_req, hi_req = bounds_of(req.time_range)
        recipe = resolve(req.recipe, list(req.memory_types or []) or None,
                         self.ctx.profiles.get(caller.app_id).get("context_recipes") or {}, self.models,
                         req.include_segments)
        t0 = time.perf_counter()
        now = timeutil.now()
        query = (req.query or "").strip() or None
        conv = tuple((t.role, t.text) for t in req.conversation or [])
        store = self.read.store(scope) if scope.rt is not None else None
        step("1 组合规则", f"组合规则 {recipe.name}：{[str(c.model.memory_type) for c in recipe.types]}，" +
             (f"带问题「{query}」" if query else "不带问题") + f"，时间 {lo_req} ~ {hi_req}", request=req,
             recipe={"name": recipe.name, "include_segments": recipe.include_segments,
                     "types": [{"memory_type": c.model.memory_type, "limit": c.limit, "params": c.params}
                               for c in recipe.types]})

        def section(choice: TypeChoice):
            # 带问题时没给时间范围就不按 lookback 截：让模型按问题定位时间
            lo, hi = (lo_req, hi_req) if (lo_req or hi_req or query) else choice.model.time_window(choice.params, now)
            return self._section(scope, store, choice, lo, hi, query, conv, now)

        results = parallel([lambda c=c: section(c) for c in recipe.types])
        reranked = self._rerank(scope, store, query, recipe.types, results) if query else None
        scores: dict[str, float] | None = {} if reranked is not None else None
        picked, used, held_all = [], [], []
        for idx, (choice, (cands, recs, held)) in enumerate(zip(recipe.types, results)):
            part = reranked[idx] if reranked is not None else None
            mems, mem_scores = choice.model.select_candidates(
                cands, recs, part, choice.limit, has_query=bool(query), pool=RERANK_POOL, params=choice.params)
            if scores is not None:
                scores.update(mem_scores)
            held_all += held
            used += mems
            picked.append((choice.model.memory_type, mems, not held))
        fusion_stats: dict[str, Any] | None = None
        if query and (recipe.dedup or recipe.max_hits is not None):
            picked, used, fusion_stats = fuse_external_sections(
                picked, scores, dedup=recipe.dedup, max_hits=recipe.max_hits,
                embed_fn=lambda texts: self._embed_dedup(store, texts),
            )
            step("4.5 跨渠道融合",
                 f"跨渠道融合：原始 {fusion_stats['raw_hits']} 条 → 字面合并 {fusion_stats['lexical_merged']} 条、"
                 f"语义合并 {fusion_stats['semantic_merged']} 条、护栏保护 {fusion_stats['guardrail_kept']} 次"
                 f"（同段冲突 {fusion_stats['same_segment_conflicts']} 次）→ 最终保留 {fusion_stats['selected_hits']} 条",
                 fusion=fusion_stats)
        step("4 挑选", "每种类型挑出的记忆：" + "，".join(f"{t} {len(m)} 条" for t, m, _ in picked),
             picked=[{"memory_type": t, "complete": c, "memories": [{"memory_id": m.memory_id, "unit": m.unit,
                                                                      "score": (scores or {}).get(m.memory_id)} for m in ms]}
                     for t, ms, c in picked],
             held=[(m.memory_id, g) for m, g in held_all])
        withheld = self.read.withheld(scope, held_all, SOURCE, recipe=recipe.name,
                                      memory_types=[c.model.memory_type for c in recipe.types],
                                      include_segments=recipe.include_segments)
        out = self._package(scope, recipe.name, picked, used, recipe.include_segments, scores,
                            fusion=fusion_stats, conflict_segments=recipe.conflict_segments)
        self.read.audit(scope, "context.query", used, withheld)
        step("5 完成", f"返回 {len(used)} 条记忆，{len(held_all)} 条需要确认（withheld {len(withheld)} 组），"
             f"{'精排过' if scores is not None else '没有精排'}，耗时 {(time.perf_counter() - t0) * 1000:.0f}ms",
             returned=[m.memory_id for m in used], withheld=withheld, reranked=scores is not None,
             timings={k: round(v) for k, v in (store.timings if store else {}).items()},
             cost_ms=round((time.perf_counter() - t0) * 1000))
        return partial(withheld, **out)

    def _section(self, scope: ReadScope, store, choice: TypeChoice, lo, hi, query, conv,
                 now) -> tuple[list[Candidate], dict[str, MemoryRecord], Held]:
        """一种类型：(排好的候选, 候选里要用的记录, 需要确认的 [(记忆, 需要确认的组)])。
        带问题时先规划（一次），能读的和需要确认的用同一份参数召回；候选多取一些给精排挑。"""
        if scope.rt is None:
            return [], {}, []
        model, key = choice.model, scope.key
        q = RecallQuery(key, model.memory_type, query, lo, hi, choice.limit, choice.params.model_dump(), conv, now)
        if query:  # 问题里的“今天”“昨天”按用户当地的日期理解
            q = replace(q, utc_offset=scope.rt.user_offset(key.account_domain, key.user_id))
            q = replace(q, params=model.plan(q, store), limit=max(choice.limit, RERANK_POOL))
            step("2 规划", f"{model.memory_type}：问题拆成召回参数", memory_type=model.memory_type, params=q.params,
                 utc_offset=q.utc_offset, limit=q.limit)
        found = model.recall(q, scope.readable_scope(), store)[:q.limit]
        recs = {m.memory_id: m for m in scope.rt.memories.get_many(key.account_domain, key.user_id,
                                                                   [c.memory_id for c in found])}
        cands = [c for c in found if c.memory_id in recs and scope.classify(recs[c.memory_id])[0] == "readable"]
        for c in cands:   # 外部记忆框架：命中结果放进要展示的记忆（权限已按原记录判定过）
            recs[c.memory_id] = model.materialize(recs[c.memory_id], c.hint)
        held: Held = []
        if scope.visible.confirm:
            hids = [c.memory_id for c in model.recall(replace(q, limit=WITHHELD_SCAN), scope.confirm_scope(), store)]
            held += [(m, scope.visible.confirm[m.label_id])
                     for m in scope.rt.memories.get_many(key.account_domain, key.user_id, hids)
                     if m.label_id in scope.visible.confirm]
        held += scope.item_once(model.memory_type)
        step("3 召回", f"{model.memory_type}：召回 {len(found)} 条候选，按配料表重新判定后可读 {len(cands)} 条，需要确认 {len(held)} 条",
             memory_type=model.memory_type, query=q, candidates=found, readable=cands,
             records=[recs[c.memory_id] for c in cands], held=[(m.memory_id, g) for m, g in held])
        return cands, recs, held

    def _rerank(self, scope: ReadScope, store, query: str, choices: Sequence[TypeChoice],
                results) -> list[list[float] | None] | None:
        """所有类型的候选展开后一起精排（每类最多 RERANK_POOL 项，单次请求）；精排不可用或超时返回 None，各类型用召回的顺序。"""
        r = self.ctx.retrieval
        if r is None or r.reranker is None or store is None:
            return None
        spans: list[tuple[int, int]] = []
        meta: list[tuple[str, str]] = []
        docs: list[str] = []
        for choice, (cands, recs, _) in zip(choices, results):
            part = choice.model.rerank_documents(cands, recs, store.renderer, RERANK_POOL)
            start = len(docs)
            docs.extend(part)
            spans.append((start, len(docs)))
            meta.extend((choice.model.memory_type, t) for t in part)
        if not docs:
            return [[] for _ in choices]
        out, ms = within("精排", r.rerank_timeout, lambda: r.reranker.score(query, docs))
        store.timings["rerank"] = ms
        ok = out is not None and len(out) == len(docs)
        step("精排", f"{len(docs)} 条候选一起精排，{ms:.0f}ms" + ("" if ok else "，不可用或超时：各类型用召回的顺序"), query=query,
             candidates=[{"memory_type": mt, "text": t, "score": (out[n] if ok else None)}
                         for n, (mt, t) in enumerate(meta)])
        return [list(out[lo:hi]) for lo, hi in spans] if ok else None

    def _released(self, scope: ReadScope, readable: list[MemoryRecord], held: Held, extra: dict[str, Any]) -> dict:
        """票据取回：和 context:query 同一个形状，只含当时被挡住、现在放行的记忆，按当时的类型顺序分组。"""
        types = list(extra.get("memory_types") or dict.fromkeys(m.memory_type for m in readable))
        held_types = {m.memory_type for m, _ in held}
        picked = []
        for t in types:
            model = self.models.get(t)
            mine = [m for m in readable if m.memory_type == t]
            picked.append((t, model.order(mine) if model else mine, t not in held_types))
        withheld = self.read.withheld(scope, held, SOURCE, **{k: v for k, v in extra.items()
                                                             if k not in ("source", "memory_ids")})
        out = self._package(scope, extra.get("recipe", "default"), picked, readable,
                            bool(extra.get("include_segments")))
        return partial(withheld, **out)

    def _embed_dedup(self, store, texts: list[str]) -> list[list[float]] | None:
        r = self.ctx.retrieval
        if r is None or r.embedder is None or not texts:
            return None
        vecs, ms = within("去重向量化", r.embed_timeout, lambda: r.embedder.embed(texts))
        if store is not None:
            store.timings["dedup_embed"] = ms
        return vecs if (vecs is not None and len(vecs) == len(texts)) else None

    def _package(self, scope: ReadScope, recipe: str, picked: list[tuple[str, list[MemoryRecord], bool]],
                 used: list[MemoryRecord], include_segments: bool,
                 scores: dict[str, float] | None = None,
                 fusion: dict[str, Any] | None = None,
                 conflict_segments: bool = False) -> dict[str, Any]:
        """ContextPackage：来源 Segment 整个包只取一次（include_segments 时取完整的，sources 也用它）。"""
        segs = self.read.load_segments(scope, used, include_segments, None if include_segments else MAX_SOURCES)
        out: dict[str, Any] = {"recipe": recipe, "generated_at": now_iso(), "sections": [
            {"memory_type": t, "complete": complete, "memories": self.read.memories_out(scope, mems, segs, scores)}
            for t, mems, complete in picked]}
        if include_segments:
            out["segments"] = self.read.segments_out(scope, used, segs)
        if conflict_segments and fusion and fusion.get("conflict_segment_ids") and scope.rt is not None:
            c_ids = list(fusion["conflict_segment_ids"])
            c_segs = {s.segment_id: s for s in scope.rt.segments.get_many(
                scope.key.account_domain, scope.key.user_id, c_ids, light=False)}
            rendered_conflicts = self.read.segments_out(scope, (), c_segs)
            if rendered_conflicts:
                out["conflict_segments"] = rendered_conflicts
        if fusion is not None:
            out["fusion"] = fusion
        return out
