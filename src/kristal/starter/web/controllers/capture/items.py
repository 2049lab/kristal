"""写入、溯源、删除接口。"""

from fastapi import APIRouter, Depends, Request, Response

from kristal.api.capture.items import (DataDeleteRequest, DeletionResponse, DeletionStatus, ItemGetResponse,
                                          ItemsBatchRequest, ItemsBatchResponse, ItemsGetRequest, ItemsGetResponse,
                                          ItemsListRequest, ItemsListResponse, LookupResponse, ReprocessRequest,
                                          SetVisibilityRequest, SetVisibilityResponse)
from kristal.api.common import Kind

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Access, Caller, CallerDep, Services, ServicesDep, access_query

router = APIRouter(route_class=EnvelopeRoute, responses=ERRORS)


@router.post("/v1/items:batch", tags=["写入"], responses={200: {"model": ItemsBatchResponse}}, summary="批量写入")
def write_batch(body: ItemsBatchRequest, request: Request, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.write_batch(c, body, trace=request.state.trace_id)


@router.post("/v1/items/{item_id}:set-visibility", tags=["写入"], responses={200: {"model": SetVisibilityResponse}},
             summary="修改密级")
def set_visibility(item_id: str, body: SetVisibilityRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.set_visibility(c, item_id, body)


@router.post("/v1/items/{item_id}:reprocess", tags=["写入"], status_code=202, summary="重新处理")
def reprocess(item_id: str, body: ReprocessRequest, request: Request, c: Caller = CallerDep,
              s: Services = ServicesDep):
    s.items.reprocess(c, item_id, body, trace=request.state.trace_id)
    return Response(status_code=202)


@router.get("/v1/items:lookup", tags=["写入"], responses={200: {"model": LookupResponse}},
            summary="用 external_id 换 item_id")
def lookup(kind: Kind, external_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.lookup(c, kind, external_id)


@router.post("/v1/items:get", tags=["溯源"], responses={200: {"model": ItemsGetResponse}}, summary="批量读原文")
def get_many(body: ItemsGetRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.get_many(c, body)


@router.post("/v1/items:list", tags=["溯源"], responses={200: {"model": ItemsListResponse}}, summary="按条件分页查原文")
def list_items(body: ItemsListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.list(c, body)


@router.get("/v1/items/{item_id}", tags=["溯源"], responses={200: {"model": ItemGetResponse}}, summary="读原文详情")
def get_item(item_id: str, access: Access = Depends(access_query), c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.get(c, item_id, access)


@router.delete("/v1/items/{item_id}", tags=["删除"], status_code=202,
               summary="删除一条（立即读不到；已进入观察层的，段和记忆随后异步更新）")
def delete_item(item_id: str, request: Request, c: Caller = CallerDep, s: Services = ServicesDep):
    s.items.delete(c, item_id, trace=request.state.trace_id)
    return Response(status_code=202)


@router.post("/v1/data:delete", tags=["删除"], status_code=202, responses={202: {"model": DeletionResponse}},
             summary="按条件删除")
def delete_by_filter(body: DataDeleteRequest, request: Request, c: Caller = CallerDep, s: Services = ServicesDep):
    from fastapi.responses import JSONResponse
    return JSONResponse(s.items.delete_by_filter(c, body, trace=request.state.trace_id), status_code=202)


@router.get("/v1/data/deletions/{deletion_id}", tags=["删除"], responses={200: {"model": DeletionStatus}},
            summary="删除进度")
def deletion_status(deletion_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.items.deletion_status(c, deletion_id)
