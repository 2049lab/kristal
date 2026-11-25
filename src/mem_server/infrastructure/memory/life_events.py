"""人生事件仓储的内存实现（单测、本地联调；只能单副本）。和 MySQL 实现跑同一套契约用例（tests/test_life_events.py）。"""

from __future__ import annotations

import copy
import threading
from datetime import date
from typing import Any, Sequence

from mem_server.domain.memory.types.life_timeline_events import (EventEntry, EventLink, LifeChapterLink, LifeEvent,
                                                                 LooseTopic, TidyChanges)


class MemoryLifeEventRepo:
    def __init__(self):
        self.lock = threading.RLock()
        self._e: dict[str, LifeEvent] = {}
        self._x: dict[tuple[str, str], EventEntry] = {}
        self._l: dict[str, EventLink] = {}
        self._p: dict[tuple[str, int], LooseTopic] = {}
        self._c: dict[tuple[str, str], LifeChapterLink] = {}
        self._state: dict[tuple[str, str], tuple[int, str | None]] = {}

    @staticmethod
    def _mine(x, d: str, u: str) -> bool:
        return (x.account_domain, x.user_id) == (d, u)

    def get_many(self, d: str, u: str, event_ids: Sequence[str]) -> dict[str, LifeEvent]:
        with self.lock:
            return {i: copy.deepcopy(self._e[i]) for i in event_ids if i in self._e and self._mine(self._e[i], d, u)}

    def candidates(self, d: str, u: str, since_ms: int, limit: int) -> list[LifeEvent]:
        with self.lock:
            xs = [e for e in self._e.values() if self._mine(e, d, u) and e.merged_into is None
                  and e.last_ms is not None and e.last_ms >= since_ms]
            return [copy.deepcopy(e) for e in sorted(xs, key=lambda e: (e.last_ms, e.event_id), reverse=True)[:limit]]

    def list(self, d: str, u: str, natures: Sequence[str], categories: Sequence[str], lo_ms: int | None,
             hi_ms: int | None, order: str, after: tuple[int, str] | None, limit: int) -> list[LifeEvent]:
        desc = order == "last_desc"
        key = (lambda e: (e.last_ms, e.event_id)) if desc else (lambda e: (e.first_ms, e.event_id))
        with self.lock:
            xs = [e for e in self._e.values() if self._mine(e, d, u) and not e.deleted and e.merged_into is None
                  and e.last_ms is not None and (not natures or e.nature in natures)
                  and (not categories or e.category in categories) and (lo_ms is None or e.last_ms >= lo_ms)
                  and (hi_ms is None or e.first_ms < hi_ms)
                  and (after is None or (key(e) < after if desc else key(e) > after))]
            return [copy.deepcopy(e) for e in sorted(xs, key=key, reverse=desc)[:limit]]

    def entries_of(self, d: str, u: str, event_ids: Sequence[str]) -> list[EventEntry]:
        ids = set(event_ids)
        with self.lock:
            return sorted((copy.deepcopy(x) for x in self._x.values() if self._mine(x, d, u) and x.event_id in ids),
                          key=lambda x: (x.start_ms, x.segment_id))

    def entries_of_segments(self, d: str, u: str, segment_ids: Sequence[str]) -> list[EventEntry]:
        ids = set(segment_ids)
        with self.lock:
            return [copy.deepcopy(x) for x in self._x.values() if self._mine(x, d, u) and x.segment_id in ids]

    def entries_on_day(self, d: str, u: str, day: date) -> list[EventEntry]:
        with self.lock:
            return sorted((copy.deepcopy(x) for x in self._x.values() if self._mine(x, d, u) and x.local_day == day),
                          key=lambda x: (x.start_ms, x.segment_id))

    def processed(self, d: str, u: str, segment_ids: Sequence[str]) -> set[str]:
        ids = set(segment_ids)
        with self.lock:
            return {x.segment_id for x in [*self._x.values(), *self._p.values()] if self._mine(x, d, u)
                    and x.segment_id in ids}

    def links_of(self, d: str, u: str, event_ids: Sequence[str]) -> list[EventLink]:
        ids = set(event_ids)
        with self.lock:
            return sorted((copy.deepcopy(x) for x in self._l.values() if self._mine(x, d, u)
                           and (x.from_event_id in ids or x.to_event_id in ids)), key=lambda x: (x.since_day, x.link_key))

    def links_by_origin(self, d: str, u: str, origins: Sequence[str]) -> list[EventLink]:
        want = set(origins)
        with self.lock:
            return [copy.deepcopy(x) for x in self._l.values() if self._mine(x, d, u) and x.origin in want]

    def loose(self, d: str, u: str, consumed: bool | None = None, limit: int = 200,
              reasons: Sequence[str] | None = None, newest: bool = False) -> list[LooseTopic]:
        want = {str(x) for x in reasons} if reasons else None
        with self.lock:
            xs = [x for x in self._p.values() if self._mine(x, d, u) and (consumed is None or x.consumed == consumed)
                  and (want is None or str(x.reason) in want)]
            return [copy.deepcopy(x) for x in sorted(xs, key=lambda x: x.created_ms, reverse=newest)[:limit]]

    def apply(self, d: str, u: str, removed_segments: Sequence[str], result: Any, events: Sequence[LifeEvent]) -> None:
        gone = set(removed_segments)
        with self.lock:
            for k in [k for k, x in self._x.items() if self._mine(x, d, u) and x.segment_id in gone]:
                del self._x[k]
            for k in [k for k, x in self._p.items() if self._mine(x, d, u) and x.segment_id in gone]:
                del self._p[k]
            for e in events:
                self._e[e.event_id] = copy.deepcopy(e)
            if result is None:
                return
            for x in result.entries:
                self._x[(x.segment_id, x.event_id)] = copy.deepcopy(x)
            for k in result.links_delete:
                self._l.pop(k, None)
            for x in result.links:
                self._l[x.link_key] = copy.deepcopy(x)
            for x in result.loose:
                self._p[(x.segment_id, x.topic_idx)] = copy.deepcopy(x)

    def save_events(self, d: str, u: str, events: Sequence[LifeEvent]) -> list[str]:
        ok = []
        with self.lock:
            for e in events:
                cur = self._e.get(e.event_id)
                if cur is None or not self._mine(cur, d, u) or cur.version != e.version:
                    continue
                e.version += 1
                self._e[e.event_id] = copy.deepcopy(e)
                ok.append(e.event_id)
        return ok

    def apply_tidy(self, d: str, u: str, ch: TidyChanges) -> None:
        with self.lock:
            for e in ch.events:
                self._e[e.event_id] = copy.deepcopy(e)
            for k in ch.entries_delete:
                self._x.pop(k, None)
            for x in ch.entries_upsert:
                self._x[(x.segment_id, x.event_id)] = copy.deepcopy(x)
            for k in ch.links_delete:
                self._l.pop(k, None)
            for x in ch.links_upsert:
                self._l[x.link_key] = copy.deepcopy(x)
            for k in ch.loose_delete:
                self._p.pop(k, None)
            for x in ch.loose_upsert:
                self._p[(x.segment_id, x.topic_idx)] = copy.deepcopy(x)
            for k in ch.loose_consumed:
                if k in self._p:
                    self._p[k].consumed = True
            for drop, keep in ch.chapters_move:
                for k, c in [(k, c) for k, c in self._c.items() if self._mine(c, d, u) and c.event_id == drop]:
                    del self._c[k]
                    nk = (c.memory_id, keep)
                    if nk not in self._c or _rank(c.role) < _rank(self._c[nk].role):
                        self._c[nk] = LifeChapterLink(**{**c.__dict__, "event_id": keep})
            for eid in ch.chapters_delete:
                for k in [k for k, c in self._c.items() if self._mine(c, d, u) and c.event_id == eid]:
                    del self._c[k]

    def tidy_state(self, d: str, u: str) -> tuple[int, str | None]:
        with self.lock:
            return self._state.get((d, u), (0, None))

    def set_tidy_state(self, d: str, u: str, tidied_ms: int, batch: str) -> None:
        with self.lock:
            self._state[(d, u)] = (tidied_ms, batch)

    def count_since(self, d: str, u: str, since_ms: int) -> tuple[int, int]:
        with self.lock:
            return (sum(1 for e in self._e.values() if self._mine(e, d, u) and e.created_ms > since_ms),
                    sum(1 for x in self._p.values() if self._mine(x, d, u) and x.created_ms > since_ms))

    def chapters_of_events(self, d: str, u: str, event_ids: Sequence[str]) -> list[LifeChapterLink]:
        ids = set(event_ids)
        with self.lock:
            return sorted((copy.deepcopy(c) for c in self._c.values() if self._mine(c, d, u) and c.event_id in ids),
                          key=lambda c: (c.start_ms, c.memory_id))

    def chapters_of_memories(self, d: str, u: str, memory_ids: Sequence[str]) -> list[LifeChapterLink]:
        ids = set(memory_ids)
        with self.lock:
            return [copy.deepcopy(c) for c in self._c.values() if self._mine(c, d, u) and c.memory_id in ids]

    def replace_chapter(self, d: str, u: str, memory_id: str, links: Sequence[LifeChapterLink]) -> None:
        with self.lock:
            for k in [k for k, c in self._c.items() if self._mine(c, d, u) and c.memory_id == memory_id]:
                del self._c[k]
            for c in links:
                self._c[(c.memory_id, c.event_id)] = copy.deepcopy(c)

    def delete_user(self, d: str, u: str) -> None:
        with self.lock:
            self._state.pop((d, u), None)
            for store in (self._e, self._x, self._l, self._p, self._c):
                for k in [k for k, x in store.items() if self._mine(x, d, u)]:
                    del store[k]


def _rank(role: str) -> int:
    return {"main": 0, "side": 1, "mention": 2}.get(role, 3)
