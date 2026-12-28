"""人生叙事的专属接口（docs/api.md §9）：按时间和层级列出、按 ID 或周期取、生产状态。

只读：权限、withheld、票据、渲染都经 MemoryReadService，和上下文包同一套。
列表的 withheld 按页统计：每页只报这一页时间段内被挡住的叙事，各页时间段不重叠（api.md §9 规则）。
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import date
from typing import Any, Sequence

from kristal.api.common import Caller, bounds_of
from kristal.api.memory.types.life_timeline import (LifeTimelineGetRequest, LifeTimelineListRequest,
                                                        LifeTimelineStatusRequest)
from kristal.domain.errors import invalid_request
from kristal.domain.memory.model import MemoryRecord, UserKey
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.memory.types.life_timeline.model import split_unit, unit_of_period
from kristal.domain.models import LifeLevel, MemoryType
from kristal.infrastructure.telemetry.logs import step

from ....support import AppContext, partial, require_scope, require_user
from ...read import WITHHELD_SCAN, Held, MemoryReadService, ReadScope, renderer_for
from ...reader import open_on_day

SOURCE = "life_timeline"
MEMORY_TYPE = MemoryType.LIFE_TIMELINE
DEFAULT_LIMIT = 20
CHAPTER_LEVELS = tuple(x.value for x in LifeLevel)


class _OpenThreads:
    """MemoryReader 里 ready 用到的那一项：用户没闭合的素材线一次查出来，逐天在内存里数（不在循环里查库）。"""

    def __init__(self, observations: list):
        self.obs = observations

    def open_threads(self, key: UserKey, day: date, consumes=None) -> int:
        return open_on_day(self.obs, day, consumes)


class LifeTimelineAppService:
    def __init__(self, ctx: AppContext, models: MemoryModelRegistry, reader: MemoryReadService):
        self.ctx = ctx
        self.models = models
        self.read = reader
        reader.handlers[SOURCE] = self._released

    @property
    def model(self):
        return self.models.get(MEMORY_TYPE)

    # ---------------- :list ----------------
    def list(self, caller: Caller, req: LifeTimelineListRequest) -> dict:
        require_scope(caller, "memories:read")
        scope = self.read.scope(caller, req.access)
        lo, hi = bounds_of(req.time_range)
        levels = list(dict.fromkeys(req.levels or [LifeLevel.DAY.value]))
        order, limit = req.order or "desc", req.limit or DEFAULT_LIMIT
        sig = _signature(lo, hi, levels, order)
        after = _decode_cursor(req.cursor, sig) if req.cursor else None
        page: list[MemoryRecord] = []
        held: Held = []
        nxt = None
        if scope.rt is not None:
            mem, key = scope.rt.memories, scope.key
            rs = scope.readable_scope()
            rows = mem.by_time(key.account_domain, key.user_id, MEMORY_TYPE, list(rs.label_ids), lo, hi, levels,
                               limit + 1, list(rs.exclude), order=order, after=after) if rs.label_ids else []
            page = rows[:limit]
            last = page[-1].time_key if len(rows) > limit else None  # 这一页时间段的另一端；最后一页到范围的尽头
            nxt = _encode_cursor(last, sig) if last else None
            held = self._held_in_page(scope, lo, hi, levels, order, after, last)
        withheld = self.read.withheld(scope, held, SOURCE, include_segments=bool(req.include_segments))
        out = {**self._out(scope, page, bool(req.include_segments)), "next_cursor": nxt}
        self.read.audit(scope, "memories.life_timeline.list", page, withheld)
        step("查询", f"按时间列出 {levels}（{order}）：这一页 {len(page)} 条，需要确认 {len(held)} 条" +
             ("，还有下一页" if nxt else ""), time_range=[lo, hi], levels=levels, order=order, limit=limit, after=after,
             memories=page, held=[(m.memory_id, g) for m, g in held], next_cursor=nxt)
        return partial(withheld, **out)

    def _held_in_page(self, scope: ReadScope, lo, hi, levels: list[str], order: str, after, last) -> Held:
        """这一页时间段内（游标之后、到这一页最后一条为止）需要确认的叙事：同样的条件，只在需要确认的配料表里查。"""
        desc = order == "desc"

        def in_page(k: tuple[int, str]) -> bool:
            if after is not None and not (k < after if desc else k > after):
                return False
            return last is None or (k >= last if desc else k <= last)

        mem, key, held = scope.rt.memories, scope.key, []
        cs = scope.confirm_scope()
        if cs.label_ids:
            for m in mem.by_time(key.account_domain, key.user_id, MEMORY_TYPE, list(cs.label_ids), lo, hi, levels,
                                 WITHHELD_SCAN, list(cs.exclude), order=order, after=after):
                if in_page(m.time_key):
                    held.append((m, scope.visible.confirm[m.label_id]))
        return held + scope.item_once(MEMORY_TYPE, lambda m: m.level in levels and in_page(m.time_key)
                                      and (lo is None or m.end_at >= lo) and (hi is None or m.start_at < hi))

    # ---------------- :get ----------------
    def get(self, caller: Caller, req: LifeTimelineGetRequest) -> dict:
        require_scope(caller, "memories:read")
        if (req.memory_ids is None) == (req.periods is None):
            raise invalid_request("memory_ids 和 periods 要传其中一个")
        units = [unit_of_period(p) for p in req.periods] if req.periods else []
        scope = self.read.scope(caller, req.access)
        if req.memory_ids:
            readable, held = self.read.by_ids(scope, req.memory_ids, MEMORY_TYPE)
            # 只认日、月、年的章节：事件、事件叙事的 ID 当作没有（它们由 life_timeline/events 接口读）
            readable = [m for m in readable if m.level in CHAPTER_LEVELS]
            held = [(m, g) for m, g in held if m.level in CHAPTER_LEVELS]
        elif scope.rt is not None:
            key = scope.key
            by_unit = {m.unit: m for m in scope.rt.memories.of_units(key.account_domain, key.user_id, MEMORY_TYPE,
                                                                     list(dict.fromkeys(units)))}
            readable, held = scope.split(by_unit[u] for u in dict.fromkeys(units) if u in by_unit)
        else:
            readable, held = [], []
        withheld = self.read.withheld(scope, held, SOURCE, include_segments=bool(req.include_segments))
        out = self._out(scope, readable, bool(req.include_segments))
        self.read.audit(scope, "memories.life_timeline.get", readable, withheld)
        step("查询", f"按 {'ID' if req.memory_ids else '时段'}取 {len(req.memory_ids or units)} 条：能读 {len(readable)} 条，"
             f"需要确认 {len(held)} 条", memory_ids=req.memory_ids, periods=req.periods, units=units, memories=readable,
             held=[(m.memory_id, g) for m, g in held])
        return partial(withheld, **out)

    def _out(self, scope: ReadScope, memories: Sequence[MemoryRecord], include_segments: bool) -> dict[str, Any]:
        mems, segs = self.read.render(scope, memories, include_segments)
        self._events(scope, mems)
        return {"memories": mems, **({"segments": segs} if include_segments else {})}

    def _events(self, scope: ReadScope, mems: list[dict[str, Any]]) -> None:
        """data.events（这一章写到的事件）：标题取事件当前的标题，被合并的换成保留的那个，读取方读不到的、已不存在的不列。"""
        ids = list(dict.fromkeys(x["event_id"] for m in mems for x in m["data"].get("events", [])))
        repo = getattr(scope.rt, "life_events", None) if scope.rt is not None else None
        if not ids or repo is None:
            for m in mems:
                m["data"]["events"] = []
            return
        d, u = scope.key.account_domain, scope.key.user_id
        found = repo.get_many(d, u, ids)
        found.update(repo.get_many(d, u, [e.merged_into for e in found.values() if e.merged_into]))
        live = {i: (found[found[i].merged_into] if found[i].merged_into else found[i]) for i in ids if i in found}
        cards = {m.unit[len("event:"):]: m for m in scope.rt.memories.of_units(
            d, u, MEMORY_TYPE, [f"event:{e.event_id}" for e in live.values() if not e.deleted])}
        lookup = scope.people(self.ctx)
        for m in mems:
            out, seen = [], set()
            for x in m["data"].get("events", []):
                e = live.get(x["event_id"])
                card = cards.get(e.event_id) if e is not None else None
                if card is None or e.event_id in seen or scope.classify(card)[0] != "readable":
                    continue
                seen.add(e.event_id)
                render = renderer_for(self.ctx, self.models, card, lookup)
                out.append({"event_id": e.event_id, "title": render(e.title), "role": x["role"]})
            m["data"]["events"] = out

    def _released(self, scope: ReadScope, readable: list[MemoryRecord], held: Held, extra: dict[str, Any]) -> dict:
        """票据取回：和 :list / :get 同一个形状（memories），只含当时被挡住、现在放行的叙事。"""
        include = bool(extra.get("include_segments"))
        withheld = self.read.withheld(scope, held, SOURCE, include_segments=include)
        return partial(withheld, **self._out(scope, readable, include))

    # ---------------- :status ----------------
    def status(self, caller: Caller, req: LifeTimelineStatusRequest) -> dict:
        """生产状态：不返回正文，不按读取方过滤（目前接入的 app 都可信，api.md §9）。"""
        require_scope(caller, "memories:read")
        domain, user = require_user(caller)
        units = [unit_of_period(p) for p in req.periods]
        rt, key, model = self.read.rt, UserKey(domain, user), self.model
        mems: dict[str, MemoryRecord] = {}
        dirty: dict[str, int] = {}
        threads = _OpenThreads([])
        if rt is not None:
            uniq = list(dict.fromkeys(units))
            mems = {m.unit: m for m in rt.memories.of_units(domain, user, MEMORY_TYPE, uniq)}
            dirty = rt.dirty.get_many(domain, user, MEMORY_TYPE, uniq)
            if any(split_unit(u)[0] is LifeLevel.DAY for u in uniq):
                threads = _OpenThreads(rt.observations.open_of_user(domain, user))
        out = []
        for period, unit in zip(req.periods, units):
            level = split_unit(unit)[0]
            m = mems.get(unit)
            st: dict[str, Any] = {"period": period, "level": level.value,
                                  "state": "pending" if unit in dirty else ("ready" if m else "none")}
            if level is LifeLevel.DAY:
                day = date.fromisoformat(period)
                st["waiting_material"] = model is not None and threads.open_threads(key, day, model.consumes) > 0
                st["waiting_events"] = rt is not None and _waiting_events(rt, domain, user, day, model)
            if m is not None:
                st.update(memory_id=m.memory_id, version=m.version, updated_at=m.updated_at)
            out.append(st)
        step("查询", f"{len(units)} 个时段的生产状态：{sum(1 for x in out if x['state'] == 'pending')} 个待生成",
             periods=req.periods, units=units, dirty=dirty, status=out)
        return {"units": out}


def _waiting_events(rt, domain: str, user: str, day: date, model) -> bool:
    """这一天还有有效段没归过事件（经认知透镜只读过滤，跳过 none 段与未过评估水线的段，绝不在查询接口内触发写库或调模型）。"""
    if model is None:
        return False
    from ...reader import RepoMemoryReader
    reader = (
        rt.reader_for(model, read_only=True)
        if hasattr(rt, "reader_for")
        else RepoMemoryReader(rt).scoped(model, read_only=True)
    )
    return not model.events_assigned(UserKey(domain, user), day, reader)


# ---------------- 游标 ----------------

def _signature(lo, hi, levels: list[str], order: str) -> str:
    """游标带上查询条件的指纹：翻页时条件变了就拒绝，不返回错位的结果。"""
    raw = json.dumps([lo.isoformat() if lo else None, hi.isoformat() if hi else None, sorted(levels), order])
    return hashlib.sha1(raw.encode()).hexdigest()[:10]


def _encode_cursor(key: tuple[int, str], sig: str) -> str:
    return "lt_" + base64.urlsafe_b64encode(json.dumps([key[0], key[1], sig]).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, sig: str) -> tuple[int, str]:
    try:
        if not cursor.startswith("lt_"):
            raise ValueError
        raw = cursor[3:]
        start, mid, s = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        ok = isinstance(start, int) and isinstance(mid, str)
    except (ValueError, TypeError):
        raise invalid_request("cursor 无效")
    if not ok or s != sig:
        raise invalid_request("cursor 和这次的查询条件不匹配：翻页时 time_range、levels、order 要和第一页相同")
    return start, mid
