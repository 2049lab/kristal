"""令牌接口。"""

from fastapi import APIRouter

from mem_server.api.access.tokens import TokenRequest, TokenResponse

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["令牌"], responses=ERRORS)


@router.post("/v1/tokens", response_model=None, responses={200: {"model": TokenResponse}}, summary="换短期令牌")
def issue_token(body: TokenRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.tokens.issue(c, body)
