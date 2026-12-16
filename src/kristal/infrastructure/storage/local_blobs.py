"""本地目录上的文件存储：单机部署没配 S3 时用。上传、下载地址和内存实现一样指向本服务带签名的 /files/{blob_id}，
内容落在 {目录}/blobs/{blob_id}，重启不丢。登记外部对象时，key 是相对 {目录}/external/ 的路径。"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import BinaryIO, Iterable

from kristal.domain.errors import too_large
from kristal.domain.models import BlobRecord
from kristal.infrastructure.memory.capture import MemoryBlobStorage


class _ExternalDir:
    """“调用方自己的对象”放在 {目录}/external/ 下：mock 数据加载时往里写演示用的对象（和内存 mock 的 external 同一个用法）。"""

    def __init__(self, owner: "LocalBlobStorage"):
        self.owner = owner

    def __setitem__(self, key: str, data: bytes) -> None:
        p = self.owner._external(key)
        if p is None:
            raise ValueError(f"对象 key 不合法：{key!r}")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def get(self, key: str, default: bytes | None = None) -> bytes | None:
        p = self.owner._external(key)
        return p.read_bytes() if p is not None and p.is_file() else default


class LocalBlobStorage(MemoryBlobStorage):
    def __init__(self, root: str | Path, public_base_url: str):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        super().__init__(public_base_url, self._load_secret())
        (self.root / "blobs").mkdir(parents=True, exist_ok=True)
        (self.root / "external").mkdir(parents=True, exist_ok=True)
        self.external = _ExternalDir(self)  # type: ignore[assignment]

    def _load_secret(self) -> bytes:
        """地址签名的密钥存在数据目录里（只有本用户可读）：重启后已经发出去的地址照样有效。"""
        p = self.root / ".url_secret"
        if not p.is_file():
            import secrets
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32))
        return p.read_bytes()

    def _own(self, blob: BlobRecord) -> Path:
        return self.root / "blobs" / blob.blob_id

    def _external(self, key: str) -> Path | None:
        p = (self.root / "external" / key).resolve()
        return p if p.is_relative_to((self.root / "external").resolve()) else None   # 不许 .. 逃出目录

    def _path(self, blob: BlobRecord) -> Path | None:
        return self._external(blob.external_key) if blob.external_key else self._own(blob)

    def location(self, blob: BlobRecord) -> dict[str, str]:
        return {"bucket": "local", "object_key": blob.external_key or f"blobs/{blob.blob_id}"}

    def read(self, blob: BlobRecord) -> bytes | None:
        p = self._path(blob)
        return p.read_bytes() if p is not None and p.is_file() else None

    def size_of(self, blob: BlobRecord) -> int | None:
        p = self._path(blob)
        return p.stat().st_size if p is not None and p.is_file() else None

    def sha256_of(self, blob: BlobRecord) -> str | None:
        p = self._path(blob)
        if p is None or not p.is_file():
            return None
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for part in iter(lambda: f.read(1 << 20), b""):
                h.update(part)
        return h.hexdigest()

    def write(self, blob: BlobRecord, data: bytes) -> None:
        p = self._own(blob)
        tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)    # 先写临时文件再改名：读到的要么是旧的要么是完整的新文件

    def write_stream(self, blob: BlobRecord, chunks: Iterable[bytes],
                     max_bytes: int | None = None) -> tuple[int, str]:
        p = self._own(blob)
        tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        size = 0
        h = hashlib.sha256()
        try:
            with open(tmp, "wb") as f:
                for part in chunks:
                    if not part:
                        continue
                    size += len(part)
                    if max_bytes is not None and size > max_bytes:
                        raise too_large("文件超过大小限制", limit=max_bytes)
                    f.write(part)
                    h.update(part)
            os.replace(tmp, p)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return size, h.hexdigest()

    def open_read(self, blob: BlobRecord) -> BinaryIO | None:
        p = self._path(blob)
        return open(p, "rb") if p is not None and p.is_file() else None

    def local_path(self, blob: BlobRecord) -> Path | None:
        p = self._path(blob)
        return p if p is not None and p.is_file() else None

    def remove(self, blob: BlobRecord) -> None:
        if blob.external_key:   # 登记的外部对象归调用方管
            return
        self._own(blob).unlink(missing_ok=True)

    def external_size(self, key: str) -> int | None:
        p = self._external(key)
        return p.stat().st_size if p is not None and p.is_file() else None
