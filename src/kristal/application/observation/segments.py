"""成段信息（Segment）查询、批量读取与票据取回：docs/api.md §5。

权限与记忆层共用同一套配料表判定（domain/access/labels.VisibleLabels + item_level_blocks）：
- 配料表全部放行且未命中指定条目 deny / once 的段直接返回，人物代号批量渲染为当前名字；
- 需要确认的段按“写入方 × subtype”签发 read_kind = 'segment' 的票据，批准后经 tickets/{id}:read 按 ID 取回；
- 不存在、已作废（superseded）或对读取方无资格 / deny 的段一律当作不存在。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from kristal.api.common import Access, Caller, bounds_of
from kristal.api.observation.segments import SegmentsGetRequest, SegmentsListRequest
from kristal.domain import timeutil
from kristal.domain.access.labels import PermissionGroup, VisibleLabels, item_level_blocks
from kristal.domain.access.reading import Decision, judge_item
from kristal.domain.errors import segmenting_not_supported, too_large
from kristal.domain.graph.directory import ME
from kristal.domain.graph.persons import ANONYMOUS, render, template_ids
from kristal.domain.models import Ticket
from kristal.domain.observation.model import Segment
from kristal.domain.scopes import scopes_overlap, subtype_matches
from kristal.infrastructure.telemetry.logs import step

from ..support import (AppContext, WithheldCollector, audit, decision_of, partial, read_ctx, reader_app,
                       require_scope, require_user)

MAX_GET_MANY = 50
WITHHELD_SCAN = 100
READ_KIND = "segment"
SegHeld = list[tuple[Segment, list[PermissionGroup]]]


@dataclass
class _SegmentScope:
    caller: Caller
    access: Access | None
    domain: str
    user: str
    rt: Any
    visible: VisibleLabels
    deny_items: set[str] = field(default_factory=set)
    once_items: set[str] = field(default_factory=set)

    def classify(self, seg: Segment) -> tuple[str, list[PermissionGroup]]:
        iids = set(seg.item_ids)
        if iids & self.deny_items:
            return "gone", []
        if seg.label_id in self.visible.readable:
            return ("confirm", []) if (iids & self.once_items) else ("readable", [])
        if seg.label_id in self.visible.confirm:
            return "confirm", self.visible.confirm[seg.label_id]
        return "gone", []

    def split(self, segments: Iterable[Segment]) -> tuple[list[Segment], SegHeld]:
        readable: list[Segment] = []
        held: SegHeld = []
        for s in segments:
            if s.superseded:
                continue
            kind, groups = self.classify(s)
            if kind == "readable":
                readable.append(s)
            elif kind == "confirm":
                held.append((s, groups))
        return readable, held


def _matches_any_selector(kind_pat: str, sub_pat: str, selectors: Sequence[str]) -> bool:
    if sub_pat == "*" or sub_pat.endswith(".*"):
        return any(scopes_overlap(f"{kind_pat}/{sub_pat}", sel) for sel in selectors)
    for sel in selectors:
        if "/" not in sel:
            continue
        sk, ssub = sel.split("/", 1)
        if (kind_pat == "*" or sk == "*" or kind_pat == sk) and subtype_matches(ssub, sub_pat):
            return True
    return False


class SegmentAppService:
    def __init__(self, ctx: AppContext, default_profiles: Any = None):
        self.ctx = ctx
        self._default_profiles = default_profiles

    @property
    def rt(self):
        return self.ctx.pipeline or self.ctx.derived_view

    def _supported_selectors(self) -> list[str]:
        profiles = getattr(self.ctx.pipeline, "profiles", None) or self._default_profiles
        return profiles.selectors() if profiles is not None else []

    def _check_supported_filters(self, req: SegmentsListRequest, selectors: list[str]) -> None:
        if not selectors or (not req.kinds and not req.subtypes):
            return
        kinds = [str(k) for k in dict.fromkeys(req.kinds or ())]
        subtypes = list(dict.fromkeys(req.subtypes or ()))
        unsupported: list[str] = []
        if kinds and not subtypes:
            for k in kinds:
                if not _matches_any_selector(k, "*", selectors):
                    unsupported.append(f"{k}/*")
        elif subtypes and not kinds:
            for sub in subtypes:
                if not _matches_any_selector("*", sub, selectors):
                    unsupported.append(sub)
        else:
            for k in kinds:
                if not any(_matches_any_selector(k, sub, selectors) for sub in subtypes):
                    for sub in subtypes:
                        tag = f"{k}/{sub}"
                        if tag not in unsupported:
                            unsupported.append(tag)
            for sub in subtypes:
                if not any(_matches_any_selector(k, sub, selectors) for k in kinds):
                    for k in kinds:
                        tag = f"{k}/{sub}"
                        if tag not in unsupported:
                            unsupported.append(tag)
        if unsupported:
            raise segmenting_not_supported(unsupported, selectors)

    def _scope(self, caller: Caller, access: Access | None,
               released_groups: frozenset[tuple[str, str, str]] = frozenset(),
               released_items: frozenset[str] = frozenset()) -> _SegmentScope:
        domain, user = require_user(caller)
        reader = reader_app(self.ctx, caller)
        rt = self.rt
        settings = self.ctx.permissions.of_user(domain, user)
        rc = read_ctx(reader, access, released_items)
        visible = VisibleLabels.compute(rt.labels.all_of(domain, user) if rt else {}, settings, rc, released_groups)
        deny, once = item_level_blocks(settings, rc)
        once = once - deny - set(released_items)
        return _SegmentScope(caller, access, domain, user, rt, visible, deny, once)

    def _wanted_person_codes(self, domain: str, user: str, person_ids: Sequence[str]) -> tuple[set[str], bool]:
        """解析查询传入的 person_ids → (段内匹配的代号集合, 是否包含用户本人 me)。"""
        has_me = False
        p_ids: list[str] = []
        for pid in dict.fromkeys(person_ids):
            if pid == ME:
                has_me = True
            else:
                p_ids.append(pid)
        codes: set[str] = {ME} if has_me else set()
        if p_ids and self.ctx.people is not None:
            resolved = self.ctx.people.lookup(domain, user, p_ids)
            real_pids: list[str] = []
            for raw_id in p_ids:
                rec = resolved.get(raw_id)
                if rec is None or rec.deleted:
                    codes.add(raw_id)
                    continue
                if rec.person_type == "user":
                    has_me = True
                    codes.add(ME)
                    codes.add(rec.person_id)
                else:
                    real_pids.append(rec.person_id)
            if real_pids:
                for group in self.ctx.people.with_merged(domain, user, real_pids).values():
                    codes.update(group)
        else:
            codes.update(p_ids)
        return codes, has_me

    def list(self, caller: Caller, req: SegmentsListRequest) -> dict:
        require_scope(caller, "segments:read")
        selectors = self._supported_selectors()
        self._check_supported_filters(req, selectors)
        scope = self._scope(caller, req.access)
        lo, hi = bounds_of(req.time_range)
        desc = req.order == "desc"

        if scope.rt is None:
            return partial([], segments=[], page=req.page, page_size=req.page_size, total=0, has_more=False)

        obs_ids: list[str] | None = list(dict.fromkeys(req.observation_ids)) if req.observation_ids else None
        if req.thread_ids:
            t_obs = scope.rt.observations.ids_of_threads(
                scope.domain, scope.user, req.thread_ids, req.owner_app_ids or ())
            if not t_obs and selectors:
                reader = reader_app(self.ctx, caller)
                settings = self.ctx.permissions.of_user(scope.domain, scope.user)
                rc = read_ctx(reader, req.access)
                t_items = self.ctx.items.list_light(
                    scope.domain, scope.user, owner_app_ids=req.owner_app_ids or (),
                    kinds=req.kinds or (), thread_ids=req.thread_ids,
                )
                visible_items = [it for it in t_items if judge_item(it, settings, rc)[0] is not Decision.NOT_FOUND]
                if visible_items and not any(
                    _matches_any_selector(str(it.kind), it.subtype, selectors) for it in visible_items
                ):
                    bad = sorted({f"{it.kind}/{it.subtype}" for it in visible_items})
                    raise segmenting_not_supported(bad, selectors)
            obs_ids = [o for o in obs_ids if o in set(t_obs)] if obs_ids is not None else t_obs
            if not obs_ids:
                self._audit(scope, "segments.list", [], [])
                return partial([], segments=[], page=req.page, page_size=req.page_size, total=0, has_more=False)

        wanted_codes: set[str] | None = None
        candidate_seg_ids: list[str] = []
        if req.person_ids:
            wanted_codes, has_me = self._wanted_person_codes(scope.domain, scope.user, req.person_ids)
            if not wanted_codes:
                self._audit(scope, "segments.list", [], [])
                return partial([], segments=[], page=req.page, page_size=req.page_size, total=0, has_more=False)
            # 不含本人 me 时，先走段的人物索引（kristal_segment_persons）精准缩小候选段 ID
            if not has_me and self.ctx.people is not None:
                lo_ms = int(lo.timestamp() * 1000) if lo else None
                hi_ms = int(hi.timestamp() * 1000) if hi else None
                p_only = [c for c in wanted_codes if c.startswith("p_")]
                candidate_seg_ids = self.ctx.people.segments_of(scope.domain, scope.user, p_only, lo_ms, hi_ms) \
                    if p_only else []
                if not candidate_seg_ids:
                    self._audit(scope, "segments.list", [], [])
                    return partial([], segments=[], page=req.page, page_size=req.page_size, total=0, has_more=False)

        candidate_labels = sorted(scope.visible.readable | set(scope.visible.confirm))
        if not candidate_labels:
            self._audit(scope, "segments.list", [], [])
            return partial([], segments=[], page=req.page, page_size=req.page_size, total=0, has_more=False)

        rows = scope.rt.segments.query_user(
            scope.domain, scope.user,
            label_ids=candidate_labels,
            kinds=req.kinds or (),
            owner_app_ids=req.owner_app_ids or (),
            observation_ids=obs_ids or (),
            segment_ids=candidate_seg_ids,
            lo=lo,
            hi=hi,
            light=True,
        )
        if req.subtypes:
            rows = [s for s in rows if any(subtype_matches(p, s.subtype) for p in req.subtypes)]
        if wanted_codes is not None:
            rows = [s for s in rows if set(s.persons) & wanted_codes]

        readable, all_held = scope.split(rows)
        key_fn = lambda s: (int(s.start_at.timestamp() * 1000), s.seq, s.segment_id)
        readable.sort(key=key_fn, reverse=desc)
        all_held.sort(key=lambda pair: key_fn(pair[0]), reverse=desc)

        total = len(readable)
        offset = (req.page - 1) * req.page_size
        page_light = readable[offset : offset + req.page_size]
        has_more = offset + req.page_size < total

        prev_bound = key_fn(readable[offset - 1]) if offset > 0 and readable else None
        last_bound = key_fn(page_light[-1]) if has_more and page_light else None
        held_in_page = self._filter_held_window(all_held, key_fn, desc, prev_bound, last_bound,
                                                empty_page=not page_light and offset == 0)

        full_map = {s.segment_id: s for s in scope.rt.segments.get_many(
            scope.domain, scope.user, [s.segment_id for s in page_light], light=False)} if page_light else {}
        page_segs = [full_map[s.segment_id] for s in page_light if s.segment_id in full_map]

        withheld = self._withheld(scope, held_in_page, "list", include_entries=req.include_entries,
                                  page=req.page, page_size=req.page_size)
        rendered = self._render_segments(scope, page_segs, include_entries=req.include_entries)
        self._audit(scope, "segments.list", page_segs, withheld)
        step("查询观察段", f"第 {req.page} 页（每页 {req.page_size}）：返回 {len(rendered)}/{total} 段，需确认 {len(held_in_page)} 段",
             page=req.page, page_size=req.page_size, total=total, has_more=has_more,
             segment_ids=[s.segment_id for s in page_segs], held=[s.segment_id for s, _ in held_in_page])
        return partial(withheld, segments=rendered, page=req.page, page_size=req.page_size, total=total,
                       has_more=has_more)

    @staticmethod
    def _filter_held_window(all_held: SegHeld, key_fn: Callable[[Segment], tuple[int, int, str]], desc: bool,
                            prev_bound: tuple[int, int, str] | None, last_bound: tuple[int, int, str] | None,
                            *, empty_page: bool) -> SegHeld:
        if not all_held:
            return []
        if empty_page and prev_bound is None:
            return all_held[:WITHHELD_SCAN]
        out: SegHeld = []
        for seg, groups in all_held:
            k = key_fn(seg)
            if prev_bound is not None and not (k < prev_bound if desc else k > prev_bound):
                continue
            if last_bound is not None and not (k >= last_bound if desc else k <= last_bound):
                continue
            out.append((seg, groups))
            if len(out) >= WITHHELD_SCAN:
                break
        return out

    def get_many(self, caller: Caller, req: SegmentsGetRequest) -> dict:
        require_scope(caller, "segments:read")
        if len(req.segment_ids) > MAX_GET_MANY:
            raise too_large(f"一次最多 {MAX_GET_MANY} 条", limit=MAX_GET_MANY)
        scope = self._scope(caller, req.access)
        ids = list(dict.fromkeys(req.segment_ids))
        if scope.rt is None:
            return partial([], segments=[], not_found=ids)

        found = {s.segment_id: s for s in scope.rt.segments.get_many(scope.domain, scope.user, ids, light=False)
                 if not s.superseded}
        readable: list[Segment] = []
        held: SegHeld = []
        missing: list[str] = []
        for sid in ids:
            seg = found.get(sid)
            if seg is None:
                missing.append(sid)
                continue
            kind, groups = scope.classify(seg)
            if kind == "readable":
                readable.append(seg)
            elif kind == "confirm":
                held.append((seg, groups))
            else:
                missing.append(sid)

        withheld = self._withheld(scope, held, "get", include_entries=True)
        rendered = self._render_segments(scope, readable, include_entries=True)
        self._audit(scope, "segments.get", readable, withheld)
        step("批量读观察段", f"请求 {len(ids)} 段：能读 {len(readable)} 段，需确认 {len(held)} 段，不存在 {len(missing)} 段",
             segment_ids=ids, readable=[s.segment_id for s in readable], missing=missing)
        return partial(withheld, segments=rendered, not_found=missing)

    def _withheld(self, scope: _SegmentScope, held: SegHeld, source: str, **extra: Any) -> list[dict[str, Any]]:
        col = WithheldCollector(self.ctx, scope.caller, READ_KIND, scope.access)
        if not held:
            return []
        all_item_ids = list(dict.fromkeys(iid for s, _ in held for iid in s.item_ids))
        items_map = self.ctx.items.get_many(scope.domain, scope.user, all_item_ids) if all_item_ids else {}
        for seg, groups in held:
            cats = {g.category for g in groups} if groups else None
            for iid in seg.item_ids:
                it = items_map.get(iid)
                if it is None:
                    continue
                if cats is None:
                    if not scope.once_items or iid in scope.once_items:
                        col.add(it, it.visibility)
                elif (it.owner_app_id, str(it.kind), it.subtype) in cats:
                    col.add(it, it.visibility)
        seg_ids = list(dict.fromkeys(s.segment_id for s, _ in held))
        return col.build({"source": source, "segment_ids": seg_ids, **extra})

    def read_released(self, caller: Caller, ticket: Ticket, group: list[Ticket], access: Access) -> dict:
        released_groups = frozenset((x.owner_app_id, x.kind, x.subtype) for x in group if x.released_whole_group)
        released_items = frozenset(i for x in group for i in x.released_item_ids())
        scope = self._scope(caller, access, released_groups, released_items)
        extra = dict(ticket.extra)
        seg_ids = extra.get("segment_ids") or []
        found = {s.segment_id: s for s in scope.rt.segments.get_many(scope.domain, scope.user, seg_ids, light=False)
                 if not s.superseded} if scope.rt is not None and seg_ids else {}
        readable, held = scope.split(found[sid] for sid in seg_ids if sid in found)
        include_entries = bool(extra.get("include_entries", True))
        source = extra.get("source", "get")
        withheld = self._withheld(scope, held, source, include_entries=include_entries)
        rendered = self._render_segments(scope, readable, include_entries=include_entries)
        audit(self.ctx, caller, "tickets.read", decision_of(withheld), [s.segment_id for s in readable], access,
              withheld=withheld, owners={x.owner_app_id for x in group})
        if source == "list":
            return partial(withheld, segments=rendered, page=int(extra.get("page", 1)),
                           page_size=int(extra.get("page_size", len(rendered) or 20)),
                           total=len(rendered), has_more=False)
        return partial(withheld, segments=rendered, not_found=[])

    def _audit(self, scope: _SegmentScope, action: str, used: Sequence[Segment], withheld: list) -> None:
        audit(self.ctx, scope.caller, action, decision_of(withheld), [s.segment_id for s in used], scope.access,
              withheld=withheld, owners={g.owner_app_id for s in used for g in s.label.groups})

    def _render_segments(self, scope: _SegmentScope, segments: Sequence[Segment], *,
                         include_entries: bool = True) -> list[dict[str, Any]]:
        if not segments:
            return []
        codes: set[str] = set()
        for s in segments:
            codes.update(s.person_codes(include_entries))
        lookup = self.ctx.people.person_lookup(scope.domain, scope.user).prefetch(codes)
        render_fn = lambda t: render(t, lookup, False, None) or ""
        out: list[dict[str, Any]] = []
        for s in segments:
            item: dict[str, Any] = {
                "segment_id": s.segment_id,
                "observation_id": s.observation_id,
                "seq": s.seq,
                "owner_app_id": s.owner_app_id,
                "owner_app_name": self.ctx.app_name(s.owner_app_id),
                "kind": str(s.kind),
                "subtype": s.subtype,
                "time_range": [timeutil.iso(s.start_at), timeutil.iso(s.end_at)],
                "utc_offset": s.utc_offset,
                "source_context": copy.deepcopy(s.source_context),
            }
            if include_entries:
                item["entries"] = [self._render_entry(e, render_fn) for e in s.entries]
                item["text"] = render_fn(s.text)
            item.update({
                "title": render_fn(s.title),
                "summary": render_fn(s.summary),
                "points": [render_fn(p) for p in s.points],
                "tags": list(s.tags),
                "mentions": self._mentions(lookup, " ".join("{{" + c + "}}" for c in s.person_codes(include_entries))),
                "sources": self._segment_sources(s),
                "visibility": str(s.visibility),
                "created_at": s.created_at,
            })
            out.append(item)
        return out

    def _segment_sources(self, s: Segment) -> list[dict[str, Any]]:
        return [{"item_id": x["item_id"], "item_version": x["item_version"], "owner_app_id": x["owner_app_id"],
                 "owner_app_name": self.ctx.app_name(x["owner_app_id"]),
                 **({"locator": x["locator"]} if x.get("locator") else {})} for x in s.sources]

    @staticmethod
    def _mentions(lookup, template: str) -> list[dict[str, Any]]:
        out = []
        for code in template_ids(template):
            p = lookup(code)
            if p is None or p.deleted:
                out.append({"person_id": code, "confirmed": False})
                continue
            m: dict[str, Any] = {"person_id": p.person_id, "confirmed": p.confirmed}
            if p.person_type == "user":
                m["name"] = "我"
            elif p.confirmed and p.name:
                m["name"] = p.name
            out.append(m)
        return out

    @staticmethod
    def _render_entry(e: dict[str, Any], render_fn: Callable[[str], str]) -> dict[str, Any]:
        out = dict(e)
        sp = out.get("speaker")
        if sp and (sp == ME or sp.startswith("p_")):
            out["speaker"] = render_fn("{{" + sp + "}}") or ANONYMOUS
        if "content" in out:
            out["content"] = [
                {**b, "description": render_fn(b["description"])}
                if isinstance(b, dict) and isinstance(b.get("description"), str) and "{{" in b["description"]
                else b
                for b in out["content"]
            ]
        return out
