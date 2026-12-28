"""MemoryReader 的实现：记忆模型收集输入时能读的东西，以及认知透镜公共投影切面（decisions/0002）。

所有记忆类型（内置人生叙事、社交图谱、外部记忆框架与自定义 MemoryModel）统一通过这里的公共切面读取观察段：
- `projected_changes`：对齐 `memory.assess` 安全水线，保留全部 REMOVE 作废事件，剔除 `attention == none` 的 ADD 事件；
- `project_segments` / `projected_on_day`：剔除 `none` 段；`index` 段清空 `text` 与 `entries` 只留客观背景、标题、摘要、要点与阅读指引；`full` 段保留完整正文；
- `group_observations`：按 `observation_id` 分组依次排列（消除多条并发素材线错落跳线），并为跳段素材线在组头自动补齐密级安全的同线前情。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from typing import Any, Sequence

from kristal.domain.graph.directory import PersonCard
from kristal.domain.memory.base import MemoryModel
from kristal.domain.memory.lens import (
    ASSESS_CONSUMER,
    AttentionLevel,
    ObservationGroup,
    ProjectedChanges,
    ProjectedSegment,
    SegmentAttention,
    directive_of,
    group_by_observation,
)
from kristal.domain.memory.model import MemoryRecord, UserKey
from kristal.domain.observation.model import Segment, SegmentChange

from .assess import align_legacy_assess_cursor, assess_segments_for_models


class RepoMemoryReader:
    def __init__(self, rt: Any):
        self.rt = rt

    def segments_on_day(self, key: UserKey, day: date) -> list[Segment]:
        return self.rt.segments.on_day(key.account_domain, key.user_id, day)

    def segments_before(self, key: UserKey, before: datetime, limit: int) -> list[Segment]:
        return self.rt.segments.before(key.account_domain, key.user_id, before, limit)

    def memories(self, key: UserKey, memory_type: str, units: Sequence[str]) -> list[MemoryRecord]:
        return self.rt.memories.of_units(key.account_domain, key.user_id, memory_type, units)

    def material(self, segment: Segment) -> str:
        return self.rt.material_of(None, segment)

    def lines(self, key: UserKey, segments: Sequence[Segment]) -> dict[str, str]:
        """每条线取一条原文看 source（同一条线来自同一个写入方、同一个 thread，来源一致）：一次批量查询。"""
        first: dict[str, tuple[str, str]] = {}
        for s in segments:
            if s.observation_id not in first and s.item_ids:
                first[s.observation_id] = (s.owner_app_id, s.item_ids[0])
        if not first:
            return {}
        ctx = self.rt.ctx
        items = ctx.items.get_many(key.account_domain, key.user_id, [i for _, i in first.values()])
        out: dict[str, str] = {}
        for oid, (app, iid) in first.items():
            src = (items[iid].source if iid in items else None) or {}
            bits = [x for x in (src.get("origin"), f"设备 {str(src['device_id'])[:6]}" if src.get("device_id") else "")
                    if x]
            out[oid] = ctx.app_name(app) + (f"（{'，'.join(bits)}）" if bits else "")
        return out

    def persons(self, key: UserKey, codes: Sequence[str]) -> dict[str, PersonCard]:
        return self.rt.persons(key.account_domain, key.user_id, codes)

    def profiles(self, key: UserKey, codes: Sequence[str], as_of: date,
                 dims: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        return self.rt.person_profiles(key.account_domain, key.user_id, codes, as_of, dims)

    def person_segments(self, key: UserKey, codes: Sequence[str], lo: datetime, hi: datetime) -> list[Segment]:
        d, u = key.account_domain, key.user_id
        ids = self.rt.ctx.people.segments_of(d, u, codes, int(lo.timestamp() * 1000), int(hi.timestamp() * 1000))
        segs = self.rt.segments.get_many(d, u, ids)
        return [s for s in segs if not s.superseded]

    def segments_by_ids(self, key: UserKey, segment_ids: Sequence[str], light: bool = False) -> list[Segment]:
        return self.rt.segments.get_many(key.account_domain, key.user_id, list(segment_ids), light=light) \
            if segment_ids else []

    def life_events(self) -> Any:
        return self.rt.life_events

    def social_graph(self) -> Any:
        return self.rt.social_graph

    def peer_relations(self, key: UserKey, person_id: str) -> list[dict[str, Any]]:
        return self.rt.ctx.people.peer_relations_of(key.account_domain, key.user_id, person_id)

    def labels(self, key: UserKey) -> dict[str, Any]:
        return self.rt.labels.all_of(key.account_domain, key.user_id)

    def consumer_cursor(self, key: UserKey, consumer: str) -> int:
        return self.rt.cursors.get(key.account_domain, key.user_id, consumer)

    def active_consumers(self) -> frozenset[str]:
        models = getattr(self.rt, "models", None)
        if models is None:
            return frozenset()
        names: set[str] = set()
        for m in models:
            names.add(m.memory_type)
            names.update(m.followups.keys())
        return frozenset(names)

    def open_threads(self, key: UserKey, day: date, consumes: Any = None) -> int:
        return open_on_day(self.rt.observations.open_of_user(key.account_domain, key.user_id), day, consumes)

    def scoped(self, model: MemoryModel, *, read_only: bool = False) -> "ScopedMemoryReader":
        """返回与具体 MemoryModel 绑定的受限视图：即使新写的记忆类型直接调用 segments_on_day / segments_before / person_segments，
        也自动遵守 memory.assess 水线与认知透镜裁剪（none 剔除、index 清空原文），物理上无法越权读取未评估段。
        read_only=True 用于纯查询接口（如 :status）与无流水线的 derived_view，仅读取已有状态、不发起模型调用或写库。"""
        return ScopedMemoryReader(self, model, read_only=read_only)

    # ---------------- 认知透镜公共切面 ----------------

    def _can_write(self, read_only: bool) -> bool:
        return (not read_only) and getattr(self.rt, "models", None) is not None

    def _assess_watermark(self, key: UserKey, model: MemoryModel, *, read_only: bool = False) -> int | None:
        """返回该记忆切面允许读取的最高已评估 revision 水线；None 表示该切面不启用认知透镜。"""
        if not model.uses_lens or self.rt.attentions is None:
            return None
        d, u = key.account_domain, key.user_id
        can_write = self._can_write(read_only)
        cap = align_legacy_assess_cursor(
            self.rt,
            d,
            u,
            fallback_consumers=(model.memory_type, *model.followups),
            persist=can_write,
        )
        latest = self.rt.segments.latest_revision(d, u)
        if cap < latest:
            tail = self.rt.segments.log_after(d, u, cap, 200)
            if tail and all(c.op == SegmentChange.REMOVE for c in tail):
                new_cap = tail[-1].revision
                if can_write:
                    self.rt.cursors.advance(d, u, ASSESS_CONSUMER, cap, new_cap)
                    cap = self.rt.cursors.get(d, u, ASSESS_CONSUMER)
                else:
                    cap = new_cap
        return cap

    def _ensure_attentions(self, key: UserKey, model: MemoryModel,
                           segment_ids: Sequence[str], *, read_only: bool = False) -> dict[str, SegmentAttention]:
        """批量读取该切面对这些已评估段的关注档位；若存在新启用切面或切面配置更新（spec_hash 变更），按需重评并更新表。"""
        d, u = key.account_domain, key.user_id
        ids = list(dict.fromkeys(segment_ids))
        if not ids or not model.uses_lens or self.rt.attentions is None:
            return {}
        found = self.rt.attentions.get_for_type(d, u, model.memory_type, ids)
        if not self._can_write(read_only):
            return found
        target_hash = model.facet.spec_hash if model.facet is not None else ""
        stale = [
            sid for sid in ids
            if sid not in found or (target_hash and found[sid].spec_hash != target_hash)
        ]
        if stale:
            live = [s for s in self.rt.segments.get_many(d, u, stale, light=True)
                    if not s.superseded and model.consumes(s.kind, s.subtype, s.owner_app_id)]
            if live:
                assess_segments_for_models(self.rt, d, u, live, [model], allow_degrade=True)
                found.update(self.rt.attentions.get_for_type(d, u, model.memory_type, [s.segment_id for s in live]))
        return found

    def projected_changes(self, key: UserKey, model: MemoryModel, after_revision: int,
                          limit: int) -> ProjectedChanges:
        """公共增量日志切面（唯一读取 segment_log 的下游入口）：强制对齐 memory.assess 水线并过滤 none。"""
        d, u = key.account_domain, key.user_id
        cap = self._assess_watermark(key, model)
        if cap is not None:
            if cap <= after_revision:
                return ProjectedChanges((), after_revision, more=False)
            raw = self.rt.segments.log_after(d, u, after_revision, limit)
            bounded = [c for c in raw if c.revision <= cap]
            if not bounded:
                return ProjectedChanges((), after_revision, more=False)
            cursor_to = bounded[-1].revision
            more = cursor_to < cap
        else:
            raw = self.rt.segments.log_after(d, u, after_revision, limit)
            if not raw:
                return ProjectedChanges((), after_revision, more=False)
            bounded = raw
            cursor_to = bounded[-1].revision
            more = len(raw) >= limit

        candidate_adds = [
            c.segment_id for c in bounded
            if c.op == SegmentChange.ADD and model.consumes(c.kind, c.subtype, c.owner_app_id)
        ]
        att_map = self._ensure_attentions(key, model, candidate_adds) if candidate_adds else {}

        kept: list[SegmentChange] = []
        for c in bounded:
            if c.op == SegmentChange.REMOVE:
                kept.append(c)
                continue
            if not model.consumes(c.kind, c.subtype, c.owner_app_id):
                continue
            if cap is not None:
                att = att_map.get(c.segment_id)
                if att is not None and att.level is AttentionLevel.NONE:
                    continue
            kept.append(c)
        return ProjectedChanges(tuple(kept), cursor_to, more=more)

    def project_segments(self, key: UserKey, model: MemoryModel,
                         segments: Sequence[Segment], *, read_only: bool = False) -> list[ProjectedSegment]:
        """将候选段按 model 的认知透镜与 memory.assess 水线裁剪为 ProjectedSegment（越过水线的未评段、none 段一律剔除）。"""
        cap = self._assess_watermark(key, model, read_only=read_only)
        allowed = [
            s for s in segments
            if not s.superseded
            and model.consumes(s.kind, s.subtype, s.owner_app_id)
            and (cap is None or s.revision == 0 or s.revision <= cap)
        ]
        if not allowed:
            return []
        if cap is None:
            return [ProjectedSegment(s, AttentionLevel.FULL) for s in allowed]

        att_map = self._ensure_attentions(key, model, [s.segment_id for s in allowed], read_only=read_only)
        out: list[ProjectedSegment] = []
        for s in allowed:
            att = att_map.get(s.segment_id)
            level = att.level if att is not None else AttentionLevel.FULL
            if level is AttentionLevel.NONE:
                continue
            aspects = att.aspects if att is not None else ()
            directive = directive_of(model.facet, att)
            if level is AttentionLevel.INDEX:
                trimmed = replace(s, text="", entries=[])
                out.append(ProjectedSegment(trimmed, AttentionLevel.INDEX, aspects, directive))
            else:
                out.append(ProjectedSegment(s, AttentionLevel.FULL, aspects, directive))
        return out

    def projected_by_ids(self, key: UserKey, model: MemoryModel, segment_ids: Sequence[str], *,
                         need_text: bool = True, read_only: bool = False) -> list[ProjectedSegment]:
        """两阶段按需加载：先用 light=True 读索引过透镜（none 与 index 全程不碰 MEDIUMTEXT 大字段），仅对 full 段补读原文。"""
        d, u = key.account_domain, key.user_id
        ids = list(dict.fromkeys(segment_ids))
        if not ids:
            return []
        light_segs = self.rt.segments.get_many(d, u, ids, light=True)
        proj = self.project_segments(key, model, light_segs, read_only=read_only)
        if not need_text or not proj:
            return proj
        full_ids = [ps.segment_id for ps in proj if ps.level is AttentionLevel.FULL]
        if not full_ids:
            return proj
        heavy_map = {s.segment_id: s for s in self.rt.segments.get_many(d, u, full_ids, light=False)}
        return [
            ProjectedSegment(heavy_map[ps.segment_id], ps.level, ps.aspects, ps.directive)
            if ps.level is AttentionLevel.FULL and ps.segment_id in heavy_map else ps
            for ps in proj
        ]

    def projected_on_day(self, key: UserKey, model: MemoryModel, day: date, *,
                         need_text: bool = True, read_only: bool = False) -> list[ProjectedSegment]:
        """两阶段按天加载：先用 light=True 扫当天段索引过透镜，仅对最终需要原文的 full 段按主键批量取回正文。"""
        d, u = key.account_domain, key.user_id
        light_segs = self.rt.segments.on_day(d, u, day, light=True)
        proj = self.project_segments(key, model, light_segs, read_only=read_only)
        if not need_text or not proj:
            return proj
        full_ids = [ps.segment_id for ps in proj if ps.level is AttentionLevel.FULL]
        if not full_ids:
            return proj
        heavy_map = {s.segment_id: s for s in self.rt.segments.get_many(d, u, full_ids, light=False)}
        return [
            ProjectedSegment(heavy_map[ps.segment_id], ps.level, ps.aspects, ps.directive)
            if ps.level is AttentionLevel.FULL and ps.segment_id in heavy_map else ps
            for ps in proj
        ]

    def group_observations(self, key: UserKey, projected: Sequence[ProjectedSegment], *,
                           model: MemoryModel | None = None, read_only: bool = False) -> list[ObservationGroup]:
        """按 observation_id 分组排序；预先收集所有存在跳段缺口的 observation_id 合并为最多 1 次轻量 SQL 查询（消除 N+1），
        且前情段同样遵守 memory.assess 水线隔离。"""
        if not projected:
            return []
        d, u = key.account_domain, key.user_id
        cap = self._assess_watermark(key, model, read_only=read_only) if model is not None else None

        by_obs: dict[str, list[ProjectedSegment]] = {}
        for ps in projected:
            by_obs.setdefault(ps.observation_id, []).append(ps)

        gap_oids: list[str] = []
        for oid, xs in by_obs.items():
            ordered = sorted(xs, key=lambda x: (x.segment.start_at, x.segment.seq, x.segment_id))
            if ordered[0].segment.seq > 0 or any(
                ordered[i].segment.seq > ordered[i - 1].segment.seq + 1 for i in range(1, len(ordered))
            ):
                gap_oids.append(oid)

        prefetched: dict[str, list[Segment]] = {}
        if gap_oids:
            for s in self.rt.segments.query_user(d, u, observation_ids=gap_oids, light=True):
                if not s.superseded and (cap is None or s.revision == 0 or s.revision <= cap):
                    prefetched.setdefault(s.observation_id, []).append(s)
            for lst in prefetched.values():
                lst.sort(key=lambda s: (s.start_at, s.seq, s.segment_id))

        def _load_earlier(oid: str, before_start: datetime, before_seq: int) -> Sequence[Segment]:
            return [
                s for s in prefetched.get(oid, ())
                if (s.start_at, s.seq) < (before_start, before_seq)
            ]

        return group_by_observation(projected, earlier_loader=_load_earlier if gap_oids else None)


class ScopedMemoryReader:
    """绑定了目标 MemoryModel 的无状态受限读取器：所有段查询自动遵守实时 memory.assess 水线与切面投影。"""

    def __init__(self, base: RepoMemoryReader, model: MemoryModel, *, read_only: bool = False):
        self._base = base
        self._model = model
        self._read_only = read_only

    def segments_on_day(self, key: UserKey, day: date) -> list[Segment]:
        return [ps.segment for ps in self._base.projected_on_day(key, self._model, day, read_only=self._read_only)]

    def segments_before(self, key: UserKey, before: datetime, limit: int) -> list[Segment]:
        raw = self._base.segments_before(key, before, limit)
        return [ps.segment for ps in self._base.project_segments(key, self._model, raw, read_only=self._read_only)]

    def person_segments(self, key: UserKey, codes: Sequence[str], lo: datetime, hi: datetime) -> list[Segment]:
        raw = self._base.person_segments(key, codes, lo, hi)
        return [ps.segment for ps in self._base.project_segments(key, self._model, raw, read_only=self._read_only)]

    def projected_changes(self, key: UserKey, model: MemoryModel, after_revision: int,
                          limit: int) -> ProjectedChanges:
        return self._base.projected_changes(key, model, after_revision, limit)

    def project_segments(self, key: UserKey, model: MemoryModel,
                         segments: Sequence[Segment], *, read_only: bool = False) -> list[ProjectedSegment]:
        return self._base.project_segments(key, model, segments, read_only=self._read_only or read_only)

    def projected_on_day(self, key: UserKey, model: MemoryModel, day: date, *,
                         need_text: bool = True, read_only: bool = False) -> list[ProjectedSegment]:
        return self._base.projected_on_day(
            key, model, day, need_text=need_text, read_only=self._read_only or read_only
        )

    def group_observations(self, key: UserKey, projected: Sequence[ProjectedSegment], *,
                           model: MemoryModel | None = None) -> list[ObservationGroup]:
        return self._base.group_observations(
            key, projected, model=model or self._model, read_only=self._read_only
        )

    def active_consumers(self) -> frozenset[str]:
        base_names = self._base.active_consumers()
        if base_names:
            return base_names
        return frozenset([
            self._model.memory_type,
            *self._model.followups.keys(),
            *getattr(self._model, "wait_for_consumers", ()),
        ])

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


def open_on_day(observations: Sequence[Any], day: date, consumes: Any = None) -> int:
    """这些还没闭合的素材线里，有几条还会给这一天产出段（只数这种记忆读的素材）。"""
    return sum(1 for o in observations if o.is_open_on(day) and (consumes is None or consumes(o.kind, o.subtype, o.owner_app_id)))
