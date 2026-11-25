"""观测：变更和审计，docs/api.md §12。"""

from __future__ import annotations

from mem_server.api.common import Caller
from mem_server.domain import timeutil
from mem_server.domain.errors import forbidden, gone, invalid_request

from ..support import AppContext, clamp_limit, reader_app, require_user

CHANGE_SCOPE = {"items": "items:read", "memories": "memories:read", "permissions": "permissions:manage",
                "persons": "persons:read"}
AUDIT_SCAN_BATCH = 200


class ObserveAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def changes(self, caller: Caller, types: list[str] | None, limit: int, cursor: str | None) -> dict:
        allowed = {k for k, s in CHANGE_SCOPE.items() if caller.has_scope(s)}
        if not allowed:
            raise forbidden("令牌缺少 scope：items:read、memories:read、permissions:manage、persons:read 之一")
        limit = clamp_limit(limit)
        first, last = self.ctx.changes.bounds()
        if cursor is None:  # 首次不带游标：从最新位置开始
            return {"changes": [], "next_cursor": f"c_{max(last + 1, self.ctx.changes.floor)}"}
        try:
            start = int(cursor.removeprefix("c_"))
        except ValueError:
            raise invalid_request("cursor 无效")
        # 早于保留的第一条：游标过期。序号的起点由存储决定（MySQL 自增从 1 开始），不假设固定值
        if start < self.ctx.changes.floor or (first and start < first):
            raise gone("cursor_expired", "游标已过期")
        out = self.ctx.changes.read(caller.account_domain, caller.app_id, start, caller.user_id, allowed, types,
                                    limit)
        nxt = f"c_{out[-1]['seq'] + 1}" if out else cursor
        return {"changes": out, "next_cursor": nxt}

    def audit(self, caller: Caller, from_: str | None, to: str | None, actions: list[str] | None,
              actor_app_id: str | None, resource_id: str | None, limit: int, cursor: str | None) -> dict:
        """新的在前，游标是上一页最后一条的序号。第三方只看到和自己数据有关的部分。"""
        if not caller.is_aksk:
            raise forbidden("只接受 AK/SK 调用")
        domain, user = require_user(caller)
        me = reader_app(self.ctx, caller)
        limit = clamp_limit(limit)
        try:
            before = int(cursor.removeprefix("a_")) if cursor else None
        except ValueError:
            raise invalid_request("cursor 无效")
        for name, v in (("from", from_), ("to", to)):  # 时刻：必须带时区；按时刻比较，不比字符串（偏移可能不同）
            if v is not None and not timeutil.is_instant(v):
                raise invalid_request(timeutil.INSTANT_HINT, path=f"$.{name}")
        lo = timeutil.parse(from_) if from_ else None
        hi = timeutil.parse(to) if to else None
        mine = None
        out, last_seq = [], None
        while len(out) < limit:
            batch = self.ctx.audits.list(domain, user, before, AUDIT_SCAN_BATCH)
            if not batch:
                break
            for r in batch:
                before = r["_seq"]
                rec = {k: v for k, v in r.items() if not k.startswith("_")}
                if not me.first_party and r["actor_app_id"] != me.app_id:
                    if me.app_id not in r["_owners"]:
                        continue
                    if mine is None:
                        mine = {i.item_id for i in self.ctx.items.of_user(domain, user, me.app_id)}
                    rec["resources"] = [x for x in rec["resources"] if x in mine]
                    if rec.get("withheld"):
                        rec["withheld"] = [w for w in rec["withheld"] if w["owner_app_id"] == me.app_id]
                    if rec.get("permission_ids"):
                        rec["permission_ids"] = [p for p in rec["permission_ids"] if (
                            (pr := self.ctx.permissions.get(p)) is not None and pr.owner_app_id == me.app_id)]
                if lo or hi:
                    at = timeutil.ts_key(rec["at"])
                    if (lo and at < lo) or (hi and at >= hi):
                        continue
                if (actions and rec["action"] not in actions) or (actor_app_id and rec["actor_app_id"] != actor_app_id):
                    continue
                if resource_id and resource_id not in rec["resources"]:
                    continue
                out.append(rec)
                last_seq = r["_seq"]
                if len(out) >= limit:
                    break
            if len(batch) < AUDIT_SCAN_BATCH:
                before = None
                break
        more = len(out) >= limit and (before is not None)
        return {"records": out, "next_cursor": f"a_{last_seq}" if more and last_seq else None}
