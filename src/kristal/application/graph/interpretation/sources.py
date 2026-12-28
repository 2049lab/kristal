"""解读的取材（domain/graph/interpretation/base.Sources 的实现）：一次任务内懒加载、缓存，各项共享。

只给第一层的画像（当前一版、历史版本、信号）、记忆类型经 interpretation_material 供的高层材料、第二层自己的往期结果；
不读段、原文、日叙事全文。材料来自哪种记忆类型，这里不认识：挨个问注册了的记忆类型。
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import cached_property
from typing import Any, Sequence

from kristal.domain import timeutil
from kristal.domain.graph import profile as prof
from kristal.domain.graph.directory import ME
from kristal.domain.graph.interpretation.base import PieceState
from kristal.domain.graph.persons import PersonRecord
from kristal.domain.graph.repositories import InterpretationRecord, ProfileSnapshot
from kristal.domain.memory.base import InterpretationMaterial, ProfileSubject
from kristal.domain.memory.model import UserKey

HISTORY_DAYS = 120        # 往期结果往回看多久【初值】


class RepoSources:
    def __init__(self, people, rt, d: str, u: str, person: PersonRecord, snapshot: ProfileSnapshot):
        self.people, self.rt, self.d, self.u, self.person, self.snapshot = people, rt, d, u, person, snapshot
        self.as_of = date.fromisoformat(snapshot.as_of)
        self.is_user = person.person_type == "user"
        self._snaps: dict[str, ProfileSnapshot] = {snapshot.as_of: snapshot}
        self._materials: dict[str, list[InterpretationMaterial]] = {}
        self._history: list[InterpretationRecord] | None = None

    @property
    def repo(self):
        return self.people.repo

    def profile(self, keys: Sequence[str] | None = None) -> dict[str, Any]:
        return prof.values_of(self.snapshot.profile, keys)

    def _at(self, day: date) -> ProfileSnapshot | None:
        s = self.repo.snapshots_at(self.d, self.u, [self.person.person_id], day.isoformat()).get(self.person.person_id)
        if s is not None:
            self._snaps.setdefault(s.as_of, s)
        return s

    def versions(self, keys: Sequence[str], months: int) -> list[tuple[str, dict[str, Any]]]:
        """每月抽一版（每个点取不晚于它的最新一份，一次按主键取一行），再加 7 天前和当前这一版。"""
        points = [self.as_of - timedelta(days=30 * k) for k in range(months, 0, -1)] + [self.as_of - timedelta(days=7)]
        found = {s.as_of: s for s in (self._at(p) for p in points) if s is not None}
        found[self.snapshot.as_of] = self.snapshot
        return [(day, prof.values_of(found[day].profile, keys)) for day in sorted(found)]

    def recent(self, keys: Sequence[str], days: int) -> list[tuple[str, dict[str, Any]]]:
        rows = self.repo.snapshots_of(self.d, self.u, self.person.person_id, (self.as_of - timedelta(days=days)).isoformat(),
                                      self.as_of.isoformat())
        return [(s.as_of, prof.values_of(s.profile, keys)) for s in rows]

    def signs(self, kinds: Sequence[str] | None = None) -> list[dict[str, Any]]:
        want = set(kinds) if kinds else None
        return [s for s in prof.signs_of(self.snapshot.profile) if want is None or s.get("kind") in want]

    def material(self, kind: str) -> list[InterpretationMaterial]:
        if kind not in self._materials:
            out: list[InterpretationMaterial] = []
            if self.rt is not None:
                codes = set(self.people.with_merged(self.d, self.u, [self.person.person_id])[self.person.person_id])
                subject = ProfileSubject(self.person.person_id, frozenset(codes | ({ME} if self.is_user else set())),
                                         self.is_user)
                for model in self.rt.models:
                    m = model.interpretation_material(
                        UserKey(self.d, self.u), subject, kind, self.as_of, self.rt.reader_for(model)
                    )
                    if m is not None and m.text:
                        out.append(m)
            self._materials[kind] = out
        return self._materials[kind]

    @cached_property
    def offset(self) -> str:
        """用户现在在哪个时区：最近一段素材的时区（没接生产链路、还没有素材时 UTC）。"""
        return self.rt.user_offset(self.d, self.u) if self.rt is not None else timeutil.DEFAULT_OFFSET

    def rows(self) -> list[InterpretationRecord]:
        """往期的解读（as_of 之前 HISTORY_DAYS 天到 as_of），从近到远。"""
        if self._history is None:
            self._history = sorted(self.repo.interpretations(
                self.d, self.u, [self.person.person_id], (self.as_of - timedelta(days=HISTORY_DAYS)).isoformat(),
                self.as_of.isoformat()), key=lambda r: r.as_of, reverse=True)
        return self._history

    def history(self, key: str, n: int) -> list[PieceState]:
        out, seen = [], set()
        for r in self.rows():
            st = PieceState.load(r.interpretation.get(key))
            if st is None or not st.value or st.value in seen:
                continue
            seen.add(st.value)
            out.append(st)
            if len(out) >= n:
                break
        return out
