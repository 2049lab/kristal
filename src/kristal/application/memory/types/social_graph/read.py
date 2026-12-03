"""社交图谱记忆的专属读取接口（docs/api.md §9.5）：:list、:get、:graph。

全部经 MemoryReadService 做统一的配料表权限判定、withheld 票据签发与取回、人物代号渲染及来源段组装，
对外完全屏蔽底层多表细节。
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from kristal.api.common import Caller, bounds_of
from kristal.api.memory.types.social_graph import (
    SocialGraphGetRequest,
    SocialGraphListRequest,
    SocialGraphViewRequest,
)
from kristal.domain.errors import invalid_request
from kristal.domain.graph.directory import ME
from kristal.domain.graph.phonetic import sounds_like
from kristal.domain.memory.model import MemoryRecord
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.memory.types.social_graph.clues import TIE_ORDER, person_of_unit, person_unit
from kristal.domain.models import MemoryType, TieStrength
from kristal.infrastructure.telemetry.logs import step

from ....support import AppContext, partial, require_scope
from ...read import WITHHELD_SCAN, Held, MemoryReadService, ReadScope, renderer_for

SOURCE_LIST = "social_graph.list"
SOURCE_GET = "social_graph.get"
SOURCE_GRAPH = "social_graph.graph"
MT = MemoryType.SOCIAL_GRAPH
DEFAULT_LIMIT = 20


def _sort_key(rec: MemoryRecord, order: str) -> tuple:
    if order == "closeness_desc":
        tie = rec.data.get("tie_strength", "")
        rank = TIE_ORDER.get(TieStrength(tie), 2) if tie in tuple(TieStrength) else 2
        return (rank, -int(rec.data.get("clue_count", 0)), -int(rec.end_at.timestamp() * 1000), rec.memory_id)
    return (-int(rec.end_at.timestamp() * 1000), rec.memory_id)


def _matches_filter(rec: MemoryRecord, person, ties: set[str], rel_q: str | None) -> bool:
    if ties and rec.data.get("tie_strength") not in ties:
        return False
    if not rel_q:
        return True
    q = rel_q.strip()
    names = [n for n in [person.name if person else None, *(person.aliases if person else ()),
                         *(person.spoken_names if person else ())] if n]
    rel = (rec.data.get("relation_to_user") or (person.relation_to_user if person else "") or "")
    if any(q in n or n in q for n in names) or (names and sounds_like(q, names)):
        return True
    return q in rel or rel in q or q in (rec.data.get("identity") or "")


def _sig(ties: list[str], rel_q: str | None, lo, hi, order: str) -> str:
    raw = json.dumps([sorted(ties), rel_q or "", lo.isoformat() if lo else None, hi.isoformat() if hi else None, order],
                     ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()[:10]


def _encode_cursor(offset: int, sig: str) -> str:
    return "sg_" + base64.urlsafe_b64encode(json.dumps([offset, sig]).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, sig: str) -> int:
    try:
        if not cursor.startswith("sg_"):
            raise ValueError
        raw = cursor[3:]
        offset, s = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        ok = isinstance(offset, int) and offset >= 0
    except (ValueError, TypeError):
        raise invalid_request("cursor 无效")
    if not ok or s != sig:
        raise invalid_request("cursor 与本次查询条件不匹配")
    return offset


class SocialGraphAppService:
    def __init__(self, ctx: AppContext, models: MemoryModelRegistry, reader: MemoryReadService):
        self.ctx = ctx
        self.models = models
        self.read = reader
        reader.handlers[SOURCE_LIST] = self._released_memories
        reader.handlers[SOURCE_GET] = self._released_memories
        reader.handlers[SOURCE_GRAPH] = self._released_graph

    # ---------------- :list ----------------
    def list(self, caller: Caller, req: SocialGraphListRequest) -> dict:
        require_scope(caller, "memories:read")
        scope = self.read.scope(caller, req.access)
        lo, hi = bounds_of(req.time_range)
        ties = list(dict.fromkeys(req.tie_strengths or []))
        tie_set = set(ties)
        order = req.order or "recent_desc"
        limit = req.limit or DEFAULT_LIMIT
        sig = _sig(ties, req.relation_query, lo, hi, order)
        offset = _decode_cursor(req.cursor, sig) if req.cursor else 0

        page_recs: list[MemoryRecord] = []
        held: Held = []
        nxt = None
        if scope.rt is not None:
            d, u = scope.key.account_domain, scope.key.user_id
            humans = {p.person_id: p for p in self.ctx.people.visible_humans(d, u)}
            rs = scope.readable_scope()
            rows = scope.rt.memories.by_time(d, u, MT, list(rs.label_ids), lo, hi, ["person"], 500, list(rs.exclude)) \
                if rs.label_ids else []
            matched = [r for r in rows if (pid := person_of_unit(r.unit)) in humans
                       and _matches_filter(r, humans.get(pid), tie_set, req.relation_query)]
            matched.sort(key=lambda r: _sort_key(r, order))
            page_recs = matched[offset:offset + limit]
            if offset + limit < len(matched):
                nxt = _encode_cursor(offset + limit, sig)
            if offset == 0:
                held = self._held_matching(scope, humans, tie_set, req.relation_query, lo, hi)

        withheld = self.read.withheld(scope, held, SOURCE_LIST, include_segments=bool(req.include_segments)) \
            if offset == 0 else []
        out = {**self._memories_payload(scope, page_recs, bool(req.include_segments)), "next_cursor": nxt}
        self.read.audit(scope, "memories.social_graph.list", page_recs, withheld)
        step("查询", f"social_graph:list 返回 {len(page_recs)} 条，withheld {len(held)} 条", count=len(page_recs))
        return partial(withheld, **out)

    # ---------------- :get ----------------
    def get(self, caller: Caller, req: SocialGraphGetRequest) -> dict:
        require_scope(caller, "memories:read")
        if not req.person_ids and not req.memory_ids:
            raise invalid_request("person_ids 和 memory_ids 至少要传一个")
        scope = self.read.scope(caller, req.access)
        d, u = scope.key.account_domain, scope.key.user_id
        readable: list[MemoryRecord] = []
        held: Held = []
        seen_ids: set[str] = set()

        if req.memory_ids:
            r_ids, h_ids = self.read.by_ids(scope, req.memory_ids, MT)
            for m in r_ids:
                if m.memory_id not in seen_ids:
                    seen_ids.add(m.memory_id)
                    readable.append(m)
            held.extend(h_ids)

        if req.person_ids and scope.rt is not None:
            resolved = self.ctx.people.lookup(d, u, req.person_ids)
            pids = [p.person_id for c in req.person_ids if (p := resolved.get(c)) is not None and p.visible and p.person_type == "human"]
            units = [person_unit(pid) for pid in dict.fromkeys(pids)]
            by_unit = {m.unit: m for m in scope.rt.memories.of_units(d, u, MT, units)}
            for unit in units:
                m = by_unit.get(unit)
                if m is None or m.memory_id in seen_ids:
                    continue
                status, groups = scope.classify(m)
                if status == "readable":
                    seen_ids.add(m.memory_id)
                    readable.append(m)
                elif status == "confirm":
                    held.append((m, groups))

        withheld = self.read.withheld(scope, held, SOURCE_GET, include_segments=bool(req.include_segments),
                                      include_clues=bool(req.include_clues))
        out = self._memories_payload(scope, readable, bool(req.include_segments), bool(req.include_clues))
        self.read.audit(scope, "memories.social_graph.get", readable, withheld)
        return partial(withheld, **out)

    # ---------------- :graph ----------------
    def graph(self, caller: Caller, req: SocialGraphViewRequest) -> dict:
        require_scope(caller, "memories:read")
        scope = self.read.scope(caller, req.access)
        ties = set(req.tie_strengths or [])
        nodes, edges, used, held = self._build_graph(scope, ties)
        withheld = self.read.withheld(scope, held, SOURCE_GRAPH, tie_strengths=list(ties))
        self.read.audit(scope, "memories.social_graph.graph", used, withheld)
        return partial(withheld, nodes=nodes, edges=edges)

    def _build_graph(self, scope: ReadScope, ties: set[str],
                     allowed_override: dict[str, MemoryRecord] | None = None):
        d, u = scope.key.account_domain, scope.key.user_id
        me = self.ctx.people.ensure_me(d, u)
        humans = self.ctx.people.visible_humans(d, u)
        by_unit: dict[str, MemoryRecord] = {}
        if scope.rt is not None and humans:
            by_unit = {m.unit: m for m in scope.rt.memories.of_units(d, u, MT, [person_unit(p.person_id) for p in humans])}

        readable_by_pid: dict[str, MemoryRecord] = {}
        held: Held = []
        for p in humans:
            m = (allowed_override or {}).get(p.person_id) or by_unit.get(person_unit(p.person_id))
            if m is None:
                continue
            if allowed_override is not None and p.person_id in allowed_override:
                readable_by_pid[p.person_id] = m
                continue
            status, groups = scope.classify(m)
            if status == "readable":
                readable_by_pid[p.person_id] = m
            elif status == "confirm":
                held.append((m, groups))

        nodes: list[dict[str, Any]] = [{
            "person_id": me.person_id,
            "is_user": True,
            **({"name": me.name} if me.name else {}),
            "aliases": list(me.aliases),
            "source": me.source,
            "updated_at": me.updated_at,
        }]
        kept_pids = {me.person_id}
        used: list[MemoryRecord] = []
        lookup = self.ctx.people.person_lookup(d, u).prefetch([ME, me.person_id, *(p.person_id for p in humans)])

        for p in sorted(humans, key=lambda x: (x.created_at, x.person_id)):
            m = readable_by_pid.get(p.person_id)
            if ties and (m is None or m.data.get("tie_strength") not in ties):
                continue
            kept_pids.add(p.person_id)
            node: dict[str, Any] = {
                "person_id": p.person_id,
                "is_user": False,
                **({"name": p.name} if p.name and p.confirmed else {}),
                "aliases": list(p.aliases) if p.confirmed else [],
                **({"relation_to_user": p.relation_to_user} if p.relation_to_user else {}),
                "source": p.source,
                "updated_at": m.updated_at if m else p.updated_at,
            }
            if m is not None:
                render = renderer_for(self.ctx, self.models, m, lookup)
                node.update({
                    "tie_strength": m.data.get("tie_strength", "familiar"),
                    "relation_status": render(m.data.get("relation_status", "")),
                    "summary": render(m.content_template),
                    "memory_id": m.memory_id,
                })
                used.append(m)
            nodes.append(node)

        edges: list[dict[str, Any]] = []
        seen_exact: set[tuple[str, str, str]] = set()
        seen_mem_pairs: set[tuple[str, str]] = set()
        for r in self.ctx.people.all_relations(d, u):
            if r.from_person_id not in kept_pids or r.to_person_id not in kept_pids:
                continue
            undir = tuple(sorted((r.from_person_id, r.to_person_id)))
            if r.source == "user":
                pair = (r.from_person_id, r.to_person_id, r.type)
                if pair in seen_exact:
                    continue
                seen_exact.add(pair)
                seen_mem_pairs.add(undir)
            else:
                if undir in seen_mem_pairs:
                    continue
                seen_mem_pairs.add(undir)
            edge: dict[str, Any] = {
                "edge_id": r.relation_id,
                "from_person_id": r.from_person_id,
                "to_person_id": r.to_person_id,
                "type": r.type,
                "source": r.source,
            }
            target_mem = readable_by_pid.get(r.to_person_id) if r.from_person_id == me.person_id else None
            if target_mem is not None:
                render = renderer_for(self.ctx, self.models, target_mem, lookup)
                edge["tie_strength"] = target_mem.data.get("tie_strength", "familiar")
                raw_desc = render(target_mem.data.get("relation_status", "")) or (render(r.description) if r.description else "")
                if raw_desc:
                    edge["description"] = raw_desc
            elif r.description:
                from kristal.domain.graph.persons import render as render_person
                edge["description"] = render_person(r.description, lookup, third_person=True) or r.description
            edges.append(edge)

        # 若某角色有 relation_to_user 但尚未落显式关系行，补齐一条 me → p 的推导边保证图连通
        for p in humans:
            if p.person_id in kept_pids and p.relation_to_user:
                if not any(e["from_person_id"] == me.person_id and e["to_person_id"] == p.person_id for e in edges):
                    m = readable_by_pid.get(p.person_id)
                    edge = {
                        "edge_id": f"edge_{me.person_id}_{p.person_id}",
                        "from_person_id": me.person_id,
                        "to_person_id": p.person_id,
                        "type": p.relation_to_user,
                        "source": p.source,
                    }
                    if m is not None:
                        render = renderer_for(self.ctx, self.models, m, lookup)
                        edge["tie_strength"] = m.data.get("tie_strength", "familiar")
                        edge["description"] = render(m.data.get("relation_status", ""))
                    edges.append(edge)
        return nodes, edges, used, held

    def _held_matching(self, scope: ReadScope, humans: dict[str, Any], ties: set[str], rel_q: str | None,
                       lo, hi) -> Held:
        d, u = scope.key.account_domain, scope.key.user_id
        cs = scope.confirm_scope()
        held: Held = []
        if cs.label_ids:
            for m in scope.rt.memories.by_time(d, u, MT, list(cs.label_ids), lo, hi, ["person"],
                                               WITHHELD_SCAN, list(cs.exclude)):
                pid = person_of_unit(m.unit)
                if pid in humans and _matches_filter(m, humans.get(pid), ties, rel_q):
                    held.append((m, scope.visible.confirm[m.label_id]))
        held += scope.item_once(MT, lambda m: (pid := person_of_unit(m.unit)) in humans
                                and _matches_filter(m, humans.get(pid), ties, rel_q)
                                and (lo is None or m.end_at >= lo) and (hi is None or m.start_at < hi))
        return held

    def _memories_payload(self, scope: ReadScope, recs: list[MemoryRecord], include_segments: bool,
                          include_clues: bool = False) -> dict[str, Any]:
        out_mems, segs_out = self.read.render(scope, recs, include_segments)
        if include_clues and recs and scope.rt is not None and getattr(scope.rt, "social_graph", None) is not None:
            d, u = scope.key.account_domain, scope.key.user_id
            readable_labels = set(scope.readable_scope().label_ids)
            pids = [pid for r in recs if (pid := person_of_unit(r.unit))]
            clues_all = scope.rt.social_graph.clues_of(d, u, pids)
            by_pid: dict[str, list] = {}
            for c in clues_all:
                if c.label_id in readable_labels:
                    by_pid.setdefault(c.person_id, []).append(c)
            lookup = self.ctx.people.person_lookup(d, u)
            for rec, mo in zip(recs, out_mems):
                pid = person_of_unit(rec.unit)
                render = renderer_for(self.ctx, self.models, rec, lookup)
                mo["data"]["clues"] = [
                    {
                        "segment_id": c.segment_id,
                        "day": c.local_day.isoformat(),
                        "mode": str(c.mode),
                        "summary": render(c.summary),
                        "relation_signal": render(c.relation_signal),
                        "weight": c.weight,
                        "milestone": c.milestone,
                    }
                    for c in by_pid.get(pid or "", [])
                ]
        out: dict[str, Any] = {"memories": out_mems}
        if include_segments and segs_out is not None:
            out["segments"] = segs_out
        return out

    def _released_memories(self, scope: ReadScope, readable: list[MemoryRecord], still_held: Held,
                           extra: dict[str, Any]) -> dict:
        rest = {k: v for k, v in extra.items() if k not in ("source", "memory_ids")}
        withheld = self.read.withheld(scope, still_held, extra.get("source", SOURCE_GET), **rest)
        out = self._memories_payload(scope, readable, bool(extra.get("include_segments")),
                                     bool(extra.get("include_clues")))
        return partial(withheld, **out)

    def _released_graph(self, scope: ReadScope, readable: list[MemoryRecord], still_held: Held,
                        extra: dict[str, Any]) -> dict:
        allowed = {pid: m for m in readable if (pid := person_of_unit(m.unit))}
        ties = set(extra.get("tie_strengths") or [])
        nodes, edges, _, more_held = self._build_graph(scope, ties, allowed_override=allowed)
        held_ids = {m.memory_id for m, _ in still_held}
        combined_held = still_held + [(m, g) for m, g in more_held if m.memory_id not in held_ids]
        rest = {k: v for k, v in extra.items() if k not in ("source", "memory_ids")}
        withheld = self.read.withheld(scope, combined_held, SOURCE_GRAPH, **rest)
        return partial(withheld, nodes=nodes, edges=edges)
