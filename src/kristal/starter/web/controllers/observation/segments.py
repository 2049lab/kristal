"""观察段（Segment）查询与批量读取接口。"""

from fastapi import APIRouter

from kristal.api.observation.segments import (SegmentsGetRequest, SegmentsGetResponse, SegmentsListRequest,
                                                SegmentsListResponse)

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["观察段"], responses=ERRORS)


@router.post("/v1/segments:list", responses={200: {"model": SegmentsListResponse}}, summary="按条件分页查观察段")
def list_segments(body: SegmentsListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.segments.list(c, body)


@router.post("/v1/segments:get", responses={200: {"model": SegmentsGetResponse}}, summary="批量读观察段")
def get_segments(body: SegmentsGetRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.segments.get_many(c, body)
