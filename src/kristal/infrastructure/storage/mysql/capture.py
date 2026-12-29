"""采集仓储的 MySQL 实现：mem_items、mem_item_blobs、mem_blobs、mem_deletions。"""

from __future__ import annotations

from typing import Any, Sequence

from kristal.domain.capture.repositories import CatalogRow, blob_refs
from kristal.domain.models import BlobRecord, ItemRecord, Stage, StageStatus
from kristal.domain.ports import NOOP_CIPHER, FieldCipher
from kristal.domain.sharding import shard_of
from kristal.infrastructure.clients.mysql import MySQL

from .common import (chunks, deadlock_retry, dec_json, dec_text, dumps, enc_json, enc_text, is_duplicate, loads,
                     now_ms, placeholders)

_ITEM_COLS = ("item_id, account_domain, user_id, owner_app_id, kind, subtype, external_id, thread_id, schema_version, "
              "kind_version, type_version, payload, source, context, metadata, visibility, visibility_source, "
              "occurred_at, created_at, updated_at, version, segmenting_status, observation_id, "
              "received_version")
_TOMB_COL = "deleted_ms"  # 改表前代码就能上线：没有这列时不读不写、不过滤（supports_tombstones）


def _item(r: dict[str, Any], cipher: FieldCipher = NOOP_CIPHER) -> ItemRecord:
    d, u = r["account_domain"], r["user_id"]
    return ItemRecord(
        item_id=r["item_id"], account_domain=d, user_id=u, owner_app_id=r["owner_app_id"],
        kind=r["kind"], subtype=r["subtype"], external_id=r["external_id"], schema_version=r["schema_version"],
        kind_version=r["kind_version"], payload=dec_json(cipher, d, u, "items", r["payload"], {}),
        visibility=r["visibility"], visibility_source=r["visibility_source"], created_at=r["created_at"],
        updated_at=r["updated_at"], occurred_at=r["occurred_at"], version=int(r["version"]),
        type_version=r["type_version"], source=dec_json(cipher, d, u, "items", r["source"]),
        context=dec_json(cipher, d, u, "items", r["context"]),
        metadata=dec_json(cipher, d, u, "items", r["metadata"]),
        processing={Stage.SEGMENTING: StageStatus(r["segmenting_status"])},
        thread_id=r["thread_id"], observation_id=r["observation_id"], received_version=int(r["received_version"]),
        deleted_ms=r.get(_TOMB_COL))


def _values(rec: ItemRecord, tombstones: bool, cipher: FieldCipher = NOOP_CIPHER) -> tuple:
    d, u = rec.account_domain, rec.user_id
    return (rec.item_id, d, u, rec.owner_app_id, str(rec.kind), rec.subtype,
            rec.external_id, rec.thread_id, rec.schema_version, rec.kind_version, rec.type_version,
            enc_json(cipher, d, u, "items", rec.payload),
            enc_json(cipher, d, u, "items", rec.source) if rec.source is not None else None,
            enc_json(cipher, d, u, "items", rec.context) if rec.context is not None else None,
            enc_json(cipher, d, u, "items", rec.metadata) if rec.metadata is not None else None,
            str(rec.visibility), str(rec.visibility_source),
            rec.occurred_at, rec.created_at, rec.updated_at, rec.version,
            str(rec.processing.get(Stage.SEGMENTING, StageStatus.PENDING)), rec.observation_id, rec.received_version) \
        + ((rec.deleted_ms,) if tombstones else ())


class MySQLItemRepo:
    """读取方法默认过滤删除墓碑（ItemRepo 的约定）：在 SQL 里加 `deleted_ms IS NULL`，调用方不用各自判断。"""

    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.t = db.table("items")
        self.tb = db.table("item_blobs")
        self._tombstones: bool | None = None

    def supports_tombstones(self) -> bool:
        if self._tombstones is None:
            self._tombstones = bool(self.db.fetch_all(f"SHOW COLUMNS FROM {self.t} LIKE '{_TOMB_COL}'"))
        return self._tombstones

    @property
    def _cols(self) -> str:
        return _ITEM_COLS + (f", {_TOMB_COL}" if self.supports_tombstones() else "")

    @property
    def _light_cols(self) -> str:
        return self._cols.replace("payload,", "NULL AS payload,")

    def _live(self, with_deleted: bool = False) -> str:
        """只要没删除的：拼在 WHERE 后面。"""
        return f" AND {_TOMB_COL} IS NULL" if self.supports_tombstones() and not with_deleted else ""

    def get(self, domain: str, user: str, item_id: str, with_deleted: bool = False) -> ItemRecord | None:
        r = self.db.fetch_one(f"SELECT {self._cols} FROM {self.t} WHERE item_id=%s AND account_domain=%s AND user_id=%s"
                              f"{self._live(with_deleted)}", (item_id, domain, user))
        return _item(r, self.cipher) if r else None

    def get_many(self, domain: str, user: str, item_ids: Sequence[str]) -> dict[str, ItemRecord]:
        out: dict[str, ItemRecord] = {}
        ids = list(dict.fromkeys(item_ids))
        for part in chunks(ids):
            for r in self.db.fetch_all(f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s "
                                       f"AND item_id IN ({placeholders(len(part))}){self._live()}", (domain, user, *part)):
                out[r["item_id"]] = _item(r, self.cipher)
        return out

    def find(self, domain: str, user: str, app_id: str, kind: str, external_id: str,
             with_deleted: bool = False) -> ItemRecord | None:
        r = self.db.fetch_one(f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s AND "
                              f"owner_app_id=%s AND kind=%s AND external_id=%s{self._live(with_deleted)}",
                              (domain, user, app_id, kind, external_id))
        return _item(r, self.cipher) if r else None

    def thread_sibling(self, domain: str, user: str, app_id: str, thread_id: str,
                       exclude: str | None) -> ItemRecord | None:
        r = self.db.fetch_one(f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s AND "
                              f"owner_app_id=%s AND thread_id=%s AND item_id<>%s{self._live()} LIMIT 1",
                              (domain, user, app_id, thread_id, exclude or ""))
        return _item(r, self.cipher) if r else None

    def _sync_blobs(self, tx, rec: ItemRecord, fresh: bool = False, old_payload: dict[str, Any] | None = None) -> None:
        if rec.deleted:
            tx.execute(f"DELETE FROM {self.tb} WHERE account_domain=%s AND user_id=%s AND item_id=%s",
                       (rec.account_domain, rec.user_id, rec.item_id))
            return
        new_bids = list(dict.fromkeys(b for b in blob_refs(rec.payload) if b))
        if not fresh and old_payload is not None:
            gone_list = sorted(set(blob_refs(old_payload)) - set(new_bids))
            for part in chunks(gone_list, 100):
                tx.execute(
                    f"DELETE FROM {self.tb} WHERE account_domain=%s AND user_id=%s AND item_id=%s "
                    f"AND blob_id IN ({placeholders(len(part))})",
                    (rec.account_domain, rec.user_id, rec.item_id, *part),
                )
        for part in chunks(new_bids, 100):
            vals = ",".join(["(%s,%s,%s,%s)"] * len(part))
            params: list[Any] = []
            for bid in part:
                params.extend((rec.account_domain, rec.user_id, bid, rec.item_id))
            tx.execute(f"INSERT IGNORE INTO {self.tb} (account_domain, user_id, blob_id, item_id) VALUES {vals}",
                       tuple(params))

    @deadlock_retry
    def insert(self, rec: ItemRecord) -> bool:
        values = _values(rec, self.supports_tombstones(), self.cipher)
        try:
            with self.db.transaction() as tx:
                tx.execute(f"INSERT INTO {self.t} ({self._cols}, shard, touched_ms) VALUES "
                           f"({placeholders(len(values))}, %s, %s)", (*values, shard_of(rec.account_domain, rec.user_id),
                                                                    now_ms()))
                self._sync_blobs(tx, rec, fresh=True)
            return True
        except Exception as e:  # noqa: BLE001
            if is_duplicate(e):
                return False
            raise

    @deadlock_retry
    def update(self, rec: ItemRecord, expected_version: int) -> bool:
        cols = [c.strip() for c in self._cols.split(",")][1:]
        sets = ", ".join(f"{c}=%s" for c in cols)
        new_vals = _values(rec, self.supports_tombstones(), self.cipher)[1:]
        with self.db.transaction() as tx:
            old_row = tx.fetch_one(f"SELECT payload FROM {self.t} WHERE item_id=%s AND version=%s",
                                   (rec.item_id, expected_version))
            if old_row is None:
                return False
            n = tx.execute(f"UPDATE {self.t} SET {sets}, touched_ms=%s WHERE item_id=%s AND version=%s",
                           (*new_vals, now_ms(), rec.item_id, expected_version))
            if n:
                old_payload = dec_json(self.cipher, rec.account_domain, rec.user_id, "items", old_row["payload"], {})
                self._sync_blobs(tx, rec, old_payload=old_payload)
        return bool(n)

    @deadlock_retry
    def delete_unattached(self, rec: ItemRecord) -> bool:
        with self.db.transaction() as tx:
            n = tx.execute(f"DELETE FROM {self.t} WHERE item_id=%s AND account_domain=%s AND user_id=%s AND version=%s "
                           f"AND observation_id IS NULL", (rec.item_id, rec.account_domain, rec.user_id, rec.version))
            if n:
                tx.execute(f"DELETE FROM {self.tb} WHERE item_id=%s", (rec.item_id,))
        return bool(n)

    def of_user(self, domain: str, user: str, owner_app_id: str | None = None) -> list[ItemRecord]:
        sql = f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s{self._live()}"
        params: tuple = (domain, user)
        if owner_app_id:
            sql, params = sql + " AND owner_app_id=%s", params + (owner_app_id,)
        return [_item(r, self.cipher) for r in self.db.fetch_all(sql + " ORDER BY item_id", params)]

    def page_of_owner(self, domain, user, owner_app_id, after_item_id, limit, kinds=(), external_ids=()):
        # 走唯一键 uk_external 的前缀 (account_domain, user_id, owner_app_id)，按 item_id 游标翻页
        sql = (f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s AND owner_app_id=%s "
               f"AND item_id>%s{self._live()}")
        params: tuple = (domain, user, owner_app_id, after_item_id)
        if kinds:
            sql, params = sql + f" AND kind IN ({','.join(['%s'] * len(kinds))})", params + tuple(kinds)
        if external_ids:
            sql, params = sql + f" AND external_id IN ({','.join(['%s'] * len(external_ids))})", params + tuple(external_ids)
        return [_item(r, self.cipher) for r in self.db.fetch_all(sql + " ORDER BY item_id LIMIT %s", params + (int(limit),))]

    def list_light(self, domain: str, user: str, *, owner_app_ids: Sequence[str] = (), kinds: Sequence[str] = (),
                   thread_ids: Sequence[str] = (), external_ids: Sequence[str] = ()) -> list[ItemRecord]:
        sql = f"SELECT {self._light_cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s{self._live()}"
        params: list[Any] = [domain, user]
        post_filters: list[tuple[str, set[str]]] = []
        for col, attr, vals in (("owner_app_id", "owner_app_id", owner_app_ids),
                                ("kind", "kind", [str(k) for k in kinds]),
                                ("thread_id", "thread_id", thread_ids),
                                ("external_id", "external_id", external_ids)):
            uniq = list(dict.fromkeys(vals))
            if not uniq:
                continue
            if len(uniq) <= 200:
                sql += f" AND {col} IN ({placeholders(len(uniq))})"
                params.extend(uniq)
            else:
                post_filters.append((attr, set(uniq)))
        rows = [_item(r, self.cipher) for r in self.db.fetch_all(sql, tuple(params))]
        for attr, wanted in post_filters:
            rows = [x for x in rows if str(getattr(x, attr)) in wanted]
        return rows

    def referencing_blob(self, domain: str, user: str, blob_id: str) -> list[ItemRecord]:
        rows = self.db.fetch_all(f"SELECT item_id FROM {self.tb} WHERE account_domain=%s AND user_id=%s AND blob_id=%s",
                                 (domain, user, blob_id))
        return list(self.get_many(domain, user, [r["item_id"] for r in rows]).values())

    @deadlock_retry
    def link_blobs(self, domain: str, user: str, item_id: str, blob_ids: Sequence[str]) -> None:
        uniq = list(dict.fromkeys(b for b in blob_ids if b))
        if not uniq:
            return
        with self.db.transaction() as tx:
            if not tx.fetch_one(f"SELECT item_id FROM {self.t} WHERE item_id=%s AND account_domain=%s AND user_id=%s"
                                f"{self._live()}",
                                (item_id, domain, user)):
                return
            for part in chunks(uniq, 100):
                vals = ",".join(["(%s,%s,%s,%s)"] * len(part))
                params: list[Any] = []
                for bid in part:
                    params.extend((domain, user, bid, item_id))
                tx.execute(f"INSERT IGNORE INTO {self.tb} (account_domain, user_id, blob_id, item_id) VALUES {vals}",
                           tuple(params))

    def blobs_of_item(self, domain: str, user: str, item_id: str) -> list[str]:
        rows = self.db.fetch_all(f"SELECT blob_id FROM {self.tb} WHERE account_domain=%s AND user_id=%s AND item_id=%s",
                                 (domain, user, item_id))
        rec = self.get(domain, user, item_id)
        payload_bids = blob_refs(rec.payload) if rec is not None else []
        return list(dict.fromkeys([*payload_bids, *(r["blob_id"] for r in rows)]))

    def catalog(self, domain: str, user: str) -> list[CatalogRow]:
        # occurred_at 是调用方写的字符串，偏移可能不同（各地用户、出差）：同一偏移的字符串按字典序比较就是按时刻比较，
        # 所以按偏移（末 6 位）再分一层组取 MIN / MAX，跨偏移的合并交给上层按时刻比较
        rows = self.db.fetch_all(
            f"SELECT owner_app_id, kind, subtype, visibility, COUNT(*) AS n, MIN(occurred_at) AS a, MAX(occurred_at) AS b "
            f"FROM {self.t} WHERE account_domain=%s AND user_id=%s{self._live()} "
            f"GROUP BY owner_app_id, kind, subtype, visibility, RIGHT(occurred_at, 6) "
            f"ORDER BY owner_app_id, kind, subtype, visibility", (domain, user))
        return [CatalogRow(r["owner_app_id"], r["kind"], r["subtype"], r["visibility"], int(r["n"]), r["a"], r["b"])
                for r in rows]

    @deadlock_retry
    def delete_user(self, domain: str, user: str) -> list[str]:
        ids = [r["item_id"] for r in self.db.fetch_all(
            f"SELECT item_id FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))]
        with self.db.transaction() as tx:
            tx.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))
            tx.execute(f"DELETE FROM {self.tb} WHERE account_domain=%s AND user_id=%s", (domain, user))
        return ids

    def unreceived(self, domain: str, user: str, observation_id: str) -> list[ItemRecord]:
        return [_item(r, self.cipher) for r in self.db.fetch_all(
            f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s AND observation_id=%s "
            f"AND received_version < version", (domain, user, observation_id))]

    def of_observation(self, domain: str, user: str, observation_id: str) -> list[ItemRecord]:
        return [_item(r, self.cipher) for r in self.db.fetch_all(
            f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s AND observation_id=%s"
            f"{self._live()}", (domain, user, observation_id))]

    def unsettled(self, domain: str, user: str, observation_id: str) -> list[ItemRecord]:
        return [_item(r, self.cipher) for r in self.db.fetch_all(
            f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s AND observation_id=%s "
            f"AND (received_version < version OR segmenting_status=%s)",
            (domain, user, observation_id, str(StageStatus.RUNNING)))]

    def unsettled_of_user(self, domain: str, user: str, ) -> list[ItemRecord]:
        return [_item(r, self.cipher) for r in self.db.fetch_all(
            f"SELECT {self._cols} FROM {self.t} WHERE account_domain=%s AND user_id=%s "
            f"AND segmenting_status NOT IN (%s, %s) "
            f"AND (received_version < version OR segmenting_status IN (%s, %s))",
            (domain, user, str(StageStatus.SKIPPED), str(StageStatus.FAILED),
             str(StageStatus.PENDING), str(StageStatus.RUNNING)))]

    def set_segmenting(self, rec: ItemRecord, status: StageStatus, observation_id: str | None = None) -> bool:
        # touched_ms 每次都变，所以状态没变（如 skipped → skipped）时受影响行数也是 1，不会被误判成条件不满足
        n = self.db.execute(
            f"UPDATE {self.t} SET segmenting_status=%s, observation_id=COALESCE(%s, observation_id), touched_ms=%s "
            f"WHERE item_id=%s AND version=%s AND segmenting_status=%s",
            (str(status), observation_id, now_ms(), rec.item_id, rec.version,
             str(rec.processing.get(Stage.SEGMENTING, StageStatus.PENDING))))
        if n:
            rec.processing[Stage.SEGMENTING] = status
            rec.observation_id = observation_id or rec.observation_id
        return bool(n)

    def stuck(self, shard: int, before_ms: int, limit: int) -> list[ItemRecord]:
        """巡检：pending / running 超时没推进的原文（信号可能丢了）。"""
        rows = self.db.fetch_all(f"SELECT {self._cols} FROM {self.t} WHERE shard=%s AND segmenting_status IN "
                                 f"('pending','running') AND touched_ms < %s LIMIT %s", (shard, before_ms, limit))
        return [_item(r, self.cipher) for r in rows]

    def touch(self, item_ids: Sequence[str]) -> None:
        """巡检补发后刷新“最近一次动静”：同一条原文过一个巡检周期才会再命中，每轮的名额也轮到后面的。"""
        for part in chunks(list(item_ids)):
            self.db.execute(f"UPDATE {self.t} SET touched_ms=%s WHERE item_id IN ({placeholders(len(part))})",
                            (now_ms(), *part))


class MySQLBlobRepo:
    def __init__(self, db: MySQL, cipher: FieldCipher = NOOP_CIPHER):
        self.db = db
        self.cipher = cipher
        self.t = db.table("blobs")
        self._external: bool | None = None

    def supports_external(self) -> bool:
        """blobs 表有没有 external_key 列（改表之前代码就能上线：没有这列时不启用登记）。"""
        if self._external is None:
            self._external = bool(self.db.fetch_all(f"SHOW COLUMNS FROM {self.t} LIKE 'external_key'"))
        return self._external

    def _blob(self, r: dict[str, Any]) -> BlobRecord:
        d, u = r["account_domain"], r["user_id"]
        return BlobRecord(r["blob_id"], d, u, r["owner_app_id"], r["sha256"],
                          int(r["size"]), r["mime_type"], r["status"],
                          dec_text(self.cipher, d, u, "blobs", r["name"]),
                          r["created_at"], r.get("external_key"))

    def get(self, blob_id: str) -> BlobRecord | None:
        r = self.db.fetch_one(f"SELECT * FROM {self.t} WHERE blob_id=%s", (blob_id,))
        return self._blob(r) if r else None

    def find_ready(self, domain: str, user: str, app_id: str, sha256: str) -> BlobRecord | None:
        r = self.db.fetch_one(f"SELECT * FROM {self.t} WHERE account_domain=%s AND user_id=%s AND owner_app_id=%s "
                              f"AND sha256=%s AND status='ready' LIMIT 1", (domain, user, app_id, sha256))
        return self._blob(r) if r else None

    def find_external(self, domain: str, user: str, app_id: str, key: str) -> BlobRecord | None:
        if not self.supports_external():
            return None
        r = self.db.fetch_one(f"SELECT * FROM {self.t} WHERE account_domain=%s AND user_id=%s AND owner_app_id=%s "
                              f"AND external_key=%s LIMIT 1", (domain, user, app_id, key))
        return self._blob(r) if r else None

    def save(self, b: BlobRecord) -> None:
        ext = self.supports_external()
        cols = "blob_id, account_domain, user_id, owner_app_id, sha256, size, mime_type, status, name, created_at" + \
            (", external_key" if ext else "")
        enc_name = enc_text(self.cipher, b.account_domain, b.user_id, "blobs", b.name)
        vals = (b.blob_id, b.account_domain, b.user_id, b.owner_app_id, b.sha256, b.size, b.mime_type, b.status,
                enc_name, b.created_at or "") + ((b.external_key,) if ext else ())
        self.db.execute(f"INSERT INTO {self.t} ({cols}) VALUES ({','.join(['%s'] * len(vals))}) "
                        f"ON DUPLICATE KEY UPDATE status=VALUES(status)", vals)

    def delete(self, blob_id: str) -> None:
        self.db.execute(f"DELETE FROM {self.t} WHERE blob_id=%s", (blob_id,))

    def _blob_for_delete(self, r: dict[str, Any]) -> BlobRecord:
        """注销清理时即使该用户的加密密钥已被擦除，也不应因解密文件名失败而中断外部对象与行记录清理。"""
        try:
            return self._blob(r)
        except RuntimeError:
            return BlobRecord(r["blob_id"], r["account_domain"], r["user_id"], r["owner_app_id"], r["sha256"],
                              int(r["size"]), r["mime_type"], r["status"], None, r["created_at"], r.get("external_key"))

    def delete_user(self, domain: str, user: str, remove_object=None) -> list[BlobRecord]:
        rows = [self._blob_for_delete(r) for r in self.db.fetch_all(
            f"SELECT * FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))]
        if remove_object is not None:
            for blob in rows:
                remove_object(blob)
        self.db.execute(f"DELETE FROM {self.t} WHERE account_domain=%s AND user_id=%s", (domain, user))
        return rows


class MySQLDeletionRepo:
    def __init__(self, db: MySQL):
        self.db = db
        self.t = db.table("deletions")

    def save(self, d: dict[str, Any]) -> None:
        self.db.execute(f"INSERT INTO {self.t} (deletion_id, body, created_ms) VALUES (%s,%s,%s) "
                        f"ON DUPLICATE KEY UPDATE body=VALUES(body)", (d["deletion_id"], dumps(d), now_ms()))

    def get(self, deletion_id: str) -> dict[str, Any] | None:
        r = self.db.fetch_one(f"SELECT body FROM {self.t} WHERE deletion_id=%s", (deletion_id,))
        return loads(r["body"]) if r else None
