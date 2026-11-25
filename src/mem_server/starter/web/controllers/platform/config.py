"""配置接口：app 列表、App Profile、类型、origin。"""

from fastapi import APIRouter

from mem_server.api.objects import AppProfile, TypeDefinition
from mem_server.api.platform.config import AppsResponse, OriginsResponse, TypesResponse

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["配置"], responses=ERRORS)


@router.get("/v1/apps", responses={200: {"model": AppsResponse}}, summary="账号域内的 app")
def apps(c: Caller = CallerDep, s: Services = ServicesDep):
    return s.config.apps(c)


@router.get("/v1/apps/me/profile", responses={200: {"model": AppProfile}}, summary="读 App Profile")
def get_profile(c: Caller = CallerDep, s: Services = ServicesDep):
    return s.config.get_profile(c)


@router.put("/v1/apps/me/profile", responses={200: {"model": AppProfile}}, summary="覆盖 App Profile")
def put_profile(body: AppProfile, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.config.put_profile(c, body)


@router.get("/v1/types", responses={200: {"model": TypesResponse}}, summary="类型清单")
def types(kind: str | None = None, subtype: str | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.config.types(c, kind, subtype)


@router.get("/v1/origins", responses={200: {"model": OriginsResponse}}, summary="标准 origin 清单")
def origins(c: Caller = CallerDep, s: Services = ServicesDep):
    from mem_server.domain.errors import forbidden
    if not c.is_aksk:
        raise forbidden("只接受 AK/SK 调用")
    return s.config.origins()


@router.put("/v1/types/{kind}/{subtype}", responses={200: {"model": TypeDefinition}}, summary="注册自定义类型")
def put_type(kind: str, subtype: str, body: TypeDefinition, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.config.put_type(c, kind, subtype, body)
