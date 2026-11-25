"""身份比对：docs/api.md §8“身份比对”。异步，提交返回比对单，结果按单取。"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import Field, model_validator

from ..common import Caller, Model, Out


class IdentifySample(Model):
    """一段代表片段：上传好的文件（ref）+ 区间 / 画框，或已写入的原文里的一处（from）。"""
    ref: dict[str, Any] | None = None
    range_ms: list[int] | None = Field(None, min_length=2, max_length=2)
    region: dict[str, float] | None = None          # 图片、视频里的框：{x, y, w, h}，0–1 的相对坐标
    from_: dict[str, Any] | None = Field(None, alias="from")
    modality: Literal["voice", "face", "body"] | None = None   # 不给时用请求的 modality

    @model_validator(mode="after")
    def _one_source(self) -> "IdentifySample":
        if (self.ref is None) == (self.from_ is None):
            raise ValueError("ref 和 from 二选一")
        if self.range_ms is not None and self.range_ms[1] <= self.range_ms[0]:
            raise ValueError("range_ms 要是 [起, 止]，止大于起")
        for k in ("x", "y", "w", "h"):
            if self.region is not None and not 0 <= float(self.region.get(k, 0 if k in "xy" else 1)) <= 1:
                raise ValueError("region 是 0–1 的相对坐标")
        return self


class IdentifySubject(Model):
    key: str = Field(min_length=1, max_length=64)
    samples: list[IdentifySample] = Field(min_length=1, max_length=5)
    hint: dict[str, Any] | None = None


class IdentifyMaterial(Model):
    """整段素材：给模型看上下文。transcript 的格式同 media 的 payload.transcript，说话人写 subjects 的 key。"""
    ref: dict[str, Any] | None = None
    transcript: dict[str, Any] | None = None
    caption: str | None = Field(None, max_length=2000)


class IdentifyRequest(Model):
    subjects: list[IdentifySubject] = Field(min_length=1, max_length=20)
    material: IdentifyMaterial | None = None
    modality: Literal["voice", "face", "body"] | None = None
    create_unknown: bool = True
    # 场景：同一段录音 / 视频拆成的多个文件给同一个 thread_id（同写原文时的 thread_id），调用方保证同一个 key 始终是同一个人。
    # 这个场景里已经认出来的 key 直接沿用、不再比对，只比新出现的 key；mode=full 时全部重新比对
    thread_id: str | None = Field(None, min_length=1, max_length=256)
    mode: Literal["incremental", "full"] = "incremental"

    @model_validator(mode="after")
    def _modalities(self) -> "IdentifyRequest":
        for s in self.subjects:
            for x in s.samples:
                if (x.modality or self.modality) is None:
                    raise ValueError("每段片段要有 modality（或在请求上给默认的 modality）")
        if len({s.key for s in self.subjects}) != len(self.subjects):
            raise ValueError("subjects 的 key 不能重复")
        return self


class IdentifyResult(Out):
    key: str
    status: Literal["matched", "candidate", "created", "unknown"]
    person_id: str | None = None
    person_type: Literal["user", "human", "agent"] | None = None  # 有 person_id 时有；matched + user 就是用户本人
    name: str | None = None
    confidence: float | None = None
    samples_added: list[str] | None = None
    reused: bool | None = None          # true：这个 key 在这个场景（thread_id）里已经认出过，直接沿用，没有重新比对


class IdentifyResponse(Out):
    identification_id: str
    status: Literal["pending", "done", "failed"]
    results: list[IdentifyResult] | None = None
    error: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class IdentityService(Protocol):
    def identify(self, caller: Caller, req: IdentifyRequest) -> dict: ...
    def identification(self, caller: Caller, identification_id: str) -> dict: ...
