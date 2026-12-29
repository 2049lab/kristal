"""生产链路仓储的 MySQL 实现：Observation、Segment（+ 来源、revision 日志、用户 revision）、配料表、游标、
脏标记、记忆（+ 来源）。表结构见 mysql/schema.sql；并发正确性靠事务、行锁和条件更新（internals/pipeline.md §3.2）。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Sequence

from kristal.domain import timeutil
from kristal.domain.access.labels import Label, PermissionGroup
from kristal.domain.memory.lens import AttentionLevel, SegmentAttention
from kristal.domain.memory.model import MemoryRecord
from kristal.domain.memory.repositories import SourceItem
from kristal.domain.models import StageStatus
from kristal.domain.observation.model import Observation, ObservationState, Segment, SegmentChange, UnitRef
from kristal.domain.observation.repositories import CommitBatch
from kristal.domain.ports import NOOP_CIPHER, FieldCipher
from kristal.domain.sharding import shard_of
from kristal.infrastructure.clients.mysql import MySQL

from .capture import MySQLItemRepo
from .common import (chunks, deadlock_retry, dec_json, dec_text, dumps, enc_json, enc_text, from_ms, is_duplicate,
                     key_hash, loads, ms, now_ms, placeholders)


def _label(groups_json: str | None) -> Label:
    return Label.of(PermissionGroup.parse(k) for k in loads(groups_json, []))


class MySQLObservationRepo:
    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.t = db.table("observations")

    def open_of_user(self, domain: str, user: str) -> list[Observation]:
        return [self._obs(r) for r in self.db.fetch_all(
            f"SELECT * FROM {self.t} WHERE account_domain=%s AND user_id=%s AND pending IS NOT NULL "
            f"AND pending NOT IN ('', '[]')", (domain, user))]

    def ids_of_threads(self, domain: str, user: str, thread_ids: Sequence[str],
                       owner_app_ids: Sequence[str] = ()) -> list[str]:
        tids = list(dict.fromkeys(thread_ids))
        if not tids:
            return []
        sql = (f"SELECT observation_id FROM {self.t} WHERE account_domain=%s AND user_id=%s "
               f"AND thread_id IN ({placeholders(len(tids))})")
        params: list[Any] = [domain, user, *tids]
        owners = list(dict.fromkeys(owner_app_ids))
        if owners:
            sql += f" AND owner_app_id IN ({placeholders(len(owners))})"
            params.extend(owners)
        return [r["observation_id"] for r in self.db.fetch_all(sql, tuple(params))]

    def _obs(self, r: dict[str, Any]) -> Observation:
        d, u = r["account_domain"], r["user_id"]
        return Observation(r["observation_id"], d, u, r["owner_app_id"], r["kind"],
                           r["subtype"], r["thread_id"], r["profile"], from_ms(r["start_ms"]), from_ms(r["end_ms"]),
                           ObservationState.from_dict(dec_json(self.cipher, d, u, "observations", r["state"], {})),
                           [UnitRef.from_dict(x) for x in loads(r["pending"], [])], from_ms(r["last_arrival_ms"]),
                           int(r["version"]), tail_days=loads(r.get("tail_days"), None))

    def upsert(self, o: Observation) -> Observation:
        enc_state = enc_json(self.cipher, o.account_domain, o.user_id, "observations", o.state.to_dict())
        try:
            self.db.execute(
                f"INSERT INTO {self.t} (observation_id, account_domain, user_id, owner_app_id, kind, subtype, thread_id, "
                f"profile, state, pending, tail_days, version, shard, created_ms, updated_ms) "
                f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s,%s)",
                (o.observation_id, o.account_domain, o.user_id, o.owner_app_id, str(o.kind), o.subtype, o.thread_id,
                 o.profile, enc_state, "[]", "[]", shard_of(o.account_domain, o.user_id), now_ms(),
                 now_ms()))
        except Exception as e:  # noqa: BLE001  别的实例先建好了：用已有的
            if not is_duplicate(e):
                raise
        return self.get(o.account_domain, o.user_id, o.observation_id)

    def get(self, domain: str, user: str, observation_id: str) -> Observation | None:
        r = self.db.fetch_one(f"SELECT * FROM {self.t} WHERE observation_id=%s AND account_domain=%s AND user_id=%s",
                              (observation_id, domain, user))
        return self._obs(r) if r else None

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


_SEG_COLS = ("segment_id, segment_key, account_domain, user_id, observation_id, owner_app_id, kind, subtype, start_ms, "
             "end_ms, utc_offset, entries, text, data, title, summary, tags, sources, persons, unit_refs, "
             "label_id, visibility, revision, supersedes, superseded, created_at, local_day")
_N_SEG = len(_SEG_COLS.split(","))  # 插入的占位符个数跟着列走
# data 列存 {"seq", "points", "source_context"}：都很短，轻读也取
_SEG_HEAVY = {"entries", "text", "unit_refs"}


def _legacy_points(understanding: str | None, cipher: FieldCipher = NOOP_CIPHER,
                   domain: str = "", user: str = "") -> list[str]:
    """加 points 之前生成的段：当时的话题清单（understanding.topics）每条的 what 就是一条要点。"""
    raw = dec_json(cipher, domain, user, "segments", understanding, {})
    topics = raw.get("topics") if isinstance(raw, dict) else None
    return [str(t["what"]).strip() for t in (topics or []) if isinstance(t, dict) and str(t.get("what") or "").strip()]


class MySQLSegmentRepo:
    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.t, self.ts, self.tl = db.table("segments"), db.table("segment_sources"), db.table("segment_log")
        self.tr, self.to, self.ti = db.table("user_revisions"), db.table("observations"), db.table("items")
        self.tib = db.table("item_blobs")
        self.tlab = db.table("permission_labels")
        self._und: bool | None = None

    @property
    def has_understanding(self) -> bool:
        """segments 表有没有 understanding 列（只读旧段用，新段不写；没有这列的库跳过它）。"""
        if self._und is None:
            self._und = bool(self.db.fetch_all(f"SHOW COLUMNS FROM {self.t} LIKE 'understanding'"))
        return self._und

    def _select(self, where: str, light: bool = False) -> str:
        cols = ", ".join(f"NULL AS {c}" if light and c in _SEG_HEAVY else f"s.{c}"
                         for c in (x.strip() for x in _SEG_COLS.split(",")))
        if self.has_understanding:
            cols += ", s.understanding"
        return (f"SELECT {cols}, l.`groups` AS label_groups FROM {self.t} s LEFT JOIN {self.tlab} l ON "
                f"l.account_domain=s.account_domain AND l.user_id=s.user_id AND l.label_id=s.label_id WHERE {where}")

    def _seg(self, r: dict[str, Any]) -> Segment:
        d, u, c = r["account_domain"], r["user_id"], self.cipher
        raw_persons = dec_json(c, d, u, "segments", r["persons"], {})
        persons = raw_persons if isinstance(raw_persons, dict) else {}
        raw_meta = dec_json(c, d, u, "segments", r["data"], {})
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        raw_points = meta.get("points")
        points = ([s for x in raw_points if isinstance(x, str) and (s := x.strip())]
                  if isinstance(raw_points, list) else _legacy_points(r.get("understanding"), c, d, u))
        raw_ctx = meta.get("source_context")
        source_context = dict(raw_ctx) if isinstance(raw_ctx, dict) else {}
        raw_seq = meta.get("seq", 0)
        seq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
        return Segment(r["segment_id"], r["segment_key"], d, u, r["observation_id"],
                       r["owner_app_id"], r["kind"], r["subtype"], from_ms(r["start_ms"]), from_ms(r["end_ms"]),
                       r["utc_offset"], dec_json(c, d, u, "segments", r["entries"], []),
                       dec_text(c, d, u, "segments", r["text"]) or "",
                       dec_text(c, d, u, "segments", r["title"]) or "",
                       dec_text(c, d, u, "segments", r["summary"]) or "",
                       dec_json(c, d, u, "segments", r["tags"], []), loads(r["sources"], []),
                       persons.get("codes", []), r["label_id"], _label(r.get("label_groups")),
                       [UnitRef.from_dict(x) for x in loads(r["unit_refs"], [])], persons.get("hints", {}),
                       int(r["revision"]), loads(r["supersedes"], []), bool(r["superseded"]), r["created_at"],
                       points, source_context, seq)

    @deadlock_retry
    def commit(self, batch: CommitBatch) -> list[SegmentChange]:
        o = batch.observation
        d, u, c = o.account_domain, o.user_id, self.cipher
        changes: list[SegmentChange] = []
        # 进事务拿 FOR UPDATE 行锁前，预先完成用户密钥加载与全部正文列加密，避免锁内发生额外查询
        prepared_segs = [
            (
                s,
                enc_json(c, d, u, "segments", s.entries),
                enc_text(c, d, u, "segments", s.text),
                enc_json(c, d, u, "segments", {"seq": s.seq, "points": s.points, "source_context": s.source_context}),
                enc_text(c, d, u, "segments", s.title[:255]),
                enc_text(c, d, u, "segments", s.summary),
                enc_json(c, d, u, "segments", s.tags),
                enc_json(c, d, u, "segments", {"codes": s.persons, "hints": s.person_hints}),
            )
            for s in batch.new_segments
        ]
        enc_obs_state = enc_json(c, d, u, "observations", o.state.to_dict())
        # 建行放在事务外（单独提交）：INSERT IGNORE 撞到已有的行会留一把共享锁，放在事务里的话，同一个用户的两条素材线
        # 同时提交就各拿一把共享锁、又都等对方放手去升级成排他锁，必然死锁（实测 8 并发 240 次提交死锁 190 次）
        self.db.execute(f"INSERT IGNORE INTO {self.tr} (account_domain, user_id, revision, shard) VALUES (%s,%s,0,%s)",
                        (d, u, shard_of(d, u)))
        with self.db.transaction() as tx:
            # 行锁分配 revision：后一个提交者要等前一个提交完才拿到锁，所以提交顺序 = revision 顺序
            rev = int(tx.fetch_one(f"SELECT revision FROM {self.tr} WHERE account_domain=%s AND user_id=%s FOR UPDATE",
                                   (d, u))["revision"])
            for s, e_entries, e_text, e_data, e_title, e_summary, e_tags, e_persons in prepared_segs:
                n = tx.execute(
                    f"INSERT IGNORE INTO {self.t} ({_SEG_COLS}) VALUES ({placeholders(_N_SEG)})",
                    (s.segment_id, s.segment_key, d, u, s.observation_id, s.owner_app_id, str(s.kind), s.subtype,
                     ms(s.start_at), ms(s.end_at), s.utc_offset, e_entries, e_text, e_data,
                     e_title, e_summary, e_tags, dumps(s.sources), e_persons,
                     dumps([r.to_dict() for r in s.unit_refs]),
                     s.label_id, str(s.visibility), rev + 1, dumps(s.supersedes), 0, s.created_at,
                     s.local_day.isoformat()))
                if not n:
                    # 同样的段已经提交过：幂等；但如果它已经作废（说话人改了又改回、密级变严又变宽），复活它并记一条 add
                    if not tx.execute(f"UPDATE {self.t} SET superseded=0, revision=%s WHERE segment_key=%s AND "
                                      f"account_domain=%s AND user_id=%s AND superseded=1", (rev + 1, s.segment_key, d, u)):
                        continue
                    rev += 1
                    tx.execute(f"INSERT INTO {self.tl} (account_domain, user_id, revision, segment_id, op, start_ms, "
                               f"utc_offset, kind, subtype, owner_app_id, label_id) VALUES (%s,%s,%s,%s,'add',%s,%s,%s,%s,%s,%s)",
                               (d, u, rev, s.segment_id, ms(s.start_at), s.utc_offset, s.kind, s.subtype,
                                s.owner_app_id, s.label_id))
                    changes.append(SegmentChange(rev, s.segment_id, SegmentChange.ADD, s.start_at, s.utc_offset,
                                                 s.kind, s.subtype, s.owner_app_id, s.label_id))
                    continue
                rev += 1
                src_rows = [(s.segment_id, src["item_id"], d, u, src["item_version"]) for src in s.sources]
                for part in chunks(src_rows, 100):
                    vals = ",".join(["(%s,%s,%s,%s,%s)"] * len(part))
                    flat = [v for row in part for v in row]
                    tx.execute(
                        f"INSERT IGNORE INTO {self.ts} (segment_id, item_id, account_domain, user_id, item_version) "
                        f"VALUES {vals}",
                        tuple(flat),
                    )
                tx.execute(f"INSERT INTO {self.tl} (account_domain, user_id, revision, segment_id, op, start_ms, utc_offset, "
                           f"kind, subtype, owner_app_id, label_id) VALUES (%s,%s,%s,%s,'add',%s,%s,%s,%s,%s,%s)",
                           (d, u, rev, s.segment_id, ms(s.start_at), s.utc_offset, s.kind, s.subtype, s.owner_app_id,
                            s.label_id))
                changes.append(SegmentChange(rev, s.segment_id, SegmentChange.ADD, s.start_at, s.utc_offset, s.kind,
                                             s.subtype, s.owner_app_id, s.label_id))
            for s in batch.superseded:
                if not tx.execute(f"UPDATE {self.t} SET superseded=1 WHERE segment_id=%s AND superseded=0", (s.segment_id,)):
                    continue
                rev += 1
                tx.execute(f"INSERT INTO {self.tl} (account_domain, user_id, revision, segment_id, op, start_ms, utc_offset, "
                           f"kind, subtype, owner_app_id, label_id) VALUES (%s,%s,%s,%s,'remove',%s,%s,%s,%s,%s,%s)",
                           (d, u, rev, s.segment_id, ms(s.start_at), s.utc_offset, s.kind, s.subtype, s.owner_app_id,
                            s.label_id))
                changes.append(SegmentChange(rev, s.segment_id, SegmentChange.REMOVE, s.start_at, s.utc_offset, s.kind,
                                             s.subtype, s.owner_app_id, s.label_id))
            tx.execute(f"UPDATE {self.tr} SET revision=%s WHERE account_domain=%s AND user_id=%s", (rev, d, u))
            tx.execute(f"UPDATE {self.to} SET start_ms=%s, end_ms=%s, state=%s, pending=%s, tail_days=%s, "
                       f"last_arrival_ms=%s, version=version+1, updated_ms=%s WHERE observation_id=%s",
                       (ms(o.start_at), ms(o.end_at), enc_obs_state, dumps([r.to_dict() for r in o.pending]),
                        None if o.tail_days is None else dumps(o.tail_days), ms(o.last_arrival_at), now_ms(),
                        o.observation_id))
            # 合并相同状态参数组的原文进度更新，大幅缩短 user_revisions FOR UPDATE 行锁持有时间
            progress_groups: dict[tuple[int, str, str | None], list[str]] = {}
            for p in batch.items:
                progress_groups.setdefault((p.received_version, str(p.segmenting), p.observation_id), []).append(p.item_id)
            ts_now = now_ms()
            for (rver, seg_st, oid_val), iids in progress_groups.items():
                for part in chunks(list(dict.fromkeys(iids)), 100):
                    tx.execute(
                        f"UPDATE {self.ti} SET segmenting_status=IF(GREATEST(received_version, %s) < version, %s, %s), "
                        f"received_version=GREATEST(received_version, %s), observation_id=%s, touched_ms=%s "
                        f"WHERE item_id IN ({placeholders(len(part))})",
                        (rver, str(StageStatus.PENDING), seg_st, rver, oid_val, ts_now, *part),
                    )
            for t in batch.tombstones:  # 版本条件：T2 期间又被重新写入的不删
                if tx.execute(f"DELETE FROM {self.ti} WHERE item_id=%s AND version=%s AND deleted_ms IS NOT NULL",
                              (t.item_id, t.version)):
                    tx.execute(f"DELETE FROM {self.tib} WHERE item_id=%s", (t.item_id,))
        return changes

    def get_many(self, domain: str, user: str, segment_ids: Sequence[str], light: bool = False) -> list[Segment]:
        out = []
        for part in chunks(list(dict.fromkeys(segment_ids))):
            out += [self._seg(r) for r in self.db.fetch_all(self._select(
                f"s.account_domain=%s AND s.user_id=%s AND s.segment_id IN ({placeholders(len(part))})", light),
                (domain, user, *part))]
        return out

    def of_observation(self, domain: str, user: str, observation_id: str, lo: datetime, hi: datetime) -> list[Segment]:
        segs = [self._seg(r) for r in self.db.fetch_all(self._select(
            "s.observation_id=%s AND s.superseded=0 AND s.start_ms <= %s AND s.end_ms >= %s AND s.account_domain=%s "
            "AND s.user_id=%s ORDER BY s.start_ms"), (observation_id, ms(hi), ms(lo), domain, user))]
        return sorted(segs, key=lambda s: (s.start_at, s.seq, s.segment_id))

    def using_items(self, domain: str, user: str, item_ids: Sequence[str]) -> list[Segment]:
        ids: list[str] = []
        for part in chunks(list(item_ids)):
            ids += [r["segment_id"] for r in self.db.fetch_all(
                f"SELECT segment_id FROM {self.ts} WHERE item_id IN ({placeholders(len(part))}) AND account_domain=%s "
                f"AND user_id=%s", (*part, domain, user))]
        return [s for s in self.get_many(domain, user, ids) if not s.superseded]

    def between(self, domain: str, user: str, lo: datetime, hi: datetime) -> list[Segment]:
        segs = [self._seg(r) for r in self.db.fetch_all(self._select(
            "s.account_domain=%s AND s.user_id=%s AND s.start_ms >= %s AND s.start_ms < %s AND s.superseded=0 "
            "ORDER BY s.start_ms"), (domain, user, ms(lo), ms(hi)))]
        return sorted(segs, key=lambda s: (s.start_at, s.seq, s.segment_id))

    def query_user(self, domain: str, user: str, *, label_ids: Sequence[str] = (), kinds: Sequence[str] = (),
                   owner_app_ids: Sequence[str] = (), observation_ids: Sequence[str] = (),
                   segment_ids: Sequence[str] = (), lo: datetime | None = None, hi: datetime | None = None,
                   light: bool = True) -> list[Segment]:
        conds = ["s.account_domain=%s", "s.user_id=%s", "s.superseded=0"]
        params: list[Any] = [domain, user]
        post_filters: list[tuple[str, set[str]]] = []
        for col, attr, vals in (("s.label_id", "label_id", label_ids),
                                ("s.kind", "kind", [str(k) for k in kinds]),
                                ("s.owner_app_id", "owner_app_id", owner_app_ids),
                                ("s.observation_id", "observation_id", observation_ids),
                                ("s.segment_id", "segment_id", segment_ids)):
            uniq = list(dict.fromkeys(vals))
            if not uniq:
                continue
            if len(uniq) <= 200:
                conds.append(f"{col} IN ({placeholders(len(uniq))})")
                params.extend(uniq)
            else:
                post_filters.append((attr, set(uniq)))
        if lo is not None:
            conds.append("s.end_ms >= %s")
            params.append(ms(lo))
        if hi is not None:
            conds.append("s.start_ms < %s")
            params.append(ms(hi))
        rows = [self._seg(r) for r in self.db.fetch_all(self._select(" AND ".join(conds), light=light), tuple(params))]
        for attr, wanted in post_filters:
            rows = [x for x in rows if str(getattr(x, attr)) in wanted]
        return rows

    def on_day(self, domain: str, user: str, day: date, light: bool = False) -> list[Segment]:
        segs = [self._seg(r) for r in self.db.fetch_all(self._select(
            "s.account_domain=%s AND s.user_id=%s AND s.local_day=%s AND s.superseded=0", light=light), (domain, user, day))]
        # 加 local_day 列之前写的行（回填前为空）：按开始时间在“这一天可能的全部时刻”里找，再按各自的时区精确筛
        lo, hi = timeutil.any_zone_window(day)
        segs += [s for s in (self._seg(r) for r in self.db.fetch_all(self._select(
            "s.account_domain=%s AND s.user_id=%s AND s.start_ms >= %s AND s.start_ms < %s AND s.local_day IS NULL "
            "AND s.superseded=0", light=light), (domain, user, ms(lo), ms(hi)))) if s.local_day == day]
        return sorted(segs, key=lambda s: (s.start_at, s.seq, s.segment_id))

    def before(self, domain: str, user: str, before: datetime, limit: int) -> list[Segment]:
        rows = self.db.fetch_all(self._select(
            "s.account_domain=%s AND s.user_id=%s AND s.start_ms < %s AND s.superseded=0 ORDER BY s.start_ms DESC "
            "LIMIT %s"), (domain, user, ms(before), limit))
        return [self._seg(r) for r in reversed(rows)]

    def latest_offset(self, domain: str, user: str, before: datetime) -> str | None:
        r = self.db.fetch_one(f"SELECT utc_offset FROM {self.t} WHERE account_domain=%s AND user_id=%s AND start_ms < %s "
                              f"AND superseded=0 ORDER BY start_ms DESC LIMIT 1", (domain, user, ms(before)))
        return r["utc_offset"] if r else None

    def log_after(self, domain: str, user: str, revision: int, limit: int) -> list[SegmentChange]:
        rows = self.db.fetch_all(f"SELECT revision, segment_id, op, start_ms, utc_offset, kind, subtype, owner_app_id, label_id "
                                 f"FROM {self.tl} "
                                 f"WHERE account_domain=%s AND user_id=%s AND revision > %s ORDER BY revision LIMIT %s",
                                 (domain, user, revision, limit))
        return [SegmentChange(int(r["revision"]), r["segment_id"], r["op"], from_ms(r["start_ms"]), r["utc_offset"],
                              r["kind"] or "", r["subtype"] or "", r["owner_app_id"] or "", r["label_id"] or "") for r in rows]

    def latest_revision(self, domain: str, user: str) -> int:
        r = self.db.fetch_one(f"SELECT revision FROM {self.tr} WHERE account_domain=%s AND user_id=%s", (domain, user))
        return int(r["revision"]) if r else 0

    def count_using_item(self, domain: str, user: str, item_id: str) -> int:
        return len(self.using_items(domain, user, [item_id]))

    @deadlock_retry
    def relabel(self, domain: str, user: str, labels: dict[str, tuple[str, Label]]) -> list[SegmentChange]:
        """改段的配料表，并在 revision 日志里记一对 remove（旧配料表）+ add（新配料表）：按配料表划分单元的消费者
        （外部记忆框架的命名空间）据此把内容从旧的单元移到新的单元；作废的段只改配料表。"""
        if not labels:
            return []
        changes: list[SegmentChange] = []
        with self.db.transaction() as tx:
            row = tx.fetch_one(f"SELECT revision FROM {self.tr} WHERE account_domain=%s AND user_id=%s FOR UPDATE",
                               (domain, user))
            rev = int(row["revision"]) if row else 0
            for sid, (lid, lab) in labels.items():
                r = tx.fetch_one(f"SELECT label_id, start_ms, utc_offset, kind, subtype, owner_app_id, superseded "
                                 f"FROM {self.t} WHERE segment_id=%s AND account_domain=%s AND user_id=%s",
                                 (sid, domain, user))
                if r is None or r["label_id"] == lid:
                    continue
                if int(r["superseded"]):
                    tx.execute(f"UPDATE {self.t} SET label_id=%s, visibility=%s WHERE segment_id=%s",
                               (lid, str(lab.visibility), sid))
                    continue
                for op, label_id in ((SegmentChange.REMOVE, r["label_id"]), (SegmentChange.ADD, lid)):
                    rev += 1
                    tx.execute(f"INSERT INTO {self.tl} (account_domain, user_id, revision, segment_id, op, start_ms, "
                               f"utc_offset, kind, subtype, owner_app_id, label_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                               (domain, user, rev, sid, op, r["start_ms"], r["utc_offset"], r["kind"] or "",
                                r["subtype"] or "", r["owner_app_id"] or "", label_id))
                    changes.append(SegmentChange(rev, sid, op, from_ms(r["start_ms"]), r["utc_offset"], r["kind"] or "",
                                                 r["subtype"] or "", r["owner_app_id"] or "", label_id))
                tx.execute(f"UPDATE {self.t} SET label_id=%s, visibility=%s, revision=%s WHERE segment_id=%s",
                           (lid, str(lab.visibility), rev, sid))
            if changes and row:
                tx.execute(f"UPDATE {self.tr} SET revision=%s WHERE account_domain=%s AND user_id=%s", (rev, domain, user))
        return changes

    def lagging_users(self, shard: int, consumer: str, cursors_table: str, limit: int,
                      closed_before: str | None = None) -> list[tuple[str, str]]:
        """游标落后于最新 revision 的用户。closed_before：只算游标之后有段在这个时刻之前就闭合了的（还没被处理的段
        已经等过了正常的延迟）——延迟投递的后续任务（归事件）在等的期间游标本来就落后，不算丢。"""
        if closed_before is None:
            rows = self.db.fetch_all(
                f"SELECT r.account_domain, r.user_id FROM {self.tr} r LEFT JOIN {cursors_table} c ON "
                f"c.account_domain=r.account_domain AND c.user_id=r.user_id AND c.consumer=%s WHERE r.shard=%s AND "
                f"r.revision > COALESCE(c.revision, 0) LIMIT %s", (consumer, shard, limit))
        else:
            rows = self.db.fetch_all(
                f"SELECT DISTINCT r.account_domain, r.user_id FROM {self.tr} r LEFT JOIN {cursors_table} c ON "
                f"c.account_domain=r.account_domain AND c.user_id=r.user_id AND c.consumer=%s "
                f"JOIN {self.tl} l ON l.account_domain=r.account_domain AND l.user_id=r.user_id "
                f"AND l.revision > COALESCE(c.revision, 0) "
                f"JOIN {self.t} s ON s.segment_id=l.segment_id WHERE r.shard=%s AND r.revision > COALESCE(c.revision, 0) "
                f"AND s.created_at < %s LIMIT %s", (consumer, shard, closed_before, limit))
        return [(r["account_domain"], r["user_id"]) for r in rows]

    @deadlock_retry
    def delete_user(self, domain: str, user: str) -> None:
        ids = [r["segment_id"] for r in self.db.fetch_all(
            f"SELECT segment_id FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))]
        with self.db.transaction() as tx:
            for part in chunks(ids):  # 来源表按 segment_id 主键删
                tx.execute(f"DELETE FROM {self.ts} WHERE segment_id IN ({placeholders(len(part))})", tuple(part))
                tx.execute(f"DELETE FROM {self.t} WHERE segment_id IN ({placeholders(len(part))})", tuple(part))
            for t in (self.tl, self.tr):
                tx.execute(f"DELETE FROM {t} WHERE account_domain=%s AND user_id=%s", (domain, user))


class MySQLLabelRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("permission_labels")

    @deadlock_retry
    def ensure(self, domain: str, user: str, labels: Sequence[Label]) -> dict[str, Label]:
        out = {lab.label_id(domain, user): lab for lab in labels}
        if not out:
            return out
        items_list = list(out.items())
        with self.db.transaction() as tx:
            for part in chunks(items_list, 100):
                vals = ",".join(["(%s,%s,%s,%s)"] * len(part))
                params: list[Any] = []
                for lid, lab in part:
                    params.extend((domain, user, lid, dumps(lab.keys)))
                tx.execute(f"INSERT IGNORE INTO {self.t} (account_domain, user_id, label_id, `groups`) VALUES {vals}",
                           tuple(params))
        return out

    def all_of(self, domain: str, user: str) -> dict[str, Label]:
        return {r["label_id"]: _label(r["groups"]) for r in self.db.fetch_all(
            f"SELECT label_id, `groups` FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))}

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


class MySQLCursorRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("consumer_cursors")

    def get(self, domain: str, user: str, consumer: str) -> int:
        r = self.db.fetch_one(f"SELECT revision FROM {self.t} WHERE account_domain=%s AND user_id=%s AND consumer=%s",
                              (domain, user, consumer))
        return int(r["revision"]) if r else 0

    def advance(self, domain: str, user: str, consumer: str, old: int, new: int) -> bool:
        if new < old:
            return False
        if old == 0:
            try:
                self.db.execute(f"INSERT INTO {self.t} (account_domain, user_id, consumer, revision) VALUES (%s,%s,%s,%s)",
                                (domain, user, consumer, new))
                return True
            except Exception as e:  # noqa: BLE001  已经有游标了：按条件更新
                if not is_duplicate(e):
                    raise
        return bool(self.db.execute(f"UPDATE {self.t} SET revision=%s WHERE account_domain=%s AND user_id=%s AND "
                                    f"consumer=%s AND revision=%s", (new, domain, user, consumer, old)))

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


class MySQLSegmentAttentionRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("segment_attention")

    @staticmethod
    def _row(r: dict[str, Any]) -> SegmentAttention:
        raw_lv = str(r.get("level") or AttentionLevel.INDEX.value).strip().lower()
        lv = AttentionLevel(raw_lv) if raw_lv in ("none", "index", "full") else AttentionLevel.INDEX
        raw_asp = loads(r.get("aspects"), [])
        aspects = tuple(str(x) for x in raw_asp if isinstance(x, str) and x) if isinstance(raw_asp, list) else ()
        return SegmentAttention(
            account_domain=r["account_domain"],
            user_id=r["user_id"],
            memory_type=r["memory_type"],
            segment_id=r["segment_id"],
            level=lv,
            aspects=aspects,
            spec_hash=str(r.get("spec_hash") or ""),
            degraded=bool(int(r.get("degraded") or 0)),
            created_ms=int(r.get("created_ms") or 0),
        )

    @deadlock_retry
    def put_many(self, rows: Sequence[SegmentAttention]) -> None:
        if not rows:
            return
        # 按主键去重取最后一条，再按 100 行一批合并为单条多值 INSERT，避免大批量回填时数百次数据库往返
        deduped = {(r.account_domain, r.user_id, r.memory_type, r.segment_id): r for r in rows}
        batch_rows = list(deduped.values())
        row_ph = "(%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        with self.db.transaction() as tx:
            for part in chunks(batch_rows, 100):
                values_sql = ",".join([row_ph] * len(part))
                params: list[Any] = []
                for r in part:
                    params.extend((
                        r.account_domain, r.user_id, r.memory_type, r.segment_id,
                        str(r.level), dumps(list(r.aspects)), r.spec_hash[:40], int(r.degraded), int(r.created_ms),
                    ))
                tx.execute(
                    f"INSERT INTO {self.t} (account_domain, user_id, memory_type, segment_id, level, aspects, "
                    f"spec_hash, degraded, created_ms) VALUES {values_sql} "
                    f"ON DUPLICATE KEY UPDATE level=VALUES(level), aspects=VALUES(aspects), "
                    f"spec_hash=VALUES(spec_hash), degraded=VALUES(degraded), created_ms=VALUES(created_ms)",
                    tuple(params),
                )

    def get_for_type(self, domain: str, user: str, memory_type: str,
                     segment_ids: Sequence[str]) -> dict[str, SegmentAttention]:
        out: dict[str, SegmentAttention] = {}
        for part in chunks(list(dict.fromkeys(segment_ids))):
            rows = self.db.fetch_all(
                f"SELECT account_domain, user_id, memory_type, segment_id, level, aspects, spec_hash, degraded, "
                f"created_ms FROM {self.t} WHERE account_domain=%s AND user_id=%s AND memory_type=%s "
                f"AND segment_id IN ({placeholders(len(part))})",
                (domain, user, memory_type, *part),
            )
            for r in rows:
                att = self._row(r)
                out[att.segment_id] = att
        return out

    def get_for_segments(self, domain: str, user: str,
                         segment_ids: Sequence[str]) -> dict[tuple[str, str], SegmentAttention]:
        out: dict[tuple[str, str], SegmentAttention] = {}
        for part in chunks(list(dict.fromkeys(segment_ids))):
            rows = self.db.fetch_all(
                f"SELECT account_domain, user_id, memory_type, segment_id, level, aspects, spec_hash, degraded, "
                f"created_ms FROM {self.t} WHERE account_domain=%s AND user_id=%s "
                f"AND segment_id IN ({placeholders(len(part))})",
                (domain, user, *part),
            )
            for r in rows:
                att = self._row(r)
                out[(att.memory_type, att.segment_id)] = att
        return out

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


def _unit_key(domain: str, user: str, memory_type: str, unit: str) -> str:
    return key_hash(domain, user, memory_type, unit)


class MySQLDirtyRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("memory_dirty")

    @deadlock_retry
    def mark(self, domain: str, user: str, memory_type: str, units: dict[str, int]) -> None:
        if not units:
            return
        shard, now = shard_of(domain, user), now_ms()
        sorted_items = sorted(units.items())
        with self.db.transaction() as tx:
            for part in chunks(sorted_items, 100):
                vals = ",".join(["(%s,%s,%s,%s,%s,%s,%s,%s)"] * len(part))
                params: list[Any] = []
                for unit, rev in part:
                    params.extend((_unit_key(domain, user, memory_type, unit), domain, user, memory_type, unit, rev, shard, now))
                tx.execute(
                    f"INSERT INTO {self.t} (unit_key, account_domain, user_id, memory_type, unit, revision, shard, "
                    f"updated_ms) VALUES {vals} ON DUPLICATE KEY UPDATE "
                    f"revision=GREATEST(revision, VALUES(revision)), "
                    f"updated_ms=GREATEST(updated_ms + 1, VALUES(updated_ms))",
                    tuple(params),
                )

    def get(self, domain: str, user: str, memory_type: str, unit: str) -> int | None:
        r = self.db.fetch_one(f"SELECT revision FROM {self.t} WHERE unit_key=%s",
                              (_unit_key(domain, user, memory_type, unit),))
        return int(r["revision"]) if r else None

    def get_many(self, domain: str, user: str, memory_type: str, units: Sequence[str]) -> dict[str, int]:
        keys = {_unit_key(domain, user, memory_type, u): u for u in dict.fromkeys(units)}
        out: dict[str, int] = {}
        for part in chunks(list(keys)):
            for r in self.db.fetch_all(f"SELECT unit_key, revision FROM {self.t} WHERE unit_key IN "
                                       f"({placeholders(len(part))})", tuple(part)):
                out[keys[r["unit_key"]]] = int(r["revision"])
        return out

    def stamped(self, domain: str, user: str, memory_type: str, unit: str) -> tuple[int, int] | None:
        r = self.db.fetch_one(f"SELECT revision, updated_ms FROM {self.t} WHERE unit_key=%s",
                              (_unit_key(domain, user, memory_type, unit),))
        return (int(r["revision"]), int(r["updated_ms"])) if r else None

    def clear(self, domain: str, user: str, memory_type: str, unit: str, revision: int,
              stamp: int | None = None) -> bool:
        key = _unit_key(domain, user, memory_type, unit)
        if stamp is None:
            return bool(self.db.execute(f"DELETE FROM {self.t} WHERE unit_key=%s AND revision=%s", (key, revision)))
        return bool(self.db.execute(f"DELETE FROM {self.t} WHERE unit_key=%s AND revision=%s AND updated_ms=%s",
                                    (key, revision, stamp)))

    def of_user(self, domain: str, user: str, memory_type: str | None = None) -> dict[str, int]:
        if memory_type is None:
            rows = self.db.fetch_all(
                f"SELECT unit, revision FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))
        else:
            rows = self.db.fetch_all(
                f"SELECT unit, revision FROM {self.t} WHERE account_domain=%s AND user_id=%s AND memory_type=%s",
                (domain, user, memory_type))
        return {r["unit"]: int(r["revision"]) for r in rows}

    def stale(self, shard: int, before_ms: int, limit: int) -> list[tuple[str, str, str, str]]:
        return [(r["account_domain"], r["user_id"], r["memory_type"], r["unit"]) for r in self.db.fetch_all(
            f"SELECT account_domain, user_id, memory_type, unit FROM {self.t} WHERE shard=%s AND updated_ms < %s "
            f"LIMIT %s", (shard, before_ms, limit))]

    def delete_user(self, domain: str, user: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))


_MEM_COLS = ("memory_id, account_domain, user_id, memory_type, unit, level, content_template, data, start_ms, end_ms, "
             "label_id, visibility, sources_total, built_revision, version, created_at, updated_at")
_N_MEM = len(_MEM_COLS.split(","))  # 插入的占位符个数跟着列走


class MySQLMemoryRepo:
    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.t, self.ts, self.tlab = db.table("memories"), db.table("memory_sources"), db.table("permission_labels")
        self.tv = db.table("memory_versions")
        self.tseg, self.tss, self.ti = db.table("segments"), db.table("segment_sources"), db.table("items")
        self.items = MySQLItemRepo(db, cipher)

    def _select(self, where: str) -> str:
        cols = ", ".join(f"m.{c.strip()}" for c in _MEM_COLS.split(","))
        return (f"SELECT {cols}, l.`groups` AS label_groups FROM {self.t} m LEFT JOIN {self.tlab} l ON "
                f"l.account_domain=m.account_domain AND l.user_id=m.user_id AND l.label_id=m.label_id WHERE {where}")

    def _load(self, rows: list[dict[str, Any]]) -> list[MemoryRecord]:
        if not rows:
            return []
        srcs: dict[str, list[tuple[str, float]]] = {}
        d, u = rows[0]["account_domain"], rows[0]["user_id"]
        ids = [r["memory_id"] for r in rows]
        for part in chunks(ids):
            for s in self.db.fetch_all(f"SELECT memory_id, segment_id, weight FROM {self.ts} WHERE memory_id IN "
                                       f"({placeholders(len(part))}) AND account_domain=%s AND user_id=%s",
                                       (*part, d, u)):
                srcs.setdefault(s["memory_id"], []).append((s["segment_id"], float(s["weight"])))
        c = self.cipher
        return [MemoryRecord(r["memory_id"], r["account_domain"], r["user_id"], r["memory_type"], r["unit"], r["level"],
                             dec_text(c, r["account_domain"], r["user_id"], "memories", r["content_template"]) or "",
                             dec_json(c, r["account_domain"], r["user_id"], "memories", r["data"], {}),
                             from_ms(r["start_ms"]), from_ms(r["end_ms"]),
                             r["label_id"], _label(r.get("label_groups")),
                             sorted(srcs.get(r["memory_id"], []), key=lambda x: -x[1]), int(r["built_revision"]),
                             int(r["version"]), r["created_at"], r["updated_at"]) for r in rows]

    def get(self, domain: str, user: str, memory_type: str, unit: str) -> MemoryRecord | None:
        rows = self.db.fetch_all(self._select("m.account_domain=%s AND m.user_id=%s AND m.unit=%s AND m.memory_type=%s"),
                                 (domain, user, unit, memory_type))
        out = self._load(rows)
        return out[0] if out else None

    def get_many(self, domain: str, user: str, memory_ids: Sequence[str]) -> list[MemoryRecord]:
        out = []
        for part in chunks(list(dict.fromkeys(memory_ids))):
            out += self._load(self.db.fetch_all(self._select(
                f"m.account_domain=%s AND m.user_id=%s AND m.memory_id IN ({placeholders(len(part))})"),
                (domain, user, *part)))
        return out

    def of_units(self, domain: str, user: str, memory_type: str, units: Sequence[str]) -> list[MemoryRecord]:
        out = []
        for part in chunks(list(units)):
            out += self._load(self.db.fetch_all(self._select(
                f"m.account_domain=%s AND m.user_id=%s AND m.unit IN ({placeholders(len(part))}) AND m.memory_type=%s"),
                (domain, user, *part, memory_type)))
        return out

    def _version(self, tx, m: MemoryRecord, version: int, reason: str,
                 enc_ver_tpl: str | None = None, enc_ver_data: str | None = None) -> None:
        c, d, u = self.cipher, m.account_domain, m.user_id
        vtpl = enc_ver_tpl if enc_ver_tpl is not None else enc_text(c, d, u, "memory_versions", m.content_template)
        vdata = enc_ver_data if enc_ver_data is not None else enc_json(c, d, u, "memory_versions", m.data)
        tx.execute(f"INSERT IGNORE INTO {self.tv} (memory_id, version, account_domain, user_id, memory_type, unit, reason, "
                   f"built_revision, content_template, data, created_at) VALUES ({placeholders(11)})",
                   (m.memory_id, version, d, u, m.memory_type, m.unit, reason, m.built_revision,
                    vtpl, vdata, timeutil.iso(timeutil.now())))

    def history(self, domain: str, user: str, memory_id: str) -> list[dict]:
        c = self.cipher
        return [{**r,
                 "data": dec_json(c, domain, user, "memory_versions", r["data"], {}),
                 "content_template": dec_text(c, domain, user, "memory_versions", r["content_template"]) or ""}
                for r in self.db.fetch_all(f"SELECT * FROM {self.tv} WHERE memory_id=%s AND account_domain=%s AND user_id=%s "
                                           f"ORDER BY version", (memory_id, domain, user))]

    @deadlock_retry
    def save(self, m: MemoryRecord, reason: str | None = None) -> bool:
        """条件写入：在一个事务里锁住这一行比较 built_revision，旧结果不会覆盖新结果；内容变了同一事务追加版本历史。"""
        c, d, u = self.cipher, m.account_domain, m.user_id
        enc_tpl = enc_text(c, d, u, "memories", m.content_template)
        enc_data = enc_json(c, d, u, "memories", m.data)
        enc_vtpl = enc_text(c, d, u, "memory_versions", m.content_template) if reason else None
        enc_vdata = enc_json(c, d, u, "memory_versions", m.data) if reason else None
        with self.db.transaction() as tx:
            # 按主键锁行（memory_id 由 用户 × 类型 × 单元 × 序号 确定）
            cur = tx.fetch_one(f"SELECT built_revision FROM {self.t} WHERE memory_id=%s FOR UPDATE", (m.memory_id,))
            if cur is not None and int(cur["built_revision"]) > m.built_revision:
                return False
            vals = (m.memory_id, d, u, m.memory_type, m.unit, m.level, enc_tpl,
                    enc_data, ms(m.start_at), ms(m.end_at), m.label_id, str(m.visibility), len(m.sources),
                    m.built_revision, m.version, m.created_at, m.updated_at)
            if cur is None:
                tx.execute(f"INSERT INTO {self.t} ({_MEM_COLS}) VALUES ({placeholders(_N_MEM)})", vals)
            else:
                cols = [x.strip() for x in _MEM_COLS.split(",")][1:]
                tx.execute(f"UPDATE {self.t} SET {', '.join(f'{col}=%s' for col in cols)} WHERE memory_id=%s",
                           (*vals[1:], m.memory_id))
            tx.execute(f"DELETE FROM {self.ts} WHERE memory_id=%s", (m.memory_id,))
            for sid, w in m.sources:
                tx.execute(f"INSERT INTO {self.ts} (memory_id, segment_id, account_domain, user_id, weight) VALUES "
                           f"(%s,%s,%s,%s,%s)", (m.memory_id, sid, d, u, w))
            if reason:
                self._version(tx, m, m.version, reason, enc_vtpl, enc_vdata)
        return True

    @deadlock_retry
    def delete(self, domain: str, user: str, memory_type: str, unit: str, built_revision: int) -> bool:
        enc_empty_data = enc_json(self.cipher, domain, user, "memory_versions", {})
        with self.db.transaction() as tx:
            cur = tx.fetch_one(f"SELECT memory_id, built_revision, version FROM {self.t} WHERE account_domain=%s AND "
                               f"user_id=%s AND unit=%s AND memory_type=%s FOR UPDATE", (domain, user, unit, memory_type))
            if cur is None or int(cur["built_revision"]) > built_revision:
                return False
            tx.execute(f"DELETE FROM {self.t} WHERE memory_id=%s", (cur["memory_id"],))
            tx.execute(f"DELETE FROM {self.ts} WHERE memory_id=%s", (cur["memory_id"],))
            gone = MemoryRecord(cur["memory_id"], domain, user, memory_type, unit, "", "", {}, from_ms(0), from_ms(0),
                                "", None, [], built_revision)
            self._version(tx, gone, int(cur["version"]) + 1, "deleted", "", enc_empty_data)
        return True

    def by_time(self, domain: str, user: str, memory_type: str, label_ids: Sequence[str], lo, hi,
                levels: Sequence[str], limit: int, exclude: Sequence[str], order: str = "desc",
                after: tuple[int, str] | None = None) -> list[MemoryRecord]:
        if not label_ids:
            return []
        desc = order == "desc"
        where = (f"m.account_domain=%s AND m.user_id=%s AND m.memory_type=%s "
                 f"AND m.label_id IN ({placeholders(len(label_ids))})")
        params: list[Any] = [domain, user, memory_type, *label_ids]
        if levels:
            where += f" AND m.level IN ({placeholders(len(levels))})"
            params += list(levels)
        if lo is not None:
            where, params = where + " AND m.end_ms >= %s", params + [ms(lo)]
        if hi is not None:
            where, params = where + " AND m.start_ms < %s", params + [ms(hi)]
        if exclude:
            where += f" AND m.memory_id NOT IN ({placeholders(len(exclude))})"
            params += list(exclude)
        if after is not None:
            op = "<" if desc else ">"
            where += f" AND (m.start_ms {op} %s OR (m.start_ms = %s AND m.memory_id {op} %s))"
            params += [after[0], after[0], after[1]]
        sort = "DESC" if desc else "ASC"
        return self._load(self.db.fetch_all(self._select(
            where + f" ORDER BY m.start_ms {sort}, m.memory_id {sort} LIMIT %s"), tuple(params + [limit])))

    def source_items(self, domain: str, user: str, memory_ids: Sequence[str]) -> list[SourceItem]:
        out = []
        live = " AND i.deleted_ms IS NULL" if self.items.supports_tombstones() else ""  # 删除墓碑不再列为来源
        for part in chunks(list(memory_ids)):
            rows = self.db.fetch_all(
                f"SELECT DISTINCT ms.memory_id, i.item_id, i.owner_app_id, i.kind, i.subtype, i.visibility, i.occurred_at "
                f"FROM {self.ts} ms JOIN {self.tseg} s ON s.segment_id=ms.segment_id "
                f"JOIN {self.tss} ss ON ss.segment_id=s.segment_id JOIN {self.ti} i ON "
                f"i.item_id=ss.item_id WHERE ms.memory_id IN ({placeholders(len(part))}) AND ms.account_domain=%s "
                f"AND ms.user_id=%s AND s.superseded=0{live}", (*part, domain, user))
            out += [SourceItem(r["memory_id"], r["item_id"], r["owner_app_id"], r["kind"], r["subtype"], r["visibility"],
                               r["occurred_at"]) for r in rows]
        return out

    def using_segments(self, domain: str, user: str, segment_ids: Sequence[str]) -> list[MemoryRecord]:
        ids: list[str] = []
        for part in chunks(list(segment_ids)):
            ids += [r["memory_id"] for r in self.db.fetch_all(
                f"SELECT DISTINCT memory_id FROM {self.ts} WHERE segment_id IN ({placeholders(len(part))}) "
                f"AND account_domain=%s AND user_id=%s", (*part, domain, user))]
        return self.get_many(domain, user, ids)

    @deadlock_retry
    def relabel(self, domain: str, user: str, labels: dict[str, tuple[str, Label]]) -> None:
        with self.db.transaction() as tx:
            for mid, (lid, lab) in labels.items():
                tx.execute(f"UPDATE {self.t} SET label_id=%s, visibility=%s WHERE memory_id=%s AND account_domain=%s "
                           f"AND user_id=%s", (lid, str(lab.visibility), mid, domain, user))

    @deadlock_retry
    def delete_user(self, domain: str, user: str) -> None:
        ids = [r["memory_id"] for r in self.db.fetch_all(
            f"SELECT memory_id FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))]
        with self.db.transaction() as tx:
            for part in chunks(ids):  # 来源表按 memory_id 主键删
                tx.execute(f"DELETE FROM {self.ts} WHERE memory_id IN ({placeholders(len(part))})", tuple(part))
                tx.execute(f"DELETE FROM {self.t} WHERE memory_id IN ({placeholders(len(part))})", tuple(part))
            tx.execute(f"DELETE FROM {self.tv} WHERE account_domain=%s AND user_id=%s", (domain, user))

