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

from .assess import assess_segments_for_models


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

    def segment_changes(self, key: UserKey, after_revision: int, limit: int) -> list[SegmentChange]:
        return self.rt.segments.log_after(key.account_domain, key.user_id, after_revision, limit)

    def consumer_cursor(self, key: UserKey, consumer: str) -> int:
        return self.rt.cursors.get(key.account_domain, key.user_id, consumer)

    def active_consumers(self) -> frozenset[str]:
        names: set[str] = set()
        for m in self.rt.models:
            names.add(m.memory_type)
            names.update(m.followups.keys())
        return frozenset(names)

    def open_threads(self, key: UserKey, day: date, consumes: Any = None) -> int:
        return open_on_day(self.rt.observations.open_of_user(key.account_domain, key.user_id), day, consumes)

    # ---------------- 认知透镜公共切面 ----------------

    def _ensure_attentions(self, key: UserKey, model: MemoryModel,
                           segment_ids: Sequence[str]) -> dict[str, SegmentAttention]:
        """批量读取该切面对这些段的关注档位；若存在存量未评段（如新启用的记忆类型补历史或直接提交单测），按需补评并落表。"""
        d, u = key.account_domain, key.user_id
        ids = list(dict.fromkeys(segment_ids))
        if not ids or not model.uses_lens or self.rt.attentions is None:
            return {}
        found = self.rt.attentions.get_for_type(d, u, model.memory_type, ids)
        missing = [sid for sid in ids if sid not in found]
        if missing:
            live = [s for s in self.rt.segments.get_many(d, u, missing, light=True)
                    if not s.superseded and model.consumes(s.kind, s.subtype, s.owner_app_id)]
            if live:
                assess_segments_for_models(self.rt, d, u, live, [model], allow_degrade=True)
                found.update(self.rt.attentions.get_for_type(d, u, model.memory_type, [s.segment_id for s in live]))
        return found

    def projected_changes(self, key: UserKey, model: MemoryModel, after_revision: int,
                          limit: int) -> ProjectedChanges:
        """公共增量日志切面：对齐评估水线并按认知档位过滤。"""
        d, u = key.account_domain, key.user_id
        if model.uses_lens and self.rt.attentions is not None:
            cap = self.rt.cursors.get(d, u, ASSESS_CONSUMER)
            latest = self.rt.segments.latest_revision(d, u)
            if cap < latest:
                # 兜底：若调用方绕过 T2 直接 commit 并调用了 submit_consume（或补历史尚未跑 T2.5），内联推进评估水线
                from ..pipeline.tasks import TaskName
                from kristal.domain.models import Lane
                from kristal.domain.ports import Task
                self.rt.dispatcher.run_inline(Task(
                    TaskName.ASSESS,
                    {"account_domain": d, "user_id": u, "allow_degrade": True},
                    f"assess-sync:{d}:{u}:{cap}",
                    Lane.RT,
                    "-",
                ))
                cap = self.rt.cursors.get(d, u, ASSESS_CONSUMER)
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
            if model.uses_lens and self.rt.attentions is not None:
                att = att_map.get(c.segment_id)
                if att is not None and att.level is AttentionLevel.NONE:
                    continue
            kept.append(c)
        return ProjectedChanges(tuple(kept), cursor_to, more=more)

    def project_segments(self, key: UserKey, model: MemoryModel,
                         segments: Sequence[Segment]) -> list[ProjectedSegment]:
        """将候选段按 model 的认知透镜裁剪为 ProjectedSegment（剔除 none，index 置空 text/entries）。"""
        allowed = [s for s in segments if not s.superseded and model.consumes(s.kind, s.subtype, s.owner_app_id)]
        if not allowed:
            return []
        if not model.uses_lens or self.rt.attentions is None:
            return [ProjectedSegment(s, AttentionLevel.FULL) for s in allowed]

        att_map = self._ensure_attentions(key, model, [s.segment_id for s in allowed])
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

    def projected_on_day(self, key: UserKey, model: MemoryModel, day: date) -> list[ProjectedSegment]:
        raw = self.segments_on_day(key, day)
        return self.project_segments(key, model, raw)

    def group_observations(self, key: UserKey,
                           projected: Sequence[ProjectedSegment]) -> list[ObservationGroup]:
        """按 observation_id 分组排序，并为存在跳段前序的组头查询同素材线轻量前情。"""
        d, u = key.account_domain, key.user_id

        def _load_earlier(oid: str, before_start: datetime, before_seq: int) -> Sequence[Segment]:
            rows = self.rt.segments.query_user(d, u, observation_ids=[oid], light=True)
            return sorted(
                (s for s in rows if not s.superseded and (s.start_at, s.seq) < (before_start, before_seq)),
                key=lambda s: (s.start_at, s.seq, s.segment_id),
            )

        return group_by_observation(projected, earlier_loader=_load_earlier)


def open_on_day(observations: Sequence[Any], day: date, consumes: Any = None) -> int:
    """这些还没闭合的素材线里，有几条还会给这一天产出段（只数这种记忆读的素材）。"""
    return sum(1 for o in observations if o.is_open_on(day) and (consumes is None or consumes(o.kind, o.subtype, o.owner_app_id)))
