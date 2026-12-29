"""应用层公共部分：调用方校验、部分返回（withheld + 票据）、分页、审计、对象输出。"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from kristal.api.common import Access, Caller
from kristal.domain import timeutil
from kristal.domain.access.reading import Decision, ReadContext
from kristal.domain.access.repositories import NonceRepo, PermissionRepo, TicketRepo, TokenRepo
from kristal.domain.capture.repositories import BlobRepo, BlobStorage, DeletionRepo, ItemRepo
from kristal.domain.errors import DomainError, forbidden, invalid_request
from kristal.domain.models import App, ItemRecord, PermissionRecord, Ticket
from kristal.domain.platform.repositories import AppRepo, AuditRepo, ChangeRepo, DefinitionRepo, ProfileRepo
from kristal.domain.ports import FieldCipher, IdGen, NoopFieldCipher
from kristal.infrastructure.telemetry.logs import step

TICKET_TTL_SECONDS = 600
WITHHELD_ITEMS_CAP = 200
MAX_LIMIT = 200


def now_iso() -> str:
    return timeutil.iso(timeutil.now())


@dataclass
class AppContext:
    """应用层运行时依赖：全部仓储和端口，由组合根（container.py）按配置选实现后注入各服务。

    服务只依赖这里的接口，不知道背后是内存还是 MySQL / Redis。生产链路的仓储和端口挂在 pipeline 上（阶段 5 起）。
    """

    apps: AppRepo
    profiles: ProfileRepo
    types: DefinitionRepo
    origins: DefinitionRepo
    items: ItemRepo
    blobs: BlobRepo
    blob_storage: BlobStorage
    deletions: DeletionRepo
    permissions: PermissionRepo
    tickets: TicketRepo
    tokens: TokenRepo
    nonces: NonceRepo
    changes: ChangeRepo
    audits: AuditRepo
    ids: IdGen
    public_base_url: str = "http://127.0.0.1:8000"
    cipher: FieldCipher = field(default_factory=NoopFieldCipher)
    pipeline: Any = None
    # 观察层、记忆层等派生数据的仓储（都有 delete_user）：不开生产链路的进程注销用户时也要删干净
    derived: list = field(default_factory=list)
    # 读取派生数据用的仓储（memories / segments / labels / dirty / observations）：不开生产链路的 web 进程也要能读记忆
    derived_view: Any = None
    # 读取时的模型和向量索引（application/memory/retrieval.Retrieval）：web 和 worker 都装上，没配置时为空
    retrieval: Any = None
    # 快速结构化决策模型（domain/ports.DecisionModel）：用于切面准入过滤与轻量判别
    decision: Any = None
    # 可选多模态内容理解器、媒体分析器与通用文件前置解包器（domain/ports.MediaDescriber / MediaAnalyzer / FileUnpacker）
    media_describer: Any = None
    media_analyzer: Any = None
    file_unpacker: Any = None
    # 人物服务（application/graph/service.PersonService）：组合根按存储选仓储后挂上，web 和 worker 共用
    people: Any = None
    routing: Any = None        # app 级路由（application/memory/routing.py）：改 App Profile 时让本实例立即生效
    # 身份比对、外貌描述（application/graph/recognition.PersonRecognition）：要模型，组装生成器之后挂上
    recognition: Any = None
    # 人物画像的生产（application/graph/profiles.PersonProfiles）：要模型，组装生成器之后挂上
    person_profiles: Any = None
    # 画像的第二层：解读（application/graph/interpretation/service.PersonInterpretations）：要模型，和画像一起挂上
    person_interpretations: Any = None
    _names: dict[str, str] = field(default_factory=dict)

    def app(self, app_id: str) -> App | None:
        return self.apps.get(app_id)

    def app_name(self, app_id: str) -> str:
        """显示名：每个请求里会反复用到，进程内缓存；app 改名后最多短暂显示旧名（可丢弃的加速层）。"""
        name = self._names.get(app_id)
        if name is None:
            a = self.apps.get(app_id)
            name = a.name if a else app_id
            self._names[app_id] = name
        return name

    def forget_app_name(self, app_id: str) -> None:
        self._names.pop(app_id, None)

    def domain_apps(self, domain: str) -> list[App]:
        return [a for a in self.apps.list() if a.account_domain == domain]

    def add_change(self, domain: str, user: str, app_ids: Iterable[str], change: dict[str, Any], scope: str) -> None:
        self.changes.add(domain, user, app_ids, change, scope)

    def segment_count(self, item: ItemRecord) -> int:
        """来源包含这条原文的 Segment 段数（删除被拒时告诉调用方）。"""
        if self.pipeline is None:
            return 0
        return self.pipeline.segments.count_using_item(item.account_domain, item.user_id, item.item_id)


def require_user(caller: Caller) -> tuple[str, str]:
    if not caller.user_id:
        raise invalid_request("这个接口要指定用户：AK/SK 调用请带 X-User-Id")
    return caller.account_domain, caller.user_id


def require_scope(caller: Caller, *scopes: str) -> None:
    if caller.scopes is not None and not any(s in caller.scopes for s in scopes):
        raise forbidden(f"令牌缺少 scope：{' 或 '.join(scopes)}")


def reader_app(ctx: AppContext, caller: Caller) -> App:
    app = ctx.app(caller.app_id)
    if app is None:
        raise forbidden("app 不存在")
    return app


def clamp_limit(limit: int | None, default: int = 50, maximum: int = MAX_LIMIT) -> int:
    if limit is None:
        return default
    if limit < 1:
        raise invalid_request("limit 至少为 1")
    return min(limit, maximum)


def page(items: list[Any], limit: int, cursor: str | None, prefix: str = "o") -> tuple[list[Any], str | None]:
    """mock 分页：游标是偏移量。真实实现应换成不透明的稳定游标。"""
    start = 0
    if cursor:
        try:
            start = int(cursor.split("_", 1)[1])
        except (IndexError, ValueError):
            raise invalid_request("cursor 无效")
    chunk = items[start:start + limit]
    nxt = f"{prefix}_{start + limit}" if start + limit < len(items) else None
    return chunk, nxt


def read_ctx(app: App, access: Access | None, released: Iterable[str] = ()) -> ReadContext:
    return ReadContext(app, access.session_id if access else None, frozenset(released))


# ---------------- 部分返回 ----------------

class WithheldCollector:
    """收集一次读取里被挡住的数据，按“写入方 × subtype”分组并发票据。"""

    def __init__(self, ctx: AppContext, caller: Caller, read_kind: str, access: Access | None):
        self.ctx = ctx
        self.caller = caller
        self.read_kind = read_kind
        self.session_id = access.session_id if access else None
        self.read_id = ctx.ids.next("read")
        self._groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._tickets: dict[tuple[str, str, str], str] = {}

    def ticket_for(self, item: ItemRecord) -> str:
        key = (item.owner_app_id, item.kind, item.subtype)
        if key not in self._tickets:
            self._tickets[key] = self.ctx.ids.next("tk")
        return self._tickets[key]

    def add(self, item: ItemRecord, visibility: str) -> None:
        key = (item.owner_app_id, item.kind, item.subtype)
        g = self._groups.setdefault(key, {"items": {}, "vis": {}})
        g["items"][item.item_id] = item
        g["vis"][item.item_id] = visibility

    @property
    def empty(self) -> bool:
        return not self._groups

    def build(self, extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """extra 存进每张票据：取回时按原读取的条件重读（上下文包用）。"""
        out: list[dict[str, Any]] = []
        domain, user = self.caller.account_domain, self.caller.user_id or ""
        for (owner, kind, subtype), g in sorted(self._groups.items()):
            items = sorted(g["items"].values(), key=lambda i: timeutil.ts_key(i.occurred_at), reverse=True)
            by_vis: dict[str, int] = defaultdict(int)
            for i in items:
                by_vis[g["vis"][i.item_id]] += 1
            tk = self.ticket_for(items[0])
            self.ctx.tickets.save(Ticket(
                ticket_id=tk, read_id=self.read_id, account_domain=domain, user_id=user,
                reader_app_id=self.caller.app_id, owner_app_id=owner, kind=kind, subtype=subtype,
                item_ids=[i.item_id for i in items], read_kind=self.read_kind,
                expires_at=time.time() + TICKET_TTL_SECONDS, session_id=self.session_id, extra=dict(extra or {})))
            times = [timeutil.ts_key(i.occurred_at) for i in items]  # 按时刻比较，返回 UTC（data-model `time`）
            out.append({
                "kind": kind, "subtype": subtype, "owner_app_id": owner, "owner_app_name": self.ctx.app_name(owner),
                "count": len(items), "by_visibility": dict(by_vis),
                "time_range": [timeutil.iso(min(times)), timeutil.iso(max(times))],
                "items": [{"item_id": i.item_id, "occurred_at": i.occurred_at} for i in items[:WITHHELD_ITEMS_CAP]],
                "ticket": tk,
            })
        return out


def partial(withheld: list[dict[str, Any]], **data: Any) -> dict[str, Any]:
    return {**data, "complete": not withheld, "withheld": withheld}


# ---------------- 对象输出 ----------------

def item_out(ctx: AppContext, item: ItemRecord, payload: dict[str, Any] | None = None,
             attributions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """attributions：批量读原文时由调用方一次查好（PersonService.attributions_out）传进来，避免逐条查询。"""
    from .graph.support import item_attributions
    out = item.to_dict(ctx.app_name(item.owner_app_id), payload)
    out["attributions"] = attributions if attributions is not None else \
        item_attributions(ctx, item, payload if payload is not None else item.payload)
    return out


def permission_out(ctx: AppContext, p: PermissionRecord) -> dict[str, Any]:
    out: dict[str, Any] = {"permission_id": p.permission_id, "owner_app_id": p.owner_app_id,
                           "owner_app_name": ctx.app_name(p.owner_app_id), "target": p.target(),
                           "grantee_app_id": p.grantee_app_id}
    if p.grantee_app_id != "*":
        out["grantee_app_name"] = ctx.app_name(p.grantee_app_id)
    out["level"] = p.level
    if p.session_id:
        out["session_id"] = p.session_id
    out.update({"set_by": p.set_by, "updated_at": p.updated_at})
    return out


# ---------------- 审计 ----------------

def audit(ctx: AppContext, caller: Caller, action: str, decision: str, resources: Iterable[str],
          access: Access | None = None, permission_ids: Iterable[str] = (), withheld: list | None = None,
          owners: Iterable[str] = ()) -> None:
    """审计记录只存 ID，不存内容。owners 是涉及数据的写入方，用于第三方查审计时过滤。"""
    rec: dict[str, Any] = {
        "audit_id": ctx.ids.next("aud"), "at": now_iso(), "account_domain": caller.account_domain,
        "user_id": caller.user_id or "", "actor_app_id": caller.app_id,
        "actor_app_name": ctx.app_name(caller.app_id), "action": action,
    }
    if access and access.purpose:
        rec["purpose"] = access.purpose
    if access and access.session_id:
        rec["session_id"] = access.session_id
    rec["decision"] = decision
    pids = sorted(set(permission_ids))
    if pids:
        rec["permission_ids"] = pids
    rec["resources"] = list(dict.fromkeys(resources))
    if withheld:
        rec["withheld"] = withheld
    rec["_owners"] = sorted(set(owners))
    ctx.audits.add(rec)
    step("审计", f"{action}：{caller.app_id} → {decision}，涉及 {len(rec['resources'])} 个对象", audit=rec)


def decision_of(withheld: list) -> str:
    return "partial" if withheld else "allow"


def ensure(condition: bool, err: DomainError) -> None:
    if not condition:
        raise err


__all__ = ["AppContext", "Decision", "WithheldCollector", "audit", "clamp_limit", "decision_of", "ensure",
           "item_out", "page", "partial", "permission_out", "read_ctx", "reader_app", "require_scope",
           "require_user", "now_iso"]
