"""委托用户注销路由（docs/api.md §6 `POST /v1/users:delete`）：开通白名单的 app 在 strict 签名下注销所属账号域内的用户。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from kristal.api.capture.items import DeletionResponse
from kristal.api.platform.admin import UserDeleteRequest
from kristal.domain.errors import invalid_request

from ...auth import user_deleter
from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["删除"], responses=ERRORS)


async def _no_body(request: Request) -> None:
    if await request.body():
        raise invalid_request("注销没有请求体：注销的是签名里 X-User-Id 那个用户")


@router.post("/v1/users:delete", status_code=202, responses={202: {"model": DeletionResponse}}, summary="用户注销",
             dependencies=[Depends(_no_body)])
def delete_user(c: Caller = Depends(user_deleter), s: Services = ServicesDep):
    req = UserDeleteRequest(account_domain=c.account_domain, user_id=c.user_id)
    return JSONResponse(s.admin.delete_user(req, by=c), status_code=202)
