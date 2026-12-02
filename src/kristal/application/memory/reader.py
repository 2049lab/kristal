"""MemoryReader 的实现：记忆模型收集输入时能读的东西，全部经仓储查询，带用户维度。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Sequence

from kristal.domain.graph.directory import PersonCard
from kristal.domain.memory.model import MemoryRecord, UserKey
from kristal.domain.observation.model import Segment


class RepoMemoryReader:
    def __init__(self, rt):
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

    def labels(self, key: UserKey) -> dict:
        return self.rt.labels.all_of(key.account_domain, key.user_id)

    def segment_changes(self, key: UserKey, after_revision: int, limit: int) -> list:
        return self.rt.segments.log_after(key.account_domain, key.user_id, after_revision, limit)

    def consumer_cursor(self, key: UserKey, consumer: str) -> int:
        return self.rt.cursors.get(key.account_domain, key.user_id, consumer)

    def active_consumers(self) -> frozenset[str]:
        names: set[str] = set()
        for m in self.rt.models:
            names.add(m.memory_type)
            names.update(m.followups.keys())
        return frozenset(names)

    def open_threads(self, key: UserKey, day: date, consumes=None) -> int:
        return open_on_day(self.rt.observations.open_of_user(key.account_domain, key.user_id), day, consumes)


def open_on_day(observations: Sequence, day: date, consumes=None) -> int:
    """这些还没闭合的素材线里，有几条还会给这一天产出段（只数这种记忆读的素材）。"""
    return sum(1 for o in observations if o.is_open_on(day) and (consumes is None or consumes(o.kind, o.subtype, o.owner_app_id)))
