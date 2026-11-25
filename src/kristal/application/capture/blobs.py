"""文件：申请上传 → PUT 到 OSS（或 mock OSS）→ 通知完成 → 被 Item 引用（docs/api.md §3）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from kristal.api.capture.blobs import BlobCreateRequest, BlobRegisterRequest
from kristal.api.common import Access, Caller
from kristal.domain import timeutil
from kristal.domain.access.reading import Decision, view_item
from kristal.domain.errors import conflict, forbidden, not_found, not_implemented, schema_invalid, too_large
from kristal.domain.models import BlobRecord
from kristal.infrastructure.telemetry.logs import step

from ..support import AppContext, audit, now_iso, read_ctx, reader_app, require_scope, require_user

MAX_BLOB_BYTES = 200 * 1024 * 1024


def _in(minutes: int) -> str:
    return timeutil.iso(datetime.now(timezone.utc) + timedelta(minutes=minutes))


class BlobAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def create(self, caller: Caller, req: BlobCreateRequest) -> dict:
        require_scope(caller, "blobs:write")
        domain, user = require_user(caller)
        if req.size > MAX_BLOB_BYTES:
            raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
        same = self.ctx.blobs.find_ready(domain, user, caller.app_id, req.sha256)
        if same is not None:  # 同 app 同用户传过相同文件：直接复用
            return {"blob_id": same.blob_id, "status": "ready"}
        blob = BlobRecord(self.ctx.ids.next("blob"), domain, user, caller.app_id, req.sha256, req.size,
                          req.mime_type, "pending", req.name, now_iso())
        self.ctx.blobs.save(blob)
        return {"blob_id": blob.blob_id, "status": "pending",
                "upload": {**self.ctx.blob_storage.upload_url(blob), "expires_at": _in(15)}}

    def register(self, caller: Caller, req: BlobRegisterRequest) -> dict:
        """登记调用方已经放在对象存储（S3）上的对象（同一个 bucket）：触达一次确认存在，不拷贝；服务自己的前缀不许登记。"""
        require_scope(caller, "blobs:write")
        domain, user = require_user(caller)
        key = req.key.strip().lstrip("/")
        if not key or "\\" in key or any(p in ("", ".", "..") for p in key.split("/")):
            raise schema_invalid("key 不合法：不能为空、不能有空段、. 或 ..", "$.key")
        mine = self.ctx.blob_storage.protected(key)
        if mine is None or not self.ctx.blobs.supports_external():
            raise not_implemented("这个部署没有启用外部对象登记")
        if mine:
            raise forbidden("不能登记服务自己存储前缀下的对象")
        same = self.ctx.blobs.find_external(domain, user, caller.app_id, key)
        if same is not None:
            return same.to_dict()
        size = self.ctx.blob_storage.external_size(key)
        if size is None:
            raise schema_invalid("对象不存在或读不到，请确认 key 和读取权限", "$.key")
        if size > MAX_BLOB_BYTES:
            raise too_large("文件超过大小限制", limit=MAX_BLOB_BYTES)
        blob = BlobRecord(self.ctx.ids.next("blob"), domain, user, caller.app_id, "", size, req.mime_type, "ready",
                          req.name, now_iso(), external_key=key)
        self.ctx.blobs.save(blob)
        return blob.to_dict()

    def _own_blob(self, caller: Caller, blob_id: str) -> BlobRecord:
        domain, user = require_user(caller)
        b = self.ctx.blobs.get(blob_id)
        if b is None or (b.account_domain, b.user_id) != (domain, user) or b.owner_app_id != caller.app_id:
            raise not_found("文件不存在")
        return b

    def complete(self, caller: Caller, blob_id: str) -> dict:
        require_scope(caller, "blobs:write")
        b = self._own_blob(caller, blob_id)
        if b.status == "ready":
            return {"blob_id": b.blob_id, "status": "ready"}
        size = self.ctx.blob_storage.size_of(b)
        if size is None:
            step("上传完成", f"对象存储上没有找到文件 {b.blob_id}", _level="WARNING", blob=b)
            raise conflict("对象存储上没有找到文件，请先上传")
        sha = self.ctx.blob_storage.sha256_of(b)
        if size != b.size or sha != b.sha256:
            self.ctx.blob_storage.remove(b)
            step("上传完成", f"文件 {b.blob_id} 的大小或哈希和申请时不一致，删掉对象、要求重新申请", _level="WARNING", blob=b,
                 actual_size=size, actual_sha256=sha)
            raise conflict("文件哈希或大小和申请时不一致，请重新申请上传")
        b.status = "ready"
        self.ctx.blobs.save(b)
        step("上传完成", f"文件 {b.blob_id} 校验通过（{size} 字节），状态 ready", blob=b)
        return {"blob_id": b.blob_id, "status": "ready"}

    def get(self, caller: Caller, blob_id: str, access: Access) -> dict:
        require_scope(caller, "blobs:read")
        domain, user = require_user(caller)
        b = self.ctx.blobs.get(blob_id)
        if b is None or (b.account_domain, b.user_id) != (domain, user):
            raise not_found("文件不存在")
        reader = reader_app(self.ctx, caller)
        refs = self.ctx.items.referencing_blob(domain, user, blob_id)
        if not refs:
            ok = b.owner_app_id == caller.app_id
        else:  # 能读引用它的任意一条原文，就能读这个文件
            settings = self.ctx.permissions.of_user(domain, user)
            rc = read_ctx(reader, access)
            ok = any(view_item(i, settings, rc).decision is Decision.ALLOW for i in refs)
        if not ok:
            raise not_found("文件不存在")
        audit(self.ctx, caller, "blobs.get", "allow", [blob_id], access, owners=[b.owner_app_id])
        return {**b.to_dict(), "download": {"url": self.ctx.blob_storage.download_url(b), "expires_at": _in(60)}}

    # ----- mock OSS（只在没配 OSS 时挂路由）-----
    def _check_url(self, method: str, blob_id: str, expires: str | None, sig: str | None) -> None:
        verify = getattr(self.ctx.blob_storage, "verify", None)
        if verify is None or not verify(method, blob_id, expires, sig):
            raise not_found("地址无效或已过期")

    def oss_put(self, blob_id: str, body: bytes, expires: str | None = None, sig: str | None = None) -> None:
        self._check_url("PUT", blob_id, expires, sig)
        b = self.ctx.blobs.get(blob_id)
        if b is None or b.status != "pending":
            raise not_found("上传地址无效")
        self.ctx.blob_storage.write(b, body)

    def oss_get(self, blob_id: str, expires: str | None = None, sig: str | None = None) -> tuple[bytes, str]:
        self._check_url("GET", blob_id, expires, sig)
        b = self.ctx.blobs.get(blob_id)
        data = self.ctx.blob_storage.read(b) if b and b.status == "ready" else None
        if data is None:
            raise not_found("文件不存在")
        return data, b.mime_type
