"""身份比对的接口用例（docs/api.md §8）。

- :identify 异步：校验文件和原文属于这个用户 → 存比对单 → 投任务 person.identify（没接生产链路的进程就地执行）→ 202；
- identifications/{id}：取结果（只能取自己用户的）。
"""

from __future__ import annotations

from mem_server.api.common import Caller
from mem_server.api.graph.identity import IdentifyRequest
from mem_server.domain.errors import not_found, not_implemented
from mem_server.domain.models import Lane
from mem_server.domain.ports import Task
from mem_server.infrastructure.telemetry import trace as tracing

from ..pipeline.tasks import TaskName
from ..support import AppContext, audit, require_scope, require_user

class IdentityAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    def identify(self, caller: Caller, req: IdentifyRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = require_user(caller)
        rec = self.ctx.recognition
        if rec is None:
            raise not_implemented("身份比对没有启用")
        self.ctx.people.touch_me(domain, user)
        x = rec.submit(domain, user, caller.app_id, req.model_dump(by_alias=True, exclude_none=True))
        rt = self.ctx.pipeline
        if rt is not None:
            rt.dispatcher.submit(Task(TaskName.IDENTIFY, {"account_domain": domain, "user_id": user,
                                                          "identification_id": x.identification_id},
                                      f"identify:{x.identification_id}", Lane.RT, tracing.trace_id() or "-"))
        else:  # 没接生产链路（本地 off 模式）：就地执行
            x = rec.run(domain, user, x.identification_id, tracing.trace_id() or "-")
        audit(self.ctx, caller, "persons.identify", "allow", [x.identification_id])
        return x.out()

    def identification(self, caller: Caller, identification_id: str) -> dict:
        require_scope(caller, "persons:read", "persons:write")
        domain, user = require_user(caller)
        rec = self.ctx.recognition
        x = rec.ids_repo.get(domain, user, identification_id) if rec is not None else None
        if x is None:
            raise not_found("比对单不存在或已过期")
        return x.out()
