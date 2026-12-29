"""社交图谱仓储的 MySQL 实现（表结构见 mysql/schema.sql“社交图谱”一节）。

- 每条查询都带 (account_domain, user_id)：用户隔离不靠索引、靠查询条件；
- 批量方法一次 IN 查询（分批 500）；写入能幂等就幂等：本人靠 me_key 唯一键、关系靠 pair_key、归属靠 where_key；
- 写入的归属不覆盖用户订正：ON DUPLICATE KEY UPDATE 里 person_id、source 按旧值是不是 user 决定（赋值从左到右，source 放最后）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from kristal.domain.graph.bindings import SpeakerBinding
from kristal.domain.graph.persons import AttributionRecord, PersonRecord, RelationRecord, SampleRecord, me_key
from kristal.domain.graph.repositories import InterpretationRecord, PersonRepo, ProfileSnapshot, SegmentPerson
from kristal.domain.ports import NOOP_CIPHER, FieldCipher
from kristal.infrastructure.clients.mysql import MySQL

from .common import chunks, deadlock_retry, dec_json, dec_text, dumps, enc_json, enc_text, loads, placeholders

_P_COLS = ("person_id, account_domain, user_id, person_type, me_key, name, aliases, description, relation_to_user, "
           "appearance, appearance_source, voice_traits, voice_traits_source, profile, profile_version, profile_since, "
           "source, confidence, merged_into, deleted, last_seen_ms, created_at, updated_at")
_A_COLS = ("attribution_id, where_key, account_domain, user_id, item_id, item_version, locator, role, cluster_id, "
           "person_id, source, confidence, updated_at")
_S_COLS = ("sample_id, person_id, account_domain, user_id, modality, kind, media, ref, from_item_id, from_locator, "
           "duration_ms, quality, reason, origin, created_at")
_R_COLS = ("relation_id, pair_key, account_domain, user_id, from_person_id, to_person_id, type, description, source, "
           "confidence, deleted, created_at")


def _f(v: Any) -> float | None:
    return None if v is None else float(v)


def _day(v: Any) -> str | None:
    if v is None:
        return None
    return v.isoformat() if isinstance(v, date) else str(v)


class MySQLPersonRepo(PersonRepo):
    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.tp, self.tpp = db.table("persons"), db.table("person_profiles")
        self.ts, self.tr = db.table("person_samples"), db.table("person_relations")
        self.ta, self.tsp = db.table("attributions"), db.table("segment_persons")
        self.tb = db.table("speaker_bindings")
        self.ti = db.table("person_interpretations")
        self._spoken: bool | None = None
        self._interp: bool | None = None

    @property
    def spoken(self) -> bool:
        """persons 表有没有 spoken_names 列（改表之前代码就能上线：没有这列时读写都跳过它）。"""
        if self._spoken is None:
            self._spoken = bool(self.db.fetch_all(f"SHOW COLUMNS FROM {self.tp} LIKE 'spoken_names'"))
        return self._spoken

    @property
    def has_interpretations(self) -> bool:
        """解读表建了没有（新表经 scripts/apply_schema.py 建；代码可以先上线：没有这张表时读到的都是空，写入跳过）。"""
        if self._interp is None:
            self._interp = bool(self.db.fetch_all("SHOW TABLES LIKE %s", (self.ti.strip("`"),)))
        return self._interp

    # ---------- 行 ↔ 实体 ----------
    def _person(self, r: dict[str, Any]) -> PersonRecord:
        d, u, c = r["account_domain"], r["user_id"], self.cipher
        return PersonRecord(
            r["person_id"], d, u, r["person_type"], r["source"],
            r["created_at"], r["updated_at"],
            dec_text(c, d, u, "persons", r["name"]),
            list(dec_json(c, d, u, "persons", r["aliases"], [])),
            dec_text(c, d, u, "persons", r["description"]),
            dec_text(c, d, u, "persons", r["relation_to_user"]),
            _f(r["confidence"]), r["merged_into"], bool(r["deleted"]),
            dec_text(c, d, u, "persons", r["appearance"]), r["appearance_source"],
            dec_text(c, d, u, "persons", r["voice_traits"]), r["voice_traits_source"],
            dec_json(c, d, u, "persons", r["profile"], {}) or {},
            int(r["profile_version"]), _day(r["profile_since"]), r["last_seen_ms"],
            list(dec_json(c, d, u, "persons", r.get("spoken_names"), []) or []),
        )

    @staticmethod
    def _sample(r: dict[str, Any]) -> SampleRecord:
        frm = {"item_id": r["from_item_id"], "locator": loads(r["from_locator"], {})} if r["from_item_id"] else None
        return SampleRecord(r["sample_id"], r["person_id"], r["modality"], float(r["quality"]), r["created_at"],
                            loads(r["ref"]), frm, r["account_domain"], r["user_id"], r["kind"], r["media"],
                            r["duration_ms"], r["reason"], r["origin"])

    def _relation(self, r: dict[str, Any]) -> RelationRecord:
        d, u, c = r["account_domain"], r["user_id"], self.cipher
        return RelationRecord(
            r["relation_id"], d, u, r["from_person_id"], r["to_person_id"],
            dec_text(c, d, u, "person_relations", r["type"]) or "",
            r["source"], r["created_at"],
            dec_text(c, d, u, "person_relations", r["description"]),
            _f(r["confidence"]), bool(r["deleted"]),
        )

    @staticmethod
    def _attribution(r: dict[str, Any]) -> AttributionRecord:
        return AttributionRecord(r["attribution_id"], r["item_id"], loads(r["locator"], {}), r["role"],
                                 r["person_id"], r["source"], r["cluster_id"], _f(r["confidence"]),
                                 r["account_domain"], r["user_id"], int(r["item_version"]), r["updated_at"])

    def _in(self, table: str, col: str, d: str, u: str, values, extra: str = "", params: tuple = (),
            cols: str = "*") -> list[dict[str, Any]]:
        values = list(dict.fromkeys(values))
        out: list[dict[str, Any]] = []
        for part in chunks(values):
            out += self.db.fetch_all(
                f"SELECT {cols} FROM {table} WHERE account_domain=%s AND user_id=%s AND {col} IN ({placeholders(len(part))})"
                f"{extra}", (d, u, *part, *params))
        return out

    # ---------- 人物 ----------
    def get_many(self, d, u, person_ids):
        return {r["person_id"]: self._person(r) for r in self._in(self.tp, "person_id", d, u, person_ids)}

    def me(self, d, u):
        r = self.db.fetch_one(f"SELECT * FROM {self.tp} WHERE me_key=%s AND account_domain=%s AND user_id=%s",
                              (me_key(d, u), d, u))
        return self._person(r) if r else None

    def insert(self, p):
        c, d, u = self.cipher, p.account_domain, p.user_id
        cols, n = (_P_COLS + ", spoken_names", 24) if self.spoken else (_P_COLS, 23)
        extra = (enc_json(c, d, u, "persons", p.spoken_names) if p.spoken_names else None,) if self.spoken else ()
        return self.db.execute(
            f"INSERT IGNORE INTO {self.tp} ({cols}) VALUES ({placeholders(n)})",
            (p.person_id, d, u, p.person_type, p.me_key,
             enc_text(c, d, u, "persons", p.name),
             enc_json(c, d, u, "persons", p.aliases),
             enc_text(c, d, u, "persons", p.description),
             enc_text(c, d, u, "persons", p.relation_to_user),
             enc_text(c, d, u, "persons", p.appearance), p.appearance_source,
             enc_text(c, d, u, "persons", p.voice_traits), p.voice_traits_source,
             enc_json(c, d, u, "persons", p.profile) if p.profile else None,
             p.profile_version, p.profile_since,
             p.source, p.confidence, p.merged_into, int(p.deleted), p.last_seen_ms, p.created_at, p.updated_at,
             *extra)) > 0

    def save(self, p):
        c, d, u = self.cipher, p.account_domain, p.user_id
        self.db.execute(
            f"UPDATE {self.tp} SET person_type=%s, name=%s, aliases=%s, {'spoken_names=%s, ' if self.spoken else ''}"
            f"description=%s, relation_to_user=%s, "
            f"appearance=%s, appearance_source=%s, voice_traits=%s, voice_traits_source=%s, source=%s, confidence=%s, "
            f"deleted=%s, updated_at=%s WHERE person_id=%s AND account_domain=%s AND user_id=%s",
            (p.person_type, enc_text(c, d, u, "persons", p.name), enc_json(c, d, u, "persons", p.aliases),
             *((enc_json(c, d, u, "persons", p.spoken_names) if p.spoken_names else None,) if self.spoken else ()),
             enc_text(c, d, u, "persons", p.description),
             enc_text(c, d, u, "persons", p.relation_to_user),
             enc_text(c, d, u, "persons", p.appearance), p.appearance_source,
             enc_text(c, d, u, "persons", p.voice_traits), p.voice_traits_source,
             p.source, p.confidence, int(p.deleted),
             p.updated_at, p.person_id, d, u))

    def list(self, d, u, include_hidden=False):
        extra = "" if include_hidden else " AND deleted=0 AND merged_into IS NULL"
        return [self._person(r) for r in self.db.fetch_all(
            f"SELECT * FROM {self.tp} WHERE account_domain=%s AND user_id=%s{extra} ORDER BY created_at, person_id",
            (d, u))]

    def merged_into(self, d, u, targets):
        targets = list(dict.fromkeys(targets))
        out: dict[str, list[str]] = {t: [] for t in targets}
        for r in self._in(self.tp, "merged_into", d, u, targets, cols="person_id, merged_into"):
            out[r["merged_into"]].append(r["person_id"])
        return out

    @deadlock_retry
    def redirect(self, d, u, src, dst):
        with self.db.transaction() as tx:
            # 两行按 person_id 排序加行锁（固定顺序，两个方向同时合并也不会死锁），再判断能不能认领
            rows = {r["person_id"]: r for r in tx.fetch_all(
                f"SELECT person_id, merged_into FROM {self.tp} WHERE account_domain=%s AND user_id=%s AND "
                f"person_id IN (%s, %s) ORDER BY person_id FOR UPDATE", (d, u, *sorted((src, dst))))}
            a, b = rows.get(src), rows.get(dst)
            if a is None or b is None or a["merged_into"] or b["merged_into"] == src:
                return False
            tx.execute(f"UPDATE {self.tp} SET merged_into=%s WHERE account_domain=%s AND user_id=%s AND merged_into=%s",
                       (dst, d, u, src))
            tx.execute(f"UPDATE {self.tp} SET merged_into=%s WHERE account_domain=%s AND user_id=%s AND person_id=%s "
                       f"AND merged_into IS NULL", (dst, d, u, src))
            return True

    def revive(self, d, u, person_id):
        self.db.execute(f"UPDATE {self.tp} SET merged_into=NULL WHERE account_domain=%s AND user_id=%s AND person_id=%s",
                        (d, u, person_id))

    def update_profile(self, d, u, person_id, profile, expected_version, since=None, clear_since=False):
        since_sql = ("profile_since=NULL, " if clear_since else "") + (
            "profile_since=IF(profile_since IS NULL OR profile_since > %s, %s, profile_since), " if since else "")
        params = ((since, since) if since else ())
        enc_prof = enc_json(self.cipher, d, u, "persons", profile)
        return self.db.execute(
            f"UPDATE {self.tp} SET profile=%s, {since_sql}profile_version=profile_version+1 "
            f"WHERE account_domain=%s AND user_id=%s AND person_id=%s AND profile_version=%s",
            (enc_prof, *params, d, u, person_id, expected_version)) > 0

    def mark_profile_since(self, d, u, person_ids, day):
        for part in chunks(list(dict.fromkeys(person_ids))):
            self.db.execute(
                f"UPDATE {self.tp} SET profile_since=IF(profile_since IS NULL OR profile_since > %s, %s, profile_since) "
                f"WHERE account_domain=%s AND user_id=%s AND person_id IN ({placeholders(len(part))})",
                (day, day, d, u, *part))

    def touch_seen(self, d, u, person_ids, at_ms):
        for part in chunks(list(dict.fromkeys(person_ids))):
            self.db.execute(
                f"UPDATE {self.tp} SET last_seen_ms=GREATEST(COALESCE(last_seen_ms, 0), %s) "
                f"WHERE account_domain=%s AND user_id=%s AND person_id IN ({placeholders(len(part))})",
                (at_ms, d, u, *part))

    # ---------- 样本 ----------
    @deadlock_retry
    def add_samples(self, samples):
        rows = [(s.sample_id, s.person_id, s.account_domain, s.user_id, s.modality, s.kind, s.media,
                 dumps(s.ref) if s.ref else None, (s.from_ or {}).get("item_id"),
                 dumps((s.from_ or {}).get("locator")) if s.from_ else None, s.duration_ms, s.quality, s.reason,
                 s.origin, s.created_at) for s in samples]
        for part in chunks(rows, 200):
            with self.db.transaction() as tx:
                for row in part:
                    tx.execute(f"INSERT IGNORE INTO {self.ts} ({_S_COLS}) VALUES ({placeholders(15)})", row)

    def samples_of(self, d, u, person_ids):
        return sorted((self._sample(r) for r in self._in(self.ts, "person_id", d, u, person_ids)),
                      key=lambda s: (s.created_at, s.sample_id))

    def get_sample(self, d, u, sample_id):
        r = self.db.fetch_one(f"SELECT * FROM {self.ts} WHERE sample_id=%s AND account_domain=%s AND user_id=%s",
                              (sample_id, d, u))
        return self._sample(r) if r else None

    @deadlock_retry
    def update_samples(self, d, u, samples):
        with self.db.transaction() as tx:
            for s in samples:
                tx.execute(f"UPDATE {self.ts} SET person_id=%s, kind=%s, ref=%s, media=%s, duration_ms=%s "
                           f"WHERE sample_id=%s AND account_domain=%s AND user_id=%s",
                           (s.person_id, s.kind, dumps(s.ref) if s.ref else None, s.media, s.duration_ms, s.sample_id,
                            d, u))

    def delete_samples(self, d, u, sample_ids):
        for part in chunks(list(dict.fromkeys(sample_ids))):
            self.db.execute(f"DELETE FROM {self.ts} WHERE account_domain=%s AND user_id=%s AND sample_id IN "
                            f"({placeholders(len(part))})", (d, u, *part))

    # ---------- 关系 ----------
    def relations_of(self, d, u, person_ids=None, include_deleted=False):
        extra = "" if include_deleted else " AND deleted=0"
        if person_ids is None:
            rows = self.db.fetch_all(f"SELECT * FROM {self.tr} WHERE account_domain=%s AND user_id=%s{extra}", (d, u))
        else:
            ids = list(dict.fromkeys(person_ids))
            rows = self._in(self.tr, "from_person_id", d, u, ids, extra) + self._in(self.tr, "to_person_id", d, u, ids, extra)
        uniq = {r["relation_id"]: r for r in rows}
        return sorted((self._relation(r) for r in uniq.values()), key=lambda r: (r.created_at, r.relation_id))

    def get_relation(self, d, u, relation_id):
        r = self.db.fetch_one(f"SELECT * FROM {self.tr} WHERE relation_id=%s AND account_domain=%s AND user_id=%s",
                              (relation_id, d, u))
        return self._relation(r) if r else None

    def put_relation(self, r):
        c, d, u = self.cipher, r.account_domain, r.user_id
        self.db.execute(
            f"INSERT INTO {self.tr} ({_R_COLS}) VALUES ({placeholders(12)}) ON DUPLICATE KEY UPDATE "
            f"description=COALESCE(VALUES(description), description), source=VALUES(source), "
            f"confidence=VALUES(confidence), deleted=VALUES(deleted)",
            (r.relation_id, r.pair_key, d, u, r.from_person_id, r.to_person_id,
             enc_text(c, d, u, "person_relations", r.type),
             enc_text(c, d, u, "person_relations", r.description),
             r.source, r.confidence, int(r.deleted), r.created_at))
        row = self.db.fetch_one(f"SELECT * FROM {self.tr} WHERE pair_key=%s", (r.pair_key,))
        return self._relation(row)

    def save_relation(self, r):
        c, d, u = self.cipher, r.account_domain, r.user_id
        self.db.execute(
            f"UPDATE {self.tr} SET from_person_id=%s, to_person_id=%s, pair_key=%s, type=%s, description=%s, source=%s, "
            f"confidence=%s, deleted=%s WHERE relation_id=%s AND account_domain=%s AND user_id=%s",
            (r.from_person_id, r.to_person_id, r.pair_key,
             enc_text(c, d, u, "person_relations", r.type),
             enc_text(c, d, u, "person_relations", r.description),
             r.source, r.confidence,
             int(r.deleted), r.relation_id, d, u))

    def delete_relations(self, d, u, relation_ids):
        for part in chunks(list(dict.fromkeys(relation_ids))):
            self.db.execute(f"DELETE FROM {self.tr} WHERE account_domain=%s AND user_id=%s AND relation_id IN "
                            f"({placeholders(len(part))})", (d, u, *part))

    # ---------- 归属 ----------
    def attributions_of_items(self, d, u, item_ids):
        return [self._attribution(r) for r in self._in(self.ta, "item_id", d, u, item_ids)]

    def attributions_of_persons(self, d, u, person_ids):
        return [self._attribution(r) for r in self._in(self.ta, "person_id", d, u, person_ids)]

    def attributions_of_clusters(self, d, u, cluster_ids):
        return [self._attribution(r) for r in self._in(self.ta, "cluster_id", d, u, cluster_ids)]

    @staticmethod
    def _arow(a: AttributionRecord) -> tuple:
        return (a.attribution_id, a.where_key, a.account_domain, a.user_id, a.item_id, a.item_version,
                dumps(a.locator), a.role, a.cluster_id, a.person_id, a.source, a.confidence, a.updated_at)

    def upsert_attributions(self, rows):
        for part in chunks([self._arow(a) for a in rows], 200):
            self.db.execute(
                f"INSERT INTO {self.ta} ({_A_COLS}) VALUES " + ",".join([f"({placeholders(13)})"] * len(part)) +
                " ON DUPLICATE KEY UPDATE item_version=VALUES(item_version), locator=VALUES(locator), "
                "cluster_id=VALUES(cluster_id), updated_at=VALUES(updated_at), "
                "person_id=IF(source='user', person_id, VALUES(person_id)), "
                "confidence=IF(source='user', confidence, VALUES(confidence)), "
                "source=IF(source='user', source, VALUES(source))",
                tuple(v for row in part for v in row))

    def assign_attributions(self, d, u, rows, person_id):
        """订正：新建的行直接写成 person_id / user；已有的行改人物和来源（覆盖用户以前的订正也可以）。"""
        mine = [a for a in rows if (a.account_domain, a.user_id) == (d, u)]
        for part in chunks(mine, 200):
            values = [v for a in part for v in (a.attribution_id, a.where_key, a.account_domain, a.user_id, a.item_id,
                                                a.item_version, dumps(a.locator), a.role, a.cluster_id, person_id,
                                                "user", None, a.updated_at)]
            self.db.execute(
                f"INSERT INTO {self.ta} ({_A_COLS}) VALUES " + ",".join([f"({placeholders(13)})"] * len(part)) +
                " ON DUPLICATE KEY UPDATE person_id=VALUES(person_id), source='user', confidence=NULL, "
                "updated_at=VALUES(updated_at)", tuple(values))

    def delete_attributions(self, d, u, attribution_ids):
        for part in chunks(list(dict.fromkeys(attribution_ids))):
            self.db.execute(f"DELETE FROM {self.ta} WHERE account_domain=%s AND user_id=%s AND attribution_id IN "
                            f"({placeholders(len(part))})", (d, u, *part))

    def delete_attributions_of_items(self, d, u, item_ids):
        for part in chunks(list(dict.fromkeys(item_ids))):
            self.db.execute(f"DELETE FROM {self.ta} WHERE account_domain=%s AND user_id=%s AND item_id IN "
                            f"({placeholders(len(part))})", (d, u, *part))

    def appearance_counts(self, d, u, person_ids):
        ids = list(dict.fromkeys(person_ids))
        out = {p: 0 for p in ids}
        for part in chunks(ids):
            for r in self.db.fetch_all(
                    f"SELECT person_id, COUNT(DISTINCT item_id) AS n FROM {self.ta} WHERE account_domain=%s AND "
                    f"user_id=%s AND person_id IN ({placeholders(len(part))}) GROUP BY person_id", (d, u, *part)):
                out[r["person_id"]] = int(r["n"])
        return out

    # ---------- 段的人物索引 ----------
    def index_segments(self, d, u, rows):
        values = [(r.segment_id, r.person_id, d, u, r.start_ms) for r in rows]
        for part in chunks(values, 200):
            self.db.execute(
                f"INSERT INTO {self.tsp} (segment_id, person_id, account_domain, user_id, start_ms) VALUES " +
                ",".join(["(%s,%s,%s,%s,%s)"] * len(part)) + " ON DUPLICATE KEY UPDATE superseded=0",
                tuple(v for row in part for v in row))

    def supersede_segments(self, d, u, segment_ids):
        for part in chunks(list(dict.fromkeys(segment_ids))):
            self.db.execute(f"UPDATE {self.tsp} SET superseded=1 WHERE account_domain=%s AND user_id=%s AND "
                            f"segment_id IN ({placeholders(len(part))})", (d, u, *part))

    def segments_of_persons(self, d, u, person_ids, lo_ms=None, hi_ms=None):
        extra, params = " AND superseded=0", ()
        if lo_ms is not None:
            extra, params = extra + " AND start_ms >= %s", params + (lo_ms,)
        if hi_ms is not None:
            extra, params = extra + " AND start_ms < %s", params + (hi_ms,)
        rows = self._in(self.tsp, "person_id", d, u, person_ids, extra, params)
        return sorted((SegmentPerson(r["segment_id"], r["person_id"], int(r["start_ms"])) for r in rows),
                      key=lambda x: (x.start_ms, x.segment_id, x.person_id))

    # ---------- 画像快照 ----------
    def put_snapshot(self, s):
        c, d, u = self.cipher, s.account_domain, s.user_id
        self.db.execute(
            f"INSERT INTO {self.tpp} (person_id, as_of, account_domain, user_id, profile, mode, note, created_at) "
            f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE profile=VALUES(profile), mode=VALUES(mode), "
            f"note=VALUES(note), created_at=VALUES(created_at)",
            (s.person_id, s.as_of, d, u, enc_json(c, d, u, "person_profiles", s.profile),
             s.mode, enc_text(c, d, u, "person_profiles", s.note), s.created_at))

    def _snap(self, r: dict[str, Any]) -> ProfileSnapshot:
        d, u, c = r["account_domain"], r["user_id"], self.cipher
        return ProfileSnapshot(
            r["person_id"], _day(r["as_of"]), d, u,
            dec_json(c, d, u, "person_profiles", r["profile"], {}) or {},
            r["mode"], dec_text(c, d, u, "person_profiles", r["note"]), r["created_at"],
        )

    def snapshots_at(self, d, u, person_ids, as_of):
        out: dict[str, ProfileSnapshot] = {}
        for pid in dict.fromkeys(person_ids):  # 每人一次按主键倒序取 1 行（人数是一次调用里出场的人，几个到十几个）
            r = self.db.fetch_one(f"SELECT * FROM {self.tpp} WHERE person_id=%s AND as_of<=%s AND account_domain=%s "
                                  f"AND user_id=%s ORDER BY as_of DESC LIMIT 1", (pid, as_of, d, u))
            if r:
                out[pid] = self._snap(r)
        return out

    def snapshots_of(self, d, u, person_id, lo=None, hi=None):
        sql, params = f"SELECT * FROM {self.tpp} WHERE person_id=%s AND account_domain=%s AND user_id=%s", [person_id, d, u]
        if lo:
            sql, params = sql + " AND as_of>=%s", params + [lo]
        if hi:
            sql, params = sql + " AND as_of<=%s", params + [hi]
        return [self._snap(r) for r in self.db.fetch_all(sql + " ORDER BY as_of", tuple(params))]

    def snapshots_page(self, d, u, person_ids, lo, hi, after, limit):
        sql, params = f"SELECT * FROM {self.tpp} WHERE account_domain=%s AND user_id=%s", [d, u]
        ids = list(dict.fromkeys(person_ids)) if person_ids is not None else None
        if ids is not None:
            if not ids:
                return []
            sql, params = sql + f" AND person_id IN ({placeholders(len(ids))})", params + ids
        if lo:
            sql, params = sql + " AND as_of>=%s", params + [lo]
        if hi:
            sql, params = sql + " AND as_of<=%s", params + [hi]
        if after:
            sql, params = sql + " AND (person_id > %s OR (person_id = %s AND as_of > %s))", params + [after[0], after[0], after[1]]
        return [self._snap(r) for r in self.db.fetch_all(sql + " ORDER BY person_id, as_of LIMIT %s", (*params, limit))]

    def delete_snapshots(self, d, u, person_id, days=None):
        if days is None:
            self.db.execute(f"DELETE FROM {self.tpp} WHERE person_id=%s AND account_domain=%s AND user_id=%s",
                            (person_id, d, u))
            return
        for part in chunks(list(dict.fromkeys(days))):
            self.db.execute(f"DELETE FROM {self.tpp} WHERE person_id=%s AND account_domain=%s AND user_id=%s AND "
                            f"as_of IN ({placeholders(len(part))})", (person_id, d, u, *part))

    # ---------- 画像的第二层：解读 ----------
    def put_interpretation(self, r):
        if not self.has_interpretations:
            return
        enc_interp = enc_json(self.cipher, r.account_domain, r.user_id, "person_interpretations", r.interpretation)
        self.db.execute(
            f"INSERT INTO {self.ti} (person_id, as_of, account_domain, user_id, interpretation, created_at, updated_at) "
            f"VALUES (%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE interpretation=VALUES(interpretation), "
            f"updated_at=VALUES(updated_at)",
            (r.person_id, r.as_of, r.account_domain, r.user_id, enc_interp, r.created_at, r.updated_at))

    def _interpretation(self, r: dict[str, Any]) -> InterpretationRecord:
        d, u = r["account_domain"], r["user_id"]
        return InterpretationRecord(
            r["person_id"], _day(r["as_of"]), d, u,
            dec_json(self.cipher, d, u, "person_interpretations", r["interpretation"], {}) or {},
            r["created_at"], r["updated_at"],
        )

    def latest_interpretation(self, d, u, person_id, as_of=None):
        if not self.has_interpretations:
            return None
        sql, params = f"SELECT * FROM {self.ti} WHERE person_id=%s AND account_domain=%s AND user_id=%s", [person_id, d, u]
        if as_of:
            sql, params = sql + " AND as_of<=%s", params + [as_of]
        r = self.db.fetch_one(sql + " ORDER BY as_of DESC LIMIT 1", tuple(params))
        return self._interpretation(r) if r else None

    def interpretations(self, d, u, person_ids, lo=None, hi=None):
        ids = list(dict.fromkeys(person_ids))
        if not ids or not self.has_interpretations:
            return []
        out = []
        for part in chunks(ids):
            sql = (f"SELECT * FROM {self.ti} WHERE account_domain=%s AND user_id=%s "
                   f"AND person_id IN ({placeholders(len(part))})")
            params = [d, u, *part]
            if lo:
                sql, params = sql + " AND as_of>=%s", params + [lo]
            if hi:
                sql, params = sql + " AND as_of<=%s", params + [hi]
            out += [self._interpretation(r) for r in self.db.fetch_all(sql, tuple(params))]
        return sorted(out, key=lambda r: (r.person_id, r.as_of))

    def latest_interpretation_items(self, d, u, person_id, keys):
        """按主键（person_id, as_of）倒序扫描，取每一项最近一次有字符串正文的快照（每行保存完整快照，兼容加密列不依赖 SQL JSON_EXTRACT）。"""
        wanted = list(dict.fromkeys(keys))
        if not wanted or not self.has_interpretations:
            return {}
        out: dict[str, InterpretationRecord] = {}
        rows = self.db.fetch_all(
            f"SELECT * FROM {self.ti} WHERE person_id=%s AND account_domain=%s AND user_id=%s ORDER BY as_of DESC",
            (person_id, d, u),
        )
        for r in rows:
            rec = self._interpretation(r)
            for k in wanted:
                if k not in out:
                    item = rec.interpretation.get(k)
                    if isinstance(item, dict) and isinstance(item.get("value"), str):
                        out[k] = rec
            if len(out) == len(wanted):
                break
        return out

    def delete_interpretations(self, d, u, person_id):
        if self.has_interpretations:
            self.db.execute(f"DELETE FROM {self.ti} WHERE person_id=%s AND account_domain=%s AND user_id=%s",
                            (person_id, d, u))

    # ---------- 说话人标签 → 人物 ----------
    def bindings_of_thread(self, d, u, app, thread):
        rows = self.db.fetch_all(f"SELECT * FROM {self.tb} WHERE account_domain=%s AND user_id=%s AND owner_app_id=%s "
                                 f"AND thread_id=%s", (d, u, app, thread))
        return {r["cluster"]: SpeakerBinding(r["binding_key"], r["account_domain"], r["user_id"], r["owner_app_id"],
                                             r["thread_id"], r["cluster"], r["person_id"], bool(r["declared"]),
                                             r["item_id"], int(r["version"]), int(r["created_ms"]), int(r["updated_ms"]),
                                             int(r["declared_ms"]), int(r["written_ms"]))
                for r in rows}

    @deadlock_retry
    def put_bindings(self, rows):
        if not rows:
            return
        cols = ("binding_key", "account_domain", "user_id", "owner_app_id", "thread_id", "cluster", "person_id",
                "declared", "item_id", "version", "created_ms", "updated_ms", "declared_ms", "written_ms")
        upd = ", ".join(f"{c}=VALUES({c})" for c in cols[6:] if c != "created_ms")
        sql = (f"INSERT INTO {self.tb} ({', '.join(cols)}) VALUES ({placeholders(len(cols))}) "
               f"ON DUPLICATE KEY UPDATE {upd}")
        with self.db.transaction() as tx:
            for b in rows:
                tx.execute(sql, (b.binding_key, b.account_domain, b.user_id, b.owner_app_id, b.thread_id, b.cluster,
                                 b.person_id, int(b.declared), b.item_id, b.version, b.created_ms, b.updated_ms,
                                 b.declared_ms, b.written_ms))

    # ---------- 注销 ----------
    def delete_user(self, d, u, remove_sample=None):
        gone = [self._sample(r) for r in self.db.fetch_all(
            f"SELECT * FROM {self.ts} WHERE account_domain=%s AND user_id=%s", (d, u))]
        if remove_sample is not None:
            for s in gone:
                remove_sample(s)
        for t in (self.ta, self.tsp, self.tpp, self.ts, self.tr, self.tp, self.tb) + ((self.ti,) if self.has_interpretations else ()):
            self.db.execute(f"DELETE FROM {t} WHERE account_domain=%s AND user_id=%s", (d, u))
        return gone
