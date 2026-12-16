"""授权：票据批准与取回、数据目录、权限设置，docs/api.md §10。"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import replace

from kristal.api.access.authorization import ApproveRequest, PermissionPutRequest, TicketReadRequest
from kristal.api.common import Access, Caller
from kristal.domain import timeutil
from kristal.domain.access.labels import PermissionGroup, judge_group
from kristal.domain.access.permissions import (check_can_set, check_grantee_scope, clear_reader_rows_for_domain,
                                                  plan_setting, validate_target)
from kristal.domain.access.reading import Decision, view_item
from kristal.domain.errors import DomainError, forbidden, gone, invalid_request, not_found
from kristal.domain.models import PermissionRecord, Ticket
from kristal.domain.scopes import scope_matches, scope_within
from kristal.infrastructure.telemetry.logs import step

from ..support import (AppContext, WithheldCollector, audit, clamp_limit, decision_of, item_out, now_iso, page,
                       partial, permission_out, read_ctx, reader_app, require_scope, require_user)


class AuthorizationAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.memories = None  # MemoryReadService：取回被挡住的记忆时按票据里的 ID 读（组合根注入）
        self.segments = None  # SegmentAppService：取回被挡住的观察段时按票据里的 ID 读（组合根注入）

    # ---------------- 票据 ----------------
    def _ticket(self, caller: Caller, ticket_id: str) -> Ticket:
        domain, user = require_user(caller)
        t = self.ctx.tickets.get(ticket_id)
        if (t is None or t.reader_app_id != caller.app_id or (t.account_domain, t.user_id) != (domain, user)
                or t.expires_at < time.time() or t.used):
            raise gone("ticket_expired", "票据已过期、已用完，或不是本 app 发起的读取")
        return t

    def _apply_setting(self, new: PermissionRecord, clear_reader: str | None = None) -> PermissionRecord:
        repo = self.ctx.permissions
        existing = repo.of_user(new.account_domain, new.user_id)
        before = {p.permission_id: list(p.item_ids or []) for p in existing}
        change = plan_setting(existing, new)
        delete = set(change.delete_ids)
        if clear_reader:
            delete |= set(clear_reader_rows_for_domain(existing, new.owner_app_id, clear_reader, new.scope,
                                                       new.item_ids))
        delete.discard(change.upsert.permission_id)
        for p in existing:
            if p.permission_id in delete:
                repo.delete(p.permission_id)
                self._emit(p, "permission.deleted")
            elif p.permission_id != change.upsert.permission_id and list(p.item_ids or []) != before[p.permission_id]:
                repo.save(p)  # plan_setting 从别的“指定数据”设置里移除了重叠的条目
                self._emit(p, "permission.updated")
        repo.save(change.upsert)
        self._emit(change.upsert, "permission.updated")
        return change.upsert

    def _emit(self, p: PermissionRecord, type_: str) -> None:
        apps = {p.owner_app_id}
        if p.grantee_app_id == "*":
            apps |= {a.app_id for a in self.ctx.domain_apps(p.account_domain)}
        else:
            apps.add(p.grantee_app_id)
        self.ctx.add_change(p.account_domain, p.user_id, apps, {"type": type_, "permission_id": p.permission_id},
                            "permissions")

    def approve(self, caller: Caller, req: ApproveRequest) -> dict:
        require_scope(caller, "tickets:approve")
        domain, user = require_user(caller)
        if req.level == "session" and not req.session_id:
            raise invalid_request("level 为 session 时必须传 session_id")
        reader = reader_app(self.ctx, caller)
        results, perm_ids, resources, owners = [], [], [], set()
        for g in req.grants:
            try:
                if bool(g.item_ids) == bool(g.all):
                    raise invalid_request("item_ids 和 all 二选一")
                t = self._ticket(caller, g.ticket)
                if t.owner_app_id != reader.app_id and not reader.first_party:
                    raise forbidden("第三方 app 不能批准别的 app 的数据")
                if g.item_ids and not set(g.item_ids) <= set(t.item_ids):
                    raise invalid_request("item_ids 不在票据范围内")
                t.approved_level = req.level
                t.approved_item_ids = list(g.item_ids) if g.item_ids else None
                t.session_id = req.session_id or t.session_id
                self.ctx.tickets.save(t)
                owners.add(t.owner_app_id)
                resources += g.item_ids or []
                res = {"ticket": t.ticket_id, "status": "approved"}
                if req.level != "once":
                    p = PermissionRecord(
                        self.ctx.ids.next("perm"), domain, user, t.owner_app_id,
                        "*" if req.level == "domain" else reader.app_id, req.level, "ticket", now_iso(),
                        scope=None if g.item_ids else f"{t.kind}/{t.subtype}", item_ids=list(g.item_ids or []) or None,
                        session_id=req.session_id if req.level == "session" else None)
                    p = self._apply_setting(p, reader.app_id if req.level == "domain" else None)
                    res["permission_id"] = p.permission_id
                    perm_ids.append(p.permission_id)
                results.append(res)
                step("批准票据", f"票据 {t.ticket_id} 按 {req.level} 批准" + (f"，生成权限设置 {res['permission_id']}" if
                     "permission_id" in res else "（仅一次，不生成权限设置）"), grant=g, ticket=t, result=res)
            except DomainError as e:
                results.append({"ticket": g.ticket, "status": "rejected", "error": e.to_error()})
                step("批准票据", f"票据 {g.ticket} 拒绝：{e.message}", _level="WARNING", grant=g, error=e.to_error())
        audit(self.ctx, caller, "tickets.approve", "allow", resources, permission_ids=perm_ids, owners=owners)
        return {"results": results}

    def ticket_items(self, caller: Caller, ticket_id: str, limit: int, cursor: str | None) -> dict:
        require_scope(caller, "tickets:approve")
        t = self._ticket(caller, ticket_id)
        found = self.ctx.items.get_many(t.account_domain, t.user_id, t.item_ids)
        items = [found[i] for i in t.item_ids if i in found]
        chunk, nxt = page(items, clamp_limit(limit), cursor)
        return {"items": [{"item_id": i.item_id, "occurred_at": i.occurred_at} for i in chunk], "next_cursor": nxt}

    def ticket_read(self, caller: Caller, ticket_id: str, req: TicketReadRequest) -> dict:
        t = self._ticket(caller, ticket_id)
        is_memory = t.read_kind == "memory"
        is_segment = t.read_kind == "segment"
        require_scope(caller, "memories:read" if is_memory else "segments:read" if is_segment else "items:read")
        if t.approved_level is None:
            raise forbidden("票据还没有批准")
        group = self.ctx.tickets.group(t.read_id)
        access = req.access or Access(session_id=t.session_id)
        for x in group:  # 用到的“仅一次”批准随之用完
            if x.approved_level == "once" and not x.used:
                x.used = True
                self.ctx.tickets.save(x)
        step("票据取回", f"票据 {t.ticket_id}（{t.read_kind}）取回：同组 {len(group)} 张，仅一次的批准随之用完", ticket=t,
             group=group, access=access)
        if is_memory:
            if self.memories is None:
                raise not_found("记忆读取还没有启用")
            return self.memories.read_released(caller, t, group, access)
        if is_segment:
            if self.segments is None:
                raise not_found("观察段读取还没有启用")
            return self.segments.read_released(caller, t, group, access)
        released = set().union(*(x.released_item_ids() for x in group))
        reader = reader_app(self.ctx, caller)
        rc = read_ctx(reader, access, released)
        settings = self.ctx.permissions.of_user(t.account_domain, t.user_id)
        col = WithheldCollector(self.ctx, caller, t.read_kind, access)
        ids = list(dict.fromkeys(i for x in group for i in x.item_ids))
        recs = self.ctx.items.get_many(t.account_domain, t.user_id, ids)
        out, shown = [], []
        for iid in ids:
            rec = recs.get(iid)
            if rec is None:
                continue
            v = view_item(rec, settings, rc, ticket_for=col.ticket_for)
            if v.decision is Decision.ALLOW or (v.decision is Decision.WITHHELD and v.payload is not None):
                shown.append((rec, v.payload))
            if v.decision is Decision.WITHHELD:
                col.add(rec, v.withheld_visibility or rec.visibility)
            step("读取判定", f"原文 {iid}：{v.decision.value}", item_id=iid, decision=v.decision, setting=v.setting,
                 released=iid in released)
        attrs = self.ctx.people.attributions_out([replace(rec, payload=p) for rec, p in shown])  # 一次批量查
        out = [item_out(self.ctx, rec, p, attrs.get(rec.item_id)) for rec, p in shown]
        withheld = col.build()
        audit(self.ctx, caller, "tickets.read", decision_of(withheld), [i["item_id"] for i in out], access,
              withheld=withheld, owners={x.owner_app_id for x in group})
        if t.read_kind == "item":
            return partial(withheld, item=out[0] if out else None)
        return partial(withheld, items=out, not_found=[])

    # ---------------- 数据目录 ----------------
    def catalog(self, caller: Caller, owner_app_id: str | None, scope: str | None, limit: int,
                cursor: str | None) -> dict:
        require_scope(caller, "permissions:manage", "items:read", "segments:read", "memories:read")
        domain, user = require_user(caller)
        reader = reader_app(self.ctx, caller)
        settings = None if reader.first_party else self.ctx.permissions.of_user(domain, user)
        rc = None if reader.first_party else read_ctx(reader, None)
        groups: dict[tuple[str, str, str], list] = defaultdict(list)
        for row in self.ctx.items.catalog(domain, user):
            if not reader.first_party and row.owner_app_id != reader.app_id:
                grp = PermissionGroup(row.owner_app_id, row.kind, row.subtype, row.visibility)
                if judge_group(grp, settings or [], rc) is not Decision.ALLOW:  # type: ignore[arg-type]
                    continue
            if owner_app_id and row.owner_app_id != owner_app_id:
                continue
            if scope and not scope_matches(scope, row.kind, row.subtype):
                continue
            groups[(row.owner_app_id, row.kind, row.subtype)].append(row)
        entries = []
        for (owner, kind, subtype), rows in sorted(groups.items()):
            by_vis: dict[str, int] = defaultdict(int)  # 同一密级可能分在几行里（不同时区偏移），要累加
            for r in rows:
                by_vis[r.visibility] += r.count
            # 按时刻比较（偏移可能不同），返回时统一写成 UTC（data-model `time`）
            entries.append({"owner_app_id": owner, "owner_app_name": self.ctx.app_name(owner), "kind": kind,
                            "subtype": subtype, "count": sum(r.count for r in rows), "by_visibility": dict(by_vis),
                            "time_range": [timeutil.iso(min(timeutil.ts_key(r.first_at) for r in rows)),
                                           timeutil.iso(max(timeutil.ts_key(r.last_at) for r in rows))]})
        chunk, nxt = page(entries, clamp_limit(limit), cursor)
        return {"entries": chunk, "next_cursor": nxt}

    # ---------------- 权限设置 ----------------
    def list_permissions(self, caller: Caller, owner_app_id: str | None, grantee_app_id: str | None,
                         scope: str | None, item_id: str | None, limit: int, cursor: str | None) -> dict:
        require_scope(caller, "permissions:manage")
        domain, user = require_user(caller)
        reader = reader_app(self.ctx, caller)
        out = []
        for p in self.ctx.permissions.of_user(domain, user):
            if not reader.first_party and reader.app_id not in (p.owner_app_id, p.grantee_app_id):
                continue
            if owner_app_id and p.owner_app_id != owner_app_id:
                continue
            if grantee_app_id and p.grantee_app_id != grantee_app_id:
                continue
            if scope and not (p.scope and scope_within(p.scope, scope)):
                continue
            if item_id and item_id not in (p.item_ids or []):
                continue
            out.append(p)
        out.sort(key=lambda p: (p.updated_at, p.permission_id), reverse=True)
        chunk, nxt = page(out, clamp_limit(limit), cursor)
        return {"permissions": [permission_out(self.ctx, p) for p in chunk], "next_cursor": nxt}

    def put_permission(self, caller: Caller, req: PermissionPutRequest) -> dict:
        require_scope(caller, "permissions:manage")
        domain, user = require_user(caller)
        caller_app = reader_app(self.ctx, caller)
        check_can_set(caller_app, req.owner_app_id)
        scope, item_ids = req.target.scope, req.target.item_ids
        validate_target(scope, item_ids)
        if req.level == "session":
            raise invalid_request("session 只能在弹窗批准时选")
        if (req.level == "domain") != (req.grantee_app_id == "*"):
            raise invalid_request("level 为 domain 时 grantee_app_id 为 \"*\"，反之亦然")
        owner = self.ctx.app(req.owner_app_id)
        if owner is None or owner.account_domain != domain:
            raise invalid_request("owner_app_id 不存在")
        grantee = None if req.grantee_app_id == "*" else self.ctx.app(req.grantee_app_id)
        if req.grantee_app_id != "*" and (grantee is None or grantee.account_domain != domain):
            raise invalid_request("grantee_app_id 不存在")
        kinds = []
        found = self.ctx.items.get_many(domain, user, item_ids or [])
        for iid in item_ids or []:
            it = found.get(iid)
            if it is None or it.owner_app_id != req.owner_app_id:
                raise invalid_request(f"{iid} 不是 owner_app_id 为这个用户写入的数据")
            kinds.append((it.kind, it.subtype))
        check_grantee_scope(grantee, req.grantee_app_id, scope, kinds, req.owner_app_id)
        set_by = "owner" if req.owner_app_id == caller.app_id else "settings"
        p = PermissionRecord(self.ctx.ids.next("perm"), domain, user, req.owner_app_id, req.grantee_app_id, req.level,
                             set_by, now_iso(), scope, list(item_ids) if item_ids else None)
        p = self._apply_setting(p)
        step("权限设置", f"{req.owner_app_id} 的数据对 {req.grantee_app_id} 设为 {req.level}（{set_by}）", request=req, permission=p)
        audit(self.ctx, caller, "permissions.put", "allow", [], Access(purpose=req.reason) if req.reason else None,
              [p.permission_id], owners=[req.owner_app_id])
        return permission_out(self.ctx, p)

    def delete_permission(self, caller: Caller, permission_id: str) -> None:
        require_scope(caller, "permissions:manage")
        domain, user = require_user(caller)
        p = self.ctx.permissions.get(permission_id)
        if p is None or (p.account_domain, p.user_id) != (domain, user):
            raise not_found("权限设置不存在")
        check_can_set(reader_app(self.ctx, caller), p.owner_app_id)
        self.ctx.permissions.delete(permission_id)
        step("权限设置", f"删除权限设置 {permission_id}", permission=p)
        self._emit(p, "permission.deleted")
        audit(self.ctx, caller, "permissions.delete", "allow", [], permission_ids=[permission_id],
              owners=[p.owner_app_id])
