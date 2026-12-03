"""社交图谱仓储的内存实现（单测、本地联调；只能单副本）。语义和 MySQL 实现一致，两者跑同一套仓储用例。"""

from __future__ import annotations

import copy
import threading
from dataclasses import replace

from kristal.domain.graph.bindings import SpeakerBinding
from kristal.domain.graph.persons import AttributionRecord, PersonRecord, RelationRecord, SampleRecord
from kristal.domain.graph.repositories import InterpretationRecord, PersonRepo, ProfileSnapshot, SegmentPerson


def _copy(x):
    return replace(x)


class MemoryPersonRepo(PersonRepo):
    def __init__(self):
        self.persons: dict[str, PersonRecord] = {}
        self.samples: dict[str, SampleRecord] = {}
        self.relations: dict[str, RelationRecord] = {}
        self.attributions: dict[str, AttributionRecord] = {}   # where_key → 行
        self.segment_persons: dict[tuple[str, str], tuple[str, str, int, bool]] = {}  # (段, 人) → (d, u, 开始, 已替代)
        self.snapshots: dict[tuple[str, str], ProfileSnapshot] = {}
        self.interpretations_: dict[tuple[str, str], InterpretationRecord] = {}   # (人, 日期) → 解读
        self.bindings: dict[str, SpeakerBinding] = {}
        self.lock = threading.RLock()

    def _mine(self, x, d: str, u: str) -> bool:
        return (x.account_domain, x.user_id) == (d, u)

    # ---------- 人物 ----------
    def get_many(self, d, u, person_ids):
        with self.lock:
            return {pid: _copy(p) for pid in dict.fromkeys(person_ids)
                    if (p := self.persons.get(pid)) is not None and self._mine(p, d, u)}

    def me(self, d, u):
        with self.lock:
            hit = next((p for p in self.persons.values() if self._mine(p, d, u) and p.person_type == "user"), None)
            return _copy(hit) if hit else None

    def insert(self, p):
        with self.lock:
            if p.person_id in self.persons or (p.person_type == "user" and self.me(p.account_domain, p.user_id)):
                return False
            self.persons[p.person_id] = _copy(p)
            return True

    def save(self, p):
        with self.lock:
            cur = self.persons.get(p.person_id)
            if cur is None or not self._mine(cur, p.account_domain, p.user_id):
                return
            # 画像、合并、出现时间不经 save 改（各有专门的方法）
            self.persons[p.person_id] = replace(p, profile=cur.profile, profile_version=cur.profile_version,
                                                profile_since=cur.profile_since, merged_into=cur.merged_into,
                                                last_seen_ms=cur.last_seen_ms)

    def list(self, d, u, include_hidden=False):
        with self.lock:
            return [_copy(p) for p in self.persons.values() if self._mine(p, d, u) and (include_hidden or p.visible)]

    def merged_into(self, d, u, targets):
        want = set(targets)
        out: dict[str, list[str]] = {t: [] for t in want}
        with self.lock:
            for p in self.persons.values():
                if self._mine(p, d, u) and p.merged_into in want:
                    out[p.merged_into].append(p.person_id)
        return out

    def redirect(self, d, u, src, dst):
        with self.lock:
            a, b = self.persons.get(src), self.persons.get(dst)
            if a is None or b is None or not self._mine(a, d, u) or not self._mine(b, d, u):
                return False
            if a.merged_into or b.merged_into == src:  # 已经被合并走 / 对方正指向自己（两个方向同时合并）
                return False
            for p in self.persons.values():
                if self._mine(p, d, u) and (p.person_id == src or p.merged_into == src):
                    p.merged_into = dst
            return True

    def revive(self, d, u, person_id):
        with self.lock:
            p = self.persons.get(person_id)
            if p is not None and self._mine(p, d, u):
                p.merged_into = None

    def update_profile(self, d, u, person_id, profile, expected_version, since=None, clear_since=False):
        with self.lock:
            p = self.persons.get(person_id)
            if p is None or not self._mine(p, d, u) or p.profile_version != expected_version:
                return False
            p.profile, p.profile_version = dict(profile), p.profile_version + 1
            if clear_since:
                p.profile_since = None
            if since:
                p.profile_since = min(filter(None, [p.profile_since, since]))
            return True

    def mark_profile_since(self, d, u, person_ids, day):
        with self.lock:
            for pid in person_ids:
                p = self.persons.get(pid)
                if p is not None and self._mine(p, d, u):
                    p.profile_since = min(filter(None, [p.profile_since, day]))

    def touch_seen(self, d, u, person_ids, at_ms):
        with self.lock:
            for pid in person_ids:
                p = self.persons.get(pid)
                if p is not None and self._mine(p, d, u):
                    p.last_seen_ms = max(p.last_seen_ms or 0, at_ms)

    # ---------- 样本 ----------
    def add_samples(self, samples):
        with self.lock:
            for s in samples:
                self.samples[s.sample_id] = _copy(s)

    def samples_of(self, d, u, person_ids):
        want = set(person_ids)
        with self.lock:
            return sorted((_copy(s) for s in self.samples.values() if self._mine(s, d, u) and s.person_id in want),
                          key=lambda s: (s.created_at, s.sample_id))

    def get_sample(self, d, u, sample_id):
        with self.lock:
            s = self.samples.get(sample_id)
            return _copy(s) if s is not None and self._mine(s, d, u) else None

    def update_samples(self, d, u, samples):
        with self.lock:
            for s in samples:
                cur = self.samples.get(s.sample_id)
                if cur is not None and self._mine(cur, d, u):
                    cur.person_id, cur.kind, cur.ref = s.person_id, s.kind, s.ref
                    cur.media, cur.duration_ms = s.media, s.duration_ms

    def delete_samples(self, d, u, sample_ids):
        with self.lock:
            for sid in sample_ids:
                s = self.samples.get(sid)
                if s is not None and self._mine(s, d, u):
                    del self.samples[sid]

    # ---------- 关系 ----------
    def relations_of(self, d, u, person_ids=None, include_deleted=False):
        want = set(person_ids) if person_ids is not None else None
        with self.lock:
            return sorted((_copy(r) for r in self.relations.values() if self._mine(r, d, u)
                           and (include_deleted or not r.deleted)
                           and (want is None or r.from_person_id in want or r.to_person_id in want)),
                          key=lambda r: (r.created_at, r.relation_id))

    def get_relation(self, d, u, relation_id):
        with self.lock:
            r = self.relations.get(relation_id)
            return _copy(r) if r is not None and self._mine(r, d, u) else None

    def put_relation(self, r):
        with self.lock:
            hit = next((x for x in self.relations.values() if x.pair_key == r.pair_key), None)
            if hit is not None:
                hit.source, hit.confidence, hit.deleted = r.source, r.confidence, r.deleted
                hit.description = r.description if r.description is not None else hit.description
                return _copy(hit)
            self.relations[r.relation_id] = _copy(r)
            return _copy(r)

    def save_relation(self, r):
        with self.lock:
            cur = self.relations.get(r.relation_id)
            if cur is not None and self._mine(cur, r.account_domain, r.user_id):
                self.relations[r.relation_id] = _copy(r)

    def delete_relations(self, d, u, relation_ids):
        with self.lock:
            for rid in relation_ids:
                r = self.relations.get(rid)
                if r is not None and self._mine(r, d, u):
                    del self.relations[rid]

    # ---------- 归属 ----------
    def _attrs(self, d, u, pred):
        with self.lock:
            return sorted((_copy(a) for a in self.attributions.values() if self._mine(a, d, u) and pred(a)),
                          key=lambda a: (a.item_id, a.role, str(a.locator)))

    def attributions_of_items(self, d, u, item_ids):
        want = set(item_ids)
        return self._attrs(d, u, lambda a: a.item_id in want)

    def attributions_of_persons(self, d, u, person_ids):
        want = set(person_ids)
        return self._attrs(d, u, lambda a: a.person_id in want)

    def attributions_of_clusters(self, d, u, cluster_ids):
        want = set(cluster_ids)
        return self._attrs(d, u, lambda a: a.cluster_id in want)

    def upsert_attributions(self, rows):
        with self.lock:
            for a in rows:
                cur = self.attributions.get(a.where_key)
                if cur is None:
                    self.attributions[a.where_key] = _copy(a)
                    continue
                if cur.source != "user":  # 用户订正过的：人物、来源都不改
                    cur.person_id, cur.source, cur.confidence = a.person_id, a.source, a.confidence
                cur.cluster_id, cur.item_version, cur.locator, cur.updated_at = (a.cluster_id, a.item_version,
                                                                                 a.locator, a.updated_at)

    def assign_attributions(self, d, u, rows, person_id):
        with self.lock:
            for a in rows:
                cur = self.attributions.get(a.where_key)
                if cur is None:
                    cur = self.attributions[a.where_key] = _copy(a)
                if self._mine(cur, d, u):
                    cur.person_id, cur.source, cur.confidence = person_id, "user", None
                    cur.updated_at = a.updated_at or cur.updated_at

    def delete_attributions(self, d, u, attribution_ids):
        want = set(attribution_ids)
        with self.lock:
            for k in [k for k, a in self.attributions.items() if a.attribution_id in want and self._mine(a, d, u)]:
                del self.attributions[k]

    def delete_attributions_of_items(self, d, u, item_ids):
        want = set(item_ids)
        with self.lock:
            for k in [k for k, a in self.attributions.items() if a.item_id in want and self._mine(a, d, u)]:
                del self.attributions[k]

    def appearance_counts(self, d, u, person_ids):
        want = set(person_ids)
        items: dict[str, set[str]] = {p: set() for p in want}
        with self.lock:
            for a in self.attributions.values():
                if self._mine(a, d, u) and a.person_id in want:
                    items[a.person_id].add(a.item_id)
        return {p: len(v) for p, v in items.items()}

    # ---------- 段的人物索引 ----------
    def index_segments(self, d, u, rows):
        with self.lock:
            for r in rows:  # 传进来的都是活着的段：已有的行（如复活的段）一并恢复成未替代
                self.segment_persons[(r.segment_id, r.person_id)] = (d, u, r.start_ms, False)

    def supersede_segments(self, d, u, segment_ids):
        want = set(segment_ids)
        with self.lock:
            for k, (dd, uu, start, _) in list(self.segment_persons.items()):
                if k[0] in want and (dd, uu) == (d, u):
                    self.segment_persons[k] = (dd, uu, start, True)

    def segments_of_persons(self, d, u, person_ids, lo_ms=None, hi_ms=None):
        want = set(person_ids)
        with self.lock:
            return sorted((SegmentPerson(sid, pid, start) for (sid, pid), (dd, uu, start, gone)
                           in self.segment_persons.items() if (dd, uu) == (d, u) and pid in want and not gone
                           and (lo_ms is None or start >= lo_ms) and (hi_ms is None or start < hi_ms)),
                          key=lambda x: (x.start_ms, x.segment_id, x.person_id))

    # ---------- 画像快照 ----------
    def put_snapshot(self, s):
        with self.lock:
            self.snapshots[(s.person_id, s.as_of)] = _copy(s)

    def snapshots_at(self, d, u, person_ids, as_of):
        out: dict[str, ProfileSnapshot] = {}
        want = set(person_ids)
        with self.lock:
            for (pid, day), s in self.snapshots.items():
                if pid in want and day <= as_of and self._mine(s, d, u) and (pid not in out or day > out[pid].as_of):
                    out[pid] = _copy(s)
        return out

    def snapshots_of(self, d, u, person_id, lo=None, hi=None):
        with self.lock:
            return sorted((_copy(s) for (pid, day), s in self.snapshots.items() if pid == person_id
                           and self._mine(s, d, u) and (lo is None or day >= lo) and (hi is None or day <= hi)),
                          key=lambda s: s.as_of)

    def snapshots_page(self, d, u, person_ids, lo, hi, after, limit):
        want = set(person_ids) if person_ids is not None else None
        with self.lock:
            rows = sorted((_copy(s) for (pid, day), s in self.snapshots.items() if self._mine(s, d, u)
                           and (want is None or pid in want) and (lo is None or day >= lo) and (hi is None or day <= hi)
                           and (after is None or (pid, day) > tuple(after))), key=lambda s: (s.person_id, s.as_of))
        return rows[:limit]

    def delete_snapshots(self, d, u, person_id, days=None):
        want = set(days) if days is not None else None
        with self.lock:
            for k in [k for k, s in self.snapshots.items() if k[0] == person_id and self._mine(s, d, u)
                      and (want is None or k[1] in want)]:
                del self.snapshots[k]

    # ---------- 画像的第二层：解读 ----------
    def put_interpretation(self, r):
        with self.lock:
            old = self.interpretations_.get((r.person_id, r.as_of))
            new = copy.deepcopy(r)
            if old is not None and self._mine(old, r.account_domain, r.user_id):
                new.created_at = old.created_at
            self.interpretations_[(r.person_id, r.as_of)] = new

    def latest_interpretation(self, d, u, person_id, as_of=None):
        with self.lock:
            rows = [r for (pid, day), r in self.interpretations_.items()
                    if pid == person_id and self._mine(r, d, u) and (as_of is None or day <= as_of)]
            return copy.deepcopy(max(rows, key=lambda r: r.as_of)) if rows else None

    def interpretations(self, d, u, person_ids, lo=None, hi=None):
        want = set(person_ids)
        with self.lock:
            return sorted((copy.deepcopy(r) for (pid, day), r in self.interpretations_.items()
                           if pid in want and self._mine(r, d, u) and (lo is None or day >= lo) and (hi is None or day <= hi)),
                          key=lambda r: (r.person_id, r.as_of))

    def latest_interpretation_items(self, d, u, person_id, keys):
        out = {}
        with self.lock:
            rows = sorted((r for (pid, _), r in self.interpretations_.items() if pid == person_id and self._mine(r, d, u)),
                          key=lambda r: r.as_of, reverse=True)
            for k in keys:
                r = next((r for r in rows if isinstance(r.interpretation.get(k), dict) and r.interpretation[k].get("value")), None)
                if r is not None:
                    out[k] = copy.deepcopy(r)
        return out

    def delete_interpretations(self, d, u, person_id):
        with self.lock:
            for k in [k for k, r in self.interpretations_.items() if k[0] == person_id and self._mine(r, d, u)]:
                del self.interpretations_[k]

    # ---------- 说话人标签 → 人物 ----------
    def bindings_of_thread(self, d, u, app, thread):
        with self.lock:
            return {b.cluster: replace(b) for b in self.bindings.values()
                    if self._mine(b, d, u) and (b.owner_app_id, b.thread_id) == (app, thread)}

    def put_bindings(self, rows):
        with self.lock:
            for b in rows:
                self.bindings[b.binding_key] = replace(b)

    # ---------- 注销 ----------
    def delete_user(self, d, u, remove_sample=None):
        with self.lock:
            gone = [copy.deepcopy(s) for s in self.samples.values() if self._mine(s, d, u)]
        if remove_sample is not None:
            for s in gone:
                remove_sample(s)
        with self.lock:
            for coll in (self.persons, self.samples, self.relations, self.attributions, self.snapshots,
                         self.interpretations_, self.bindings):
                for k in [k for k, v in coll.items() if self._mine(v, d, u)]:
                    del coll[k]
            for k in [k for k, v in self.segment_persons.items() if v[:2] == (d, u)]:
                del self.segment_persons[k]
            return gone



class MemoryIdentificationRepo:
    """身份比对单的内存实现（单测、本地）。不做过期。"""

    def __init__(self):
        self._d: dict[str, dict] = {}
        self._scenes: dict[tuple[str, str, str], dict[str, dict]] = {}
        self._lock = threading.Lock()

    def scene_get(self, d, u, thread_id):
        with self._lock:
            return {k: dict(v) for k, v in self._scenes.get((d, u, thread_id), {}).items()}

    def scene_put(self, d, u, thread_id, entries, ttl_seconds):
        with self._lock:
            self._scenes.setdefault((d, u, thread_id), {}).update({k: dict(v) for k, v in entries.items()})

    def save(self, x, ttl_seconds: int) -> None:
        with self._lock:
            self._d[x.identification_id] = x.to_dict()

    def get(self, d, u, identification_id):
        from kristal.domain.graph.identify import Identification
        with self._lock:
            raw = self._d.get(identification_id)
        if raw is None:
            return None
        x = Identification.from_dict(raw)
        return x if (x.account_domain, x.user_id) == (d, u) else None

    def delete_user(self, d, u) -> None:
        with self._lock:
            for key in [x for x in self._scenes if x[:2] == (d, u)]:
                del self._scenes[key]
        with self._lock:
            for k in [k for k, v in self._d.items() if (v["account_domain"], v["user_id"]) == (d, u)]:
                del self._d[k]
