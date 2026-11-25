"""观测接口：变更、审计。"""

from fastapi import APIRouter, Query

from mem_server.api.platform.observe import AuditResponse, ChangesResponse

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep, csv

router = APIRouter(route_class=EnvelopeRoute, tags=["观测"], responses=ERRORS)


@router.get("/v1/changes", responses={200: {"model": ChangesResponse}}, summary="拉取变更")
def changes(types: str | None = None, limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
            c: Caller = CallerDep, s: Services = ServicesDep):
    return s.observe.changes(c, csv(types), limit, cursor)


@router.get("/v1/audit", responses={200: {"model": AuditResponse}}, summary="查询审计")
def audit(from_: str | None = Query(None, alias="from"), to: str | None = None, action: str | None = None,
          actor_app_id: str | None = None, resource_id: str | None = None, limit: int = Query(50, ge=1, le=200),
          cursor: str | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.observe.audit(c, from_, to, csv(action), actor_app_id, resource_id, limit, cursor)
