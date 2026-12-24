"""采集仓储的内存实现。"""

from __future__ import annotations

import copy
import hashlib
import hmac
import io
import secrets
import threading
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Sequence

from kristal.domain import timeutil
from kristal.domain.capture.repositories import CatalogRow, blob_refs
from kristal.domain.errors import too_large
from kristal.domain.models import BlobRecord, ItemRecord, Stage, StageStatus


class MemoryItemRepo:
    """读取方法默认过滤删除墓碑（ItemRepo 的约定）；_mine 含墓碑，_live 不含。"""

    def __init__(self) -> None:
        self._items: dict[str, ItemRecord] = {}
        self._derived_blobs: dict[str, set[str]] = defaultdict(set)
        self._lock = threading.RLock()

    def _mine(self, domain: str, user: str):
        return [i for i in self._items.values() if (i.account_domain, i.user_id) == (domain, user)]

    def _live(self, domain: str, user: str):
        return [i for i in self._mine(domain, user) if not i.deleted]

    def supports_tombstones(self) -> bool:
        return True

    def get(self, domain: str, user: str, item_id: str, with_deleted: bool = False) -> ItemRecord | None:
        with self._lock:
            i = self._items.get(item_id)
            if i is None or (i.account_domain, i.user_id) != (domain, user) or (i.deleted and not with_deleted):
                return None
            return copy.deepcopy(i)

    def get_many(self, domain: str, user: str, item_ids: Sequence[str]) -> dict[str, ItemRecord]:
        out = {}
        for iid in item_ids:
            rec = self.get(domain, user, iid)
            if rec:
                out[iid] = rec
        return out

    def find(self, domain: str, user: str, app_id: str, kind: str, external_id: str,
             with_deleted: bool = False) -> ItemRecord | None:
        with self._lock:
            hit = next((i for i in (self._mine if with_deleted else self._live)(domain, user)
                        if (i.owner_app_id, i.kind, i.external_id) == (app_id, kind, external_id)), None)
            return copy.deepcopy(hit) if hit else None

    def thread_sibling(self, domain: str, user: str, app_id: str, thread_id: str,
                       exclude: str | None) -> ItemRecord | None:
        with self._lock:
            hit = next((i for i in self._live(domain, user) if i.owner_app_id == app_id and i.thread_id == thread_id
                        and i.item_id != exclude), None)
            return copy.deepcopy(hit) if hit else None

    def insert(self, rec: ItemRecord) -> bool:
        with self._lock:
            if self.find(rec.account_domain, rec.user_id, rec.owner_app_id, rec.kind, rec.external_id,
                         with_deleted=True) is not None:
                return False
            self._items[rec.item_id] = copy.deepcopy(rec)
            return True

    def update(self, rec: ItemRecord, expected_version: int) -> bool:
        with self._lock:
            cur = self._items.get(rec.item_id)
            if cur is None or cur.version != expected_version:
                return False
            self._items[rec.item_id] = copy.deepcopy(rec)
            if rec.deleted:
                self._derived_blobs.pop(rec.item_id, None)
            return True

    def put(self, rec: ItemRecord) -> None:
        """无条件写入（加载 mock 数据、T2 推进进度用）。"""
        with self._lock:
            self._items[rec.item_id] = copy.deepcopy(rec)

    def delete_unattached(self, rec: ItemRecord) -> bool:
        with self._lock:
            cur = self._items.get(rec.item_id)
            if cur is None or (cur.account_domain, cur.user_id) != (rec.account_domain, rec.user_id) \
                    or cur.version != rec.version or cur.observation_id is not None:
                return False
            del self._items[rec.item_id]
            self._derived_blobs.pop(rec.item_id, None)
            return True

    def of_user(self, domain: str, user: str, owner_app_id: str | None = None) -> list[ItemRecord]:
        with self._lock:
            return [copy.deepcopy(i) for i in self._live(domain, user)
                    if owner_app_id is None or i.owner_app_id == owner_app_id]

    def page_of_owner(self, domain, user, owner_app_id, after_item_id, limit, kinds=(), external_ids=()):
        with self._lock:
            rows = sorted((i for i in self._live(domain, user) if i.owner_app_id == owner_app_id
                           and i.item_id > after_item_id and (not kinds or i.kind in kinds)
                           and (not external_ids or i.external_id in external_ids)), key=lambda i: i.item_id)
            return [copy.deepcopy(i) for i in rows[:limit]]

    def list_light(self, domain: str, user: str, *, owner_app_ids: Sequence[str] = (), kinds: Sequence[str] = (),
                   thread_ids: Sequence[str] = (), external_ids: Sequence[str] = ()) -> list[ItemRecord]:
        with self._lock:
            return [replace(copy.deepcopy(i), payload={}) for i in self._live(domain, user)
                    if (not owner_app_ids or i.owner_app_id in owner_app_ids)
                    and (not kinds or str(i.kind) in kinds or i.kind in kinds)
                    and (not thread_ids or i.thread_id in thread_ids)
                    and (not external_ids or i.external_id in external_ids)]

    def referencing_blob(self, domain: str, user: str, blob_id: str) -> list[ItemRecord]:
        with self._lock:
            return [copy.deepcopy(i) for i in self._live(domain, user)
                    if blob_id in blob_refs(i.payload) or blob_id in self._derived_blobs.get(i.item_id, ())]

    def link_blobs(self, domain: str, user: str, item_id: str, blob_ids: Sequence[str]) -> None:
        with self._lock:
            i = self._items.get(item_id)
            if i is not None and not i.deleted and (i.account_domain, i.user_id) == (domain, user):
                self._derived_blobs[item_id].update(b for b in blob_ids if b)

    def blobs_of_item(self, domain: str, user: str, item_id: str) -> list[str]:
        with self._lock:
            i = self._items.get(item_id)
            if i is None or i.deleted or (i.account_domain, i.user_id) != (domain, user):
                return []
            return list(dict.fromkeys([*blob_refs(i.payload), *sorted(self._derived_blobs.get(item_id, ()))]))

    def catalog(self, domain: str, user: str) -> list[CatalogRow]:
        with self._lock:
            groups: dict[tuple, list[ItemRecord]] = defaultdict(list)
            for i in self._live(domain, user):
                groups[(i.owner_app_id, i.kind, i.subtype, i.visibility)].append(i)
            return [CatalogRow(o, str(k), s, str(v), len(xs), min((x.occurred_at for x in xs), key=timeutil.ts_key),
                               max((x.occurred_at for x in xs), key=timeutil.ts_key))
                    for (o, k, s, v), xs in sorted(groups.items())]

    def delete_user(self, domain: str, user: str) -> list[str]:
        with self._lock:
            ids = [i.item_id for i in self._mine(domain, user)]
            for iid in ids:
                del self._items[iid]
                self._derived_blobs.pop(iid, None)
            return ids

    def set_segmenting(self, rec: ItemRecord, status: StageStatus, observation_id: str | None = None) -> bool:
        with self._lock:
            cur = self._items.get(rec.item_id)
            if cur is None or cur.version != rec.version or \
                    cur.processing.get(Stage.SEGMENTING) != rec.processing.get(Stage.SEGMENTING):
                return False
            for x in (cur, rec):
                x.processing[Stage.SEGMENTING] = status
                x.observation_id = observation_id or x.observation_id
            return True

    def unreceived(self, domain: str, user: str, observation_id: str) -> list[ItemRecord]:
        with self._lock:
            return [copy.deepcopy(i) for i in self._mine(domain, user)
                    if i.observation_id == observation_id and i.received_version < i.version]

    def of_observation(self, domain: str, user: str, observation_id: str) -> list[ItemRecord]:
        with self._lock:
            return [copy.deepcopy(i) for i in self._live(domain, user) if i.observation_id == observation_id]

    def unsettled(self, domain: str, user: str, observation_id: str) -> list[ItemRecord]:
        with self._lock:
            return [copy.deepcopy(i) for i in self._mine(domain, user) if i.observation_id == observation_id and (
                i.received_version < i.version or i.processing.get(Stage.SEGMENTING) == StageStatus.RUNNING)]

    def unsettled_of_user(self, domain: str, user: str) -> list[ItemRecord]:
        with self._lock:
            return [copy.deepcopy(i) for i in self._mine(domain, user) if (
                i.processing.get(Stage.SEGMENTING) not in (StageStatus.SKIPPED, StageStatus.FAILED)
                and (i.received_version < i.version
                     or i.processing.get(Stage.SEGMENTING) in (StageStatus.PENDING, StageStatus.RUNNING)))]


class MemoryBlobRepo:
    def __init__(self) -> None:
        self._blobs: dict[str, BlobRecord] = {}
        self._lock = threading.RLock()

    def get(self, blob_id: str) -> BlobRecord | None:
        with self._lock:
            b = self._blobs.get(blob_id)
            return copy.deepcopy(b) if b else None

    def find_ready(self, domain: str, user: str, app_id: str, sha256: str) -> BlobRecord | None:
        with self._lock:
            hit = next((b for b in self._blobs.values() if (b.account_domain, b.user_id, b.owner_app_id, b.sha256,
                                                            b.status) == (domain, user, app_id, sha256, "ready")), None)
            return copy.deepcopy(hit) if hit else None

    def find_external(self, domain: str, user: str, app_id: str, key: str) -> BlobRecord | None:
        with self._lock:
            hit = next((b for b in self._blobs.values() if (b.account_domain, b.user_id, b.owner_app_id,
                                                            b.external_key) == (domain, user, app_id, key)), None)
            return copy.deepcopy(hit) if hit else None

    def supports_external(self) -> bool:
        return True

    def save(self, blob: BlobRecord) -> None:
        with self._lock:
            self._blobs[blob.blob_id] = copy.deepcopy(blob)

    def delete(self, blob_id: str) -> None:
        with self._lock:
            self._blobs.pop(blob_id, None)

    def delete_user(self, domain: str, user: str, remove_object=None) -> list[BlobRecord]:
        with self._lock:
            gone = [copy.deepcopy(b) for b in self._blobs.values() if (b.account_domain, b.user_id) == (domain, user)]
        if remove_object is not None:
            for b in gone:
                remove_object(b)
        with self._lock:
            for b in gone:
                self._blobs.pop(b.blob_id, None)
            return gone


class MemoryBlobStorage:
    """进程内的文件存储（单测、内存模式）：内容放在进程内存里，上传、下载地址指向本服务的 /files/{blob_id}。
    地址和 S3 的预签名地址一样带过期时间和签名（HMAC，密钥只在服务端），拿到 blob_id 也不能直接读写。
    external 是“调用方自己的对象”（key → 内容），给登记外部对象用；服务自己的前缀是 PREFIX。"""

    PREFIX = "kristal/"
    UPLOAD_TTL, DOWNLOAD_TTL = 15 * 60, 60 * 60   # 和接口返回的 expires_at 一致

    def __init__(self, public_base_url: str, secret: bytes | None = None):
        self.base = public_base_url.rstrip("/")
        self._secret = secret or secrets.token_bytes(32)
        self._data: dict[str, bytes] = {}
        self.external: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def _sig(self, method: str, blob_id: str, expires: int) -> str:
        return hmac.new(self._secret, f"{method}\n{blob_id}\n{expires}".encode(), hashlib.sha256).hexdigest()[:40]

    def _signed(self, method: str, blob_id: str, ttl: int) -> str:
        exp = int(time.time()) + ttl
        return f"{self.base}/files/{blob_id}?expires={exp}&sig={self._sig(method, blob_id, exp)}"

    def verify(self, method: str, blob_id: str, expires: str | None, sig: str | None) -> bool:
        """上传、下载地址的签名对、没过期。"""
        try:
            exp = int(expires or "")
        except ValueError:
            return False
        return exp >= time.time() and hmac.compare_digest(self._sig(method, blob_id, exp), sig or "")

    def upload_url(self, blob: BlobRecord) -> dict[str, Any]:
        return {"method": "PUT", "url": self._signed("PUT", blob.blob_id, self.UPLOAD_TTL),
                "headers": {"Content-Type": blob.mime_type}}

    def download_url(self, blob: BlobRecord) -> str:
        return self._signed("GET", blob.blob_id, self.DOWNLOAD_TTL)

    def location(self, blob: BlobRecord) -> dict[str, str]:
        return {"bucket": "mock", "object_key": blob.external_key or f"{self.PREFIX}{blob.blob_id}"}

    def size_of(self, blob: BlobRecord) -> int | None:
        data = self.read(blob)
        return None if data is None else len(data)

    def read(self, blob: BlobRecord) -> bytes | None:
        with self._lock:
            return self.external.get(blob.external_key) if blob.external_key else self._data.get(blob.blob_id)

    def sha256_of(self, blob: BlobRecord) -> str | None:
        data = self.read(blob)
        return None if data is None else hashlib.sha256(data).hexdigest()

    def write(self, blob: BlobRecord, data: bytes) -> None:
        with self._lock:
            self._data[blob.blob_id] = data

    def write_stream(self, blob: BlobRecord, chunks: Iterable[bytes],
                     max_bytes: int | None = None) -> tuple[int, str]:
        buf = bytearray()
        h = hashlib.sha256()
        for part in chunks:
            if not part:
                continue
            if max_bytes is not None and len(buf) + len(part) > max_bytes:
                raise too_large("文件超过大小限制", limit=max_bytes)
            buf.extend(part)
            h.update(part)
        self.write(blob, bytes(buf))
        return len(buf), h.hexdigest()

    def open_read(self, blob: BlobRecord) -> BinaryIO | None:
        data = self.read(blob)
        return None if data is None else io.BytesIO(data)

    def local_path(self, blob: BlobRecord) -> Path | None:
        return None

    def remove(self, blob: BlobRecord) -> None:
        if blob.external_key:   # 登记的外部对象归调用方管
            return
        with self._lock:
            self._data.pop(blob.blob_id, None)

    def external_size(self, key: str) -> int | None:
        with self._lock:
            data = self.external.get(key)
        return None if data is None else len(data)

    def protected(self, key: str) -> bool | None:
        return key.startswith(self.PREFIX)


class MemoryDeletionRepo:
    def __init__(self) -> None:
        self._d: dict[str, dict[str, Any]] = {}

    def save(self, deletion: dict[str, Any]) -> None:
        self._d[deletion["deletion_id"]] = copy.deepcopy(deletion)

    def get(self, deletion_id: str) -> dict[str, Any] | None:
        d = self._d.get(deletion_id)
        return copy.deepcopy(d) if d else None
