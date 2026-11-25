"""人生叙事的专属接口（docs/api.md §9）：按时间和层级列出、按 ID 或周期取、生产状态；人生事件的列出和取（§9.4）。"""

from fastapi import APIRouter

from mem_server.api.memory.types.life_timeline import (LifeEventsGetRequest, LifeEventsGetResponse,
                                                        LifeEventsListRequest, LifeEventsListResponse,
                                                        LifeTimelineGetRequest, LifeTimelineGetResponse,
                                                        LifeTimelineListRequest, LifeTimelineListResponse,
                                                        LifeTimelineStatusRequest, LifeTimelineStatusResponse)

from ....envelope import EnvelopeRoute
from ..._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["人生叙事"], responses=ERRORS)


@router.post("/v1/memories/life_timeline:list", responses={200: {"model": LifeTimelineListResponse}},
             summary="按时间范围和层级列出")
def list_(body: LifeTimelineListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.life_timeline.list(c, body)


@router.post("/v1/memories/life_timeline:get", responses={200: {"model": LifeTimelineGetResponse}},
             summary="按 ID 或周期取（逐级下钻）")
def get(body: LifeTimelineGetRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.life_timeline.get(c, body)


@router.post("/v1/memories/life_timeline:status", responses={200: {"model": LifeTimelineStatusResponse}},
             summary="生产状态")
def status(body: LifeTimelineStatusRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.life_timeline.status(c, body)


@router.post("/v1/memories/life_timeline/events:list", responses={200: {"model": LifeEventsListResponse}},
             summary="列出人生事件")
def events_list(body: LifeEventsListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.life_events.list(c, body)


@router.post("/v1/memories/life_timeline/events:get", responses={200: {"model": LifeEventsGetResponse}},
             summary="取人生事件（记录时间线、关系、叙事）")
def events_get(body: LifeEventsGetRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.life_events.get(c, body)
