"""采集（ODS）的仓储接口：Item、文件元数据、文件内容、删除任务。实现在 infrastructure（内存 / MySQL / S3）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Protocol, Sequence

from ..models import BlobRecord, ItemRecord, StageStatus


def blob_refs(obj: Any) -> list[str]:
    """递归找出 `{"ref": {"blob_id": ...}}` 里的文件 ID：Item 引用了哪些文件。"""
    found: list[str] = []
    if isinstance(obj, dict):
        ref = obj.get("ref")
        if isinstance(ref, dict) and isinstance(ref.get("blob_id"), str):
            found.append(ref["blob_id"])
        for v in obj.values():
            found += blob_refs(v)
    elif isinstance(obj, list):
        for v in obj:
            found += blob_refs(v)
    return list(dict.fromkeys(found))


@dataclass(frozen=True)
class CatalogRow:
    owner_app_id: str
    kind: str
    subtype: str
    visibility: str
    count: int
    first_at: str
    last_at: str


class ItemRepo(Protocol):
    """读取方法默认过滤删除墓碑（`ItemRecord.deleted`）：墓碑对所有读取都“不存在”。只有 T1/T2 的调谐查询（unreceived、
    unsettled、unsettled_of_user、巡检）和显式传 `with_deleted=True` 的调用能看到它（internals/storage.md）。"""

    def get(self, account_domain: str, user_id: str, item_id: str,
            with_deleted: bool = False) -> ItemRecord | None: ...
    def get_many(self, account_domain: str, user_id: str, item_ids: Sequence[str]) -> dict[str, ItemRecord]: ...
    def find(self, account_domain: str, user_id: str, app_id: str, kind: str, external_id: str,
             with_deleted: bool = False) -> ItemRecord | None: ...

    def thread_sibling(self, account_domain: str, user_id: str, app_id: str, thread_id: str,
                       exclude: str | None) -> ItemRecord | None: ...

    def insert(self, rec: ItemRecord) -> bool:
        """幂等键 (账号域, 用户, app, kind, external_id) 已存在时返回 False，调用方改走更新。"""

    def update(self, rec: ItemRecord, expected_version: int) -> bool:
        """整行保存，条件是库里的 version 仍是 expected_version（乐观并发）；失败返回 False，调用方重读重试。"""

    def supports_tombstones(self) -> bool:
        """库里有没有墓碑列（改表之前代码就能上线：没有时已入素材线的原文不能删）。"""

    def delete_unattached(self, rec: ItemRecord) -> bool:
        """物理删除还没归入素材线的原文（连同文件引用），条件是库里的版本仍是 rec.version、仍未归入素材线；
        不满足（T1 刚把它挂上素材线、被覆盖、已删除）返回 False，调用方重读重试。"""

    def of_user(self, account_domain: str, user_id: str, owner_app_id: str | None = None) -> list[ItemRecord]: ...
    def page_of_owner(self, account_domain: str, user_id: str, owner_app_id: str, after_item_id: str, limit: int,
                      kinds: Sequence[str] = (), external_ids: Sequence[str] = ()) -> list[ItemRecord]:
        """这个 app 写入的原文，按 item_id 升序取 after_item_id 之后的一页（游标分页，不一次读全量）；
        kinds、external_ids 不为空时下推到查询里。"""
    def list_light(self, account_domain: str, user_id: str, *, owner_app_ids: Sequence[str] = (),
                   kinds: Sequence[str] = (), thread_ids: Sequence[str] = (),
                   external_ids: Sequence[str] = ()) -> list[ItemRecord]:
        """按用户和可下推条件读取轻量原文元信息（不含大体积 payload），供条件检索、跨时区时间排序和分页使用。"""
    def referencing_blob(self, account_domain: str, user_id: str, blob_id: str) -> list[ItemRecord]: ...
    def link_blobs(self, account_domain: str, user_id: str, item_id: str, blob_ids: Sequence[str]) -> None:
        """把观察层从该原文派生出的子文件（如 PDF 提取插图、视频关键帧）关联回母 Item，自动继承读取权限与删除回收。"""
    def blobs_of_item(self, account_domain: str, user_id: str, item_id: str) -> list[str]:
        """返回该原文关联的全部 blob_id（含 payload 直接引用与观察层派生的子文件）。"""
    def catalog(self, account_domain: str, user_id: str) -> list[CatalogRow]: ...
    def delete_user(self, account_domain: str, user_id: str) -> list[str]: ...

    def set_segmenting(self, rec: ItemRecord, status: StageStatus, observation_id: str | None = None) -> bool:
        """只推进分段状态（和所属素材线），不整行写回：T1 读出原文到写回之间，别处改的字段（密级、T2 记的进度）不会被
        旧值盖掉。条件是库里的版本和分段状态都还是 rec 读出时的值；成功后 rec 同步成新值，失败返回 False。"""

    def unreceived(self, account_domain: str, user_id: str, observation_id: str) -> list[ItemRecord]:
        """这条素材线上 received_version < version 的原文（新写入的、被覆盖的、要重新生成的）。"""

    def of_observation(self, account_domain: str, user_id: str, observation_id: str) -> list[ItemRecord]:
        """这条素材线上的全部原文（说话人身份变了时回填之前的句子用；不含墓碑）。"""

    def unsettled(self, account_domain: str, user_id: str, observation_id: str) -> list[ItemRecord]:
        """这条素材线上还没有结论的原文：unreceived 的（含墓碑），加上分段状态还是 running 的。T2 每次把它们全部调谐一遍。"""

    def unsettled_of_user(self, account_domain: str, user_id: str) -> list[ItemRecord]:
        """这个用户名下分段状态尚处于 pending / running 或 received_version < version 的全部原文。"""


class BlobRepo(Protocol):
    def get(self, blob_id: str) -> BlobRecord | None: ...
    def find_ready(self, account_domain: str, user_id: str, app_id: str, sha256: str) -> BlobRecord | None: ...
    def find_external(self, account_domain: str, user_id: str, app_id: str, key: str) -> BlobRecord | None: ...
    def supports_external(self) -> bool:
        """存储里能不能记外部对象（MySQL 加列之前为 False）。"""
    def save(self, blob: BlobRecord) -> None: ...
    def delete(self, blob_id: str) -> None: ...
    def delete_user(self, account_domain: str, user_id: str, remove_object: Any = None) -> list[BlobRecord]: ...


class BlobStorage(Protocol):
    """文件内容：内存 mock OSS 或真实 OSS（直传签名地址）。"""

    def upload_url(self, blob: BlobRecord) -> dict[str, Any]: ...
    def download_url(self, blob: BlobRecord) -> str: ...
    def location(self, blob: BlobRecord) -> dict[str, str]: ...
    def size_of(self, blob: BlobRecord) -> int | None: ...
    def read(self, blob: BlobRecord) -> bytes | None: ...
    def sha256_of(self, blob: BlobRecord) -> str | None:
        """文件内容的 SHA-256（十六进制小写）；不存在为 None。实现要流式计算，不把整个文件读进内存。"""
    def write(self, blob: BlobRecord, data: bytes) -> None: ...
    def write_stream(self, blob: BlobRecord, chunks: Iterable[bytes],
                     max_bytes: int | None = None) -> tuple[int, str]:
        """流式写入分块数据并返回 (字节数, sha256)，超 max_bytes 时中止并清理临时文件。"""
    def open_read(self, blob: BlobRecord) -> BinaryIO | None:
        """返回可读的二进制文件流（调用方负责关闭 / with 使用）；不存在时为 None。"""
    def local_path(self, blob: BlobRecord) -> Path | None:
        """本地磁盘存储时返回只读文件路径，对象存储或内存存储返回 None。"""
    def remove(self, blob: BlobRecord) -> None:
        """删文件内容。登记的外部对象（external_key）不归服务管，实现必须跳过。"""
    def external_size(self, key: str) -> int | None:
        """外部对象的大小；不存在或读不到为 None。只读元信息，不下载。"""
    def protected(self, key: str) -> bool | None:
        """key 是不是落在服务自己的存储前缀下（不许登记）；没配前缀、分不清时为 None（不启用登记）。"""


class DeletionRepo(Protocol):
    def save(self, deletion: dict[str, Any]) -> None: ...
    def get(self, deletion_id: str) -> dict[str, Any] | None: ...
