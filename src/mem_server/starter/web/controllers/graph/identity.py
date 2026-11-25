"""身份相关的动作接口：代号解析 `:resolve`、身份比对 `:identify` 和取比对结果。

要在 persons 路由之前注册：`/v1/person/identifications/…` 否则会被 `/v1/person/{person_id}` 当成人物 ID。
"""

from fastapi import APIRouter

from mem_server.api.graph.identity import IdentifyRequest, IdentifyResponse
from mem_server.api.graph.persons import ResolveRequest, ResolveResponse

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["人物"], responses={**ERRORS, 501: ERRORS[400]})


@router.post("/v1/person:resolve", responses={200: {"model": ResolveResponse}}, summary="代号换当前名字")
def resolve(body: ResolveRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.resolve(c, body)


@router.post("/v1/person:identify", status_code=202, responses={202: {"model": IdentifyResponse}},
             summary="身份比对（异步，返回比对单）")
def identify(body: IdentifyRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.identity.identify(c, body)


@router.get("/v1/person/identifications/{identification_id}", responses={200: {"model": IdentifyResponse}},
            summary="取身份比对的结果")
def identification(identification_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.identity.identification(c, identification_id)
