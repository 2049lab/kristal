"""文件内容放在 S3：调用方拿签名地址直传（docs/internals/infrastructure.md），服务端只校验大小、按需读取；
登记的外部对象（:register）直接读调用方的 key，不删它。"""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Any, BinaryIO, Iterable

from kristal.domain.errors import too_large
from kristal.domain.models import BlobRecord
from kristal.infrastructure.clients.s3 import S3


class S3BlobStorage:
    def __init__(self, s3: S3):
        self.s3 = s3

    def _key(self, blob: BlobRecord) -> str:
        return blob_object_key(self.s3, blob)

    def upload_url(self, blob: BlobRecord) -> dict[str, Any]:
        url, headers = self.s3.presign_put(self._key(blob), blob.mime_type)
        return {"method": "PUT", "url": url, "headers": headers}

    def download_url(self, blob: BlobRecord) -> str:
        return self.s3.presign_get(self._key(blob))

    def location(self, blob: BlobRecord) -> dict[str, str]:
        return {"bucket": self.s3.bucket_name, "object_key": self._key(blob)}

    def size_of(self, blob: BlobRecord) -> int | None:
        meta = self.s3.head(self._key(blob))
        return None if meta is None else int(meta["size"])

    def read(self, blob: BlobRecord) -> bytes | None:
        """整文件读进内存只给小文件用（如截片段前的兜底）；:complete 的哈希校验走 sha256_of（流式）。"""
        return None

    def sha256_of(self, blob: BlobRecord) -> str | None:
        return self.s3.sha256(self._key(blob))

    def write(self, blob: BlobRecord, data: bytes) -> None:
        self.s3.put_bytes(self._key(blob), data, blob.mime_type)

    def write_stream(self, blob: BlobRecord, chunks: Iterable[bytes],
                     max_bytes: int | None = None) -> tuple[int, str]:
        size = 0
        h = hashlib.sha256()
        with tempfile.SpooledTemporaryFile(max_size=4 << 20) as tmp:
            for part in chunks:
                if not part:
                    continue
                size += len(part)
                if max_bytes is not None and size > max_bytes:
                    raise too_large("文件超过大小限制", limit=max_bytes)
                tmp.write(part)
                h.update(part)
            tmp.seek(0)
            self.s3.client.upload_fileobj(tmp, self.s3.bucket_name, self._key(blob),
                                          ExtraArgs={"ContentType": blob.mime_type})
        return size, h.hexdigest()

    def open_read(self, blob: BlobRecord) -> BinaryIO | None:
        from botocore.exceptions import ClientError
        try:
            return self.s3.client.get_object(Bucket=self.s3.bucket_name, Key=self._key(blob))["Body"]
        except ClientError as e:
            if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (403, 404) or \
                    e.response.get("Error", {}).get("Code") in ("403", "404", "NoSuchKey", "NotFound", "AccessDenied"):
                return None
            raise

    def local_path(self, blob: BlobRecord) -> Path | None:
        return None

    def remove(self, blob: BlobRecord) -> None:
        if blob.external_key:   # 登记的外部对象归调用方管：只删服务这边的记录
            return
        self.s3.delete(self._key(blob))

    def external_size(self, key: str) -> int | None:
        """不存在、或没有权限读都算读不到（S3.head）。"""
        meta = self.s3.head(key)
        return None if meta is None else int(meta["size"])

    def protected(self, key: str) -> bool | None:
        return key.startswith(self.s3.prefix) if self.s3.prefix else None


def blob_object_key(s3: S3, blob: BlobRecord) -> str:
    """文件内容在 S3 上的 key：登记的外部对象用它自己的 key，上传的按 blobs/账号域/用户/blob_id。"""
    return blob.external_key or s3.object_key("blobs", blob.account_domain, blob.user_id, blob.blob_id)
