"""配置接口：app 列表、App Profile、类型、origin。"""

from fastapi import APIRouter, Request

from kristal.api.objects import AppProfile, TypeDefinition
from kristal.api.platform.config import AppsResponse, MemoryTypesResponse, OriginsResponse, TypesResponse

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["配置"], responses=ERRORS)


def _optional_caller(request: Request, s: Services) -> Caller | None:
    """免认证接口：不强制校验签名或令牌，若请求头带有已知 AK 或令牌则顺带解析出 app_id 以展示其自定义类型。"""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        tok = s.ctx.tokens.get(auth.removeprefix("Bearer ").strip())
        if tok is not None:
            return Caller(tok.app_id, tok.account_domain, tok.user_id, frozenset(tok.scopes), "token")
    ak = request.headers.get("X-App-Key", "")
    if ak:
        key = s.ctx.apps.get_key(ak)
        if key is not None and key.status == "active":
            app = s.ctx.app(key.app_id)
            return Caller(key.app_id, app.account_domain if app else "", None, None, "aksk")
    return None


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
def types(request: Request, kind: str | None = None, subtype: str | None = None, s: Services = ServicesDep):
    return s.config.types(_optional_caller(request, s), kind, subtype)


@router.get("/v1/origins", responses={200: {"model": OriginsResponse}}, summary="标准 origin 清单")
def origins(s: Services = ServicesDep):
    return s.config.origins()


@router.get("/v1/memories/types", responses={200: {"model": MemoryTypesResponse}}, summary="已启用的记忆类型清单")
def memory_types(s: Services = ServicesDep):
    return s.config.memory_types()


@router.put("/v1/types/{kind}/{subtype}", responses={200: {"model": TypeDefinition}}, summary="注册自定义类型")
def put_type(kind: str, subtype: str, body: TypeDefinition, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.config.put_type(c, kind, subtype, body)
