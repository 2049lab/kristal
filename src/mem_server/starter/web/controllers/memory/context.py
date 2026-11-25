"""上下文包接口：按组合规则读取组装好的记忆。"""

from fastapi import APIRouter

from mem_server.api.memory.context import ContextQueryRequest, ContextQueryResponse

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["上下文包"], responses=ERRORS)


@router.post("/v1/context:query", responses={200: {"model": ContextQueryResponse}}, summary="读取上下文包")
def query(body: ContextQueryRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.context.query(c, body)
