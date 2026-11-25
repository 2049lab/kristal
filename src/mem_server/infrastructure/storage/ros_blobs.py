"""文件内容放在 ROS：调用方拿签名地址直传（docs/internals/infrastructure.md），服务端只校验大小、按需读取；
登记的外部对象（:register）直接读调用方的 key，不删它。"""

from __future__ import annotations

from typing import Any

from mem_server.domain.models import BlobRecord
from mem_server.infrastructure.clients.ros import ROS


class RosBlobStorage:
    def __init__(self, ros: ROS):
        self.ros = ros

    def _key(self, blob: BlobRecord) -> str:
        return blob_object_key(self.ros, blob)

    def upload_url(self, blob: BlobRecord) -> dict[str, Any]:
        url, headers = self.ros.presign_put(self._key(blob), blob.mime_type)
        return {"method": "PUT", "url": url, "headers": headers}

    def download_url(self, blob: BlobRecord) -> str:
        return self.ros.presign_get(self._key(blob))

    def size_of(self, blob: BlobRecord) -> int | None:
        meta = self.ros.head(self._key(blob))
        return None if meta is None else int(meta["size"])

    def read(self, blob: BlobRecord) -> bytes | None:
        """整文件读进内存只给小文件用（如截片段前的兜底）；:complete 的哈希校验走 sha256_of（流式）。"""
        return None

    def sha256_of(self, blob: BlobRecord) -> str | None:
        return self.ros.sha256(self._key(blob))

    def write(self, blob: BlobRecord, data: bytes) -> None:
        self.ros.put_bytes(self._key(blob), data, blob.mime_type)

    def remove(self, blob: BlobRecord) -> None:
        if blob.external_key:   # 登记的外部对象归调用方管：只删服务这边的记录
            return
        self.ros.delete(self._key(blob))

    def external_size(self, key: str) -> int | None:
        """不存在、或没有权限读都算读不到（ROS.head）。"""
        meta = self.ros.head(key)
        return None if meta is None else int(meta["size"])

    def protected(self, key: str) -> bool | None:
        return key.startswith(self.ros.prefix) if self.ros.prefix else None


def blob_object_key(ros: ROS, blob: BlobRecord) -> str:
    """文件内容在 ROS 上的 key：登记的外部对象用它自己的 key，上传的按 blobs/账号域/用户/blob_id。"""
    return blob.external_key or ros.object_key("blobs", blob.account_domain, blob.user_id, blob.blob_id)
