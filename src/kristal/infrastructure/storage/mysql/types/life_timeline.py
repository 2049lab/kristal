"""人生事件的 MySQL 仓储（mysql/schema.sql「人生事件」；internals/life-events.md）。

写入只有归事件和整理，两者持同一把用户锁串行（application/memory/types/life_timeline/assign.py）；apply 在一个事务里写完一批。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Sequence

from kristal.domain.memory.types.life_timeline.events import (EventEntry, EventLink, LifeChapterLink, LifeEvent,
                                                                 LooseTopic, TidyChanges)
from kristal.domain.models import (EventCategory, EventLinkKind, EventNature, EventOutcome, EventStatus, LinkStatus,
                                      LooseReason)
from kristal.infrastructure.clients.mysql import MySQL

from ..common import chunks, deadlock_retry, dumps, loads, placeholders

_E_COLS = ("event_id, account_domain, user_id, title, nature, category, status, outcome, status_log, first_ms, last_ms, "
           "days, attention, merged_into, deleted, origin, version, created_ms, updated_ms")
_X_COLS = ("segment_id, event_id, account_domain, user_id, local_day, start_ms, fact, mode, weight, milestone, span, "
           "topics, label_id, from_event_id, created_ms")
_L_COLS = ("link_key, account_domain, user_id, from_event_id, to_event_id, kind, reason, evidence, origin, since_day, "
           "created_ms, status, until_day, history, updated_ms")
_P_COLS = "segment_id, topic_idx, account_domain, user_id, local_day, what, whose, reason, consumed, created_ms"


_C_COLS = "memory_id, event_id, account_domain, user_id, unit, role, start_ms"


def _chapter(r: dict[str, Any]) -> LifeChapterLink:
    return LifeChapterLink(r["memory_id"], r["event_id"], r["account_domain"], r["user_id"], r["unit"], r["role"],
                           int(r["start_ms"]))


def _rank(role: str) -> int:
    return {"main": 0, "side": 1, "mention": 2}.get(role, 3)


def _n(cols: str) -> int:
    return len(cols.split(","))


def _event(r: dict[str, Any]) -> LifeEvent:
    return LifeEvent(r["event_id"], r["account_domain"], r["user_id"], r["title"], EventNature(r["nature"]),
                     EventCategory(r["category"]), EventStatus(r["status"]),
                     EventOutcome(r["outcome"]) if r["outcome"] else None, loads(r["status_log"], []) or [],
                     r["first_ms"], r["last_ms"], int(r["days"]), float(r["attention"]), r["merged_into"],
                     bool(r["deleted"]), r["origin"], int(r["version"]), int(r["created_ms"]), int(r["updated_ms"]))


def _entry(r: dict[str, Any]) -> EventEntry:
    return EventEntry(r["segment_id"], r["event_id"], r["account_domain"], r["user_id"], r["local_day"],
                      int(r["start_ms"]), r["fact"] or "", r["mode"], float(r["weight"]), bool(r["milestone"]),
                      float(r["span"]), loads(r["topics"], []) or [], r["label_id"], r["from_event_id"],
                      int(r["created_ms"]))


def _link(r: dict[str, Any]) -> EventLink:
    return EventLink(r["link_key"], r["account_domain"], r["user_id"], r["from_event_id"], r["to_event_id"],
                     EventLinkKind(r["kind"]), r["reason"] or "", loads(r["evidence"], []) or [], r["origin"],
                     r["since_day"], int(r["created_ms"]), LinkStatus(r["status"] or "active"), r["until_day"],
                     loads(r["history"], []) or [], int(r["updated_ms"] or 0))


def _loose(r: dict[str, Any]) -> LooseTopic:
    return LooseTopic(r["segment_id"], int(r["topic_idx"]), r["account_domain"], r["user_id"], r["local_day"],
                      r["what"] or "", r["whose"], LooseReason(r["reason"]), bool(r["consumed"]), int(r["created_ms"]))


def _event_row(e: LifeEvent) -> tuple:
    return (e.event_id, e.account_domain, e.user_id, e.title[:191], str(e.nature), str(e.category), str(e.status),
            str(e.outcome) if e.outcome else None, dumps(e.status_log), e.first_ms, e.last_ms, e.days,
            round(e.attention, 3), e.merged_into, int(e.deleted), e.origin[:64], e.version, e.created_ms, e.updated_ms)


def _entry_row(x: EventEntry) -> tuple:
    return (x.segment_id, x.event_id, x.account_domain, x.user_id, x.local_day.isoformat(), x.start_ms, x.fact,
            str(x.mode), round(x.weight, 3), int(x.milestone), round(x.span, 2), dumps(x.topics), x.label_id,
            x.from_event_id, x.created_ms)


def _link_row(x: EventLink) -> tuple:
    return (x.link_key, x.account_domain, x.user_id, x.from_event_id, x.to_event_id, str(x.kind), x.reason,
            dumps(x.evidence), x.origin[:64], x.since_day.isoformat(), x.created_ms, str(x.status),
            x.until_day.isoformat() if x.until_day else None, dumps(x.history), x.updated_ms)


def _loose_row(x: LooseTopic) -> tuple:
    return (x.segment_id, x.topic_idx, x.account_domain, x.user_id, x.local_day.isoformat(), x.what, x.whose[:8],
            str(x.reason), int(x.consumed), x.created_ms)


def _upsert(cols: str, keys: Sequence[str]) -> str:
    return ", ".join(f"{c}=VALUES({c})" for c in (x.strip() for x in cols.split(",")) if c not in keys)


class MySQLLifeEventRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.te, self.tx = db.table("life_events"), db.table("life_event_entries")
        self.tl, self.tp = db.table("life_event_links"), db.table("life_event_loose")
        self.tc, self.ts = db.table("life_event_chapters"), db.table("life_event_state")

    # ---------------- 读 ----------------
    def get_many(self, d: str, u: str, event_ids: Sequence[str]) -> dict[str, LifeEvent]:
        out: dict[str, LifeEvent] = {}
        for part in chunks(list(dict.fromkeys(event_ids))):
            for r in self.db.fetch_all(f"SELECT {_E_COLS} FROM {self.te} WHERE event_id IN ({placeholders(len(part))}) "
                                       f"AND account_domain=%s AND user_id=%s", (*part, d, u)):
                out[r["event_id"]] = _event(r)
        return out

    def candidates(self, d: str, u: str, since_ms: int, limit: int) -> list[LifeEvent]:
        return [_event(r) for r in self.db.fetch_all(
            f"SELECT {_E_COLS} FROM {self.te} WHERE account_domain=%s AND user_id=%s AND last_ms >= %s "
            f"AND merged_into IS NULL ORDER BY last_ms DESC, event_id DESC LIMIT %s", (d, u, since_ms, limit))]

    def list(self, d: str, u: str, natures: Sequence[str], categories: Sequence[str], lo_ms: int | None,
             hi_ms: int | None, order: str, after: tuple[int, str] | None, limit: int) -> list[LifeEvent]:
        where, params = ["account_domain=%s", "user_id=%s", "deleted=0", "merged_into IS NULL", "last_ms IS NOT NULL"], [d, u]
        if natures:
            where.append(f"nature IN ({placeholders(len(natures))})")
            params += list(natures)
        if categories:
            where.append(f"category IN ({placeholders(len(categories))})")
            params += list(categories)
        if lo_ms is not None:
            where.append("last_ms >= %s")
            params.append(lo_ms)
        if hi_ms is not None:
            where.append("first_ms < %s")
            params.append(hi_ms)
        col, desc = ("last_ms", True) if order == "last_desc" else ("first_ms", False)
        if after is not None:
            where.append(f"({col}, event_id) {'<' if desc else '>'} (%s, %s)")
            params += [after[0], after[1]]
        direction = "DESC" if desc else "ASC"
        return [_event(r) for r in self.db.fetch_all(
            f"SELECT {_E_COLS} FROM {self.te} WHERE {' AND '.join(where)} ORDER BY {col} {direction}, event_id {direction} "
            f"LIMIT %s", (*params, limit))]

    def entries_of(self, d: str, u: str, event_ids: Sequence[str]) -> list[EventEntry]:
        out: list[EventEntry] = []
        for part in chunks(list(dict.fromkeys(event_ids))):
            out += [_entry(r) for r in self.db.fetch_all(
                f"SELECT {_X_COLS} FROM {self.tx} WHERE event_id IN ({placeholders(len(part))}) AND account_domain=%s "
                f"AND user_id=%s", (*part, d, u))]
        return sorted(out, key=lambda x: (x.start_ms, x.segment_id))

    def entries_of_segments(self, d: str, u: str, segment_ids: Sequence[str]) -> list[EventEntry]:
        out: list[EventEntry] = []
        for part in chunks(list(dict.fromkeys(segment_ids))):
            out += [_entry(r) for r in self.db.fetch_all(
                f"SELECT {_X_COLS} FROM {self.tx} WHERE segment_id IN ({placeholders(len(part))}) AND account_domain=%s "
                f"AND user_id=%s", (*part, d, u))]
        return out

    def entries_on_day(self, d: str, u: str, day: date) -> list[EventEntry]:
        return sorted((_entry(r) for r in self.db.fetch_all(
            f"SELECT {_X_COLS} FROM {self.tx} WHERE account_domain=%s AND user_id=%s AND local_day=%s",
            (d, u, day.isoformat()))), key=lambda x: (x.start_ms, x.segment_id))

    def processed(self, d: str, u: str, segment_ids: Sequence[str]) -> set[str]:
        out: set[str] = set()
        for part in chunks(list(dict.fromkeys(segment_ids))):
            ph = placeholders(len(part))
            for t in (self.tx, self.tp):
                out |= {r["segment_id"] for r in self.db.fetch_all(
                    f"SELECT DISTINCT segment_id FROM {t} WHERE segment_id IN ({ph}) AND account_domain=%s AND user_id=%s",
                    (*part, d, u))}
        return out

    def links_of(self, d: str, u: str, event_ids: Sequence[str]) -> list[EventLink]:
        out: dict[str, EventLink] = {}
        for part in chunks(list(dict.fromkeys(event_ids))):
            ph = placeholders(len(part))
            for col in ("from_event_id", "to_event_id"):
                for r in self.db.fetch_all(f"SELECT {_L_COLS} FROM {self.tl} WHERE {col} IN ({ph}) AND account_domain=%s "
                                           f"AND user_id=%s", (*part, d, u)):
                    out[r["link_key"]] = _link(r)
        return sorted(out.values(), key=lambda x: (x.since_day, x.link_key))

    def links_by_origin(self, d: str, u: str, origins: Sequence[str]) -> list[EventLink]:
        out: list[EventLink] = []
        for part in chunks(list(dict.fromkeys(origins))):
            out += [_link(r) for r in self.db.fetch_all(
                f"SELECT {_L_COLS} FROM {self.tl} WHERE origin IN ({placeholders(len(part))}) AND account_domain=%s "
                f"AND user_id=%s", (*part, d, u))]
        return out

    def loose(self, d: str, u: str, consumed: bool | None = None, limit: int = 200,
              reasons: Sequence[str] | None = None, newest: bool = False) -> list[LooseTopic]:
        cond, params = ("" if consumed is None else f" AND consumed={int(consumed)}"), [d, u]
        if reasons:
            cond, params = cond + f" AND reason IN ({placeholders(len(reasons))})", params + [str(x) for x in reasons]
        return [_loose(r) for r in self.db.fetch_all(
            f"SELECT {_P_COLS} FROM {self.tp} WHERE account_domain=%s AND user_id=%s{cond} "
            f"ORDER BY created_ms{' DESC' if newest else ''} LIMIT %s", (*params, limit))]

    # ---------------- 写 ----------------
    @deadlock_retry
    def apply(self, d: str, u: str, removed_segments: Sequence[str], result: Any, events: Sequence[LifeEvent]) -> None:
        with self.db.transaction() as tx:
            for part in chunks(list(dict.fromkeys(removed_segments))):
                ph = placeholders(len(part))
                tx.execute(f"DELETE FROM {self.tx} WHERE segment_id IN ({ph}) AND account_domain=%s AND user_id=%s",
                           (*part, d, u))
                tx.execute(f"DELETE FROM {self.tp} WHERE segment_id IN ({ph}) AND account_domain=%s AND user_id=%s",
                           (*part, d, u))
            for e in events:
                tx.execute(f"INSERT INTO {self.te} ({_E_COLS}) VALUES ({placeholders(_n(_E_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_E_COLS, ('event_id', 'account_domain', 'user_id', 'created_ms'))}",
                           _event_row(e))
            for x in result.entries if result is not None else ():
                tx.execute(f"INSERT INTO {self.tx} ({_X_COLS}) VALUES ({placeholders(_n(_X_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_X_COLS, ('segment_id', 'event_id', 'account_domain', 'user_id'))}",
                           _entry_row(x))
            for k in (result.links_delete if result is not None else ()):
                tx.execute(f"DELETE FROM {self.tl} WHERE link_key=%s AND account_domain=%s AND user_id=%s", (k, d, u))
            for x in result.links if result is not None else ():  # 整行写回：证据累加、状态、历史已经在内存里合好
                tx.execute(f"INSERT INTO {self.tl} ({_L_COLS}) VALUES ({placeholders(_n(_L_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_L_COLS, ('link_key', 'account_domain', 'user_id', 'created_ms'))}",
                           _link_row(x))
            for x in result.loose if result is not None else ():
                tx.execute(f"INSERT INTO {self.tp} ({_P_COLS}) VALUES ({placeholders(_n(_P_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_P_COLS, ('segment_id', 'topic_idx', 'account_domain', 'user_id'))}",
                           _loose_row(x))

    def save_events(self, d: str, u: str, events: Sequence[LifeEvent]) -> list[str]:
        ok = []
        for e in events:
            row = _event_row(e)
            sets = ", ".join(f"{c.strip()}=%s" for c in _E_COLS.split(",")[3:] if c.strip() not in ("version", "created_ms"))
            vals = [v for c, v in zip((c.strip() for c in _E_COLS.split(",")), row)
                    if c not in ("event_id", "account_domain", "user_id", "version", "created_ms")]
            if self.db.execute(f"UPDATE {self.te} SET {sets}, version=version+1 WHERE event_id=%s AND account_domain=%s "
                               f"AND user_id=%s AND version=%s", (*vals, e.event_id, d, u, e.version)):
                e.version += 1
                ok.append(e.event_id)
        return ok

    @deadlock_retry
    def apply_tidy(self, d: str, u: str, ch: TidyChanges) -> None:
        with self.db.transaction() as tx:
            for e in ch.events:
                tx.execute(f"INSERT INTO {self.te} ({_E_COLS}) VALUES ({placeholders(_n(_E_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_E_COLS, ('event_id', 'account_domain', 'user_id', 'created_ms'))}",
                           _event_row(e))
            for seg, eid in ch.entries_delete:
                tx.execute(f"DELETE FROM {self.tx} WHERE segment_id=%s AND event_id=%s AND account_domain=%s AND user_id=%s",
                           (seg, eid, d, u))
            for x in ch.entries_upsert:
                tx.execute(f"INSERT INTO {self.tx} ({_X_COLS}) VALUES ({placeholders(_n(_X_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_X_COLS, ('segment_id', 'event_id', 'account_domain', 'user_id'))}",
                           _entry_row(x))
            for k in ch.links_delete:
                tx.execute(f"DELETE FROM {self.tl} WHERE link_key=%s AND account_domain=%s AND user_id=%s", (k, d, u))
            for x in ch.links_upsert:
                tx.execute(f"INSERT INTO {self.tl} ({_L_COLS}) VALUES ({placeholders(_n(_L_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_L_COLS, ('link_key', 'account_domain', 'user_id', 'created_ms'))}",
                           _link_row(x))
            for seg, idx in ch.loose_delete:
                tx.execute(f"DELETE FROM {self.tp} WHERE segment_id=%s AND topic_idx=%s AND account_domain=%s AND user_id=%s",
                           (seg, idx, d, u))
            for x in ch.loose_upsert:
                tx.execute(f"INSERT INTO {self.tp} ({_P_COLS}) VALUES ({placeholders(_n(_P_COLS))}) "
                           f"ON DUPLICATE KEY UPDATE {_upsert(_P_COLS, ('segment_id', 'topic_idx', 'account_domain', 'user_id'))}",
                           _loose_row(x))
            for seg, idx in ch.loose_consumed:
                tx.execute(f"UPDATE {self.tp} SET consumed=1 WHERE segment_id=%s AND topic_idx=%s AND account_domain=%s "
                           f"AND user_id=%s", (seg, idx, d, u))
            for drop, keep in ch.chapters_move:
                # 同一章对两个事件都有关系时取分量大的：先删掉保留事件那边分量更小的，再把被合并的改过去
                for r in tx.fetch_all(f"SELECT memory_id, role FROM {self.tc} WHERE event_id=%s AND account_domain=%s "
                                      f"AND user_id=%s", (drop, d, u)):
                    cur = tx.fetch_one(f"SELECT role FROM {self.tc} WHERE memory_id=%s AND event_id=%s", (r["memory_id"], keep))
                    if cur is not None and _rank(cur["role"]) <= _rank(r["role"]):
                        tx.execute(f"DELETE FROM {self.tc} WHERE memory_id=%s AND event_id=%s", (r["memory_id"], drop))
                        continue
                    tx.execute(f"DELETE FROM {self.tc} WHERE memory_id=%s AND event_id=%s", (r["memory_id"], keep))
                    tx.execute(f"UPDATE {self.tc} SET event_id=%s WHERE memory_id=%s AND event_id=%s",
                               (keep, r["memory_id"], drop))
            for eid in ch.chapters_delete:
                tx.execute(f"DELETE FROM {self.tc} WHERE event_id=%s AND account_domain=%s AND user_id=%s", (eid, d, u))

    def tidy_state(self, d: str, u: str) -> tuple[int, str | None]:
        r = self.db.fetch_one(f"SELECT tidied_ms, tidy_batch FROM {self.ts} WHERE account_domain=%s AND user_id=%s", (d, u))
        return (int(r["tidied_ms"]), r["tidy_batch"]) if r else (0, None)

    def set_tidy_state(self, d: str, u: str, tidied_ms: int, batch: str) -> None:
        self.db.execute(f"INSERT INTO {self.ts} (account_domain, user_id, tidied_ms, tidy_batch, updated_ms) VALUES "
                        f"(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE tidied_ms=VALUES(tidied_ms), tidy_batch=VALUES(tidy_batch), "
                        f"updated_ms=VALUES(updated_ms)", (d, u, tidied_ms, batch, tidied_ms))

    def count_since(self, d: str, u: str, since_ms: int) -> tuple[int, int]:
        e = self.db.fetch_one(f"SELECT COUNT(*) n FROM {self.te} WHERE account_domain=%s AND user_id=%s AND created_ms > %s",
                              (d, u, since_ms))["n"]
        x = self.db.fetch_one(f"SELECT COUNT(*) n FROM {self.tp} WHERE account_domain=%s AND user_id=%s AND created_ms > %s",
                              (d, u, since_ms))["n"]
        return int(e), int(x)

    def chapters_of_events(self, d: str, u: str, event_ids: Sequence[str]) -> list[LifeChapterLink]:
        out: list[LifeChapterLink] = []
        for part in chunks(list(dict.fromkeys(event_ids))):
            out += [_chapter(r) for r in self.db.fetch_all(
                f"SELECT {_C_COLS} FROM {self.tc} WHERE event_id IN ({placeholders(len(part))}) AND account_domain=%s "
                f"AND user_id=%s", (*part, d, u))]
        return sorted(out, key=lambda c: (c.start_ms, c.memory_id))

    def chapters_of_memories(self, d: str, u: str, memory_ids: Sequence[str]) -> list[LifeChapterLink]:
        out: list[LifeChapterLink] = []
        for part in chunks(list(dict.fromkeys(memory_ids))):
            out += [_chapter(r) for r in self.db.fetch_all(
                f"SELECT {_C_COLS} FROM {self.tc} WHERE memory_id IN ({placeholders(len(part))}) AND account_domain=%s "
                f"AND user_id=%s", (*part, d, u))]
        return out

    @deadlock_retry
    def replace_chapter(self, d: str, u: str, memory_id: str, links: Sequence[LifeChapterLink]) -> None:
        with self.db.transaction() as tx:
            tx.execute(f"DELETE FROM {self.tc} WHERE memory_id=%s AND account_domain=%s AND user_id=%s", (memory_id, d, u))
            for c in links:
                tx.execute(f"INSERT INTO {self.tc} ({_C_COLS}) VALUES ({placeholders(_n(_C_COLS))})",
                           (c.memory_id, c.event_id, c.account_domain, c.user_id, c.unit, c.role, c.start_ms))

    @deadlock_retry
    def delete_user(self, d: str, u: str) -> None:
        with self.db.transaction() as tx:
            for t in (self.tx, self.tl, self.tp, self.te):
                tx.execute(f"DELETE FROM {t} WHERE account_domain=%s AND user_id=%s", (d, u))
        self.db.execute(f"DELETE FROM {self.tc} WHERE account_domain=%s AND user_id=%s", (d, u))
        self.db.execute(f"DELETE FROM {self.ts} WHERE account_domain=%s AND user_id=%s", (d, u))

