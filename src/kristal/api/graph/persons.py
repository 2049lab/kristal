"""人物（社交图谱）：docs/api.md §8。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from ..capture.blobs import DownloadTarget
from ..common import Caller, Model, Out, Page


class SampleFrom(Model):
    item_id: str
    locator: dict[str, Any]


class SampleInput(Model):
    modality: Literal["voice", "face", "body"]
    ref: dict[str, Any] | None = None
    from_: SampleFrom | None = Field(None, alias="from")

    model_config = {"extra": "forbid", "populate_by_name": True}

    @model_validator(mode="after")
    def _one_of(self):
        if (self.ref is None) == (self.from_ is None):
            raise ValueError("ref 和 from 二选一")
        return self


class PersonCreateRequest(Model):
    person_type: Literal["human", "agent", "user"] = "human"
    source: Literal["user", "imported"] | None = None
    name: str | None = None
    aliases: list[str] = Field(default_factory=list)
    # 名字常被听成的写法、英文名（如 Gran、格蓝）：ASR 把名字写错时按读音匹配人物；名字的拼音服务端自己算，不用给
    spoken_names: list[str] = Field(default_factory=list, max_length=20)
    description: str | None = None
    relation_to_user: str | None = None
    appearance: str | None = Field(None, max_length=1000)
    voice_traits: str | None = Field(None, max_length=1000)
    # 画像：维度 → 内容（text 维度给字符串，list 维度给字符串数组）；用户写的维度锁定，模型不再覆盖
    profile: dict[str, Any] | None = None
    samples: list[SampleInput] = Field(default_factory=list, max_length=20)


class PersonPatchRequest(Model):
    name: str | None = None
    aliases: list[str] | None = None
    spoken_names: list[str] | None = Field(None, max_length=20)
    description: str | None = None
    relation_to_user: str | None = None
    appearance: str | None = Field(None, max_length=1000)
    voice_traits: str | None = Field(None, max_length=1000)
    # 按维度局部更新：给了的维度改并锁定；值为 null 的维度清空并解锁（交还给模型）；没给的不动
    profile: dict[str, Any] | None = None
    person_type: Literal["human", "agent", "user"] | None = None
    confirm: bool | None = None


class SamplesRequest(Model):
    samples: list[SampleInput] = Field(min_length=1, max_length=20)


class MergeRequest(Model):
    into_person_id: str


class RelationCreateRequest(Model):
    from_person_id: str
    to_person_id: str
    type: str = Field(min_length=1)
    description: str | None = None


class RelationPatchRequest(Model):
    type: str | None = None
    description: str | None = None


class AssignRequest(Model):
    """把一组话改给一个人（concepts §8.5）。选哪些话，三选一：
    item_id + locator / locators（这几处）；item_id + cluster（这条原文里调用方的这个说话人，如 spk1，全部）；
    from_person_id（这个人的全部话，跨原文）。改给谁，二选一：person_id / new_person。"""
    item_id: str | None = None
    locator: dict[str, Any] | None = None
    locators: list[dict[str, Any]] | None = Field(None, min_length=1, max_length=500)
    cluster: str | None = None
    from_person_id: str | None = None
    role: Literal["speaker", "mentioned", "present"] = "speaker"
    person_id: str | None = None
    new_person: PersonCreateRequest | None = None
    scope: Literal["cluster", "segment"] = "cluster"
    as_sample: bool = True

    @model_validator(mode="after")
    def _one_selection(self):
        picks = [self.locator is not None or self.locators is not None, self.cluster is not None,
                 self.from_person_id is not None]
        if sum(picks) != 1:
            raise ValueError("选哪些话：locator / locators、cluster、from_person_id 三选一")
        if (picks[0] or picks[1]) and not self.item_id:
            raise ValueError("按位置、按说话人选时要给 item_id")
        if self.locator is not None and self.locators is not None:
            raise ValueError("locator 和 locators 只给一个")
        return self


class SampleCount(Out):
    voice: int
    face: int
    body: int


class SampleKindCount(Out):
    anchor: int
    observed: int


class SampleCounts(Out):
    voice: SampleKindCount
    face: SampleKindCount
    body: SampleKindCount


class PersonOut(Out):
    person_id: str
    person_type: Literal["user", "human", "agent"]
    name: str | None = None
    aliases: list[str]
    spoken_names: list[str] | None = None
    description: str | None = None
    relation_to_user: str | None = None
    appearance: str | None = None
    voice_traits: str | None = None
    profile: dict[str, Any] | None = None
    interpretation: dict[str, Any] | None = None
    source: Literal["user", "imported", "memory", "inferred"]
    confidence: float | None = None
    samples: SampleCount
    sample_counts: SampleCounts
    appearance_count: int
    created_at: str
    updated_at: str


class SampleDownload(DownloadTarget):
    bucket: str
    object_key: str


class SampleOut(Out):
    sample_id: str
    modality: str
    kind: Literal["anchor", "observed"] = "anchor"
    ref: dict[str, Any] | None = None
    from_: dict[str, Any] | None = Field(None, alias="from")
    quality: float
    usable: bool
    reason: str | None = None
    created_at: str
    download: SampleDownload | None = None   # 只在样本列表里、样本是上传的文件时有


class RelationOut(Out):
    relation_id: str
    from_person_id: str
    to_person_id: str
    type: str
    description: str | None = None
    source: str
    confidence: float | None = None
    created_at: str


class PersonCreateResponse(Out):
    person: PersonOut
    samples: list[SampleOut]


class PersonListResponse(Page):
    persons: list[PersonOut]


class PersonGraphResponse(Out):
    nodes: list[PersonOut]
    edges: list[RelationOut]


class PersonDetailResponse(Out):
    person: PersonOut
    samples: list[SampleOut]
    relations: list[RelationOut]


class SamplesResponse(Out):
    samples: list[SampleOut]


class AssignResponse(Out):
    person: PersonOut
    updated_count: int
    item_ids: list[str]
    rewrite_item_ids: list[str]
    sample: SampleOut | None = None


class ResolveRequest(Model):
    person_ids: list[str] = Field(min_length=1, max_length=200)


class ResolvedPerson(Out):
    person_id: str
    name: str | None = None
    person_type: Literal["user", "human", "agent"] | None = None
    confirmed: bool
    status: Literal["active", "merged", "deleted", "unknown"]


class ResolveResponse(Out):
    persons: dict[str, ResolvedPerson]


# ---------------- 批量取样本：转写前一次拿到本人和周围人的声纹 ----------------
class SamplesListRequest(Model):
    person_ids: list[str] | None = Field(None, min_length=1, max_length=100,
                                         description="不传 = 这个用户下有这类样本的全部人物；me 是本人")
    modality: list[Literal["voice", "face", "body"]] | None = Field(None, min_length=1, description="默认全部")
    offset: int = Field(0, ge=0, description="跳过前多少个人物，默认 0")
    page_size: int = Field(50, ge=1, le=200, description="每页多少个人物，默认 50")


class PersonSamples(Out):
    person_id: str
    person_type: str
    name: str | None = None
    relation_to_user: str | None = None
    samples: list[SampleOut]


class SamplesListResponse(Out):
    persons: list[PersonSamples]
    total: int
    next_offset: int | None = None


# ---------------- 人生快照（画像的版本，concepts §8.7） ----------------
class SnapshotVersion(Out):
    as_of: str
    mode: str
    trigger: dict[str, Any] | None = None
    changed: list[str] = []
    created_at: str


class PersonSnapshotsResponse(Page):
    person_id: str
    versions: list[SnapshotVersion]


class SnapshotsListRequest(Model):
    person_ids: list[str] | None = Field(None, min_length=1, max_length=100, description="不传 = 这个用户的全部人物；me 是本人")
    from_day: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="只要这一天及以后的版本")
    to_day: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="只要这一天及以前的版本")
    latest_only: bool | None = Field(None, description="每人只要（范围内）最新的一版")
    limit: int | None = Field(None, ge=1, le=100, description="每页条数，默认 20")
    cursor: str | None = None


class PersonSnapshot(Out):
    person_id: str
    as_of: str
    profile: dict[str, Any]
    interpretation: dict[str, Any] | None = None
    created_at: str


class SnapshotsListResponse(Page):
    snapshots: list[PersonSnapshot]


class PersonService(Protocol):
    def create(self, caller: Caller, req: PersonCreateRequest) -> dict: ...
    def list(self, caller: Caller, person_type: list[str] | None, source: list[str] | None, q: str | None,
             limit: int, cursor: str | None) -> dict: ...
    def graph(self, caller: Caller, center: str, depth: int, include_inferred: bool, min_confidence: float) -> dict: ...
    def get(self, caller: Caller, person_id: str) -> dict: ...
    def patch(self, caller: Caller, person_id: str, req: PersonPatchRequest) -> dict: ...
    def delete(self, caller: Caller, person_id: str) -> None: ...
    def add_samples(self, caller: Caller, person_id: str, req: SamplesRequest) -> dict: ...
    def list_samples(self, caller: Caller, person_id: str, modality: list[str] | None) -> dict: ...
    def delete_sample(self, caller: Caller, person_id: str, sample_id: str) -> None: ...
    def merge(self, caller: Caller, person_id: str, req: MergeRequest) -> dict: ...
    def create_relation(self, caller: Caller, req: RelationCreateRequest) -> dict: ...
    def patch_relation(self, caller: Caller, relation_id: str, req: RelationPatchRequest) -> dict: ...
    def delete_relation(self, caller: Caller, relation_id: str) -> None: ...
    def snapshots(self, caller: Caller, person_id: str, from_day: str | None, to_day: str | None, limit: int | None,
                  cursor: str | None) -> dict: ...
    def snapshots_list(self, caller: Caller, req: SnapshotsListRequest) -> dict: ...
    def samples_list(self, caller: Caller, req: SamplesListRequest) -> dict: ...
    def assign(self, caller: Caller, req: AssignRequest) -> dict: ...
    def resolve(self, caller: Caller, req: ResolveRequest) -> dict: ...

