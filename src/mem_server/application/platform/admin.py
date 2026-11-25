"""管理接口：平台注册和管理 app、密钥、标准类型、标准 origin，用户注销（docs/api.md §13）。"""

from __future__ import annotations

from mem_server.api.objects import AppIn, TypeDefinition
from mem_server.api.platform.admin import AppPatchRequest, OriginPutRequest, UserDeleteRequest
from mem_server.domain.errors import conflict, invalid_request, not_found
from mem_server.domain.models import App, KeyRecord
from mem_server.domain.scopes import valid_name
from mem_server.infrastructure.telemetry.logs import step

from ..support import AppContext, clamp_limit, now_iso, page
from .config import ConfigAppService


class AdminAppService:
    def __init__(self, ctx: AppContext, config: ConfigAppService):
        self.ctx = ctx
        self.config = config

    def _app(self, app_id: str) -> App:
        app = self.ctx.app(app_id)
        if app is None:
            raise not_found("app 不存在")
        return app

    def _new_key(self, app_id: str) -> KeyRecord:
        key = KeyRecord(self.ctx.ids.secret("ak"), self.ctx.ids.secret("sk"), app_id, "active", now_iso())
        self.ctx.apps.save_key(key)
        return key

    def register_app(self, req: AppIn) -> dict:
        if self.ctx.app(req.app_id) is not None:
            raise conflict("app_id 已存在")
        app = App(req.app_id, req.name, req.owner, req.account_domain or req.app_id, list(req.read_scopes),
                  req.trust, req.status)
        self.ctx.apps.save(app)
        key = self._new_key(app.app_id)
        return {**app.to_dict(), "ak": key.ak, "sk": key.sk}  # SK 只在这里出现一次

    def patch_app(self, app_id: str, req: AppPatchRequest) -> dict:
        app = self._app(app_id)
        for k, v in req.model_dump(exclude_none=True).items():
            setattr(app, k, v)
        self.ctx.apps.save(app)
        self.ctx.forget_app_name(app_id)
        return app.to_dict()

    def list_apps(self, account_domain: str | None, status: str | None, limit: int, cursor: str | None) -> dict:
        apps = [a for a in self.ctx.apps.list()
                if (not account_domain or a.account_domain == account_domain) and (not status or a.status == status)]
        chunk, nxt = page(apps, clamp_limit(limit), cursor)
        return {"apps": [a.to_dict() for a in chunk], "next_cursor": nxt}

    def get_app(self, app_id: str) -> dict:
        app = self._app(app_id)
        keys = [{"ak": k.ak, "status": k.status, "created_at": k.created_at} for k in self.ctx.apps.keys_of(app_id)]
        return {**app.to_dict(), "keys": keys}

    def add_key(self, app_id: str) -> dict:
        self._app(app_id)
        key = self._new_key(app_id)
        return {"ak": key.ak, "sk": key.sk}

    def disable_key(self, app_id: str, ak: str) -> None:
        key = self.ctx.apps.get_key(ak)
        if key is None or key.app_id != app_id:
            raise not_found("AK 不存在")
        active = [k for k in self.ctx.apps.keys_of(app_id) if k.status == "active"]
        if key.status == "active" and len(active) <= 1:
            raise conflict("不能停用最后一个可用的 AK")
        key.status = "disabled"
        self.ctx.apps.save_key(key)

    def delete_user(self, req: UserDeleteRequest) -> dict:
        """注销：删除账号域内这个用户的全部数据，包括证据、观察和记忆。审计保留，按保留时间清理。"""
        domain, user = req.account_domain, req.user_id
        ctx = self.ctx
        item_ids = ctx.items.delete_user(domain, user)
        samples = ctx.people.delete_user(domain, user)
        if ctx.recognition is not None:  # 样本小文件（比对、订正时截出来的）一起删；比对单在 Redis，一起删
            for s in samples:
                if s.ref and s.ref.get("key"):
                    ctx.recognition.media.delete(s.ref)
            ctx.recognition.ids_repo.delete_user(domain, user)
        for b in ctx.blobs.delete_user(domain, user):
            ctx.blob_storage.remove(b)
        ctx.permissions.delete_user(domain, user)
        ctx.tickets.delete_user(domain, user)
        ctx.tokens.delete_user(domain, user)
        if ctx.pipeline is not None:
            ctx.pipeline.delete_user(domain, user)
        else:  # 本进程没开生产链路：派生数据照样要删（别的进程生产过）
            for repo in ctx.derived:
                repo.delete_user(domain, user)
            if ctx.retrieval is not None:
                ctx.retrieval.vectors.delete_user(domain, user)
        did = ctx.ids.next("del")
        ctx.deletions.save({"deletion_id": did, "status": "done", "deleted": len(item_ids), "skipped": 0,
                            "_admin": True})
        step("注销", f"用户 {domain}:{user} 注销完成：原文 {len(item_ids)} 条、样本 {len(samples)} 个及全部派生数据已删除（审计保留）",
             deletion_id=did, item_ids=item_ids, samples=[s.sample_id for s in samples])
        return {"deletion_id": did}

    def deletion(self, deletion_id: str) -> dict:
        d = self.ctx.deletions.get(deletion_id)
        if d is None:
            raise not_found("删除任务不存在")
        return {k: v for k, v in d.items() if not k.startswith("_")}

    def put_type(self, kind: str, subtype: str, definition: TypeDefinition) -> dict:
        return self.config.put_type(None, kind, subtype, definition, platform=True)

    def put_origin(self, origin: str, req: OriginPutRequest) -> dict:
        if origin.startswith("x.") or not valid_name(origin) or "." in origin:
            raise invalid_request("origin 只能是小写字母、数字、下划线，不能带 x. 前缀")
        entry = {"origin": origin, "name": req.name}
        if req.description:
            entry["description"] = req.description
        self.ctx.origins.put(origin, entry)
        return entry
