"""记忆工作台（api.md §14）：内部排查用的只读接口；AK/SK 签名、只给第一方 app，账号域取自 app。"""

from fastapi import APIRouter, Depends, Query

from mem_server.api.common import Caller
from mem_server.api.platform.workbench import WorkbenchOverview, WorkbenchPage

from ...auth import first_party
from ...envelope import EnvelopeRoute
from .._common import ERRORS, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, prefix="/v1/workbench", tags=["记忆工作台"], responses=ERRORS)
CallerDep = Depends(first_party)

Limit = Query(20, ge=1, le=100)


@router.get("/overview", responses={200: {"model": WorkbenchOverview}}, summary="记忆工作台：总览")
def overview(user_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.workbench.overview(c.account_domain, user_id)


@router.get("/memories", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：人生叙事")
def memories(user_id: str, facet: str = "day", limit: int = Limit, cursor: str | None = None,
             c: Caller = CallerDep, s: Services = ServicesDep):
    return s.workbench.memories(c.account_domain, user_id, facet, limit, cursor)


@router.get("/events", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：人生事件")
def events(user_id: str, limit: int = Limit, cursor: str | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.workbench.events(c.account_domain, user_id, limit, cursor)


@router.get("/persons", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：人物和画像")
def persons(user_id: str, limit: int = Limit, cursor: str | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.workbench.persons(c.account_domain, user_id, limit, cursor)


@router.get("/segments", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：段")
def segments(user_id: str, limit: int = Limit, cursor: str | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.workbench.segments(c.account_domain, user_id, limit, cursor)
