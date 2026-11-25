"""管理接口：平台管理凭证（X-Admin-Token）调用。"""

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse

from mem_server.api.capture.items import DeletionResponse, DeletionStatus
from mem_server.api.objects import AppIn, AppOut, TypeDefinition
from mem_server.api.platform.admin import (AppDetail, AppListResponse, AppPatchRequest, AppWithSecret, KeyPair,
                                           OriginPutRequest, UserDeleteRequest)
from mem_server.api.platform.config import OriginEntry

from ...auth import admin
from ...envelope import EnvelopeRoute
from .._common import ERRORS, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, prefix="/admin/v1", tags=["管理"], responses=ERRORS, dependencies=[Depends(admin)])


@router.post("/apps", responses={200: {"model": AppWithSecret}}, summary="注册 app")
def register_app(body: AppIn, s: Services = ServicesDep):
    return s.admin.register_app(body)


@router.patch("/apps/{app_id}", responses={200: {"model": AppOut}}, summary="修改 app")
def patch_app(app_id: str, body: AppPatchRequest, s: Services = ServicesDep):
    return s.admin.patch_app(app_id, body)


@router.get("/apps", responses={200: {"model": AppListResponse}}, summary="列出 app")
def list_apps(account_domain: str | None = None, status: str | None = None, limit: int = Query(50, ge=1, le=200),
              cursor: str | None = None, s: Services = ServicesDep):
    return s.admin.list_apps(account_domain, status, limit, cursor)


@router.get("/apps/{app_id}", responses={200: {"model": AppDetail}}, summary="读一个 app")
def get_app(app_id: str, s: Services = ServicesDep):
    return s.admin.get_app(app_id)


@router.post("/apps/{app_id}/keys", responses={200: {"model": KeyPair}}, summary="新增 AK/SK")
def add_key(app_id: str, s: Services = ServicesDep):
    return s.admin.add_key(app_id)


@router.delete("/apps/{app_id}/keys/{ak}", status_code=204, summary="停用 AK")
def disable_key(app_id: str, ak: str, s: Services = ServicesDep):
    s.admin.disable_key(app_id, ak)
    return Response(status_code=204)


@router.post("/users:delete", status_code=202, responses={202: {"model": DeletionResponse}}, summary="用户注销")
def delete_user(body: UserDeleteRequest, s: Services = ServicesDep):
    return JSONResponse(s.admin.delete_user(body), status_code=202)


@router.get("/deletions/{deletion_id}", responses={200: {"model": DeletionStatus}}, summary="注销删除进度")
def deletion(deletion_id: str, s: Services = ServicesDep):
    return s.admin.deletion(deletion_id)


@router.put("/types/{kind}/{subtype}", responses={200: {"model": TypeDefinition}}, summary="注册标准类型")
def put_type(kind: str, subtype: str, body: TypeDefinition, s: Services = ServicesDep):
    return s.admin.put_type(kind, subtype, body)


@router.put("/origins/{origin}", responses={200: {"model": OriginEntry}}, summary="新增或修改标准 origin")
def put_origin(origin: str, body: OriginPutRequest, s: Services = ServicesDep):
    return s.admin.put_origin(origin, body)
