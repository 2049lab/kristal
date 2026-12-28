"""生产链路仓储和任务端口的内存实现：Observation、Segment、revision 日志、游标、配料表、记忆、脏标记，
以及去重、锁、计数。语义和 MySQL / Redis 实现一致（条件更新、幂等提交），单测靠它覆盖重复执行、并发和晚到。"""

from __future__ import annotations

import copy
import secrets
import threading
import time
from dataclasses import replace
from datetime import date, datetime
from typing import Sequence

from kristal.domain import timeutil
from kristal.domain.access.labels import Label
from kristal.domain.memory.lens import SegmentAttention
from kristal.domain.memory.model import MemoryRecord
from kristal.domain.memory.repositories import SourceItem
from kristal.domain.models import Stage, StageStatus
from kristal.domain.observation.model import Observation, Segment, SegmentChange
from kristal.domain.observation.repositories import CommitBatch

from .capture import MemoryItemRepo


class MemoryObservationRepo:
    def __init__(self) -> None:
        self._o: dict[str, Observation] = {}
        self.lock = threading.RLock()

    def upsert(self, obs: Observation) -> Observation:
        with self.lock:
            cur = self._o.setdefault(obs.observation_id, copy.deepcopy(obs))
            return copy.deepcopy(cur)

    def open_of_user(self, domain: str, user: str) -> list[Observation]:
        with self.lock:
            return [copy.deepcopy(o) for o in self._o.values()
                    if o.account_domain == domain and o.user_id == user and o.pending]

    def ids_of_threads(self, domain: str, user: str, thread_ids: Sequence[str],
                       owner_app_ids: Sequence[str] = ()) -> list[str]:
        tset = set(thread_ids)
        oset = set(owner_app_ids)
        with self.lock:
            return [o.observation_id for o in self._o.values()
                    if (o.account_domain, o.user_id) == (domain, user) and o.thread_id in tset
                    and (not oset or o.owner_app_id in oset)]

    def get(self, domain: str, user: str, observation_id: str) -> Observation | None:
        with self.lock:
            o = self._o.get(observation_id)
            return copy.deepcopy(o) if o and (o.account_domain, o.user_id) == (domain, user) else None

    def _put(self, obs: Observation) -> None:
        self._o[obs.observation_id] = copy.deepcopy(obs)

    def delete_user(self, domain: str, user: str) -> None:
        with self.lock:
            for k in [k for k, o in self._o.items() if (o.account_domain, o.user_id) == (domain, user)]:
                del self._o[k]


class MemorySegmentRepo:
    def __init__(self, observations: MemoryObservationRepo, items: MemoryItemRepo):
        self.obs, self.items = observations, items
        self._s: dict[str, Segment] = {}
        self._log: dict[tuple[str, str], list[SegmentChange]] = {}
        self._rev: dict[tuple[str, str], int] = {}
        self.lock = threading.RLock()

    def _mine(self, domain: str, user: str):
        return [s for s in self._s.values() if (s.account_domain, s.user_id) == (domain, user)]

    def commit(self, batch: CommitBatch) -> list[SegmentChange]:
        o = batch.observation
        key = (o.account_domain, o.user_id)
        with self.lock, self.obs.lock, self.items._lock:
            changes: list[SegmentChange] = []
            keys = {s.segment_key: s for s in self._mine(*key)}
            for s in batch.new_segments:
                old = keys.get(s.segment_key)
                if old is not None and not old.superseded:
                    continue  # 同样的段已经提交过：幂等
                if old is not None:  # 身份回到一个已经作废的段（如说话人改了又改回、密级变严又变宽）：复活它
                    old.superseded = False
                    rev = self._rev[key] = self._rev.get(key, 0) + 1
                    changes.append(SegmentChange(rev, old.segment_id, SegmentChange.ADD, old.start_at, old.utc_offset,
                                                 old.kind, old.subtype, old.owner_app_id, old.label_id))
                    continue
                rev = self._rev[key] = self._rev.get(key, 0) + 1
                seg = copy.deepcopy(s)
                seg.revision = rev
                self._s[seg.segment_id] = seg
                keys[seg.segment_key] = seg
                changes.append(SegmentChange(rev, seg.segment_id, SegmentChange.ADD, seg.start_at, seg.utc_offset,
                                             seg.kind, seg.subtype, seg.owner_app_id, seg.label_id))
            for s in batch.superseded:
                cur = self._s.get(s.segment_id)
                if cur is None or cur.superseded:
                    continue
                cur.superseded = True
                rev = self._rev[key] = self._rev.get(key, 0) + 1
                changes.append(SegmentChange(rev, cur.segment_id, SegmentChange.REMOVE, cur.start_at, cur.utc_offset,
                                             cur.kind, cur.subtype, cur.owner_app_id, cur.label_id))
            self._log.setdefault(key, []).extend(changes)
            stored = self.obs._o.get(o.observation_id)
            o.version = (stored.version if stored else 0) + 1
            self.obs._put(o)
            for p in batch.items:
                it = self.items._items.get(p.item_id)
                if it is None:
                    continue
                # 进度只推进到 T2 收进来的版本：期间又被覆盖、删除的保持 pending（同 MySQL 实现）
                stale = max(it.received_version, p.received_version) < it.version
                it.received_version = max(it.received_version, p.received_version)
                it.processing[Stage.SEGMENTING] = StageStatus.PENDING if stale else p.segmenting
                it.observation_id = p.observation_id
            for t in batch.tombstones:  # 版本条件：T2 期间又被重新写入的不删
                cur = self.items._items.get(t.item_id)
                if cur is not None and cur.deleted and cur.version == t.version:
                    del self.items._items[t.item_id]
                    self.items._derived_blobs.pop(t.item_id, None)
            return changes

    def get_many(self, domain: str, user: str, segment_ids: Sequence[str], light: bool = False) -> list[Segment]:
        with self.lock:
            return [copy.deepcopy(self._s[i]) for i in dict.fromkeys(segment_ids)
                    if i in self._s and (self._s[i].account_domain, self._s[i].user_id) == (domain, user)]

    def of_observation(self, domain: str, user: str, observation_id: str, lo: datetime, hi: datetime) -> list[Segment]:
        with self.lock:
            return sorted((copy.deepcopy(s) for s in self._mine(domain, user) if s.observation_id == observation_id
                           and not s.superseded and s.start_at <= hi and s.end_at >= lo),
                          key=lambda s: (s.start_at, s.seq, s.segment_id))

    def using_items(self, domain: str, user: str, item_ids: Sequence[str]) -> list[Segment]:
        ids = set(item_ids)
        with self.lock:
            return [copy.deepcopy(s) for s in self._mine(domain, user) if not s.superseded and ids & set(s.item_ids)]

    def between(self, domain: str, user: str, lo: datetime, hi: datetime) -> list[Segment]:
        with self.lock:
            return sorted((copy.deepcopy(s) for s in self._mine(domain, user)
                           if not s.superseded and lo <= s.start_at < hi),
                          key=lambda s: (s.start_at, s.seq, s.segment_id))

    def query_user(self, domain: str, user: str, *, label_ids: Sequence[str] = (), kinds: Sequence[str] = (),
                   owner_app_ids: Sequence[str] = (), observation_ids: Sequence[str] = (),
                   segment_ids: Sequence[str] = (), lo: datetime | None = None, hi: datetime | None = None,
                   light: bool = True) -> list[Segment]:
        lset = set(label_ids)
        kset = {str(k) for k in kinds}
        aset = set(owner_app_ids)
        oset = set(observation_ids)
        sset = set(segment_ids)
        with self.lock:
            out = []
            for s in self._mine(domain, user):
                if s.superseded:
                    continue
                if lset and s.label_id not in lset:
                    continue
                if kset and str(s.kind) not in kset:
                    continue
                if aset and s.owner_app_id not in aset:
                    continue
                if oset and s.observation_id not in oset:
                    continue
                if sset and s.segment_id not in sset:
                    continue
                if lo is not None and s.end_at < lo:
                    continue
                if hi is not None and s.start_at >= hi:
                    continue
                out.append(copy.deepcopy(s))
            return out

    def on_day(self, domain: str, user: str, day: date, light: bool = False) -> list[Segment]:
        with self.lock:
            rows = sorted(
                (copy.deepcopy(s) for s in self._mine(domain, user) if not s.superseded and s.local_day == day),
                key=lambda s: (s.start_at, s.seq, s.segment_id),
            )
            if light:
                return [replace(s, entries=[], text="", unit_refs=[]) for s in rows]
            return rows

    def before(self, domain: str, user: str, before: datetime, limit: int) -> list[Segment]:
        with self.lock:
            segs = sorted((s for s in self._mine(domain, user) if not s.superseded and s.start_at < before),
                          key=lambda s: (s.start_at, s.seq, s.segment_id))
            return [copy.deepcopy(s) for s in segs[-limit:]]

    def latest_offset(self, domain: str, user: str, before: datetime) -> str | None:
        with self.lock:
            segs = [s for s in self._mine(domain, user) if not s.superseded and s.start_at < before]
            return max(segs, key=lambda s: (s.start_at, s.seq, s.segment_id)).utc_offset if segs else None

    def log_after(self, domain: str, user: str, revision: int, limit: int) -> list[SegmentChange]:
        with self.lock:
            return [c for c in self._log.get((domain, user), []) if c.revision > revision][:limit]

    def latest_revision(self, domain: str, user: str) -> int:
        with self.lock:
            return self._rev.get((domain, user), 0)

    def count_using_item(self, domain: str, user: str, item_id: str) -> int:
        return len(self.using_items(domain, user, [item_id]))

    def relabel(self, domain: str, user: str, labels: dict[str, tuple[str, Label]]) -> list[SegmentChange]:
        key, changes = (domain, user), []
        with self.lock:
            for sid, (lid, lab) in labels.items():
                s = self._s.get(sid)
                if s is None or (s.account_domain, s.user_id) != key or s.label_id == lid:
                    continue
                old = s.label_id
                s.label_id, s.label = lid, lab
                if s.superseded:
                    continue
                for op, label_id in ((SegmentChange.REMOVE, old), (SegmentChange.ADD, lid)):
                    rev = self._rev[key] = self._rev.get(key, 0) + 1
                    changes.append(SegmentChange(rev, sid, op, s.start_at, s.utc_offset, s.kind, s.subtype,
                                                 s.owner_app_id, label_id))
                s.revision = changes[-1].revision
            self._log.setdefault(key, []).extend(changes)
        return changes

    def delete_user(self, domain: str, user: str) -> None:
        with self.lock:
            for k in [k for k, s in self._s.items() if (s.account_domain, s.user_id) == (domain, user)]:
                del self._s[k]
            self._log.pop((domain, user), None)
            self._rev.pop((domain, user), None)


class MemoryLabelRepo:
    def __init__(self) -> None:
        self._l: dict[tuple[str, str], dict[str, Label]] = {}
        self._lock = threading.Lock()

    def ensure(self, domain: str, user: str, labels: Sequence[Label]) -> dict[str, Label]:
        with self._lock:
            mine = self._l.setdefault((domain, user), {})
            out = {}
            for lab in labels:
                lid = lab.label_id(domain, user)
                mine.setdefault(lid, lab)
                out[lid] = lab
            return out

    def all_of(self, domain: str, user: str) -> dict[str, Label]:
        with self._lock:
            return dict(self._l.get((domain, user), {}))

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            self._l.pop((domain, user), None)


class MemoryCursorRepo:
    def __init__(self) -> None:
        self._c: dict[tuple[str, str, str], int] = {}
        self._lock = threading.Lock()

    def get(self, domain: str, user: str, consumer: str) -> int:
        with self._lock:
            return self._c.get((domain, user, consumer), 0)

    def advance(self, domain: str, user: str, consumer: str, old: int, new: int) -> bool:
        with self._lock:
            k = (domain, user, consumer)
            if self._c.get(k, 0) != old or new < old:
                return False
            self._c[k] = new
            return True

    def lagging(self, latest: dict[tuple[str, str], int], consumer: str) -> list[tuple[str, str]]:
        with self._lock:
            return [k for k, rev in latest.items() if self._c.get((k[0], k[1], consumer), 0) < rev]

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for k in [k for k in self._c if k[:2] == (domain, user)]:
                del self._c[k]


class MemorySegmentAttentionRepo:
    def __init__(self) -> None:
        self._a: dict[tuple[str, str, str, str], SegmentAttention] = {}
        self._lock = threading.Lock()

    def put_many(self, rows: Sequence[SegmentAttention]) -> None:
        with self._lock:
            for r in rows:
                self._a[(r.account_domain, r.user_id, r.memory_type, r.segment_id)] = copy.deepcopy(r)

    def get_for_type(self, domain: str, user: str, memory_type: str,
                     segment_ids: Sequence[str]) -> dict[str, SegmentAttention]:
        wanted = list(dict.fromkeys(segment_ids))
        with self._lock:
            return {
                sid: copy.deepcopy(r)
                for sid in wanted
                if (r := self._a.get((domain, user, memory_type, sid))) is not None
            }

    def get_for_segments(self, domain: str, user: str,
                         segment_ids: Sequence[str]) -> dict[tuple[str, str], SegmentAttention]:
        sset = set(segment_ids)
        with self._lock:
            return {
                (mt, sid): copy.deepcopy(r)
                for (d, u, mt, sid), r in self._a.items()
                if (d, u) == (domain, user) and sid in sset
            }

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for k in [k for k in self._a if k[:2] == (domain, user)]:
                del self._a[k]


class MemoryDirtyRepo:
    def __init__(self) -> None:
        self._d: dict[tuple[str, str, str, str], tuple[int, float]] = {}
        self._lock = threading.Lock()

    def mark(self, domain: str, user: str, memory_type: str, units: dict[str, int]) -> None:
        with self._lock:
            for unit, rev in units.items():
                k = (domain, user, memory_type, unit)
                old, t = self._d.get(k, (0, 0.0))
                self._d[k] = (max(old, rev), max(time.time(), t + 0.001))  # 戳严格变大（同一毫秒内也区分得开）

    def get(self, domain: str, user: str, memory_type: str, unit: str) -> int | None:
        with self._lock:
            v = self._d.get((domain, user, memory_type, unit))
            return v[0] if v else None

    def get_many(self, domain: str, user: str, memory_type: str, units: Sequence[str]) -> dict[str, int]:
        with self._lock:
            return {u: self._d[(domain, user, memory_type, u)][0] for u in units
                    if (domain, user, memory_type, u) in self._d}

    def stamped(self, domain: str, user: str, memory_type: str, unit: str) -> tuple[int, int] | None:
        with self._lock:
            v = self._d.get((domain, user, memory_type, unit))
            return (v[0], int(round(v[1] * 1000))) if v else None

    def clear(self, domain: str, user: str, memory_type: str, unit: str, revision: int,
              stamp: int | None = None) -> bool:
        with self._lock:
            k = (domain, user, memory_type, unit)
            if k in self._d and self._d[k][0] == revision and (stamp is None or int(round(self._d[k][1] * 1000)) == stamp):
                del self._d[k]
                return True
            return False

    def of_user(self, domain: str, user: str, memory_type: str | None = None) -> dict[str, int]:
        with self._lock:
            return {
                u: rev
                for (d, usr, mt, u), (rev, _) in self._d.items()
                if d == domain and usr == user and (memory_type is None or mt == memory_type)
            }

    def stale(self, before: float) -> list[tuple[str, str, str, str]]:
        with self._lock:
            return [k for k, (_, t) in self._d.items() if t < before]

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for k in [k for k in self._d if k[:2] == (domain, user)]:
                del self._d[k]


def _version_row(m: MemoryRecord, version: int, reason: str) -> dict:
    return {"memory_id": m.memory_id, "version": version, "account_domain": m.account_domain, "user_id": m.user_id,
            "memory_type": m.memory_type, "unit": m.unit, "reason": reason, "built_revision": m.built_revision,
            "content_template": m.content_template, "data": copy.deepcopy(m.data), "created_at": timeutil.iso(timeutil.now())}


class MemoryMemoryRepo:
    def __init__(self, segments: MemorySegmentRepo, items: MemoryItemRepo):
        self.segments, self.items = segments, items
        self._m: dict[str, MemoryRecord] = {}
        self._h: dict[str, list[dict]] = {}  # 版本历史：memory_id → 每一版
        self._lock = threading.RLock()

    def _mine(self, domain: str, user: str):
        return [m for m in self._m.values() if (m.account_domain, m.user_id) == (domain, user)]

    def get(self, domain: str, user: str, memory_type: str, unit: str) -> MemoryRecord | None:
        with self._lock:
            hit = next((m for m in self._mine(domain, user) if (m.memory_type, m.unit) == (memory_type, unit)), None)
            return copy.deepcopy(hit) if hit else None

    def get_many(self, domain: str, user: str, memory_ids: Sequence[str]) -> list[MemoryRecord]:
        with self._lock:
            return [copy.deepcopy(self._m[i]) for i in dict.fromkeys(memory_ids)
                    if i in self._m and (self._m[i].account_domain, self._m[i].user_id) == (domain, user)]

    def of_units(self, domain: str, user: str, memory_type: str, units: Sequence[str]) -> list[MemoryRecord]:
        u = set(units)
        with self._lock:
            return [copy.deepcopy(m) for m in self._mine(domain, user) if m.memory_type == memory_type and m.unit in u]

    def save(self, record: MemoryRecord, reason: str | None = None) -> bool:
        with self._lock:
            cur = self._m.get(record.memory_id)
            if cur is not None and cur.built_revision > record.built_revision:
                return False
            self._m[record.memory_id] = copy.deepcopy(record)
            if reason:
                self._h.setdefault(record.memory_id, []).append(_version_row(record, record.version, reason))
            return True

    def delete(self, domain: str, user: str, memory_type: str, unit: str, built_revision: int) -> bool:
        with self._lock:
            cur = next((m for m in self._mine(domain, user) if (m.memory_type, m.unit) == (memory_type, unit)), None)
            if cur is None or cur.built_revision > built_revision:
                return False
            del self._m[cur.memory_id]
            gone = replace(cur, content_template="", data={}, built_revision=built_revision)
            self._h.setdefault(cur.memory_id, []).append(_version_row(gone, cur.version + 1, "deleted"))
            return True

    def history(self, domain: str, user: str, memory_id: str) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(h) for h in self._h.get(memory_id, []) if (h["account_domain"], h["user_id"]) == (domain, user)]

    def by_time(self, domain: str, user: str, memory_type: str, label_ids: Sequence[str], lo, hi,
                levels: Sequence[str], limit: int, exclude: Sequence[str], order: str = "desc",
                after: tuple[int, str] | None = None) -> list[MemoryRecord]:
        labels, ex, fs, desc = set(label_ids), set(exclude), set(levels), order == "desc"
        with self._lock:
            hits = [m for m in self._mine(domain, user) if m.memory_type == memory_type and m.label_id in labels
                    and m.memory_id not in ex and (not fs or m.level in fs)
                    and (lo is None or m.end_at >= lo) and (hi is None or m.start_at < hi)
                    and (after is None or (m.time_key < after if desc else m.time_key > after))]
            hits.sort(key=lambda m: m.time_key, reverse=desc)
            return [copy.deepcopy(m) for m in hits[:limit]]

    def source_items(self, domain: str, user: str, memory_ids: Sequence[str]) -> list[SourceItem]:
        out = []
        for m in self.get_many(domain, user, memory_ids):
            segs = [s for s in self.segments.get_many(domain, user, [s for s, _ in m.sources]) if not s.superseded]
            ids = list(dict.fromkeys(i for s in segs for i in s.item_ids))
            for it in self.items.get_many(domain, user, ids).values():
                out.append(SourceItem(m.memory_id, it.item_id, it.owner_app_id, str(it.kind), it.subtype,
                                      str(it.visibility), it.occurred_at))
        return out

    def using_segments(self, domain: str, user: str, segment_ids: Sequence[str]) -> list[MemoryRecord]:
        ids = set(segment_ids)
        with self._lock:
            return [copy.deepcopy(m) for m in self._mine(domain, user) if ids & {s for s, _ in m.sources}]

    def relabel(self, domain: str, user: str, labels: dict[str, tuple[str, Label]]) -> None:
        with self._lock:
            for mid, (lid, lab) in labels.items():
                m = self._m.get(mid)
                if m is not None and (m.account_domain, m.user_id) == (domain, user):
                    m.label_id, m.label = lid, lab

    def delete_user(self, domain: str, user: str) -> None:
        with self._lock:
            for mid in [m for m, h in self._h.items() if h and (h[0]["account_domain"], h[0]["user_id"]) == (domain, user)]:
                del self._h[mid]
        with self._lock:
            for k in [k for k, m in self._m.items() if (m.account_domain, m.user_id) == (domain, user)]:
                del self._m[k]


class MemoryDedup:
    def __init__(self) -> None:
        self._k: dict[str, float] = {}
        self._holders: dict[str, str] = {}
        self._lock = threading.Lock()

    def claim(self, key: str, ttl_seconds: int, holder: str = "") -> bool:
        now = time.time()
        with self._lock:
            if self._k.get(key, 0) > now:
                return False
            self._k[key] = now + ttl_seconds
            self._holders[key] = holder
            return True

    def holder(self, key: str) -> str | None:
        with self._lock:
            return (self._holders.get(key) or None) if self._k.get(key, 0) > time.time() else None

    def release(self, key: str) -> None:
        with self._lock:
            self._k.pop(key, None)
            self._holders.pop(key, None)

    def done(self, key: str) -> bool:
        with self._lock:
            return self._k.get("done:" + key, 0) > time.time()

    def mark_done(self, key: str, ttl_seconds: int) -> None:
        with self._lock:
            self._k["done:" + key] = time.time() + ttl_seconds


class _MemLock:
    def __init__(self, locker: "MemoryLocker", key: str, token: str, ttl: int):
        self.locker, self.key, self.token, self.ttl = locker, key, token, ttl

    def renew(self) -> bool:
        with self.locker._lock:
            cur = self.locker._held.get(self.key)
            if cur is None or cur[0] != self.token:
                return False
            self.locker._held[self.key] = (self.token, time.time() + self.ttl)
            return True

    def release(self) -> None:
        with self.locker._lock:
            if self.locker._held.get(self.key, ("",))[0] == self.token:
                del self.locker._held[self.key]


class MemoryLocker:
    def __init__(self) -> None:
        self._held: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def acquire(self, key: str, ttl_seconds: int) -> _MemLock | None:
        now = time.time()
        with self._lock:
            cur = self._held.get(key)
            if cur is not None and cur[1] > now:
                return None
            token = secrets.token_hex(8)
            self._held[key] = (token, now + ttl_seconds)
            return _MemLock(self, key, token, ttl_seconds)


class MemoryCounter:
    def __init__(self) -> None:
        self._c: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def incr(self, key: str, ttl_seconds: int, amount: int = 1) -> int:
        now = time.time()
        with self._lock:
            n, exp = self._c.get(key, (0, 0.0))
            n = n + amount if exp > now else amount
            self._c[key] = (n, now + ttl_seconds)
            return n

    def reset(self, key: str) -> None:
        with self._lock:
            self._c.pop(key, None)
