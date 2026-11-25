"""人物（社交图谱）接口：全部以 /v1/person 开头；用户本人可以用 me 代替 person_id。"""

from fastapi import APIRouter, Query

from mem_server.api.graph.persons import (AssignRequest, AssignResponse, MergeRequest, PersonCreateRequest,
                                          PersonCreateResponse, PersonDetailResponse, PersonGraphResponse,
                                          PersonListResponse, PersonOut, PersonPatchRequest, RelationCreateRequest,
                                          PersonSnapshotsResponse, RelationOut, RelationPatchRequest, SamplesRequest,
                                          SamplesListRequest, SamplesListResponse, SamplesResponse, SnapshotsListRequest,
                                          SnapshotsListResponse)

from ...envelope import EnvelopeRoute
from .._common import ERRORS, Caller, CallerDep, Services, ServicesDep, csv

router = APIRouter(route_class=EnvelopeRoute, prefix="/v1/person", tags=["人物"], responses=ERRORS)


# 固定路径要写在 /{person_id} 之前，避免被当成人物 ID
@router.get("/list", responses={200: {"model": PersonListResponse}}, summary="人物列表")
def list_persons(person_type: str | None = Query(None, description="逗号分隔：user、human、agent"),
                 source: str | None = Query(None, description="逗号分隔：user、imported、inferred"),
                 q: str | None = None, limit: int = Query(50, ge=1, le=200), cursor: str | None = None,
                 c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.list(c, csv(person_type), csv(source), q, limit, cursor)


@router.get("/graph", responses={200: {"model": PersonGraphResponse}}, summary="人物图谱")
def graph(center: str = "me", depth: int = Query(1, ge=1, le=2), include_inferred: bool = True,
          min_confidence: float = Query(0, ge=0, le=1), c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.graph(c, center, depth, include_inferred, min_confidence)


@router.post("/relations", responses={200: {"model": RelationOut}}, summary="新增关系")
def create_relation(body: RelationCreateRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.create_relation(c, body)


@router.patch("/relations/{relation_id}", responses={200: {"model": RelationOut}}, summary="修改关系")
def patch_relation(relation_id: str, body: RelationPatchRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.patch_relation(c, relation_id, body)


@router.delete("/relations/{relation_id}", summary="删除关系")
def delete_relation(relation_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    s.persons.delete_relation(c, relation_id)
    return None


@router.post("/attributions:assign", responses={200: {"model": AssignResponse}}, summary="订正归属")
def assign(body: AssignRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.assign(c, body)


@router.post("/samples:list", responses={200: {"model": SamplesListResponse}}, summary="批量取样本（转写前取本人和周围人的声纹）")
def samples_list(body: SamplesListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.samples_list(c, body)


@router.post("/snapshots:list", responses={200: {"model": SnapshotsListResponse}}, summary="批量取人生快照（含历史）")
def snapshots_list(body: SnapshotsListRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.snapshots_list(c, body)


@router.get("/{person_id}/snapshots", responses={200: {"model": PersonSnapshotsResponse}}, summary="人生快照的版本列表")
def snapshots(person_id: str, from_day: str | None = Query(None, alias="from"), to_day: str | None = Query(None, alias="to"),
              limit: int | None = Query(None, ge=1, le=200), cursor: str | None = None, c: Caller = CallerDep,
              s: Services = ServicesDep):
    return s.persons.snapshots(c, person_id, from_day, to_day, limit, cursor)


@router.post("", responses={200: {"model": PersonCreateResponse}}, summary="注册人物")
def create(body: PersonCreateRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.create(c, body)


@router.get("/{person_id}", responses={200: {"model": PersonDetailResponse}}, summary="读一个人物")
def get(person_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.get(c, person_id)


@router.patch("/{person_id}", responses={200: {"model": PersonOut}}, summary="修改、确认人物")
def patch(person_id: str, body: PersonPatchRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.patch(c, person_id, body)


@router.delete("/{person_id}", summary="删除人物")
def delete(person_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    s.persons.delete(c, person_id)
    return None


@router.get("/{person_id}/samples", responses={200: {"model": SamplesResponse}}, summary="样本列表（带下载地址）")
def list_samples(person_id: str, modality: str | None = Query(None, description="逗号分隔：voice、face、body"),
                 c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.list_samples(c, person_id, csv(modality))


@router.post("/{person_id}/samples", responses={200: {"model": SamplesResponse}}, summary="补充样本")
def add_samples(person_id: str, body: SamplesRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.add_samples(c, person_id, body)


@router.delete("/{person_id}/samples/{sample_id}", summary="删除样本")
def delete_sample(person_id: str, sample_id: str, c: Caller = CallerDep, s: Services = ServicesDep):
    s.persons.delete_sample(c, person_id, sample_id)
    return None


@router.post("/{person_id}:merge", responses={200: {"model": PersonOut}}, summary="合并人物")
def merge(person_id: str, body: MergeRequest, c: Caller = CallerDep, s: Services = ServicesDep):
    return s.persons.merge(c, person_id, body)
