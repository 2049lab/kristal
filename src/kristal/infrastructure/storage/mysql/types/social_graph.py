"""社交图谱记忆的 MySQL / SQLite 仓储（mysql/schema.sql「社交图谱记忆」；internals/social-graph.md）。"""

from __future__ import annotations

from datetime import date
from typing import Any, Sequence

from kristal.domain.memory.types.social_graph.clues import SocialClue, SocialGraphState, merge_clue_pair
from kristal.domain.models import ClueMode
from kristal.domain.ports import NOOP_CIPHER, FieldCipher
from kristal.infrastructure.clients.mysql import MySQL

from ..common import chunks, deadlock_retry, dec_json, dec_text, enc_json, enc_text, placeholders

_C_COLS = ("segment_id, person_id, account_domain, user_id, local_day, start_ms, mode, summary, detail, weight, "
           "milestone, label_id, from_person_id, created_ms")


def _n(cols: str) -> int:
    return len(cols.split(","))


def _upsert(cols: str, keys: Sequence[str]) -> str:
    return ", ".join(f"{c}=VALUES({c})" for c in (x.strip() for x in cols.split(",")) if c not in keys)


def _clue(r: dict[str, Any], cipher: FieldCipher = NOOP_CIPHER) -> SocialClue:
    day = r["local_day"]
    local_day = day if isinstance(day, date) else date.fromisoformat(str(day)[:10])
    d, u = r["account_domain"], r["user_id"]
    return SocialClue(
        segment_id=r["segment_id"], person_id=r["person_id"], account_domain=d, user_id=u,
        local_day=local_day, start_ms=int(r["start_ms"]), mode=ClueMode(r["mode"]),
        summary=dec_text(cipher, d, u, "social_clues", r["summary"]) or "",
        detail=dec_json(cipher, d, u, "social_clues", r["detail"], {}) or {},
        weight=float(r["weight"]), milestone=bool(r["milestone"]),
        label_id=r["label_id"] or "", from_person_id=r["from_person_id"], created_ms=int(r["created_ms"]),
    )


def _clue_row(c: SocialClue, cipher: FieldCipher = NOOP_CIPHER) -> tuple:
    return (c.segment_id, c.person_id, c.account_domain, c.user_id, c.local_day.isoformat(), c.start_ms, str(c.mode),
            enc_text(cipher, c.account_domain, c.user_id, "social_clues", c.summary),
            enc_json(cipher, c.account_domain, c.user_id, "social_clues", c.detail),
            round(c.weight, 3), int(c.milestone), c.label_id, c.from_person_id, c.created_ms)


class MySQLSocialGraphRepo:
    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.tc = db.table("social_clues")
        self.ts = db.table("social_graph_state")

    def clues_of(self, d: str, u: str, person_ids: Sequence[str]) -> list[SocialClue]:
        out: list[SocialClue] = []
        for part in chunks(list(dict.fromkeys(person_ids))):
            out += [_clue(r, self.cipher) for r in self.db.fetch_all(
                f"SELECT {_C_COLS} FROM {self.tc} WHERE person_id IN ({placeholders(len(part))}) "
                f"AND account_domain=%s AND user_id=%s", (*part, d, u))]
        return sorted(out, key=lambda c: (c.start_ms, c.segment_id))

    def clues_of_segments(self, d: str, u: str, segment_ids: Sequence[str]) -> list[SocialClue]:
        out: list[SocialClue] = []
        for part in chunks(list(dict.fromkeys(segment_ids))):
            out += [_clue(r, self.cipher) for r in self.db.fetch_all(
                f"SELECT {_C_COLS} FROM {self.tc} WHERE segment_id IN ({placeholders(len(part))}) "
                f"AND account_domain=%s AND user_id=%s", (*part, d, u))]
        return out

    def clues_of_user(self, d: str, u: str) -> list[SocialClue]:
        rows = self.db.fetch_all(
            f"SELECT {_C_COLS} FROM {self.tc} WHERE account_domain=%s AND user_id=%s "
            f"ORDER BY start_ms ASC, segment_id ASC, person_id ASC", (d, u))
        return [_clue(r, self.cipher) for r in rows]

    def state(self, d: str, u: str) -> SocialGraphState:
        r = self.db.fetch_one(
            f"SELECT extracted_rev, tidied_ms, tidy_batch, updated_ms FROM {self.ts} "
            f"WHERE account_domain=%s AND user_id=%s", (d, u))
        if not r:
            return SocialGraphState()
        return SocialGraphState(int(r["extracted_rev"]), int(r["tidied_ms"]), r["tidy_batch"], int(r["updated_ms"]))

    def count_clues_since(self, d: str, u: str, since_ms: int) -> int:
        r = self.db.fetch_one(
            f"SELECT COUNT(*) AS n FROM {self.tc} WHERE account_domain=%s AND user_id=%s AND created_ms > %s",
            (d, u, since_ms))
        return int(r["n"]) if r else 0

    @deadlock_retry
    def apply_extract(self, d: str, u: str, removed_segments: Sequence[str], upserts: Sequence[SocialClue],
                      extracted_rev: int, now_ms: int) -> None:
        row_ph = f"({placeholders(_n(_C_COLS))})"
        deduped = {(c.segment_id, c.person_id, c.account_domain, c.user_id): c for c in upserts}
        prepared = [_clue_row(c, self.cipher) for c in deduped.values()]
        with self.db.transaction() as tx:
            for part in chunks(list(dict.fromkeys(removed_segments))):
                tx.execute(f"DELETE FROM {self.tc} WHERE segment_id IN ({placeholders(len(part))}) "
                           f"AND account_domain=%s AND user_id=%s", (*part, d, u))
            for part in chunks(prepared, 100):
                vals = ",".join([row_ph] * len(part))
                flat = [v for row in part for v in row]
                tx.execute(
                    f"INSERT INTO {self.tc} ({_C_COLS}) VALUES {vals} "
                    f"ON DUPLICATE KEY UPDATE {_upsert(_C_COLS, ('segment_id', 'person_id', 'account_domain', 'user_id'))}",
                    tuple(flat),
                )
            tx.execute(
                f"INSERT INTO {self.ts} (account_domain, user_id, extracted_rev, tidied_ms, tidy_batch, updated_ms) "
                f"VALUES (%s, %s, %s, 0, NULL, %s) "
                f"ON DUPLICATE KEY UPDATE extracted_rev=GREATEST(extracted_rev, VALUES(extracted_rev)), "
                f"updated_ms=VALUES(updated_ms)",
                (d, u, extracted_rev, now_ms),
            )

    def mark_tidied(self, d: str, u: str, batch_id: str, now_ms: int) -> None:
        self.db.execute(
            f"INSERT INTO {self.ts} (account_domain, user_id, extracted_rev, tidied_ms, tidy_batch, updated_ms) "
            f"VALUES (%s, %s, 0, %s, %s, %s) ON DUPLICATE KEY UPDATE tidied_ms=%s, tidy_batch=%s, updated_ms=%s",
            (d, u, now_ms, batch_id, now_ms, now_ms, batch_id, now_ms))

    @deadlock_retry
    def merge_person(self, d: str, u: str, source_person_id: str, target_person_id: str) -> list[str]:
        if source_person_id == target_person_id:
            return []
        src_clues = self.clues_of(d, u, [source_person_id])
        if not src_clues:
            return []
        dst_by_seg = {c.segment_id: c for c in self.clues_of(d, u, [target_person_id])}
        merged_rows: list[SocialClue] = []
        for c in src_clues:
            if c.segment_id in dst_by_seg:
                merged_rows.append(merge_clue_pair(dst_by_seg[c.segment_id], c, target_person_id))
            else:
                moved = SocialClue(
                    c.segment_id, target_person_id, c.account_domain, c.user_id, c.local_day, c.start_ms, c.mode,
                    c.summary, dict(c.detail), c.weight, c.milestone, c.label_id,
                    c.from_person_id or source_person_id, c.created_ms)
                merged_rows.append(moved)
        prepared = [_clue_row(m, self.cipher) for m in merged_rows]
        with self.db.transaction() as tx:
            tx.execute(f"DELETE FROM {self.tc} WHERE person_id=%s AND account_domain=%s AND user_id=%s",
                       (source_person_id, d, u))
            for row in prepared:
                tx.execute(f"INSERT INTO {self.tc} ({_C_COLS}) VALUES ({placeholders(_n(_C_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_C_COLS, ('segment_id', 'person_id', 'account_domain', 'user_id'))}",
                           row)
        return [c.segment_id for c in src_clues]

    def delete_person(self, d: str, u: str, person_id: str) -> int:
        return self.db.execute(f"DELETE FROM {self.tc} WHERE person_id=%s AND account_domain=%s AND user_id=%s",
                               (person_id, d, u))

    def delete_user(self, d: str, u: str) -> int:
        n = self.db.execute(f"DELETE FROM {self.tc} WHERE account_domain=%s AND user_id=%s", (d, u))
        self.db.execute(f"DELETE FROM {self.ts} WHERE account_domain=%s AND user_id=%s", (d, u))
        return n
