"""身份比对（concepts §8.4）：把素材里待识别的对象（说话人、一张脸）和用户认识的人对上。

“谁是谁”的方法是可替换的策略（Identifier）：第一版用多模态模型，以后可以换声纹、人脸向量，协议不变。
置信度三档（concepts §8.4）：高 → matched（给代号和名字）；中 → candidate（给代号不给名字，不留样本）；
低或模型说是新人 → created（新建未知人物）/ unknown（不新建）。宁可不认，也不认错。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Sequence

from .directory import PersonCard
from .persons import HIGH_CONFIDENCE, MID_CONFIDENCE

MEDIA_BUDGET = 16          # 一次比对最多交给模型几段媒体（2026-11-12 实测 omni 16 段可用）【初值】
CLIPS_PER_SUBJECT = 2      # 每个待识别对象最多用几段代表片段【初值】
CLIPS_PER_CANDIDATE = 2    # 每个候选人最多几段样本（锚点优先；媒体名额不够时少给）【初值】
MAX_CANDIDATES = 15        # 候选人最多几个（本人、有锚点的、最近出现的优先）【初值】
MATERIAL_MAX_MS = 5 * 60 * 1000  # 整段素材最多截前 5 分钟【初值】


@dataclass(frozen=True)
class Media:
    """交给模型的一段媒体：签好的 URL（对象存储内网域名）+ 媒体类型。"""
    media: str            # audio / image / video
    url: str
    format: str = "wav"   # 音频格式（input_audio.format）


@dataclass(frozen=True)
class Subject:
    key: str                               # 调用方的标识：spk1、face_2
    modality: str                          # voice / face / body
    clips: tuple[Media, ...]
    hint_name: str | None = None
    hint_role: str | None = None


@dataclass(frozen=True)
class Candidate:
    """一个候选人：人物卡片（身份、外貌、声音特点、人物内核）+ 几段样本。"""
    card: PersonCard
    clips: tuple[Media, ...] = ()
    anchored: bool = False                 # 有用户注册或确认过的样本


@dataclass(frozen=True)
class Material:
    """整段素材：给模型看上下文（谁叫谁“张总”、谁在汇报）。"""
    media: Media | None = None
    transcript: str = ""                   # 说话人写 subjects 的 key
    caption: str = ""


@dataclass(frozen=True)
class Verdict:
    key: str
    person_id: str | None                  # 认出的人物代号（长代号）；新人 / 认不出为 None
    confidence: float
    reason: str = ""


class Identifier(ABC):
    """谁是谁。实现只做判断，不建人物、不存样本（那些由 PersonService 按结果做）。"""

    @abstractmethod
    def identify(self, subjects: Sequence[Subject], material: Material | None, candidates: Sequence[Candidate],
                 trace: str = "-") -> list[Verdict]: ...


def status_of(v: Verdict, create_unknown: bool) -> str:
    """判断 → 对外的状态：matched / candidate / created / unknown。"""
    if v.person_id and v.confidence >= HIGH_CONFIDENCE:
        return "matched"
    if v.person_id and v.confidence >= MID_CONFIDENCE:
        return "candidate"
    return "created" if create_unknown else "unknown"


@dataclass
class Identification:
    """一张比对单（存 Redis，24 小时）：请求、状态、结果。只存文件引用和调用方给的 key，不存音视频内容。"""
    identification_id: str
    account_domain: str
    user_id: str
    app_id: str
    request: dict[str, Any]
    status: str = "pending"                # pending / done / failed
    results: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"identification_id": self.identification_id, "account_domain": self.account_domain,
                "user_id": self.user_id, "app_id": self.app_id, "request": self.request, "status": self.status,
                "results": self.results, "error": self.error, "created_at": self.created_at,
                "updated_at": self.updated_at}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Identification":
        return Identification(d["identification_id"], d["account_domain"], d["user_id"], d["app_id"], d["request"],
                              d.get("status", "pending"), d.get("results") or [], d.get("error"),
                              d.get("created_at", ""), d.get("updated_at", ""))

    def out(self) -> dict[str, Any]:
        o: dict[str, Any] = {"identification_id": self.identification_id, "status": self.status}
        if self.status == "done":
            o["results"] = self.results
        if self.error:
            o["error"] = self.error
        o.update({"created_at": self.created_at, "updated_at": self.updated_at})
        return o


class IdentificationRepo(ABC):
    @abstractmethod
    def save(self, x: Identification, ttl_seconds: int) -> None: ...

    @abstractmethod
    def get(self, d: str, u: str, identification_id: str) -> Identification | None:
        """只返回这个用户的比对单（用户隔离）。"""

    @abstractmethod
    def delete_user(self, d: str, u: str) -> None: ...

    # ---- 场景：同一个 thread_id 里已经认出来的人（调用方保证同一个 key 始终是同一个人）----
    @abstractmethod
    def scene_get(self, d: str, u: str, thread_id: str) -> dict[str, dict[str, Any]]:
        """“模态:key” → {person_id, status, confidence, tries}。"""

    @abstractmethod
    def scene_put(self, d: str, u: str, thread_id: str, entries: dict[str, dict[str, Any]], ttl_seconds: int) -> None:
        """写入（覆盖同一个“模态:key”）并刷新整个场景的过期时间。"""


def scene_key(modality: str, key: str) -> str:
    return f"{modality}:{key}"


class MediaClipper(ABC):
    """按片段截出一个小文件：音频截段（转成 16k 单声道 wav）、图片裁框、视频截段或抽一帧。"""

    @abstractmethod
    def clip(self, source: str | bytes, media: str, range_ms: Sequence[int] | None,
             region: dict[str, float] | None) -> tuple[bytes, str, int | None]:
        """source：服务端可读的 URL，或文件内容。返回 (内容, mime, 时长毫秒)。"""
