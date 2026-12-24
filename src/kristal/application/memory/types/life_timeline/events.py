"""人生事件的读接口（docs/api.md §9.4）：`life_timeline/events:list`、`events:get`。

权限和叙事同一套（MemoryReadService）：一个事件能不能读，按它的梗概那条记忆（单元 event:<id>）的配料表判断——
它是事件全部记录的出处段的并集；还没写出梗概的事件不出现（梗概在事件被碰到后几分钟内写出）。
关系的另一端读不到时这条关系不出现；记录的出处段只在 include_segments 时附上、且只给读取方能读的。
列表的 withheld 按页统计：每页只报这一页扫过的事件里需要确认的。
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, Sequence

from kristal.api.common import Caller, bounds_of
from kristal.api.memory.types.life_timeline import LifeEventsGetRequest, LifeEventsListRequest
from kristal.domain import timeutil
from kristal.domain.errors import invalid_request
from kristal.domain.memory.model import MemoryRecord
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.memory.types.life_timeline.events import (LifeEvent, event_of_unit, event_unit,
                                                                 from_ms, importance, story_unit)
from kristal.domain.models import LinkStatus, MemoryType
from kristal.infrastructure.telemetry.logs import step

from ....support import AppContext, partial, require_scope
from ...read import Held, MemoryReadService, ReadScope, renderer_for

SOURCE = "life_timeline.events"
MT = MemoryType.LIFE_TIMELINE
DEFAULT_LIMIT = 20
SCAN_ROUNDS = 5          # 一页最多扫几批（筛掉读不到、不满足状态和重要程度的之后凑满一页）【初值】
ALL_INCLUDE = ("entries", "links", "story", "chapters")


class LifeEventsAppService:
    def __init__(self, ctx: AppContext, models: MemoryModelRegistry, reader: MemoryReadService):
        self.ctx, self.models, self.read = ctx, models, reader
        reader.handlers[SOURCE] = self._released

    # ---------------- :list ----------------
    def list(self, caller: Caller, req: LifeEventsListRequest) -> dict:
        require_scope(caller, "memories:read")
        scope = self.read.scope(caller, req.access)
        lo, hi = bounds_of(req.time_range)
        order = "first_asc" if req.order == "first_active_asc" else "last_desc"
        limit = req.limit or DEFAULT_LIMIT
        statuses = set(req.status or [])
        min_imp = req.min_importance or 0.0
        sig = _signature([lo.isoformat() if lo else None, hi.isoformat() if hi else None, order, sorted(statuses),
                          sorted(req.nature or []), sorted(req.category or []), min_imp])
        after = _decode_cursor(req.cursor, sig) if req.cursor else None
        out: list[tuple[LifeEvent, MemoryRecord]] = []
        held: Held = []
        nxt = None
        repo = getattr(scope.rt, "life_events", None) if scope.rt is not None else None
        if repo is not None:
            d, u = scope.key.account_domain, scope.key.user_id
            now = timeutil.now()
            cur = after
            for _ in range(SCAN_ROUNDS):
                rows = repo.list(d, u, list(req.nature or []), list(req.category or []),
                                 int(lo.timestamp() * 1000) if lo else None, int(hi.timestamp() * 1000) if hi else None,
                                 order, cur, limit * 2)
                if not rows:
                    cur = None
                    break
                cards = self._cards(scope, rows)
                for e in rows:
                    cur = ((e.last_ms if order == "last_desc" else e.first_ms) or 0, e.event_id)
                    card = cards.get(e.event_id)
                    if card is None:
                        continue
                    if statuses and e.shown_status(now) not in statuses:
                        continue
                    if importance(e.attention, card.data.get("impact")) < min_imp:
                        continue
                    kind, groups = scope.classify(card)
                    if kind == "readable":
                        out.append((e, card))
                    elif kind == "confirm":
                        held.append((card, groups))
                    if len(out) >= limit:
                        break
                if len(out) >= limit or len(rows) < limit * 2:
                    break
            more = len(out) >= limit and cur is not None
            nxt = _encode_cursor(cur, sig) if more else None
        withheld = self.read.withheld(scope, held, SOURCE)
        events = self._render(scope, out, include=(), stories={}, chapters={})
        self.read.audit(scope, "memories.life_timeline.events.list", [c for _, c in out], withheld)
        step("查询", f"列出事件：这一页 {len(events)} 个，需要确认 {len(held)} 个" + ("，还有下一页" if nxt else ""),
             request=req, events=[(e.event_id, c.memory_id) for e, c in out], held=[(m.memory_id, g) for m, g in held],
             next_cursor=nxt)
        return partial(withheld, events=events, next_cursor=nxt)

    # ---------------- :get ----------------
    def get(self, caller: Caller, req: LifeEventsGetRequest) -> dict:
        require_scope(caller, "memories:read")
        scope = self.read.scope(caller, req.access)
        include = tuple(req.include or ALL_INCLUDE)
        readable, held, requested = self._by_ids(scope, req.event_ids)
        out, segs, story_held = self._output(scope, readable, include, bool(req.include_segments), requested)
        held = held + story_held
        withheld = self.read.withheld(scope, held, SOURCE, include=list(include),
                                      include_segments=bool(req.include_segments))
        self.read.audit(scope, "memories.life_timeline.events.get", [c for _, c in readable], withheld)
        step("查询", f"按 ID 取 {len(req.event_ids)} 个事件：能读 {len(out)} 个，需要确认 {len(held)} 条", request=req,
             requested=requested, readable=[(e.event_id, c.memory_id) for e, c in readable],
             held=[(m.memory_id, g) for m, g in held])
        return partial(withheld, events=out, **({"segments": segs} if req.include_segments else {}))

    def _by_ids(self, scope: ReadScope, ids: Sequence[str]) -> tuple[list[tuple[LifeEvent, MemoryRecord]], Held,
                                                                     dict[str, str]]:
        """按 ID 取（按请求的顺序）；被合并的跟一跳 merged_into，返回保留的事件并记下请求的 ID。"""
        repo = getattr(scope.rt, "life_events", None) if scope.rt is not None else None
        if repo is None:
            return [], [], {}
        d, u = scope.key.account_domain, scope.key.user_id
        found = repo.get_many(d, u, list(dict.fromkeys(ids)))
        targets = {e.merged_into for e in found.values() if e.merged_into and e.merged_into not in found}
        found.update(repo.get_many(d, u, sorted(targets)))
        order, requested = [], {}
        for i in dict.fromkeys(ids):
            e = found.get(i)
            if e is not None and e.merged_into:
                requested.setdefault(e.merged_into, i)
                e = found.get(e.merged_into)
            if e is not None and not e.deleted and not e.merged_into and e.event_id not in {x.event_id for x in order}:
                order.append(e)
        cards = self._cards(scope, order)
        readable, held = [], []
        for e in order:
            card = cards.get(e.event_id)
            if card is None:
                continue
            kind, groups = scope.classify(card)
            if kind == "readable":
                readable.append((e, card))
            elif kind == "confirm":
                held.append((card, groups))
        return readable, held, requested

    def _cards(self, scope: ReadScope, events: Sequence[LifeEvent]) -> dict[str, MemoryRecord]:
        units = [event_unit(e.event_id) for e in events]
        return {event_of_unit(m.unit): m for m in scope.rt.memories.of_units(
            scope.key.account_domain, scope.key.user_id, MT, units)} if units else {}

    def _output(self, scope: ReadScope, readable: list[tuple[LifeEvent, MemoryRecord]], include: Sequence[str],
                include_segments: bool, requested: dict[str, str]) -> tuple[list[dict], list[dict] | None, Held]:
        """(事件, include_segments 时的段, 事件叙事里需要确认的)：叙事按它自己的配料表判断（多了原文段和关系另一端），
        挡住时卡片照给、叙事进 withheld。"""
        rt, d, u = scope.rt, scope.key.account_domain, scope.key.user_id
        ids = [e.event_id for e, _ in readable]
        entries: dict[str, list] = {}
        links: dict[str, list] = {}
        if readable and "entries" in include:
            for x in rt.life_events.entries_of(d, u, ids):
                entries.setdefault(x.event_id, []).append(x)
        if readable and "links" in include:
            ls = rt.life_events.links_of(d, u, ids)
            others = rt.life_events.get_many(d, u, [x for l in ls for x in (l.from_event_id, l.to_event_id)])
            other_cards = self._cards(scope, [e for e in others.values() if not e.deleted and not e.merged_into])
            for l in ls:
                if l.status is LinkStatus.RETRACTED:  # 误判撤销的不对外
                    continue
                for me, other, direction in ((l.from_event_id, l.to_event_id, "out"), (l.to_event_id, l.from_event_id, "in")):
                    oc, oe = other_cards.get(other), others.get(other)
                    if me in ids and oc is not None and oe is not None and scope.classify(oc)[0] == "readable":
                        links.setdefault(me, []).append({"kind": str(l.kind), "direction": direction, "event_id": other,
                                                         "title": oe.title, "reason": l.reason,
                                                         "since_day": l.since_day.isoformat(), "status": str(l.status),
                                                         "until_day": l.until_day.isoformat() if l.until_day else None})
        stories: dict[str, dict] = {}
        story_held: Held = []
        if readable and "story" in include:
            for m in rt.memories.of_units(d, u, MT, [story_unit(i) for i in ids]):
                kind, groups = scope.classify(m)
                if kind == "readable":
                    render = renderer_for(self.ctx, self.models, m, scope.people(self.ctx))
                    stories[event_of_unit(m.unit)] = {"logline": render(m.data.get("logline", "")),
                                                      "narrative": render(m.content_template), "version": m.version,
                                                      "updated_at": m.updated_at}
                elif kind == "confirm":
                    story_held.append((m, groups))
        chapters: dict[str, list] = {}
        if readable and "chapters" in include:
            cl = rt.life_events.chapters_of_events(d, u, ids)
            mems = {m.memory_id: m for m in rt.memories.get_many(d, u, list(dict.fromkeys(c.memory_id for c in cl)))}
            for c in cl:
                m = mems.get(c.memory_id)
                if m is None or scope.classify(m)[0] != "readable":
                    continue  # 读不到的章节不列（不进 withheld：事件本身能读，章节要读时走 life_timeline:get）
                render = renderer_for(self.ctx, self.models, m, scope.people(self.ctx))
                chapters.setdefault(c.event_id, []).append({"memory_id": m.memory_id, "level": m.level,
                                                            "period": m.data.get("period", ""),
                                                            "title": render(m.data.get("title", "")), "role": c.role})
        events = self._render(scope, readable, include, stories=stories, chapters=chapters, entries=entries, links=links,
                              requested=requested)
        segs = None
        if include_segments:
            seg_ids = list(dict.fromkeys(x.segment_id for xs in entries.values() for x in xs))
            loaded = [s for s in rt.segments.get_many(d, u, seg_ids) if not s.superseded] if seg_ids else []
            segs = self.read.segments_out(scope, [], {s.segment_id: s for s in loaded})  # 只给读取方能读的
        return events, segs, story_held

    def _render(self, scope: ReadScope, rows: list[tuple[LifeEvent, MemoryRecord]], include: Sequence[str],
                stories: dict, chapters: dict, entries: dict | None = None, links: dict | None = None,
                requested: dict | None = None) -> list[dict[str, Any]]:
        if not rows:
            return []
        lookup = scope.people(self.ctx)
        now = timeutil.now()
        out = []
        for e, card in rows:
            render = renderer_for(self.ctx, self.models, card, lookup)
            data = self.models.get(MT).present(card, render)
            item: dict[str, Any] = {
                "event_id": e.event_id, "title": render(e.title), "nature": str(e.nature),
                "category": str(e.category), "status": str(e.shown_status(now)),
                "outcome": str(e.outcome) if e.outcome else None,
                "importance": importance(e.attention, data.get("impact")), "attention": round(e.attention, 3),
                "impact": float(data.get("impact") or 0.0),
                "time_range": [timeutil.iso(from_ms(e.first_ms)), timeutil.iso(from_ms(e.last_ms))] if e.first_ms else [],
                "days": e.days, "summary": data.get("summary", ""), "milestones": data.get("milestones", []),
                "themes": data.get("themes", []), "cast": data.get("cast", []), "version": card.version,
                "updated_at": card.updated_at}
            if requested and e.event_id in requested:
                item["requested_id"] = requested[e.event_id]
            if "entries" in include:
                item["entries"] = [{"day": x.local_day.isoformat(), "time": timeutil.iso(from_ms(x.start_ms)),
                                    "fact": render(x.fact), "mode": str(x.mode), "weight": round(x.weight, 3),
                                    "milestone": x.milestone, "segment_id": x.segment_id}
                                   for x in (entries or {}).get(e.event_id, [])]
            if "links" in include:
                item["links"] = (links or {}).get(e.event_id, [])
            if "story" in include:
                item["story"] = stories.get(e.event_id)
            if "chapters" in include:
                item["chapters"] = chapters.get(e.event_id, [])
            out.append(item)
        return out

    def _released(self, scope: ReadScope, readable: list[MemoryRecord], held: Held, extra: dict[str, Any]) -> dict:
        """票据取回：形状同 events:get，只含当时被挡住、现在放行的事件。"""
        repo = scope.rt.life_events
        # 放行的可能是梗概，也可能只是事件叙事（卡片本来就能读）：都按事件取回，卡片再判断一次
        ids = list(dict.fromkeys(event_of_unit(m.unit) for m in readable if event_of_unit(m.unit)))
        found = {k: e for k, e in repo.get_many(scope.key.account_domain, scope.key.user_id, ids).items()
                 if not e.deleted and not e.merged_into}
        cards = self._cards(scope, list(found.values()))
        rows = [(found[i], cards[i]) for i in ids if i in found and i in cards and scope.classify(cards[i])[0] == "readable"]
        include = tuple(extra.get("include") or ALL_INCLUDE)
        out, segs, story_held = self._output(scope, rows, include, bool(extra.get("include_segments")), {})
        held = held + story_held
        withheld = self.read.withheld(scope, held, SOURCE, include=list(include),
                                      include_segments=bool(extra.get("include_segments")))
        return partial(withheld, events=out, **({"segments": segs} if extra.get("include_segments") else {}))


# ---------------- 游标 ----------------

def _signature(parts: list) -> str:
    return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()[:10]


def _encode_cursor(key: tuple[int, str], sig: str) -> str:
    return "ev_" + base64.urlsafe_b64encode(json.dumps([key[0], key[1], sig]).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, sig: str) -> tuple[int, str]:
    try:
        if not cursor.startswith("ev_"):
            raise ValueError
        raw = cursor[3:]
        t, eid, s = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        ok = isinstance(t, int) and isinstance(eid, str)
    except (ValueError, TypeError):
        raise invalid_request("cursor 无效")
    if not ok or s != sig:
        raise invalid_request("cursor 和这次的查询条件不匹配：翻页时其他条件要和第一页相同")
    return t, eid

