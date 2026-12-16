"""文件：docs/api.md §3。"""

from __future__ import annotations

from typing import Protocol

from pydantic import Field

from ..common import Access, Caller, Model, Out
from ..objects import BlobOut


class BlobCreateRequest(Model):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)
    mime_type: str
    name: str | None = None


class BlobsBatchCreateRequest(Model):
    blobs: list[BlobCreateRequest] = Field(min_length=1)


class BlobRegisterRequest(Model):
    key: str = Field(min_length=1, max_length=1024)
    mime_type: str = Field(min_length=1)
    name: str | None = None


class BlobRegisterResponse(BlobOut):
    pass


class UploadTarget(Out):
    method: str
    url: str
    headers: dict[str, str]
    expires_at: str


class BlobCreateResponse(Out):
    blob_id: str
    status: str
    upload: UploadTarget | None = None


class BlobsBatchCreateResponse(Out):
    results: list[BlobCreateResponse]


class BlobCompleteResponse(Out):
    blob_id: str
    status: str


class DownloadTarget(Out):
    url: str
    expires_at: str


class BlobGetResponse(BlobOut):
    download: DownloadTarget


class BlobService(Protocol):
    def create(self, caller: Caller, req: BlobCreateRequest) -> dict: ...
    def create_batch(self, caller: Caller, req: BlobsBatchCreateRequest) -> dict: ...
    def complete(self, caller: Caller, blob_id: str) -> dict: ...
    def register(self, caller: Caller, req: BlobRegisterRequest) -> dict: ...
    def get(self, caller: Caller, blob_id: str, access: Access) -> dict: ...
    # mock OSS：接收上传、提供下载，真实环境由 OSS 承担
    def oss_put(self, blob_id: str, body: bytes) -> None: ...
    def oss_get(self, blob_id: str) -> tuple[bytes, str]: ...
