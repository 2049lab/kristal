"""记忆工作台（api.md §14）：平台排查用，只读。

不看权限设置、不经票据，直接读某个用户的派生数据（叙事、事件、人物画像、段）；每条给原始数据和一段 Markdown 阐述
（人物换成现在的名字，枚举换成中文）。一律从新到旧，用存储层本来就有索引的排序做 keyset 分页（游标是“排序键毫秒:ID”，
翻页期间新写入的不会让已翻过的页错位）：叙事、段按开始时间，事件按最近活跃；人物一个用户只有几十个，取全部按更新时间排。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from mem_server.api.platform.workbench import WorkbenchItem, WorkbenchOverview, WorkbenchPage
from mem_server.domain import timeutil
from mem_server.domain.errors import invalid_request
from mem_server.domain.graph import profile as prof
from mem_server.domain.graph.persons import ANONYMOUS, render
from mem_server.domain.memory.base import ProfileSubject
from mem_server.domain.memory.types.life_timeline import LifeTimelineModel
from mem_server.domain.memory.types.life_timeline_event_prompts import (CATEGORY_NAMES, NATURE_NAMES, OUTCOME_NAMES,
                                                                         STATUS_NAMES)
from mem_server.domain.observation.understanding import DOMAIN_NAMES, MODE_NAMES, SPAN_NAMES
from mem_server.infrastructure.telemetry.logs import clean

from ..support import AppContext

MEMORY_TYPE = "life_timeline"
FACETS = ("day", "month", "year", "event", "story")
FACET_NAMES = {"day": "日叙事", "month": "月叙事", "year": "年叙事", "event": "事件梗概", "story": "事件叙事"}
COUNT_CAP = 1000
# 下面的叫法跟着提示词里对各字段的定义走（提示词改了说法，这里一起改）
WHOSE_NAMES = {"me": "{{me}}自己的事", "others": "在场其他人的事", "third": "不在场的人的事", "shared": "{{me}}和在场的人一起的事"}
SIGN_NAMES: dict[str, str] = {}
for _zh, _code in prof.SIGN_KINDS.items():
    SIGN_NAMES.setdefault(_code, _zh)   # 同一类有新旧两种写法时取提示词里的新写法
# 记忆类型负责的画像节（人生经历、正在经历的事……）的中文名
SECTION_NAMES = {prof.section_key("life_timeline", x.key): x.label
                 for is_user in (True, False)
                 for x in LifeTimelineModel().profile_sections(ProfileSubject("me" if is_user else "p", frozenset({"me"}), is_user))}


def _cursor(cursor: str | None) -> tuple[int, str] | None:
    if not cursor:
        return None
    k, _, i = cursor.partition(":")
    if not k.lstrip("-").isdigit() or not i:
        raise invalid_request("cursor 格式不对，用上一页返回的 next_cursor")
    return int(k), i


def _page(rows: list, updated: Callable[[Any], int], ident: Callable[[Any], str], limit: int,
          cursor: str | None) -> tuple[list, str | None]:
    """按 (更新时间, ID) 从近到远排好，取游标之后的 limit 条。"""
    rows = sorted(rows, key=lambda r: (updated(r), ident(r)), reverse=True)
    after = _cursor(cursor)
    if after:
        rows = [r for r in rows if (updated(r), ident(r)) < after]
    page = rows[:limit]
    return page, (f"{updated(page[-1])}:{ident(page[-1])}" if len(rows) > limit else None)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _when(ms: int | None, offset: str = timeutil.DEFAULT_OFFSET) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000, timeutil.tz(offset)).strftime("%Y-%m-%d %H:%M")


def _lines(*parts: str) -> str:
    return "\n\n".join(p for p in parts if p)


class WorkbenchAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    @property
    def rt(self) -> Any:
        rt = self.ctx.pipeline or self.ctx.derived_view
        if rt is None:
            raise invalid_request("这个进程没有接派生数据（MEM_SERVER_PIPELINE=off 且不是共享存储）")
        return rt

    def _people(self, d: str, u: str) -> dict[str, Any]:
        repo = self.ctx.people.repo if self.ctx.people else None
        return {p.person_id: p for p in repo.list(d, u, include_hidden=True)} if repo else {}

    def _renderer(self, d: str, u: str) -> Callable[[str | None], str]:
        people = self._people(d, u)
        me = next((p for p in people.values() if p.person_type == "user"), None)
        lookup = lambda code: me if code == "me" else people.get(code)  # noqa: E731
        return lambda t: render(t, lookup, True) or ""

    # ---- 总览
    def overview(self, d: str, u: str) -> WorkbenchOverview:
        rt, labels = self.rt, self._labels(d, u)
        mem = {f: len(rt.memories.by_time(d, u, MEMORY_TYPE, labels, None, None, [f], COUNT_CAP, [], "desc"))
               for f in FACETS}
        events = rt.life_events.list(d, u, [], [], None, None, "last_desc", None, COUNT_CAP) if rt.life_events else []
        segs = rt.segments.before(d, u, timeutil.now() + timedelta(days=1), COUNT_CAP)
        return WorkbenchOverview(account_domain=d, memories=mem, events=len(events), persons=len(self._people(d, u)), segments=len(segs))

    def _labels(self, d: str, u: str) -> list[str]:
        return list(self.rt.labels.all_of(d, u))

    # ---- 人生叙事（日、月、年、事件梗概、事件叙事）
    def memories(self, d: str, u: str, facet: str, limit: int, cursor: str | None) -> WorkbenchPage:
        if facet not in FACETS:
            raise invalid_request(f"facet 只能是 {' / '.join(FACETS)}")
        rows = self.rt.memories.by_time(d, u, MEMORY_TYPE, self._labels(d, u), None, None, [facet], limit + 1, [],
                                        "desc", _cursor(cursor))
        page = rows[:limit]
        nxt = f"{_ms(page[-1].start_at)}:{page[-1].memory_id}" if len(rows) > limit else None
        show, off = self._renderer(d, u), self._offset(d, u)
        return WorkbenchPage(items=[self._memory_item(r, show, off) for r in page], next_cursor=nxt)

    def _offset(self, d: str, u: str) -> str:
        f = getattr(self.rt, "user_offset", None)
        return f(d, u) if f else timeutil.DEFAULT_OFFSET

    def _memory_item(self, r: Any, show: Callable[[str | None], str], off: str) -> WorkbenchItem:
        x = r.data or {}
        title = show(x.get("title")) or r.unit
        head = (f"**{FACET_NAMES.get(r.facet, r.facet)}** · `{r.unit}` · 第 {r.version} 版 · "
                f"{_when(_ms(r.start_at), off)} 到 {_when(_ms(r.end_at), off)} · 更新于 {r.updated_at or '—'}")
        beats = "\n".join(f"- {show(b.get('text'))}" for b in x.get("beats") or [])
        moments = "\n".join(f"- {show(b.get('text'))}" for b in x.get("moments") or [])
        state = "\n".join(f"- {show(c.get('person'))}：{show(c.get('text'))}" for c in x.get("state") or [] if isinstance(c, dict))
        milestones = "\n".join(f"- {m.get('day', '')} {show(m.get('text'))}" for m in x.get("milestones") or [])
        cast = "\n".join(f"- {_cast_name(c, show)}：{show(c.get('text'))}" for c in x.get("cast") or [] if isinstance(c, dict))
        text = _lines(
            f"### {title}", head,
            f"**经历日志**：{show(x.get('logline'))}" if x.get("logline") else "",
            f"**梗概**：{show(x.get('summary'))}" if x.get("summary") else "",
            f"**对人生的分量**：{x['impact']}（{show(x.get('impact_why'))}）" if x.get("impact") is not None else "",
            "**正文**\n\n" + show(r.content_template) if r.content_template and r.facet != "event" else "",
            f"**情绪推断**：{x['mood']}" if x.get("mood") else "",
            f"**人生主题**：{'、'.join(x['themes'])}" if x.get("themes") else "",
            f"**这一天的画像**：{show(x.get('portrait'))}" if x.get("portrait") else "",
            "**值得记住的事**\n" + beats if beats else "", "**小确幸**\n" + moments if moments else "",
            "**人生事件的转折点**\n" + milestones if milestones else "",
            "**配角**\n" + cast if cast else "", "**这一天结束时的状态**\n" + state if state else "",
            f"**配料表**：{len(r.sources)} 段素材，生成依据 revision {r.built_revision}")
        return WorkbenchItem(id=r.memory_id, title=title, subtitle=f"{FACET_NAMES.get(r.facet, r.facet)} · {r.unit} · v{r.version}",
                             text=text, raw=clean({**r.__dict__, "label": None}))

    # ---- 人生事件
    def events(self, d: str, u: str, limit: int, cursor: str | None) -> WorkbenchPage:
        repo = self.rt.life_events
        if repo is None:
            return WorkbenchPage(items=[])
        rows = repo.list(d, u, [], [], None, None, "last_desc", _cursor(cursor), limit + 1)
        page = rows[:limit]
        nxt = f"{page[-1].last_ms or 0}:{page[-1].event_id}" if len(rows) > limit else None
        ids = [e.event_id for e in page]
        cards = {r.unit: r for r in self.rt.memories.of_units(d, u, MEMORY_TYPE, [f"event:{i}" for i in ids])} if ids else {}
        entries: dict[str, list] = {}
        for x in repo.entries_of(d, u, ids) if ids else []:
            entries.setdefault(x.event_id, []).append(x)
        show = self._renderer(d, u)
        off = self._offset(d, u)
        items = [self._event_item(e, cards.get(f"event:{e.event_id}"), entries.get(e.event_id, []), show, off) for e in page]
        return WorkbenchPage(items=items, next_cursor=nxt)

    def _event_item(self, e: Any, card: Any, entries: list, show: Callable[[str | None], str], off: str) -> WorkbenchItem:
        state = STATUS_NAMES.get(e.status, str(e.status)) + (f" · {OUTCOME_NAMES[e.outcome]}" if e.outcome else "")
        kind = f"{NATURE_NAMES.get(e.nature, e.nature)} · {CATEGORY_NAMES.get(e.category, e.category)}"
        rows = "\n".join(f"- {x.local_day} {show(x.fact)}" for x in sorted(entries, key=lambda x: (x.local_day, x.start_ms)))
        summary = show((card.data or {}).get("summary")) if card else ""
        text = _lines(
            f"### {e.title}", f"**{kind}** · {state} · 涉及 {e.days} 天：{_when(e.first_ms, off)} 到 {_when(e.last_ms, off)} · 关注度 {e.attention:.2f}",
            f"**梗概**：{summary}" if summary else "（还没有梗概）",
            "**记录**\n" + rows if rows else "")
        return WorkbenchItem(id=e.event_id, title=e.title, subtitle=f"{kind} · {state} · {e.days} 天",
                             text=text, raw=clean({"event": e, "card": card.data if card else None, "entries": entries}))

    # ---- 人物和画像
    def persons(self, d: str, u: str, limit: int, cursor: str | None) -> WorkbenchPage:
        page, nxt = _page(list(self._people(d, u).values()), _person_ms, lambda p: p.person_id, limit, cursor)
        show = self._renderer(d, u)
        # 画像的第二层（解读，concepts §8.8）：第一期只有本人有；每一项各自最近一次写出内容的那一版
        interp = {p.person_id: self.ctx.people.current_interpretation(d, u, p.person_id)
                  for p in page if p.person_type == "user"}
        return WorkbenchPage(items=[self._person_item(p, show, interp.get(p.person_id)) for p in page], next_cursor=nxt)

    def _person_item(self, p: Any, show: Callable[[str | None], str], interp: Any = None) -> WorkbenchItem:
        name = p.name or ("用户本人" if p.person_type == "user" else "（还没有名字）")
        values = prof.values_of(p.profile)
        at = {k: (x.get("updated_at") or "") for k, x in (p.profile or {}).items() if isinstance(x, dict)}
        dims = "\n\n".join(f"**{prof.BY_KEY[k].label if k in prof.BY_KEY else SECTION_NAMES.get(k, k)}**（{_short(at.get(k))}）："
                           f"{show(v) if isinstance(v, str) else _item(v, show)}" for k, v in values.items() if v)
        prof_at = _profile_at(p)
        signs = "\n".join(f"- {s.get('day', '')}（{SIGN_NAMES.get(s.get('kind'), s.get('kind', ''))}）{show(s.get('what'))}"
                          for s in prof.signs_of(p.profile))
        flags = [x for x in ("已合并到 " + p.merged_into if p.merged_into else "", "已删除" if p.deleted else "") if x]
        text = _lines(
            f"### {name}", f"**{p.person_type}** · 和用户的关系：{p.relation_to_user or '—'} · 画像更新于 {_short(prof_at)}"
            f" · 人物信息更新于 {_short(p.updated_at)}" +
            (" · " + " · ".join(flags) if flags else ""),
            f"**描述**：{p.description}" if p.description else "", f"**外貌**：{p.appearance}" if p.appearance else "",
            f"**声音**：{p.voice_traits}" if p.voice_traits else "",
            "#### 人生快照\n\n" + dims if dims else "（还没有画像）", "**信号**\n" + signs if signs else "",
            _interpretation_text(interp, show) if interp else "")
        raw = clean(p)
        if interp:
            raw["interpretation"] = interp
        return WorkbenchItem(id=p.person_id, title=name,
                             subtitle=f"{p.person_type} · {p.relation_to_user or '—'} · 画像更新于 {_short(prof_at)}",
                             text=text, raw=raw)

    # ---- 段
    def segments(self, d: str, u: str, limit: int, cursor: str | None) -> WorkbenchPage:
        # before 是按开始时间往前取（开始时间早于 before）；游标的毫秒就是上一页最后一段的开始时间
        before = (datetime.fromtimestamp(_cursor(cursor)[0] / 1000, timeutil.tz("+00:00")) if cursor
                  else timeutil.now() + timedelta(days=1))
        # before 取的是 before 之前最近的 N 段，但按时间正序返回：先倒过来再切页
        rows = sorted(self.rt.segments.before(d, u, before, limit + 1), key=lambda x: (x.start_at, x.segment_id), reverse=True)
        page = rows[:limit]
        nxt = f"{_ms(page[-1].start_at)}:{page[-1].segment_id}" if len(rows) > limit else None
        show = self._renderer(d, u)
        return WorkbenchPage(items=[self._segment_item(s, show) for s in page], next_cursor=nxt)

    def _segment_item(self, s: Any, show: Callable[[str | None], str]) -> WorkbenchItem:
        u = s.understanding or {}
        topics = "\n".join(
            f"- {show(t.get('what'))}（{MODE_NAMES.get(t.get('mode'), t.get('mode', ''))} · {show(WHOSE_NAMES.get(t.get('whose'), t.get('whose', '')))}"
            f" · 占{SPAN_NAMES.get(t.get('span'), t.get('span', ''))}"
            + (" · " + "、".join(DOMAIN_NAMES.get(x, x) for x in t["domains"]) if t.get("domains") else "") + "）"
            + (f"：“{t['quote']}”" if t.get("quote") else "")
            for t in u.get("topics") or [] if isinstance(t, dict))
        when = f"{s.start_at.astimezone(timeutil.tz(s.utc_offset)).strftime('%Y-%m-%d %H:%M')} 到 " \
               f"{s.end_at.astimezone(timeutil.tz(s.utc_offset)).strftime('%H:%M')}"
        text = _lines(
            f"### {show(s.title)}", f"**{s.kind}/{s.subtype}** · {when}" + (" · 已被替代" if s.superseded else ""),
            f"**场景**：{show(u.get('scene'))}" if u.get("scene") else "",
            f"**总结**：{show(s.summary)}" if s.summary else "",
            f"**{show('{{me}}')}在场面里的样子**：{show(u.get('mood'))}" if u.get("mood") else "",
            "**这一段里的事**\n" + topics if topics else "",
            f"**话题标签**：{'、'.join(s.tags)}" if s.tags else "",
            "**原文**\n\n" + show(s.text) if s.text else "")
        return WorkbenchItem(id=s.segment_id, title=show(s.title), subtitle=f"{s.kind} · {when}", text=text, raw=clean(s))


def _iso_ms(v: str | None) -> int:
    try:
        return _ms(datetime.fromisoformat(v)) if v else 0
    except ValueError:
        return 0


def _interpretation_text(r: Any, show: Callable[[str | None], str]) -> str:
    """画像的解读：每一项的正文、依据哪天的画像、什么时候写的；平行时空另给选了哪个岔口，来信另给引了什么。证据不足的项写明留空。"""
    from mem_server.domain.graph.interpretation.registry import PIECES
    parts = ["#### 画像的解读（每一项最近一次写出内容的那一版）"]
    for x in PIECES:
        e = r.get(x.key) or {}
        note = {"parallel": "岔口", "letter": "引用"}.get(x.key)
        head = f"**{x.label}**（依据 {e.get('based_on') or '—'}，写于 {_short(e.get('updated_at'))}"
        head += f"；{note}：{show(e['note'])}）" if note and e.get("note") else "）"
        parts.append(head + "：\n\n" + (show(e["value"]) if e.get("value") else "（还没写出过）"))
    return "\n\n".join(parts)


def _short(v: str | None) -> str:
    """ISO 时间去掉秒和时区，页面上好读：2026-11-19T21:22:31+08:00 → 2026-11-19 21:22。"""
    return v[:16].replace("T", " ") if v else "—"


def _profile_at(p: Any) -> str:
    """画像最近一次变化：各项自己的 updated_at 取最晚的（人物行的 updated_at 只跟着名字、关系等身份信息变）。"""
    return max((x.get("updated_at") or "" for x in (p.profile or {}).values() if isinstance(x, dict)), default="")


def _person_ms(p: Any) -> int:
    return max(_iso_ms(p.updated_at), _iso_ms(_profile_at(p) or None))


def _cast_name(c: dict, show: Callable[[str | None], str]) -> str:
    """存储里配角是长代号（person_id，不带花括号）+ 称呼（call，身份未确认的人才有）。名字认得出用名字，认不出用称呼。"""
    code = c.get("person_id") or str(c.get("person") or "").strip("{}")
    name = show("{{" + code + "}}") if code else ""
    if not name or name == ANONYMOUS:
        return c.get("call") or name or "某人"
    return name + (f"（{c['call']}）" if c.get("call") and c["call"] != name else "")


def _item(v: Any, show: Callable[[str | None], str]) -> str:
    """结构化的一项：MBTI 写成类型 + 四个维度的依据，其余按文字形式。"""
    if isinstance(v, dict) and "type" in v and "axes" in v:
        axes = "\n".join(f"- {a['pick']}（{a['word']}，{a['name']}）：{show(a.get('why')) or '—'}" for a in v["axes"])
        return f"{v['type']} {v.get('name', '')}（{v.get('group', '')}，推测，仅供参考）——{v.get('summary', '')}\n{axes}"
    return show(prof.display(v))
