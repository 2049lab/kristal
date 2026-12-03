"""记忆工作台路由（docs/api.md §14）：支持第一方 AK/SK 或 X-Admin-Token 的只读浏览与排查接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from kristal.api.platform.workbench import (
    WorkbenchAppsResponse,
    WorkbenchOverview,
    WorkbenchPage,
    WorkbenchSocialGraph,
)
from kristal.domain.errors import forbidden, invalid_request

from ...auth import workbench_auth
from ...envelope import EnvelopeRoute
from .._common import ERRORS, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, prefix="/v1/workbench", tags=["记忆工作台"], responses=ERRORS)
AuthDep = Depends(workbench_auth)
Limit = Query(20, ge=1, le=100)


def _resolve_domain(auth: tuple[str | None, str | None], account_domain: str | None) -> str:
    locked_domain, _ = auth
    given = (account_domain or "").strip()
    if locked_domain is not None:
        if given and given != locked_domain:
            raise forbidden("第一方 AK/SK 只能查询自身所属的账号域")
        return locked_domain
    if not given:
        raise invalid_request("使用 X-Admin-Token 查询时请指定 account_domain")
    return given


@router.get("/apps", responses={200: {"model": WorkbenchAppsResponse}}, summary="记忆工作台：可查看的产品与账号域")
def apps(auth: tuple[str | None, str | None] = AuthDep, s: Services = ServicesDep):
    _, app_id = auth
    return s.workbench.apps(app_id)


@router.get("/overview", responses={200: {"model": WorkbenchOverview}}, summary="记忆工作台：总览")
def overview(user_id: str, account_domain: str | None = None, auth: tuple[str | None, str | None] = AuthDep,
             s: Services = ServicesDep):
    return s.workbench.overview(_resolve_domain(auth, account_domain), user_id)


@router.get("/memories", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：按记忆类型浏览记忆")
def memories(user_id: str, memory_type: str = "life_timeline", level: str | None = None, facet: str | None = None,
             account_domain: str | None = None, limit: int = Limit, cursor: str | None = None,
             auth: tuple[str | None, str | None] = AuthDep, s: Services = ServicesDep):
    return s.workbench.memories(_resolve_domain(auth, account_domain), user_id, memory_type, level or facet, limit,
                                cursor)


@router.get("/social_graph", responses={200: {"model": WorkbenchSocialGraph}}, summary="记忆工作台：社交图谱与角色档案")
def social_graph(user_id: str, account_domain: str | None = None, auth: tuple[str | None, str | None] = AuthDep,
                 s: Services = ServicesDep):
    return s.workbench.social_graph(_resolve_domain(auth, account_domain), user_id)


@router.get("/events", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：人生事件")
def events(user_id: str, account_domain: str | None = None, limit: int = Limit, cursor: str | None = None,
           auth: tuple[str | None, str | None] = AuthDep, s: Services = ServicesDep):
    return s.workbench.events(_resolve_domain(auth, account_domain), user_id, limit, cursor)


@router.get("/persons", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：人物与本我画像")
def persons(user_id: str, account_domain: str | None = None, limit: int = Limit, cursor: str | None = None,
            auth: tuple[str | None, str | None] = AuthDep, s: Services = ServicesDep):
    return s.workbench.persons(_resolve_domain(auth, account_domain), user_id, limit, cursor)


@router.get("/segments", responses={200: {"model": WorkbenchPage}}, summary="记忆工作台：观察层素材段")
def segments(user_id: str, account_domain: str | None = None, limit: int = Limit, cursor: str | None = None,
             auth: tuple[str | None, str | None] = AuthDep, s: Services = ServicesDep):
    return s.workbench.segments(_resolve_domain(auth, account_domain), user_id, limit, cursor)
