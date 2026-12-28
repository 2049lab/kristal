"""记忆工作台服务（docs/api.md §14）：平台与开发者只读浏览、排查，不修改任何业务数据。

不经业务读取授权与票据，直接只读某个 (account_domain, user_id) 的派生记忆（支持 life_timeline、social_graph、
外部记忆框架及自定义注册的 MemoryModel）、社交关系图与线索、人生事件、人物与本我画像、观察层素材段。
每条同时输出结构化展示元数据（meta）、自然语言阐述（text，代号已替换为当前名字、枚举已转中文）和脱敏后的原始数据（raw）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Callable

from kristal.api.platform.workbench import (
    WorkbenchAppItem,
    WorkbenchAppsResponse,
    WorkbenchConsumerCursor,
    WorkbenchItem,
    WorkbenchOverview,
    WorkbenchPage,
    WorkbenchPipelineStatus,
    WorkbenchSocialGraph,
)
from kristal.domain import timeutil
from kristal.domain.errors import invalid_request
from kristal.domain.graph import profile as prof
from kristal.domain.graph.directory import ME, real_name
from kristal.domain.graph.persons import ANONYMOUS, render
from kristal.domain.memory.base import ProfileSubject
from kristal.domain.memory.external import ExternalMemoryModel
from kristal.domain.memory.model import MemoryRecord
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.memory.types.life_timeline.event_prompts import (
    CATEGORY_NAMES,
    NATURE_NAMES,
    OUTCOME_NAMES,
    STATUS_NAMES,
)
from kristal.domain.memory.types.life_timeline.model import LifeTimelineModel
from kristal.domain.memory.types.social_graph.clues import TIE_ORDER, person_of_unit
from kristal.domain.models import MemoryType, TieStrength
from kristal.infrastructure.telemetry.logs import clean

from ..support import AppContext

LIFE_TIMELINE = str(MemoryType.LIFE_TIMELINE)
SOCIAL_GRAPH = str(MemoryType.SOCIAL_GRAPH)
LIFE_LEVELS = ("day", "month", "year", "event", "story")
LEVEL_NAMES = {"day": "日叙事", "month": "月叙事", "year": "年叙事", "event": "事件梗概", "story": "事件叙事"}
TIE_NAMES = {"core": "核心圈", "close": "亲近圈", "familiar": "熟识圈", "distant": "弱连带"}
CLUE_MODE_NAMES = {"direct": "当面对话", "together": "共同在场", "mentioned": "对话提及"}
PERSON_SOURCE_NAMES = {"user": "用户确认", "imported": "业务导入", "memory": "记忆提取", "inferred": "服务推断"}
COUNT_CAP = 1000

SIGN_NAMES: dict[str, str] = {}
for _zh, _code in prof.SIGN_KINDS.items():
    SIGN_NAMES.setdefault(_code, _zh)

SECTION_NAMES = {
    prof.section_key(LIFE_TIMELINE, x.key): x.label
    for is_user in (True, False)
    for x in LifeTimelineModel().profile_sections(ProfileSubject("me" if is_user else "p", frozenset({"me"}), is_user))
}


def _cursor(cursor: str | None) -> tuple[int, str] | None:
    if not cursor:
        return None
    k, _, i = cursor.partition(":")
    if not k.lstrip("-").isdigit() or not i:
        raise invalid_request("cursor 格式不对，请使用上一页返回的 next_cursor")
    return int(k), i


def _page(rows: list, updated: Callable[[Any], int], ident: Callable[[Any], str], limit: int,
          cursor: str | None) -> tuple[list, str | None]:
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


def _when_sec(ms: int | None, offset: str = timeutil.DEFAULT_OFFSET) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000, timeutil.tz(offset)).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_iso(v: str | None, offset: str = timeutil.DEFAULT_OFFSET) -> str:
    if not v:
        return "—"
    try:
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timeutil.tz(offset))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return v[:19].replace("T", " ")


def _lines(*parts: str) -> str:
    return "\n\n".join(p for p in parts if p)


class WorkbenchAppService:
    def __init__(self, ctx: AppContext, models: MemoryModelRegistry):
        self.ctx = ctx
        self.models = models

    @property
    def rt(self) -> Any:
        rt = self.ctx.pipeline or self.ctx.derived_view
        if rt is None:
            raise invalid_request("当前进程未挂载派生数据仓储（KRISTAL_PIPELINE=off 且使用的是内存存储）")
        return rt

    def apps(self, caller_app_id: str | None = None) -> WorkbenchAppsResponse:
        if caller_app_id:
            app = self.ctx.app(caller_app_id)
            rows = [app] if app and app.status == "active" else []
        else:
            rows = sorted((a for a in self.ctx.apps.list() if a.status == "active"),
                          key=lambda a: (a.account_domain, a.app_id))
        return WorkbenchAppsResponse(apps=[
            WorkbenchAppItem(app_id=a.app_id, name=a.name, account_domain=a.account_domain, trust=a.trust)
            for a in rows
        ])

    def _people(self, d: str, u: str) -> dict[str, Any]:
        repo = self.ctx.people.repo if self.ctx.people else None
        return {p.person_id: p for p in repo.list(d, u, include_hidden=True)} if repo else {}

    def _renderer(self, d: str, u: str, people: dict[str, Any] | None = None) -> Callable[[str | None], str]:
        roster = people if people is not None else self._people(d, u)
        me = next((p for p in roster.values() if p.person_type == "user"), None)

        def lookup(code: str):
            if code == ME:
                return me
            p = roster.get(code)
            hops = 0
            while p is not None and p.merged_into and hops < 4:
                p = roster.get(p.merged_into)
                hops += 1
            return p

        return lambda t: render(t, lookup, True) or ""

    def _labels(self, d: str, u: str) -> list[str]:
        return list(self.rt.labels.all_of(d, u))

    def _offset(self, d: str, u: str) -> str:
        f = getattr(self.rt, "user_offset", None)
        return f(d, u) if f else timeutil.DEFAULT_OFFSET

    def _by_time(self, d: str, u: str, memory_type: str, labels: list[str], levels: list[str], limit: int,
                 after: tuple[int, str] | None = None) -> list[MemoryRecord]:
        if not labels:
            return []
        return self.rt.memories.by_time(d, u, memory_type, labels, None, None, levels, limit, [], "desc", after)

    # ---- 总览 ----
    def overview(self, d: str, u: str) -> WorkbenchOverview:
        rt, labels = self.rt, self._labels(d, u)
        active_types = self.models.types()
        lt_counts = {lv: len(self._by_time(d, u, LIFE_TIMELINE, labels, [lv], COUNT_CAP)) for lv in LIFE_LEVELS}
        by_type: dict[str, int] = {}
        for mt in active_types:
            if mt == LIFE_TIMELINE:
                by_type[mt] = sum(lt_counts.values())
            elif mt == SOCIAL_GRAPH:
                by_type[mt] = len(self._by_time(d, u, SOCIAL_GRAPH, labels, ["person"], COUNT_CAP))
            else:
                model = self.models.get(mt)
                rows = self._by_time(d, u, mt, labels, [], COUNT_CAP)
                if isinstance(model, ExternalMemoryModel):
                    by_type[mt] = sum(len((r.data or {}).get("units") or {}) for r in rows) or len(rows)
                else:
                    by_type[mt] = len(rows)
        events = rt.life_events.list(d, u, [], [], None, None, "last_desc", None, COUNT_CAP) if rt.life_events else []
        sg_repo = getattr(rt, "social_graph", None)
        clues_cnt = min(COUNT_CAP, len(sg_repo.clues_of_user(d, u))) if sg_repo is not None else 0
        segs = rt.segments.before(d, u, timeutil.now() + timedelta(days=1), COUNT_CAP)
        pipeline_status = self._pipeline_status(rt, d, u)
        return WorkbenchOverview(
            account_domain=d,
            memory_types=active_types,
            by_memory_type=by_type,
            memories=lt_counts,
            events=len(events),
            social_clues=clues_cnt,
            persons=len(self._people(d, u)),
            segments=len(segs),
            pipeline=pipeline_status,
        )

    def _pipeline_status(self, rt: Any, d: str, u: str) -> WorkbenchPipelineStatus:
        latest_rev = rt.segments.latest_revision(d, u) if hasattr(rt.segments, "latest_revision") else 0
        consumers: list[WorkbenchConsumerCursor] = []
        if hasattr(rt, "cursors") and rt.cursors is not None:
            downstream: list[str] = []
            for m in self.models:
                downstream.append(m.memory_type)
                for fn in getattr(m, "followups", {}) or {}:
                    if fn not in downstream:
                        downstream.append(fn)
            if any(m.uses_lens for m in self.models):
                from kristal.domain.memory.lens import ASSESS_CONSUMER
                from ..memory.assess import align_legacy_assess_cursor
                assess_cur = align_legacy_assess_cursor(
                    rt, d, u, fallback_consumers=downstream, persist=False,
                )
                consumers.append(WorkbenchConsumerCursor(consumer=ASSESS_CONSUMER, cursor=assess_cur))
            consumers.extend(WorkbenchConsumerCursor(consumer=c, cursor=rt.cursors.get(d, u, c)) for c in downstream)
        return WorkbenchPipelineStatus(latest_revision=latest_rev, consumers=consumers)

    # ---- 记忆列表（支持全部记忆类型） ----
    def memories(self, d: str, u: str, memory_type: str, level: str | None, limit: int,
                 cursor: str | None) -> WorkbenchPage:
        known_types = set(self.models.types()) | {LIFE_TIMELINE, SOCIAL_GRAPH}
        if memory_type not in known_types:
            raise invalid_request(f"未知的 memory_type：{memory_type}；可用：{' / '.join(sorted(known_types))}")
        levels: list[str] = []
        if memory_type == LIFE_TIMELINE:
            lv = level or "day"
            if lv not in LIFE_LEVELS:
                raise invalid_request(f"life_timeline 的 level 只能是 {' / '.join(LIFE_LEVELS)}")
            levels = [lv]
        elif memory_type == SOCIAL_GRAPH:
            levels = [level] if level else ["person"]
        elif level:
            levels = [level]

        rows = self._by_time(d, u, memory_type, self._labels(d, u), levels, limit + 1, _cursor(cursor))
        page_rows = rows[:limit]
        nxt = f"{_ms(page_rows[-1].start_at)}:{page_rows[-1].memory_id}" if len(rows) > limit else None
        people = self._people(d, u)
        show, off = self._renderer(d, u, people), self._offset(d, u)

        if memory_type == LIFE_TIMELINE:
            items = [self._life_timeline_item(r, show, off) for r in page_rows]
        elif memory_type == SOCIAL_GRAPH:
            clues_by_pid = self._clues_by_pid(d, u, [pid for r in page_rows if (pid := person_of_unit(r.unit))])
            items = [self._social_memory_item(r, people, clues_by_pid, show, off) for r in page_rows]
        else:
            model = self.models.get(memory_type)
            items = [self._generic_memory_item(r, model, show, off) for r in page_rows]
        return WorkbenchPage(items=items, next_cursor=nxt)

    def _life_timeline_item(self, r: MemoryRecord, show: Callable[[str | None], str], off: str) -> WorkbenchItem:
        x = r.data or {}
        lv_name = LEVEL_NAMES.get(r.level, r.level or r.unit)
        title = show(x.get("title")) or r.unit
        start_s, end_s = _when(_ms(r.start_at), off), _when(_ms(r.end_at), off)
        upd_s = _fmt_iso(r.updated_at, off)
        head = f"**{lv_name}** · `{r.unit}` · 第 {r.version} 版 · {start_s} 到 {end_s} · 更新于 {upd_s}"
        beats_list = [show(b.get("text")) for b in (x.get("beats") or []) if isinstance(b, dict) and b.get("text")]
        moments_list = [show(b.get("text")) for b in (x.get("moments") or []) if isinstance(b, dict) and b.get("text")]
        state_list = [
            {"person": show(c.get("person")), "text": show(c.get("text"))}
            for c in (x.get("state") or []) if isinstance(c, dict) and c.get("text")
        ]
        milestones_list = [
            {"day": m.get("day", ""), "text": show(m.get("text"))}
            for m in (x.get("milestones") or []) if isinstance(m, dict) and m.get("text")
        ]
        cast_list = [
            {"name": _cast_name(c, show), "text": show(c.get("text"))}
            for c in (x.get("cast") or []) if isinstance(c, dict) and c.get("text")
        ]
        narrative = show(r.content_template) if r.content_template and r.level != "event" else ""
        beats_md = "\n".join(f"- {t}" for t in beats_list)
        moments_md = "\n".join(f"- {t}" for t in moments_list)
        state_md = "\n".join(f"- {c['person']}：{c['text']}" for c in state_list)
        milestones_md = "\n".join(f"- {m['day']} {m['text']}".strip() for m in milestones_list)
        cast_md = "\n".join(f"- {c['name']}：{c['text']}" for c in cast_list)
        themes = [str(t) for t in (x.get("themes") or []) if t]

        text = _lines(
            f"### {title}",
            head,
            f"**经历日志**：{show(x.get('logline'))}" if x.get("logline") else "",
            f"**梗概**：{show(x.get('summary'))}" if x.get("summary") else "",
            f"**对人生的分量**：{x['impact']}（{show(x.get('impact_why'))}）" if x.get("impact") is not None else "",
            "**正文**\n\n" + narrative if narrative else "",
            f"**情绪推断**：{x['mood']}" if x.get("mood") else "",
            f"**人生主题**：{'、'.join(themes)}" if themes else "",
            f"**这一天的画像**：{show(x.get('portrait'))}" if x.get("portrait") else "",
            "**值得记住的事**\n" + beats_md if beats_md else "",
            "**小确幸**\n" + moments_md if moments_md else "",
            "**人生事件的转折点**\n" + milestones_md if milestones_md else "",
            "**配角**\n" + cast_md if cast_md else "",
            "**这一天结束时的状态**\n" + state_md if state_md else "",
            f"**配料表**：{len(r.sources)} 段素材 · 密级 `{r.visibility}` · revision {r.built_revision}",
        )
        meta = {
            "kind": "life_timeline",
            "memory_type": r.memory_type,
            "level": r.level,
            "level_label": lv_name,
            "unit": r.unit,
            "version": r.version,
            "visibility": r.visibility,
            "start_when": start_s,
            "end_when": end_s,
            "updated_at": upd_s,
            "logline": show(x.get("logline")) if x.get("logline") else "",
            "summary": show(x.get("summary")) if x.get("summary") else "",
            "narrative": narrative,
            "mood": x.get("mood") or "",
            "themes": themes,
            "impact": x.get("impact"),
            "impact_why": show(x.get("impact_why")) if x.get("impact_why") else "",
            "heat": x.get("heat"),
            "portrait": show(x.get("portrait")) if x.get("portrait") else "",
            "beats": beats_list,
            "moments": moments_list,
            "milestones": milestones_list,
            "cast": cast_list,
            "state": state_list,
            "sources_count": len(r.sources),
            "built_revision": r.built_revision,
        }
        return WorkbenchItem(
            id=r.memory_id,
            title=title,
            subtitle=f"{lv_name} · {r.unit} · v{r.version}",
            text=text,
            meta=meta,
            raw=clean({**r.__dict__, "label": r.label.keys}),
        )

    def _clues_by_pid(self, d: str, u: str, pids: list[str]) -> dict[str, list[Any]]:
        sg_repo = getattr(self.rt, "social_graph", None)
        if sg_repo is None or not pids:
            return {}
        out: dict[str, list[Any]] = {}
        for c in sg_repo.clues_of(d, u, list(dict.fromkeys(pids))):
            out.setdefault(c.person_id, []).append(c)
        for lst in out.values():
            lst.sort(key=lambda c: (c.local_day, c.start_ms), reverse=True)
        return out

    def _social_memory_item(self, r: MemoryRecord, people: dict[str, Any], clues_by_pid: dict[str, list[Any]],
                            show: Callable[[str | None], str], off: str) -> WorkbenchItem:
        x = r.data or {}
        pid = person_of_unit(r.unit) or str(x.get("person_id") or "")
        person = people.get(pid)
        name = (person.name if person and person.name else None) or show("{{" + pid + "}}") if pid else r.unit
        if not name or name == ANONYMOUS:
            name = r.unit
        rel = x.get("relation_to_user") or (person.relation_to_user if person else "") or "熟识的人"
        tie = str(x.get("tie_strength") or "familiar")
        tie_label = TIE_NAMES.get(tie, tie)
        rel_status = show(x.get("relation_status") or "")
        identity = show(x.get("identity") or "")
        traits = show(x.get("traits") or "")
        dynamics = show(x.get("dynamics") or "")
        narrative = show(r.content_template)
        aliases = list(dict.fromkeys([*(person.aliases if person else ()), *(x.get("aliases") or [])]))
        shared = [
            {
                "day": s.get("day", ""),
                "text": show(s.get("text", "")),
                "milestone": bool(s.get("milestone")),
                "segment_ids": list(s.get("segment_ids") or []),
            }
            for s in (x.get("shared_experiences") or []) if isinstance(s, dict)
        ]
        peers = [
            {
                "person_id": p.get("person_id", ""),
                "name": show("{{" + str(p.get("person_id", "")) + "}}"),
                "type": p.get("type", ""),
                "description": show(p.get("description", "")),
            }
            for p in (x.get("related_persons") or []) if isinstance(p, dict) and p.get("person_id")
        ]
        clues_out = [
            {
                "segment_id": c.segment_id,
                "day": c.local_day.isoformat(),
                "mode": str(c.mode),
                "mode_label": CLUE_MODE_NAMES.get(str(c.mode), str(c.mode)),
                "summary": show(c.summary),
                "relation_signal": show(c.relation_signal),
                "attributes": dict(c.attributes),
                "quotes": list(c.quotes),
                "weight": round(c.weight, 2),
                "milestone": bool(c.milestone),
                "updated_at": _when_sec(c.created_ms, off),
            }
            for c in clues_by_pid.get(pid, [])
        ]
        clue_count = int(x.get("clue_count") or len(clues_out))
        first_day = str(x.get("first_day") or "")
        last_day = str(x.get("last_day") or "")
        upd_s = _fmt_iso(r.updated_at, off)

        shared_md = "\n".join(
            f"- {'[关键节点] ' if s['milestone'] else ''}{s['day']}：{s['text']}" for s in shared
        )
        peers_md = "\n".join(
            f"- **{p['name']}**（{p['type']}）" + (f"：{p['description']}" if p["description"] else "")
            for p in peers
        )
        clues_md = "\n".join(
            f"- {c['day']} · {c['mode_label']}（权重 {c['weight']}）：{c['summary']}"
            + (f"｜关系信号：{c['relation_signal']}" if c["relation_signal"] else "")
            for c in clues_out[:30]
        )
        head = (f"**{tie_label}** · 与用户的关系：{rel}"
                + (f" · 阶段：{rel_status}" if rel_status else "")
                + f" · 线索 {clue_count} 条 · {first_day or '—'} 至 {last_day or '—'} · 第 {r.version} 版 · 更新于 {upd_s}")
        text = _lines(
            f"### {name}" + (f"（别名：{'、'.join(aliases)}）" if aliases else ""),
            head,
            f"**人物身份**：{identity}" if identity else "",
            f"**性格与特质**：{traits}" if traits else "",
            "**综合人物记述**\n\n" + narrative if narrative else "",
            "**相处模式与张力**\n\n" + dynamics if dynamics else "",
            "**共同经历**\n" + shared_md if shared_md else "",
            "**关联人物关系边**\n" + peers_md if peers_md else "",
            f"**线索台账（共 {len(clues_out)} 条）**\n" + clues_md if clues_md else "",
        )
        meta = {
            "kind": "social_graph",
            "memory_type": r.memory_type,
            "person_id": pid,
            "name": name,
            "aliases": aliases,
            "relation_to_user": rel,
            "tie_strength": tie,
            "tie_label": tie_label,
            "relation_status": rel_status,
            "identity": identity,
            "traits": traits,
            "dynamics": dynamics,
            "narrative": narrative,
            "shared_experiences": shared,
            "related_persons": peers,
            "clues": clues_out,
            "clue_count": clue_count,
            "first_day": first_day,
            "last_day": last_day,
            "visibility": r.visibility,
            "version": r.version,
            "sources_count": len(r.sources),
            "updated_at": upd_s,
            "has_identity": True,
        }
        return WorkbenchItem(
            id=r.memory_id,
            title=name,
            subtitle=f"{rel} · {tie_label} · {clue_count} 条线索 · v{r.version}",
            text=text,
            meta=meta,
            raw=clean({**r.__dict__, "label": r.label.keys, "clues": clues_out}),
        )

    def _generic_memory_item(self, r: MemoryRecord, model: Any, show: Callable[[str | None], str],
                             off: str) -> WorkbenchItem:
        if isinstance(model, ExternalMemoryModel):
            d = r.data or {}
            ns = str(d.get("namespace") or r.unit)
            units = d.get("units") or {}
            ext_ids = sorted({eid for u in units.values() if isinstance(u, dict) for eid in (u.get("ids") or [])})
            upd_s = _fmt_iso(r.updated_at, off)
            unit_lines = [
                f"- `{ref}` · 段 `{u.get('seg', '—')}` · {_fmt_iso(u.get('at'), off)} · 外部记忆 {len(u.get('ids') or [])} 条"
                for ref, u in list(units.items())[:40] if isinstance(u, dict)
            ]
            title = f"{r.memory_type} 命名空间 · {ns}"
            text = _lines(
                f"### {title}",
                f"**外部记忆框架 `{r.memory_type}`** · 单元 `{r.unit}` · 已同步 {len(units)} 个输入单元 · "
                f"关联 {len(ext_ids)} 条外部记忆 ID · revision {d.get('revision', r.built_revision)} · 更新于 {upd_s}",
                "**最近同步单元**\n" + "\n".join(unit_lines) if unit_lines else "（暂无同步单元）",
            )
            meta = {
                "kind": "external_memory",
                "memory_type": r.memory_type,
                "namespace": ns,
                "unit": r.unit,
                "unit_count": len(units),
                "external_id_count": len(ext_ids),
                "external_ids": ext_ids[:100],
                "visibility": r.visibility,
                "version": r.version,
                "updated_at": upd_s,
            }
            return WorkbenchItem(
                id=r.memory_id,
                title=title,
                subtitle=f"{r.memory_type} · {len(units)} 个同步单元 · {len(ext_ids)} 条外部记忆",
                text=text,
                meta=meta,
                raw=clean({**r.__dict__, "label": r.label.keys}),
            )

        presented = model.present(r, show) if model is not None else clean(r.data)
        body = show(r.content_template)
        title = str((presented or {}).get("title") or (presented or {}).get("name") or r.unit)
        upd_s = _fmt_iso(r.updated_at, off)
        kv_lines = [
            f"- **{k}**：{json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v}"
            for k, v in (presented or {}).items() if v not in (None, "", [], {})
        ]
        text = _lines(
            f"### {title}",
            f"**`{r.memory_type}`** · `{r.unit}`" + (f" · 层级 `{r.level}`" if r.level else "")
            + f" · 第 {r.version} 版 · {_when(_ms(r.start_at), off)} 到 {_when(_ms(r.end_at), off)} · 更新于 {upd_s}",
            body,
            "**结构化字段**\n" + "\n".join(kv_lines) if kv_lines else "",
        )
        meta = {
            "kind": "generic_memory",
            "memory_type": r.memory_type,
            "level": r.level,
            "unit": r.unit,
            "narrative": body,
            "presented": clean(presented),
            "visibility": r.visibility,
            "version": r.version,
            "sources_count": len(r.sources),
            "updated_at": upd_s,
        }
        return WorkbenchItem(
            id=r.memory_id,
            title=title,
            subtitle=f"{r.memory_type} · {r.unit} · v{r.version}",
            text=text,
            meta=meta,
            raw=clean({**r.__dict__, "label": r.label.keys}),
        )

    # ---- 社交图谱全量视图（图节点 + 关系边 + 角色记忆档案） ----
    def social_graph(self, d: str, u: str) -> WorkbenchSocialGraph:
        people = self._people(d, u)
        show, off = self._renderer(d, u, people), self._offset(d, u)
        labels = self._labels(d, u)
        mem_rows = self._by_time(d, u, SOCIAL_GRAPH, labels, ["person"], COUNT_CAP)
        by_pid: dict[str, MemoryRecord] = {}
        for m in mem_rows:
            pid = person_of_unit(m.unit)
            if pid:
                by_pid[pid] = m

        me = next((p for p in people.values() if p.person_type == "user" and not p.deleted), None)
        me_id = me.person_id if me else f"me_{u}"
        nodes: list[dict[str, Any]] = [{
            "person_id": me_id,
            "is_user": True,
            "name": (me.name if me and me.name else None) or "我（用户本人）",
            "named": True,
            "has_identity": True,
            "aliases": list(me.aliases) if me else [],
            "source": me.source if me else "user",
            "updated_at": _fmt_iso(me.updated_at, off) if me else "—",
        }]
        kept_pids = {me_id}
        humans = [p for p in people.values() if p.person_type == "human" and not p.deleted and not p.merged_into]

        def _human_has_identity(p: Any) -> bool:
            return bool(real_name(p.name) or p.person_id in by_pid or p.description)

        for p in sorted(humans, key=lambda x: (
            0 if _human_has_identity(x) else 1,
            TIE_ORDER.get(TieStrength(by_pid[x.person_id].data["tie_strength"]), 2)
            if x.person_id in by_pid and by_pid[x.person_id].data.get("tie_strength") in tuple(TieStrength) else 3,
            x.created_at,
            x.person_id,
        )):
            m = by_pid.get(p.person_id)
            kept_pids.add(p.person_id)
            named = bool(real_name(p.name))
            has_identity = _human_has_identity(p)
            tie = str(m.data.get("tie_strength") or "familiar") if m else ("familiar" if has_identity else "distant")
            node: dict[str, Any] = {
                "person_id": p.person_id,
                "is_user": False,
                "name": p.name or "（未命名）",
                "named": named,
                "has_identity": has_identity,
                "aliases": list(p.aliases),
                "spoken_names": list(p.spoken_names),
                "relation_to_user": (m.data.get("relation_to_user") if m else None) or p.relation_to_user or "",
                "source": p.source,
                "confirmed": bool(p.confirmed),
                "tie_strength": tie,
                "tie_label": TIE_NAMES.get(tie, tie) if tie else "",
                "relation_status": show(m.data.get("relation_status", "")) if m else "",
                "identity": show(m.data.get("identity", "")) if m else (p.description or ""),
                "summary": show(m.content_template) if m else (p.description or ""),
                "clue_count": int(m.data.get("clue_count", 0)) if m else 0,
                "memory_id": m.memory_id if m else None,
                "visibility": m.visibility if m else None,
                "updated_at": _fmt_iso(m.updated_at if m else p.updated_at, off),
            }
            nodes.append(node)

        edges: list[dict[str, Any]] = []
        seen_exact: set[tuple[str, str, str]] = set()
        seen_mem_pairs: set[tuple[str, str]] = set()
        relations = self.ctx.people.all_relations(d, u) if self.ctx.people else []
        for rel in relations:
            src_id = me_id if (me and rel.from_person_id == me.person_id) else rel.from_person_id
            dst_id = me_id if (me and rel.to_person_id == me.person_id) else rel.to_person_id
            if src_id not in kept_pids or dst_id not in kept_pids:
                continue
            undir = tuple(sorted((src_id, dst_id)))
            if rel.source == "user":
                pair = (src_id, dst_id, rel.type)
                if pair in seen_exact:
                    continue
                seen_exact.add(pair)
                seen_mem_pairs.add(undir)
            else:
                if undir in seen_mem_pairs:
                    continue
                seen_mem_pairs.add(undir)
            target_mem = by_pid.get(dst_id) if src_id == me_id else None
            tie = str(target_mem.data.get("tie_strength") or "familiar") if target_mem else None
            desc = (show(target_mem.data.get("relation_status", "")) if target_mem else "") or show(rel.description or "")
            edges.append({
                "edge_id": rel.relation_id,
                "from_person_id": src_id,
                "to_person_id": dst_id,
                "type": rel.type,
                "description": desc,
                "tie_strength": tie,
                "source": rel.source,
                "is_peer": src_id != me_id and dst_id != me_id,
            })

        for p in humans:
            rel_txt = (by_pid[p.person_id].data.get("relation_to_user") if p.person_id in by_pid else None) or p.relation_to_user
            if p.person_id in kept_pids and rel_txt:
                if not any(e["from_person_id"] == me_id and e["to_person_id"] == p.person_id for e in edges):
                    m = by_pid.get(p.person_id)
                    tie = str(m.data.get("tie_strength") or "familiar") if m else None
                    edges.append({
                        "edge_id": f"edge_{me_id}_{p.person_id}",
                        "from_person_id": me_id,
                        "to_person_id": p.person_id,
                        "type": rel_txt,
                        "description": show(m.data.get("relation_status", "")) if m else "",
                        "tie_strength": tie,
                        "source": p.source,
                        "is_peer": False,
                    })

        ordered_mems = sorted(mem_rows, key=lambda r: (
            TIE_ORDER.get(TieStrength(r.data["tie_strength"]), 2)
            if r.data.get("tie_strength") in tuple(TieStrength) else 2,
            -int(r.end_at.timestamp() * 1000),
            r.memory_id,
        ))
        clues_by_pid = self._clues_by_pid(d, u, [pid for r in ordered_mems if (pid := person_of_unit(r.unit))])
        items = [self._social_memory_item(r, people, clues_by_pid, show, off) for r in ordered_mems]
        return WorkbenchSocialGraph(nodes=nodes, edges=edges, items=items)

    # ---- 人生事件 ----
    def events(self, d: str, u: str, limit: int, cursor: str | None) -> WorkbenchPage:
        repo = self.rt.life_events
        if repo is None:
            return WorkbenchPage(items=[])
        rows = repo.list(d, u, [], [], None, None, "last_desc", _cursor(cursor), limit + 1)
        page_rows = rows[:limit]
        nxt = f"{page_rows[-1].last_ms or 0}:{page_rows[-1].event_id}" if len(rows) > limit else None
        ids = [e.event_id for e in page_rows]
        cards = {
            r.unit: r for r in self.rt.memories.of_units(d, u, LIFE_TIMELINE, [f"event:{i}" for i in ids])
        } if ids else {}
        entries: dict[str, list] = {}
        for x in repo.entries_of(d, u, ids) if ids else []:
            entries.setdefault(x.event_id, []).append(x)
        show = self._renderer(d, u)
        off = self._offset(d, u)
        items = [
            self._event_item(e, cards.get(f"event:{e.event_id}"), entries.get(e.event_id, []), show, off)
            for e in page_rows
        ]
        return WorkbenchPage(items=items, next_cursor=nxt)

    def _event_item(self, e: Any, card: Any, entries: list, show: Callable[[str | None], str],
                    off: str) -> WorkbenchItem:
        status_label = STATUS_NAMES.get(e.status, str(e.status))
        outcome_label = OUTCOME_NAMES.get(e.outcome, str(e.outcome)) if e.outcome else ""
        state = status_label + (f" · {outcome_label}" if outcome_label else "")
        nature_label = NATURE_NAMES.get(e.nature, str(e.nature))
        category_label = CATEGORY_NAMES.get(e.category, str(e.category))
        kind = f"{nature_label} · {category_label}"
        sorted_entries = sorted(entries, key=lambda x: (x.local_day, x.start_ms))
        entry_list = [
            {"day": str(x.local_day), "fact": show(x.fact), "segment_id": x.segment_id}
            for x in sorted_entries
        ]
        rows_md = "\n".join(f"- {x['day']} {x['fact']}" for x in entry_list)
        summary = show((card.data or {}).get("summary")) if card else ""
        first_when, last_when = _when(e.first_ms, off), _when(e.last_ms, off)
        upd_ms = max(int(getattr(e, "updated_ms", 0) or 0), _iso_ms(card.updated_at if card else None))
        upd_s = _when_sec(upd_ms, off)
        text = _lines(
            f"### {e.title}",
            f"**{kind}** · {state} · 涉及 {e.days} 天：{first_when} 到 {last_when} · 关注度 {e.attention:.2f} · 更新于 {upd_s}",
            f"**梗概**：{summary}" if summary else "（还没有梗概）",
            "**记录**\n" + rows_md if rows_md else "",
        )
        meta = {
            "kind": "life_event",
            "nature": str(e.nature),
            "nature_label": nature_label,
            "category": str(e.category),
            "category_label": category_label,
            "status": str(e.status),
            "status_label": status_label,
            "outcome": str(e.outcome) if e.outcome else "",
            "outcome_label": outcome_label,
            "days": e.days,
            "attention": round(float(e.attention), 2),
            "first_when": first_when,
            "last_when": last_when,
            "updated_at": upd_s,
            "summary": summary,
            "entries": entry_list,
        }
        return WorkbenchItem(
            id=e.event_id,
            title=e.title,
            subtitle=f"{kind} · {state} · {e.days} 天",
            text=text,
            meta=meta,
            raw=clean({"event": e, "card": card.data if card else None, "entries": entries}),
        )

    # ---- 人物与本我画像 ----
    def persons(self, d: str, u: str, limit: int, cursor: str | None) -> WorkbenchPage:
        people = self._people(d, u)
        page_rows, nxt = _page(list(people.values()), _person_ms, lambda p: p.person_id, limit, cursor)
        show = self._renderer(d, u, people)
        off = self._offset(d, u)
        interp = {
            p.person_id: self.ctx.people.current_interpretation(d, u, p.person_id)
            for p in page_rows if p.person_type == "user" and self.ctx.people
        }
        return WorkbenchPage(
            items=[self._person_item(p, show, interp.get(p.person_id), off) for p in page_rows],
            next_cursor=nxt,
        )

    def _person_item(self, p: Any, show: Callable[[str | None], str], interp: Any = None,
                     off: str = timeutil.DEFAULT_OFFSET) -> WorkbenchItem:
        name = p.name or ("用户本人（Me）" if p.person_type == "user" else "（尚未命名）")
        has_identity = bool(p.person_type == "user" or real_name(p.name) or p.description)
        values = prof.values_of(p.profile)
        at = {k: (x.get("updated_at") or "") for k, x in (p.profile or {}).items() if isinstance(x, dict)}
        dims_list: list[dict[str, Any]] = []
        stress_out: dict[str, Any] | None = None
        mbti_out: dict[str, Any] | None = None
        for k, v in values.items():
            if not v or k == prof.META:
                continue
            label = prof.BY_KEY[k].label if k in prof.BY_KEY else SECTION_NAMES.get(k, k)
            upd = _fmt_iso(at.get(k), off)
            if isinstance(v, dict) and "score" in v:
                stress_out = {"score": v["score"], "level": v.get("level", ""), "updated_at": upd}
            elif isinstance(v, dict) and "type" in v and "axes" in v:
                mbti_out = {
                    "type": v["type"],
                    "name": v.get("name", ""),
                    "group": v.get("group", ""),
                    "summary": v.get("summary", ""),
                    "axes": [
                        {
                            "axis": a.get("axis", ""),
                            "pick": a.get("pick", ""),
                            "word": a.get("word", ""),
                            "name": a.get("name", ""),
                            "why": show(a.get("why")) or "",
                        }
                        for a in (v.get("axes") or [])
                    ],
                    "updated_at": upd,
                }
            else:
                dims_list.append({
                    "key": k,
                    "label": label,
                    "text": show(v) if isinstance(v, str) else _item(v, show),
                    "updated_at": upd,
                })

        dims_md = "\n\n".join(
            f"**{prof.BY_KEY[k].label if k in prof.BY_KEY else SECTION_NAMES.get(k, k)}**（{_fmt_iso(at.get(k), off)}）："
            f"{show(v) if isinstance(v, str) else _item(v, show)}"
            for k, v in values.items() if v and k != prof.META
        )
        prof_at = _profile_at(p)
        prof_upd_s = _fmt_iso(prof_at, off) if prof_at else "—"
        person_upd_s = _fmt_iso(p.updated_at, off)
        signs_list = [
            {
                "day": s.get("day", ""),
                "kind": s.get("kind", ""),
                "kind_label": SIGN_NAMES.get(s.get("kind"), s.get("kind", "")),
                "what": show(s.get("what")),
            }
            for s in prof.signs_of(p.profile)
        ]
        signs_md = "\n".join(f"- {s['day']}（{s['kind_label']}）{s['what']}" for s in signs_list)
        flags = [x for x in ("已合并到 " + p.merged_into if p.merged_into else "", "已删除" if p.deleted else "") if x]
        interp_list = _interpretation_items(interp, show, off) if interp else []

        text = _lines(
            f"### {name}",
            f"**{p.person_type}** · 来源：{PERSON_SOURCE_NAMES.get(p.source, p.source)} · "
            f"和用户的关系：{p.relation_to_user or '—'} · 画像更新于 {prof_upd_s} · "
            f"人物更新于 {person_upd_s}" + (" · " + " · ".join(flags) if flags else ""),
            f"**别名**：{'、'.join(p.aliases)}" if p.aliases else "",
            f"**描述**：{p.description}" if p.description else "",
            f"**外貌**：{p.appearance}" if p.appearance else "",
            f"**声音**：{p.voice_traits}" if p.voice_traits else "",
            "#### 人生快照\n\n" + dims_md if dims_md else ("（还没有画像）" if p.person_type == "user" else ""),
            "**信号**\n" + signs_md if signs_md else "",
            _interpretation_text(interp, show, off) if interp else "",
        )
        raw = clean(p)
        if interp:
            raw["interpretation"] = clean(interp)
        latest_upd = prof_upd_s if (prof_at and _iso_ms(prof_at) > _iso_ms(p.updated_at)) else person_upd_s
        meta = {
            "kind": "person",
            "person_type": p.person_type,
            "source": p.source,
            "source_label": PERSON_SOURCE_NAMES.get(p.source, p.source),
            "has_identity": has_identity,
            "aliases": list(p.aliases),
            "spoken_names": list(p.spoken_names),
            "relation_to_user": p.relation_to_user or "",
            "description": p.description or "",
            "appearance": p.appearance or "",
            "voice_traits": p.voice_traits or "",
            "merged_into": p.merged_into or "",
            "deleted": bool(p.deleted),
            "confirmed": bool(p.confirmed),
            "profile_updated_at": prof_upd_s,
            "person_updated_at": person_upd_s,
            "updated_at": latest_upd,
            "stress_index": stress_out,
            "mbti": mbti_out,
            "dimensions": dims_list,
            "signs": signs_list,
            "interpretations": interp_list,
        }
        sub_parts = [p.person_type, PERSON_SOURCE_NAMES.get(p.source, p.source)]
        if p.relation_to_user:
            sub_parts.append(p.relation_to_user)
        if prof_at:
            sub_parts.append(f"画像 {prof_upd_s}")
        if flags:
            sub_parts.extend(flags)
        return WorkbenchItem(id=p.person_id, title=name, subtitle=" · ".join(sub_parts), text=text, meta=meta, raw=raw)

    # ---- 观察层素材段 ----
    def segments(self, d: str, u: str, limit: int, cursor: str | None) -> WorkbenchPage:
        cur = _cursor(cursor)
        before = (datetime.fromtimestamp(cur[0] / 1000, timeutil.tz("+00:00")) if cur is not None
                  else timeutil.now() + timedelta(days=1))
        rows = sorted(self.rt.segments.before(d, u, before, limit + 1),
                      key=lambda x: (x.start_at, x.segment_id), reverse=True)
        page_rows = rows[:limit]
        nxt = f"{_ms(page_rows[-1].start_at)}:{page_rows[-1].segment_id}" if len(rows) > limit else None
        show = self._renderer(d, u)
        att_repo = getattr(self.rt, "attentions", None)
        att_all = att_repo.get_for_segments(d, u, [s.segment_id for s in page_rows]) if (att_repo and page_rows) else {}
        return WorkbenchPage(
            items=[
                self._segment_item(
                    s,
                    show,
                    {mt: att for (mt, sid), att in att_all.items() if sid == s.segment_id},
                )
                for s in page_rows
            ],
            next_cursor=nxt,
        )

    def _segment_item(self, s: Any, show: Callable[[str | None], str],
                      attentions: dict[str, Any] | None = None) -> WorkbenchItem:
        points = [show(p) for p in s.points]
        source = s.source_brief
        when = (f"{s.start_at.astimezone(timeutil.tz(s.utc_offset)).strftime('%Y-%m-%d %H:%M')} – "
                f"{s.end_at.astimezone(timeutil.tz(s.utc_offset)).strftime('%H:%M')}")
        title = show(s.title) or s.segment_id
        summary = show(s.summary) if s.summary else ""
        transcript = show(s.text) if s.text else ""
        tags = list(s.tags or [])
        upd_s = _fmt_iso(s.created_at, s.utc_offset)
        att_out = {
            mt: {
                "level": str(att.level),
                "aspects": list(att.aspects),
                "degraded": bool(att.degraded),
            }
            for mt, att in sorted((attentions or {}).items())
        }
        att_md = " · ".join(
            f"`{mt}={v['level']}`" + (f"({','.join(v['aspects'])})" if v["aspects"] else "")
            + (" [降级]" if v["degraded"] else "")
            for mt, v in att_out.items()
        )
        text = _lines(
            f"### {title}",
            f"**{s.kind}/{s.subtype}** · {when} · 写入方 `{s.owner_app_id}` · 密级 `{s.visibility}` · 入库于 {upd_s}"
            + (" · 已被替代" if s.superseded else ""),
            f"**来源**：{source}" if source else "",
            f"**切面关注档位**：{att_md}" if att_md else "",
            f"**总结**：{summary}" if summary else "",
            "**要点**\n" + "\n".join(f"- {p}" for p in points) if points else "",
            f"**话题标签**：{'、'.join(tags)}" if tags else "",
            "**原文**\n\n" + transcript if transcript else "",
        )
        meta = {
            "kind": "segment",
            "item_kind": f"{s.kind}/{s.subtype}",
            "when": when,
            "utc_offset": s.utc_offset,
            "updated_at": upd_s,
            "owner_app_id": s.owner_app_id,
            "visibility": str(s.visibility),
            "revision": s.revision,
            "superseded": bool(s.superseded),
            "source": source,
            "source_context": s.source_context,
            "attentions": att_out,
            "summary": summary,
            "points": points,
            "tags": tags,
            "transcript": transcript,
            "item_ids": [src.get("item_id") for src in (s.sources or []) if isinstance(src, dict) and src.get("item_id")],
        }
        return WorkbenchItem(
            id=s.segment_id,
            title=title,
            subtitle=f"{s.kind}/{s.subtype} · {when} · rev #{s.revision}",
            text=text,
            meta=meta,
            raw=clean(s),
        )


def _iso_ms(v: str | None) -> int:
    try:
        return _ms(datetime.fromisoformat(v)) if v else 0
    except ValueError:
        return 0


def _interpretation_items(r: Any, show: Callable[[str | None], str],
                          off: str = timeutil.DEFAULT_OFFSET) -> list[dict[str, Any]]:
    from kristal.domain.graph.interpretation.registry import PIECES
    out = []
    for x in PIECES:
        e = r.get(x.key) or {}
        if not e:
            continue
        note_label = {"letter": "引用"}.get(x.key, "")
        out.append({
            "key": x.key,
            "label": x.label,
            "based_on": e.get("based_on") or "",
            "updated_at": _fmt_iso(e.get("updated_at"), off),
            "note_label": note_label,
            "note": show(e["note"]) if note_label and e.get("note") else "",
            "value": show(e["value"]) if e.get("value") else "",
        })
    return out


def _interpretation_text(r: Any, show: Callable[[str | None], str],
                         off: str = timeutil.DEFAULT_OFFSET) -> str:
    from kristal.domain.graph.interpretation.registry import PIECES
    parts = ["#### 画像的解读（每一项最近一次写出内容的那一版）"]
    for x in PIECES:
        e = r.get(x.key) or {}
        note = {"letter": "引用"}.get(x.key)
        head = f"**{x.label}**（依据 {e.get('based_on') or '—'}，写于 {_fmt_iso(e.get('updated_at'), off)}"
        head += f"；{note}：{show(e['note'])}）" if note and e.get("note") else "）"
        parts.append(head + "：\n\n" + (show(e["value"]) if e.get("value") else "（还没写出过）"))
    return "\n\n".join(parts)


def _profile_at(p: Any) -> str:
    return max((x.get("updated_at") or "" for x in (p.profile or {}).values() if isinstance(x, dict)), default="")


def _person_ms(p: Any) -> int:
    base = max(_iso_ms(p.updated_at), _iso_ms(_profile_at(p) or None))
    if p.person_type == "user":
        return 2 * 10**15 + base
    if real_name(p.name) or p.description:
        return 10**15 + base
    return base


def _cast_name(c: dict, show: Callable[[str | None], str]) -> str:
    code = c.get("person_id") or str(c.get("person") or "").strip("{}")
    name = show("{{" + code + "}}") if code else ""
    if not name or name == ANONYMOUS:
        return c.get("call") or name or "某人"
    return name + (f"（{c['call']}）" if c.get("call") and c["call"] != name else "")


def _item(v: Any, show: Callable[[str | None], str]) -> str:
    if isinstance(v, dict) and "type" in v and "axes" in v:
        axes = "\n".join(f"- {a['pick']}（{a['word']}，{a['name']}）：{show(a.get('why')) or '—'}" for a in v["axes"])
        return f"{v['type']} {v.get('name', '')}（{v.get('group', '')}，推测，仅供参考）——{v.get('summary', '')}\n{axes}"
    return show(prof.display(v))
