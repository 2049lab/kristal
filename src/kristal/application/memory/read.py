"""读记忆的共用部分：上下文包、各记忆类型的专属接口、票据取回都经这里读。

- 权限每个请求只算一次（ReadScope）：可读的配料表、需要确认的配料表、被指定条目 deny / once 挡住的记忆，
  判定本身只在 domain（VisibleLabels、item_level_blocks）。
- 被挡住的记忆按配料表里需要确认的数据类别进 withheld，票据里存这几条记忆的 ID 和发起的接口；
  取回时按 ID 读（read_released），不重跑原来的查询（以后的查询会调模型，又慢又不幂等）。
- 输出：人物代号渲染、mentions、sources、include_segments 的 Segment。
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from kristal.api.common import Access, Caller
from kristal.domain import timeutil
from kristal.domain.access.labels import PermissionGroup, VisibleLabels, item_level_blocks
from kristal.domain.graph.directory import ME, PersonCard
from kristal.domain.graph.persons import ANONYMOUS, SELF_THIRD, TOKEN, render, template_ids
from kristal.domain.memory.base import RecallScope
from kristal.domain.memory.model import MemoryRecord, UserKey
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.models import Ticket
from kristal.domain.observation.model import Segment
from kristal.infrastructure.telemetry.logs import step

from ..support import AppContext, WithheldCollector, audit, decision_of, read_ctx, reader_app, require_user
from .retrieval import within

MAX_SOURCES = 20        # Memory.sources 最多列几段【初值】
WITHHELD_SCAN = 100     # 每次最多看多少条需要确认的记忆来统计 withheld【初值】
READ_KIND = "memory"    # 记忆类票据的 read_kind：取回时按 ID 读
Category = tuple[str, str, str]
Held = list[tuple[MemoryRecord, list[PermissionGroup]]]
# 票据取回的输出：(这次读取的权限, 能读的, 仍需确认的, 票据里存的 extra) → 和发起读取的接口同一个形状
ReleaseHandler = Callable[["ReadScope", list[MemoryRecord], Held, dict[str, Any]], dict]


def renderer_for(ctx: AppContext, models: MemoryModelRegistry, record: MemoryRecord,
                 lookup: Callable | None = None) -> Callable[[str], str]:
    """这条记忆的人物代号 → 当前名字：按记忆类型的称呼规则（人生叙事第三人称）和它给未确认的人起的称呼。
    lookup：一个请求共用的人物查询缓存（PersonLookup，先批量预取）；不给时为这条记忆单独查。"""
    model = models.get(record.memory_type)
    third, aliases = (model.narration == "third", model.aliases(record)) if model else (False, None)
    if lookup is None:
        lookup = ctx.people.person_lookup(record.account_domain, record.user_id).prefetch(codes_of([record]))
    return lambda t: render(t, lookup, third, aliases) or ""


def codes_of(memories: Iterable[MemoryRecord], segs: Iterable[Segment] = ()) -> set[str]:
    """一批记忆、段里出现的全部人物代号（正文、结构化内容、标题、摘要、要点）：渲染前一次批量预取。"""
    out: set[str] = set()
    for m in memories:
        out.update(TOKEN.findall(m.content_template or ""))
        out.update(TOKEN.findall(json.dumps(m.data, ensure_ascii=False)))
    for s in segs:
        out.update(s.person_codes())
    return out


_CODE = re.compile(r"\{\{(\w+)\}\}")


def index_renderer(models: MemoryModelRegistry, record: MemoryRecord) -> Callable[[str], str]:
    """写向量索引用：不放人名——本人按记忆类型的人称写“我”或“你”，有称呼的（人生叙事的 cast[].call）用称呼，其余“某人”。
    名字只在读取时按最新的人物表渲染，改名、合并人物不用重建向量；按人找记忆以后走人物路（第 7 项）。"""
    model = models.get(record.memory_type)
    aliases = model.aliases(record) if model else {}
    me = SELF_THIRD if model and model.narration == "third" else "我"
    return lambda t: _CODE.sub(lambda m: me if m.group(1) == ME else aliases.get(m.group(1), "某人"), t or "")


class RepoMemoryQuery:
    """MemoryQuery 的实现：召回和规划只能经它查。召回结果都只是候选，调用方按记录的配料表重新判定。"""

    def __init__(self, ctx: AppContext, models: MemoryModelRegistry, memories, retrieval=None):
        self.ctx, self.models, self.memories = ctx, models, memories
        self.retrieval = retrieval
        self.timings: dict[str, float] = {}  # 这次读取各步的耗时（毫秒），记日志
        self._lookups: dict[tuple[str, str], Any] = {}

    def by_time(self, key: UserKey, memory_type: str, label_ids, lo, hi, levels, limit, exclude):
        return self.memories.by_time(key.account_domain, key.user_id, memory_type, list(label_ids), lo, hi,
                                     list(levels), limit, list(exclude))

    def of_units(self, key: UserKey, memory_type: str, units) -> list[MemoryRecord]:
        return self.memories.of_units(key.account_domain, key.user_id, memory_type, list(units))

    def map_parallel(self, what: str, fn, items, timeout: float) -> list:
        from .retrieval import parallel_within
        return parallel_within(what, timeout, [lambda x=x: fn(x) for x in items])

    def semantic(self, key: UserKey, memory_type: str, text: str, label_ids, levels, limit, lo, hi):
        r = self.retrieval
        if r is None or not r.semantic_ready or not label_ids or not text:
            return []

        model = self.models.get(memory_type)

        def go():
            [vec] = r.embedder.embed([text], query=True, instruct=model.retrieval_task if model else "")
            return r.vectors.search(key.account_domain, key.user_id, memory_type, vec, list(label_ids), list(levels),
                                    limit, int(lo.timestamp() * 1000) if lo else None,
                                    int(hi.timestamp() * 1000) if hi else None)
        hits, ms = within("语义检索", r.embed_timeout, go)
        self.timings[f"semantic.{memory_type}"] = ms
        return hits or []

    def renderer(self, record: MemoryRecord) -> Callable[[str], str]:
        k = (record.account_domain, record.user_id)
        lookup = self._lookups.get(k)
        if lookup is None:
            lookup = self._lookups[k] = self.ctx.people.person_lookup(*k)
        return renderer_for(self.ctx, self.models, record, lookup.prefetch(codes_of([record])))

    def persons(self, key: UserKey) -> list[PersonCard]:
        """规划用的人物表：有名字的人和本人，带人物内核。"""
        return self.ctx.people.roster(key.account_domain, key.user_id)

    def person_edges(self, key: UserKey) -> list[tuple[str, str, str]]:
        return self.ctx.people.relation_edges(key.account_domain, key.user_id)

    def plan(self, spec, payload: dict[str, Any], trace: str) -> dict[str, Any] | None:
        r = self.retrieval
        if r is None or r.generator is None:
            return None
        out, ms = within(spec.name, r.plan_timeout, lambda: r.generator.run(spec, payload, trace=trace), trace)
        self.timings[spec.name] = ms
        return out


@dataclass
class ReadScope:
    """一次读取的权限结果：每个请求算一次，下推到每一次查询里。rt 为 None 表示这个进程读不到派生数据。"""

    caller: Caller
    access: Access | None
    key: UserKey
    rt: Any
    visible: VisibleLabels
    lookups: dict = field(default_factory=dict)   # 这个请求的人物查询缓存（PersonLookup），渲染前批量预取

    def people(self, ctx: AppContext):
        lookup = self.lookups.get("people")
        if lookup is None:
            lookup = self.lookups["people"] = ctx.people.person_lookup(self.key.account_domain, self.key.user_id)
        return lookup

    @property
    def blocked(self) -> set[str]:
        return self.visible.blocked_memory_ids

    @property
    def confirm_items(self) -> set[str]:
        return self.visible.confirm_memory_ids

    def readable_scope(self) -> RecallScope:
        return RecallScope(tuple(sorted(self.visible.readable)), tuple(sorted(self.blocked | self.confirm_items)))

    def confirm_scope(self) -> RecallScope:
        return RecallScope(tuple(sorted(self.visible.confirm)), tuple(sorted(self.blocked)))

    def classify(self, m: MemoryRecord) -> tuple[str, list[PermissionGroup]]:
        """一条记忆对读取方：readable / confirm（附需要确认的组；被指定条目 once 挡住时为空，类别取原文自己的）/ gone。"""
        if m.memory_id in self.blocked:
            return "gone", []
        if m.label_id in self.visible.readable:
            return ("confirm", []) if m.memory_id in self.confirm_items else ("readable", [])
        if m.label_id in self.visible.confirm:
            return "confirm", self.visible.confirm[m.label_id]
        return "gone", []

    def split(self, records: Iterable[MemoryRecord]) -> tuple[list[MemoryRecord], Held]:
        readable, held = [], []
        for m in records:
            kind, groups = self.classify(m)
            if kind == "readable":
                readable.append(m)
            elif kind == "confirm":
                held.append((m, groups))
        return readable, held

    def item_once(self, memory_type: str, keep: Callable[[MemoryRecord], bool] = lambda m: True) -> Held:
        """被指定条目 once 挡住、配料表本身能读的记忆（召回时已排除，要单独进 withheld）。"""
        if not self.confirm_items or self.rt is None:
            return []
        recs = self.rt.memories.get_many(self.key.account_domain, self.key.user_id, sorted(self.confirm_items))
        return [(m, []) for m in recs if m.memory_type == memory_type and m.label_id in self.visible.readable
                and keep(m)]


class MemoryReadService:
    def __init__(self, ctx: AppContext, models: MemoryModelRegistry):
        self.ctx = ctx
        self.models = models
        self.handlers: dict[str, ReleaseHandler] = {}  # 发起读取的接口 → 票据取回时怎么输出

    @property
    def rt(self):
        return self.ctx.pipeline or self.ctx.derived_view

    # ---------------- 权限 ----------------
    def scope(self, caller: Caller, access: Access | None, released: frozenset = frozenset()) -> ReadScope:
        domain, user = require_user(caller)
        reader = reader_app(self.ctx, caller)
        rt = self.rt
        settings = self.ctx.permissions.of_user(domain, user)
        rc = read_ctx(reader, access)
        visible = VisibleLabels.compute(rt.labels.all_of(domain, user) if rt else {}, settings, rc, released)
        if rt is not None:
            deny, once = item_level_blocks(settings, rc)
            visible.blocked_memory_ids = self._using_items(rt, domain, user, deny)
            visible.confirm_memory_ids = self._using_items(rt, domain, user, once) - visible.blocked_memory_ids
        step("权限", f"{reader.app_id if reader else caller.app_id} 读 {domain}:{user} 的记忆：可读配料表 {len(visible.readable)} 个、"
             f"需要确认 {len(visible.confirm)} 个、被指定条目挡住的记忆 {len(visible.blocked_memory_ids)} 条（deny）/ "
             f"{len(visible.confirm_memory_ids)} 条（once）", reader=caller.app_id, access=access, released=released,
             settings=settings, visible=visible)
        return ReadScope(caller, access, UserKey(domain, user), rt, visible)

    @staticmethod
    def _using_items(rt, domain: str, user: str, item_ids: set[str]) -> set[str]:
        """指定条目的 deny / once 设置挡住用到这些原文的记忆：deny 当不存在，once 需要确认。"""
        if not item_ids:
            return set()
        segs = rt.segments.using_items(domain, user, sorted(item_ids))
        return {m.memory_id for m in rt.memories.using_segments(domain, user, [s.segment_id for s in segs])}

    def store(self, scope: ReadScope) -> RepoMemoryQuery:
        return RepoMemoryQuery(self.ctx, self.models, scope.rt.memories, self.ctx.retrieval)

    def by_ids(self, scope: ReadScope, ids: Sequence[str],
               memory_type: str | None = None) -> tuple[list[MemoryRecord], Held]:
        """按 ID 取，按请求的顺序；读不到又不需要确认的、不是这个类型的当作不存在。"""
        if scope.rt is None or not ids:
            return [], []
        found = {m.memory_id: m for m in scope.rt.memories.get_many(scope.key.account_domain, scope.key.user_id,
                                                                     list(dict.fromkeys(ids)))}
        return scope.split(found[i] for i in dict.fromkeys(ids)
                           if i in found and (memory_type is None or found[i].memory_type == memory_type))

    # ---------------- withheld 与票据 ----------------
    def withheld(self, scope: ReadScope, held: Held, source: str, **extra: Any) -> list[dict[str, Any]]:
        """被挡住的记忆 → withheld（列的是这一组里记忆来源的原文，data-model Withheld）；票据里存这几条记忆的 ID，
        取回时按 ID 读，用 handlers[source] 输出成发起读取的接口的形状。"""
        col = WithheldCollector(self.ctx, scope.caller, READ_KIND, scope.access)
        if held and scope.rt is not None:
            want: dict[str, set[Category] | None] = {m.memory_id: ({g.category for g in groups} or None)
                                                      for m, groups in held}
            for src in scope.rt.memories.source_items(scope.key.account_domain, scope.key.user_id, list(want)):
                cats = want.get(src.memory_id)
                if cats is None or (src.owner_app_id, src.kind, src.subtype) in cats:
                    col.add(src, src.visibility)
        ids = list(dict.fromkeys(m.memory_id for m, _ in held))
        return col.build({"source": source, "memory_ids": ids, **extra})

    def read_released(self, caller: Caller, ticket: Ticket, group: list[Ticket], access: Access) -> dict:
        """票据取回：直接读当时被挡住的那几条记忆；整组批准的类别这次放行，只批准其中几条的不放行记忆（concepts §6.5）。"""
        released = frozenset((x.owner_app_id, x.kind, x.subtype) for x in group if x.released_whole_group)
        scope = self.scope(caller, access, released)
        extra = dict(ticket.extra)
        readable, held = self.by_ids(scope, extra.get("memory_ids") or [])
        step("票据取回", f"票据 {ticket.ticket_id}：当时挡住的 {len(extra.get('memory_ids') or [])} 条记忆，这次能读 {len(readable)} 条、"
             f"仍需确认 {len(held)} 条", ticket=ticket, group=[x.ticket_id for x in group], released=released,
             readable=[m.memory_id for m in readable], held=[(m.memory_id, g) for m, g in held])
        out = self.handlers[extra.get("source", "context")](scope, readable, held, extra)
        audit(self.ctx, caller, "tickets.read", decision_of(out["withheld"]), [m.memory_id for m in readable], access,
              withheld=out["withheld"], owners={x.owner_app_id for x in group})
        return out

    def audit(self, scope: ReadScope, action: str, used: Sequence[MemoryRecord], withheld: list) -> None:
        audit(self.ctx, scope.caller, action, decision_of(withheld), [m.memory_id for m in used], scope.access,
              withheld=withheld, owners={g.owner_app_id for m in used for g in m.label.groups})

    # ---------------- 输出 ----------------
    @staticmethod
    def _renderer(lookup, third_person: bool = False, aliases: dict[str, str] | None = None) -> Callable[[str], str]:
        return lambda t: render(t, lookup, third_person, aliases) or ""

    @staticmethod
    def _mentions(lookup, template: str) -> list[dict[str, Any]]:
        out = []
        for code in template_ids(template):
            p = lookup(code)
            if p is None or p.deleted:
                out.append({"person_id": code, "confirmed": False})
                continue
            m = {"person_id": p.person_id, "confirmed": p.confirmed}
            if p.person_type == "user":
                m["name"] = "我"
            elif p.confirmed and p.name:
                m["name"] = p.name
            out.append(m)
        return out

    def load_segments(self, scope: ReadScope, memories: Sequence[MemoryRecord], full: bool,
                      limit: int | None = None) -> dict[str, Segment]:
        """记忆引用的有效 Segment（排除已作废的段），一次批量取。full=False 只取轻字段（标题、时间、来源），够渲染 Memory.sources；
        要附上 Segment（include_segments）时取完整的一次，渲染 sources 也用它，不再查第二遍。"""
        if scope.rt is None or not memories:
            return {}
        key = scope.key
        ids = list(dict.fromkeys(sid for m in memories for sid, _ in (m.sources[:limit] if limit else m.sources)))
        return {s.segment_id: s for s in scope.rt.segments.get_many(key.account_domain, key.user_id, ids,
                                                                    light=not full) if not s.superseded}

    def render(self, scope: ReadScope, memories: Sequence[MemoryRecord],
               include_segments: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
        """(Memory 对象, include_segments 时的 Segment 对象)。"""
        segs = self.load_segments(scope, memories, include_segments)
        return self.memories_out(scope, memories, segs), \
            (self.segments_out(scope, memories, segs) if include_segments else None)

    def memories_out(self, scope: ReadScope, memories: Sequence[MemoryRecord],
                     segs: dict[str, Segment] | None = None,
                     scores: dict[str, float] | None = None) -> list[dict[str, Any]]:
        """Memory 对象（data-model Memory）。segs 是已经取好的来源 Segment；不给时批量取轻字段。
        scores：带问题读取、精排成功时每条的相关度（Memory.score）。"""
        if not memories:
            return []
        if segs is None:
            segs = self.load_segments(scope, memories, False)
        lookup = scope.people(self.ctx).prefetch(codes_of(memories, segs.values()))  # 整页一次批量取人物
        out = []
        for m in memories:
            model = self.models.get(m.memory_type)
            render_fn = renderer_for(self.ctx, self.models, m, lookup)
            live = [s for sid, _ in m.sources if (s := segs.get(sid)) is not None and not s.superseded]
            sources = [{"segment_id": s.segment_id, "title": render_fn(s.title),
                        "time_range": [timeutil.iso(s.start_at), timeutil.iso(s.end_at)],
                        "items": self._segment_sources(s)} for s in live[:MAX_SOURCES]]
            mentions = self._mentions(lookup, m.content_template)
            out.append({"memory_id": m.memory_id, "memory_type": m.memory_type, "version": m.version,
                        "content": render_fn(m.content_template), "content_template": m.content_template,
                        "data": model.present(m, render_fn) if model else dict(m.data),
                        "time_range": [timeutil.iso(m.start_at), timeutil.iso(m.end_at)], "mentions": mentions,
                        "identity_confirmed": all(x["confirmed"] for x in mentions), "sources": sources,
                        "sources_total": len(live), "visibility": str(m.visibility), "created_at": m.created_at,
                        "updated_at": m.updated_at,
                        **({"score": round(scores[m.memory_id], 4)} if scores and m.memory_id in scores else {})})
        return out

    def _segment_sources(self, s: Segment) -> list[dict[str, Any]]:
        return [{"item_id": x["item_id"], "item_version": x["item_version"], "owner_app_id": x["owner_app_id"],
                 "owner_app_name": self.ctx.app_name(x["owner_app_id"]),
                 **({"locator": x["locator"]} if x.get("locator") else {})} for x in s.sources]

    def segments_out(self, scope: ReadScope, memories: Sequence[MemoryRecord],
                     segs: dict[str, Segment] | None = None) -> list[dict[str, Any]]:
        """include_segments：只含读取方能读的 Segment；读不到的不单独进 withheld（对应的记忆已经在里面）。"""
        if segs is None:
            segs = self.load_segments(scope, memories, True)
        lookup = scope.people(self.ctx).prefetch(codes_of([], segs.values()))
        render_fn = self._renderer(lookup)
        out = []
        for s in sorted(segs.values(), key=lambda s: (s.start_at, s.seq, s.segment_id)):
            if s.superseded or s.label_id not in scope.visible.readable:
                continue
            out.append({
                "segment_id": s.segment_id, "observation_id": s.observation_id, "seq": s.seq,
                "owner_app_id": s.owner_app_id, "owner_app_name": self.ctx.app_name(s.owner_app_id),
                "kind": s.kind, "subtype": s.subtype, "time_range": [timeutil.iso(s.start_at), timeutil.iso(s.end_at)],
                "utc_offset": s.utc_offset, "source_context": copy.deepcopy(s.source_context),
                "entries": [self._entry(e, render_fn) for e in s.entries],
                "text": render_fn(s.text), "title": render_fn(s.title),
                "summary": render_fn(s.summary), "points": [render_fn(p) for p in s.points], "tags": list(s.tags),
                "mentions": self._mentions(lookup, " ".join("{{" + c + "}}" for c in s.person_codes())),
                "sources": self._segment_sources(s), "visibility": str(s.visibility),
                "created_at": s.created_at})
        return out

    @staticmethod
    def _entry(e: dict[str, Any], render_fn) -> dict[str, Any]:
        out = dict(e)
        sp = out.get("speaker")
        if sp and (sp == "me" or sp.startswith("p_")):
            out["speaker"] = render_fn("{{" + sp + "}}") or ANONYMOUS
        if "content" in out:
            out["content"] = [
                {**b, "description": render_fn(b["description"])}
                if isinstance(b, dict) and isinstance(b.get("description"), str) and "{{" in b["description"]
                else b
                for b in out["content"]
            ]
        return out
