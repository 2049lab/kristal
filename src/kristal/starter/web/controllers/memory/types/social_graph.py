"""社交图谱记忆专属接口的 FastAPI 控制器（docs/api.md §9.5）。"""

from fastapi import APIRouter

from kristal.api.memory.types.social_graph import (
    SocialGraphGetRequest,
    SocialGraphGetResponse,
    SocialGraphListRequest,
    SocialGraphListResponse,
    SocialGraphViewRequest,
    SocialGraphViewResponse,
)

from ....envelope import EnvelopeRoute
from ..._common import ERRORS, Caller, CallerDep, Services, ServicesDep

router = APIRouter(route_class=EnvelopeRoute, tags=["社交图谱记忆"], responses=ERRORS)


@router.post("/v1/memories/social_graph:list", responses={200: {"model": SocialGraphListResponse}},
             summary="按亲疏与活跃度列出角色社交记忆")
def list_(body: SocialGraphListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.social_graph.list(c, body)


@router.post("/v1/memories/social_graph:get", responses={200: {"model": SocialGraphGetResponse}},
             summary="按人物代号或记忆 ID 批量取角色社交记忆")
def get(body: SocialGraphGetRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.social_graph.get(c, body)


@router.post("/v1/memories/social_graph:graph", responses={200: {"model": SocialGraphViewResponse}},
             summary="取以用户为中心的完整属性图（节点与关系边）")
def graph(body: SocialGraphViewRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.social_graph.graph(c, body)
