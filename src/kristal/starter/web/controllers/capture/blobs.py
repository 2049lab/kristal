"""文件接口，以及 mock OSS 的上传、下载地址。"""

from fastapi import APIRouter, Depends, Request, Response

from kristal.api.capture.blobs import (BlobCompleteResponse, BlobCreateRequest, BlobCreateResponse, BlobGetResponse,
                                       BlobRegisterRequest, BlobRegisterResponse, BlobsBatchCreateRequest,
                                       BlobsBatchCreateResponse)

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Access, Caller, CallerDep, Services, ServicesDep, access_query

router = APIRouter(route_class=EnvelopeRoute, tags=["文件"], responses=ERRORS)


@router.post("/v1/blobs", responses={200: {"model": BlobCreateResponse}}, summary="申请上传")
def create_blob(body: BlobCreateRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.blobs.create(c, body)


@router.post("/v1/blobs:batch", responses={200: {"model": BlobsBatchCreateResponse}}, summary="批量申请上传")
def create_blobs_batch(body: BlobsBatchCreateRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.blobs.create_batch(c, body)


@router.post("/v1/blobs/{blob_id}:complete", responses={200: {"model": BlobCompleteResponse}}, summary="通知上传完成")
def complete_blob(blob_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.blobs.complete(c, blob_id)


@router.post("/v1/blobs:register", responses={200: {"model": BlobRegisterResponse}}, summary="登记已在对象存储上的对象（不上传）")
def register_blob(body: BlobRegisterRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.blobs.register(c, body)


@router.get("/v1/blobs/{blob_id}", responses={200: {"model": BlobGetResponse}}, summary="文件信息和下载地址")
def get_blob(blob_id: str, access: Access = Depends(access_query), c: Caller = CallerDep, s: Services = ServicesDep):
    return s.blobs.get(c, blob_id, access)


oss = APIRouter(tags=["文件存储"], include_in_schema=True)


@oss.put("/files/{blob_id}", status_code=200, summary="上传文件内容（没配 S3 时；地址由申请上传返回，带签名）")
async def oss_put(blob_id: str, request: Request, expires: str | None = None, sig: str | None = None,
                  s: Services = ServicesDep):
    s.blobs.oss_put(blob_id, await request.body(), expires, sig)
    return Response(status_code=200)


@oss.get("/files/{blob_id}", summary="下载文件内容（没配 S3 时；地址由读文件信息返回，带签名）")
def oss_get(blob_id: str, expires: str | None = None, sig: str | None = None, s: Services = ServicesDep):
    data, mime = s.blobs.oss_get(blob_id, expires, sig)
    return Response(content=data, media_type=mime)
