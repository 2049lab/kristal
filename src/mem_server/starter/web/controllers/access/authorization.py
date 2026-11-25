"""授权接口：票据、数据目录、权限设置。"""

from fastapi import APIRouter, Query, Response

from mem_server.api.access.authorization import (ApproveRequest, ApproveResponse, CatalogResponse,
                                                 PermissionListResponse, PermissionPutRequest, TicketReadRequest)
from mem_server.api.common import Page
from mem_server.api.objects import PermissionOut

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["授权"], responses=ERRORS)


@router.post("/v1/tickets:approve", responses={200: {"model": ApproveResponse}}, summary="批准票据")
def approve(body: ApproveRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.authorization.approve(c, body)


@router.get("/v1/tickets/{ticket_id}/items", responses={200: {"model": Page}}, summary="被挡住的数据 ID 翻页")
def ticket_items(ticket_id: str, limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                 c: Caller = CallerDep, s: Services = ServicesDep):
    return s.authorization.ticket_items(c, ticket_id, limit, cursor)


@router.post("/v1/tickets/{ticket_id}:read", summary="取回已批准的数据（结构同发起读取的接口）")
def ticket_read(ticket_id: str, body: TicketReadRequest | None = None, c: Caller = CallerDep,
                s: Services = ServicesDep):
    return s.authorization.ticket_read(c, ticket_id, body or TicketReadRequest())


@router.get("/v1/catalog", responses={200: {"model": CatalogResponse}}, summary="用户名下有哪些类别的数据")
def catalog(owner_app_id: str | None = None, scope: str | None = None, limit: int = Query(50, ge=1, le=200),
            cursor: str | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.authorization.catalog(c, owner_app_id, scope, limit, cursor)


@router.get("/v1/permissions", responses={200: {"model": PermissionListResponse}}, summary="列出权限设置")
def list_permissions(owner_app_id: str | None = None, grantee_app_id: str | None = None, scope: str | None = None,
                     item_id: str | None = None, limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                     c: Caller = CallerDep, s: Services = ServicesDep):
    return s.authorization.list_permissions(c, owner_app_id, grantee_app_id, scope, item_id, limit, cursor)


@router.put("/v1/permissions", responses={200: {"model": PermissionOut}}, summary="新增或修改权限设置")
def put_permission(body: PermissionPutRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.authorization.put_permission(c, body)


@router.delete("/v1/permissions/{permission_id}", status_code=204, summary="删除设置，恢复默认")
def delete_permission(permission_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    s.authorization.delete_permission(c, permission_id)
    return Response(status_code=204)
