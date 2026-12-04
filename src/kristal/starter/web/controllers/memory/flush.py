"""记忆强制追平刷新控制器：POST /v1/memories:flush 与 GET /v1/memories/flushes/{flush_id}。"""

from fastapi import APIRouter

from kristal.api.memory.flush import MemoryFlushOut, MemoryFlushRequest

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["上下文包"], responses=ERRORS)


@router.post(
    "/v1/memories:flush",
    status_code=202,
    responses={202: {"model": MemoryFlushOut}},
    summary="强制追平刷新指定类型的记忆生产（已是最新则不重复生产）",
)
def flush_memories(body: MemoryFlushRequest | None = None, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.memory_flush.flush(c, body or MemoryFlushRequest())


@router.get(
    "/v1/memories/flushes/{flush_id}",
    responses={200: {"model": MemoryFlushOut}},
    summary="查询记忆强制刷新进度与产出结果",
)
def get_flush_status(flush_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.memory_flush.get_flush(c, flush_id)
