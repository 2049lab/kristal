"""社交图谱记忆仓储的内存实现（单测、本地免基建运行）。和 MySQL/SQLite 实现共用同一套契约。"""

from __future__ import annotations

import copy
import threading
from typing import Sequence

from kristal.domain.memory.types.social_graph.clues import SocialClue, SocialGraphState, merge_clue_pair


class MemorySocialGraphRepo:
    def __init__(self):
        self.lock = threading.RLock()
        self._clues: dict[tuple[str, str], SocialClue] = {}
        self._state: dict[tuple[str, str], SocialGraphState] = {}

    @staticmethod
    def _mine(x: SocialClue, d: str, u: str) -> bool:
        return (x.account_domain, x.user_id) == (d, u)

    def clues_of(self, d: str, u: str, person_ids: Sequence[str]) -> list[SocialClue]:
        ids = set(person_ids)
        with self.lock:
            return sorted((copy.deepcopy(c) for c in self._clues.values()
                           if self._mine(c, d, u) and c.person_id in ids),
                          key=lambda c: (c.start_ms, c.segment_id))

    def clues_of_segments(self, d: str, u: str, segment_ids: Sequence[str]) -> list[SocialClue]:
        ids = set(segment_ids)
        with self.lock:
            return [copy.deepcopy(c) for c in self._clues.values() if self._mine(c, d, u) and c.segment_id in ids]

    def clues_of_user(self, d: str, u: str) -> list[SocialClue]:
        with self.lock:
            return sorted((copy.deepcopy(c) for c in self._clues.values() if self._mine(c, d, u)),
                          key=lambda c: (c.start_ms, c.segment_id, c.person_id))

    def state(self, d: str, u: str) -> SocialGraphState:
        with self.lock:
            return self._state.get((d, u), SocialGraphState())

    def count_clues_since(self, d: str, u: str, since_ms: int) -> int:
        with self.lock:
            return sum(1 for c in self._clues.values() if self._mine(c, d, u) and c.created_ms > since_ms)

    def apply_extract(self, d: str, u: str, removed_segments: Sequence[str], upserts: Sequence[SocialClue],
                      extracted_rev: int, now_ms: int) -> None:
        gone = set(removed_segments)
        with self.lock:
            for k in [k for k, c in self._clues.items() if self._mine(c, d, u) and c.segment_id in gone]:
                del self._clues[k]
            for c in upserts:
                self._clues[(c.segment_id, c.person_id)] = copy.deepcopy(c)
            prev = self._state.get((d, u), SocialGraphState())
            self._state[(d, u)] = SocialGraphState(
                extracted_rev=max(prev.extracted_rev, extracted_rev),
                tidied_ms=prev.tidied_ms,
                tidy_batch=prev.tidy_batch,
                updated_ms=now_ms,
            )

    def mark_tidied(self, d: str, u: str, batch_id: str, now_ms: int) -> None:
        with self.lock:
            prev = self._state.get((d, u), SocialGraphState())
            self._state[(d, u)] = SocialGraphState(
                extracted_rev=prev.extracted_rev, tidied_ms=now_ms, tidy_batch=batch_id, updated_ms=now_ms)

    def merge_person(self, d: str, u: str, source_person_id: str, target_person_id: str) -> list[str]:
        if source_person_id == target_person_id:
            return []
        moved: list[str] = []
        with self.lock:
            src_clues = [c for c in self._clues.values() if self._mine(c, d, u) and c.person_id == source_person_id]
            for c in src_clues:
                del self._clues[(c.segment_id, source_person_id)]
                dst_key = (c.segment_id, target_person_id)
                existing = self._clues.get(dst_key)
                if existing is not None:
                    self._clues[dst_key] = merge_clue_pair(existing, c, target_person_id)
                else:
                    moved_clue = copy.deepcopy(c)
                    moved_clue.person_id = target_person_id
                    moved_clue.from_person_id = moved_clue.from_person_id or source_person_id
                    self._clues[dst_key] = moved_clue
                moved.append(c.segment_id)
        return moved

    def delete_person(self, d: str, u: str, person_id: str) -> int:
        with self.lock:
            keys = [k for k, c in self._clues.items() if self._mine(c, d, u) and c.person_id == person_id]
            for k in keys:
                del self._clues[k]
            return len(keys)

    def delete_user(self, d: str, u: str) -> int:
        with self.lock:
            keys = [k for k, c in self._clues.items() if self._mine(c, d, u)]
            for k in keys:
                del self._clues[k]
            self._state.pop((d, u), None)
            return len(keys)
