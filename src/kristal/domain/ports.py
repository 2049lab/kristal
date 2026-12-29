"""横切端口（internals/pipeline.md §5.2）：外部依赖全部走这里定义的抽象，实现在 infrastructure，mock 实现保留。

domain 只定义协议，不依赖框架和存储；application 的编排只认这些端口，换供应商只改组合根。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Protocol, Sequence

from .models import Lane, Pool


# ---------------- 时钟、ID ----------------

class Clock(Protocol):
    def now(self) -> datetime: ...


class IdGen(Protocol):
    def next(self, prefix: str) -> str:
        """带前缀的 ID，如 itm_xxx。多副本下不能撞。"""

    def secret(self, prefix: str) -> str:
        """不可猜的随机串（令牌、SK）。"""


# ---------------- 任务 ----------------

@dataclass(frozen=True)
class Task:
    """一张任务便签：只有任务名和对象 ID，不放用户内容（internals/pipeline.md §2）。

    dedup 是投递去重键；trace 是发起它的请求 ID，贯穿 T1–T4 的日志，排查时按它串起整条链路。
    pool 由分发层按处理器盖上，和 lane 一起决定进哪个队列（queue）；旧消息没有 pool，按 main 读。
    """

    name: str
    args: dict[str, Any]
    dedup: str
    lane: Lane = Lane.RT
    trace: str = "-"
    attempt: int = 0
    pool: Pool = Pool.MAIN

    @property
    def queue(self) -> str:
        """池 × 车道：rt、bulk、heavy-rt、heavy-bulk。"""
        return str(self.lane) if self.pool is Pool.MAIN else f"{self.pool}-{self.lane}"

    def to_body(self) -> dict[str, Any]:
        return {"name": self.name, "args": self.args, "dedup": self.dedup, "lane": str(self.lane),
                "trace": self.trace, "attempt": self.attempt, "pool": str(self.pool)}

    @staticmethod
    def from_body(body: dict[str, Any]) -> "Task":
        return Task(body["name"], dict(body.get("args") or {}), body["dedup"], Lane(body.get("lane", "rt")),
                    body.get("trace", "-"), int(body.get("attempt", 0)), Pool(body.get("pool", "main")))

    def describe(self) -> str:
        return f"{self.name} {json.dumps(self.args, ensure_ascii=False, sort_keys=True)}"


class TaskQueue(ABC):
    """投递任务。实现负责“至少一次”送达；去重、锁由 application 的分发层负责。"""

    @abstractmethod
    def send(self, task: Task, delay_seconds: float = 0) -> None: ...

    def send_many(self, tasks: list[Task]) -> None:
        """一次投递多条即时任务。消息队列实现按车道批量发送（单条同步发送在一个进程里是串行的，见 internals/pipeline.md §4.2）。"""
        for t in tasks:
            self.send(t)


class Dedup(Protocol):
    """投递去重标记（Redis SET NX + TTL）。丢了只会多投一次，不影响正确性。
    标记的值是在途那张便签的 trace_id：后来的信号合并进去时，日志里写明合并进了哪条链路（observability.md §1）。"""

    def claim(self, key: str, ttl_seconds: int, holder: str = "") -> bool: ...
    def holder(self, key: str) -> str | None:
        """在途那张便签的 trace_id；标记已过期、被放掉时为 None。"""
    def release(self, key: str) -> None: ...
    # 完成标记（任务的这份输入已经处理过）：丢了只会多跑一次
    def done(self, key: str) -> bool: ...
    def mark_done(self, key: str, ttl_seconds: int) -> None: ...


class Lock(Protocol):
    def renew(self) -> bool: ...
    def release(self) -> None: ...


class Locker(Protocol):
    """对象锁：值是随机 token，带 TTL，只删自己的锁（internals/pipeline.md §3.1）。"""

    def acquire(self, key: str, ttl_seconds: int) -> Lock | None: ...


class Counter(Protocol):
    """带 TTL 的计数器：任务失败次数、写入限流窗口。"""

    def incr(self, key: str, ttl_seconds: int, amount: int = 1) -> int: ...
    def reset(self, key: str) -> None: ...


# ---------------- 大模型 ----------------

class GenerationError(RuntimeError):
    """模型调用失败或输出不合格（重试后仍然）。任务据此失败，交给重试 / 毒数据处理。"""


class RateLimited(GenerationError):
    """被限速：任务延迟重投，不占着 worker 等，也不计失败次数（internals/pipeline.md §4.1）。"""


@dataclass(frozen=True)
class PromptSpec:
    """一个模型任务：提示词、输入渲染、输出解析和 mock 都写在一处，生产和测试走同一份定义。

    - stage：模型阶段，模型配置按名字精确匹配选模型和参数（如理解用快模型、叙事用强模型）。由使用它的记忆类型
      （MemoryModel.stages）或清洗规则包声明，如 `life_timeline.write`、`observation.understand.audio`；
    - render(payload) → 用户消息：字符串，或内容数组（文字 + input_audio / image_url / video_url，媒体都是签名 URL）；
      parse(模型输出, payload) → 校验、规整后的结果，不合格抛 ValueError；
    - mock(payload) → 确定性的结果，MockGenerator 用它，单测不依赖外部服务。
    """

    name: str
    stage: str
    system: str
    render: Callable[[dict[str, Any]], str | list[dict[str, Any]]]
    parse: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
    mock: Callable[[dict[str, Any]], dict[str, Any]]
    temperature: float = 0.7
    max_tokens: int = 4096


class Generator(ABC):
    """生成模型端口：输入结构化 payload，输出 JSON 对象。实现记完整的输入输出（docs/internals/observability.md §2.3）。"""

    @abstractmethod
    def run(self, spec: PromptSpec, payload: dict[str, Any], *, trace: str = "-") -> dict[str, Any]: ...


@dataclass(frozen=True)
class QuestionSpec:
    """快速决策模型的单个结构化判别问题（`noul` 二元是否 / `choice` 枚举归类 / `score` 分档打分）。"""

    type: str
    instructions: str
    criteria: Mapping[str, str] | Sequence[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "instructions": self.instructions}
        if self.criteria is not None:
            out["criteria"] = dict(self.criteria) if isinstance(self.criteria, Mapping) else list(self.criteria)
        return out


class DecisionModel(ABC):
    """快速结构化决策模型端口（JEV）：输入待判别文本/内容块与结构化问题定义，输出各问题键对应的判别结果。"""

    @abstractmethod
    def ask(self, content: str | list[dict[str, Any]],
            questions: Mapping[str, QuestionSpec | Mapping[str, Any]], *,
            system: str = "", trace: str = "-") -> dict[str, Any]: ...

    def close(self) -> None:
        """释放底层连接池资源；默认无操作。"""


@dataclass(frozen=True)
class MediaDescribeInput:
    """内嵌多模态块理解输入：支持原始字节或外部可读 URL，附带所在对话/文档的上下文文本。"""

    media_type: str     # "image" | "audio" | "video"
    mime_type: str
    data: bytes | None = None
    url: str | None = None
    context: str = ""
    name: str = ""


class MediaDescriber(ABC):
    """内嵌多模态单块描述抽象基类：结合上下文将图片/音频/视频块转为客观文本说明；未启用或无法读取时返回 None。"""

    @abstractmethod
    def describe(self, inp: MediaDescribeInput, *, trace: str = "-") -> str | None: ...


class NoopMediaDescriber(MediaDescriber):
    """默认空实现：未配置多模态大模型时自动装配，返回 None，由下游渲染回退为 [图片]/[音频]/[视频] 占位符。"""

    def describe(self, inp: MediaDescribeInput, *, trace: str = "-") -> str | None:
        return None


DerivedBlobSaver = Callable[[bytes, str, str | None], str]


@dataclass(frozen=True)
class MediaClip:
    """独立媒体文件经 MediaAnalyzer 解析产出的时间片/内容片：
    - SimpleMultimodalAnalyzer：图片产出单块 image；音视频产出带 time_ms 的逻辑切片块（音频可选带 speaker_tag 区分未知说话人轮次）；
    - 高级实现（如抽关键帧图文混排的视频理解器、带声纹分离的专业 ASR）可在 blocks 中组合多模态块或携带 speaker/role，下游切段零改动复用。"""

    blocks: tuple[dict[str, Any], ...]
    time_ms: tuple[int, int] | None = None
    speaker: str | None = None
    speaker_name: str | None = None
    role: str | None = None
    speaker_tag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"blocks": [dict(b) for b in self.blocks]}
        if self.time_ms is not None:
            out["time_ms"] = [int(self.time_ms[0]), int(self.time_ms[1])]
        if self.speaker is not None:
            out["speaker"] = self.speaker
        if self.speaker_name is not None:
            out["speaker_name"] = self.speaker_name
        if self.role is not None:
            out["role"] = self.role
        if self.speaker_tag is not None:
            out["speaker_tag"] = self.speaker_tag
        return out

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "MediaClip":
        tms = d.get("time_ms")
        span = (int(tms[0]), int(tms[1])) if isinstance(tms, (list, tuple)) and len(tms) == 2 else None
        blocks = tuple(dict(b) for b in (d.get("blocks") or []) if isinstance(b, Mapping))
        return MediaClip(
            blocks=blocks,
            time_ms=span,
            speaker=str(d["speaker"]) if d.get("speaker") is not None else None,
            speaker_name=str(d["speaker_name"]) if d.get("speaker_name") is not None else None,
            role=str(d["role"]) if d.get("role") is not None else None,
            speaker_tag=str(d["speaker_tag"]) if d.get("speaker_tag") is not None else None,
        )


@dataclass(frozen=True)
class MediaAnalyzeInput:
    """独立媒体（media/{image,audio,video}）分析输入：支持内存字节、本地只读文件路径（供大文件流式分窗转码）或外网签名 URL。"""

    media_type: str     # "image" | "audio" | "video"
    mime_type: str
    ref: dict[str, Any]
    data: bytes | None = None
    local_path: str | None = None
    url: str | None = None
    size_bytes: int | None = None
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    name: str = ""
    context: str = ""
    put_derived_blob: DerivedBlobSaver | None = None


class MediaAnalyzer(ABC):
    """独立媒体理解与切片抽象端口：将原始图片/音频/视频解析为一组自包含 MediaClip；失败或无有效内容返回 []。"""

    @abstractmethod
    def enabled_for(self, media_type: str) -> bool: ...

    @abstractmethod
    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]: ...


class NoopMediaAnalyzer(MediaAnalyzer):
    """默认空实现：未配置多模态能力时自动装配，无附加理解文本的裸媒体直接记为 skipped，绝不产出空壳占位段。"""

    def enabled_for(self, media_type: str) -> bool:
        return False

    def analyze(self, inp: MediaAnalyzeInput, *, trace: str = "-") -> list[MediaClip]:
        return []


@dataclass(frozen=True)
class UnpackedBlock:
    """前置文件解包器（FileUnpacker）产出的单个有序内容块及其粗粒度原文定位坐标（如 `{"pages": [p, p]}`）。"""

    block: dict[str, Any]
    locator: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"block": dict(self.block)}
        if self.locator:
            out["locator"] = dict(self.locator)
        return out

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "UnpackedBlock":
        blk = dict(d.get("block") or {})
        loc = dict(d["locator"]) if isinstance(d.get("locator"), Mapping) else {}
        return UnpackedBlock(blk, loc)


@dataclass(frozen=True)
class FileUnpackInput:
    """任意受支持文件解包输入：负责将 PDF/Office/表格/网页/代码/图音视频统一拆解为有序 `UnpackedBlock[]`（不调大模型）。"""

    ref: dict[str, Any]
    mime_type: str
    name: str = ""
    data: bytes | None = None
    local_path: str | None = None
    size_bytes: int | None = None
    put_derived_blob: DerivedBlobSaver | None = None


class FileUnpacker(ABC):
    """通用文件前置解包端口（单一职责：文件二进制 -> 标准 `ContentBlock[]` + 页码 `locator`）。"""

    @abstractmethod
    def unpack(self, inp: FileUnpackInput, *, trace: str = "-") -> list[UnpackedBlock]: ...


class NoopFileUnpacker(FileUnpacker):
    def unpack(self, inp: FileUnpackInput, *, trace: str = "-") -> list[UnpackedBlock]:
        return []


# ---------------- 检索（internals/pipeline.md §8） ----------------

class Embedder(Protocol):
    """文本 → 向量。query=True 表示检索时的问题（问题和文档不对称：问题前面加一句“检索任务是什么”，文档原样），
    并用更短的超时；instruct 是这次检索的任务说明（由记忆类型给，不给用配置里的通用说明）。"""

    dim: int

    def embed(self, texts: list[str], *, query: bool = False, instruct: str = "") -> list[list[float]]: ...


@dataclass(frozen=True)
class VectorDoc:
    """一条记忆在向量索引里的元数据：过滤（用户、层级、配料表、时间）只用这些，不存正文。"""

    account_domain: str
    user_id: str
    memory_type: str
    memory_id: str
    level: str
    period: str
    start_ms: int
    end_ms: int
    label_id: str
    version: int


@dataclass(frozen=True)
class VectorHit:
    memory_id: str
    score: float
    chunk: int = 0  # 命中的是这条记忆的第几块


class VectorIndex(Protocol):
    """记忆向量索引：每种记忆类型一个集合，一条记忆切成几块。过滤条件由实现统一拼上用户、类型、层级、配料表，
    调用方拿不到裸表达式。命中只是候选：调用方要按 MySQL 里的记录和配料表重新判定（索引里的配料表可能滞后）。"""

    enabled: bool

    def replace(self, doc: VectorDoc, vectors: list[list[float]]) -> None:
        """这条记忆的块整体换成 vectors（第 i 个向量是第 i 块）：先写新的，再删多出来的旧块。"""

    def delete(self, account_domain: str, user_id: str, memory_type: str, memory_id: str) -> None: ...

    def search(self, account_domain: str, user_id: str, memory_type: str, vector: list[float],
               label_ids: list[str], levels: list[str], limit: int, lo_ms: int | None = None,
               hi_ms: int | None = None) -> list[VectorHit]:
        """块级命中，按相似度从高到低；label_ids 为空时返回空。"""

    def delete_user(self, account_domain: str, user_id: str) -> None: ...


class Reranker(Protocol):
    def score(self, query: str, documents: list[str]) -> list[float]:
        """每个文档和问题的相关度，0–1，顺序同 documents。"""


@dataclass
class NoVectorIndex:
    """没配置向量库：语义召回返回空，写索引什么都不做。"""

    enabled: bool = field(default=False)

    def replace(self, doc: VectorDoc, vectors: list[list[float]]) -> None:
        return None

    def delete(self, account_domain: str, user_id: str, memory_type: str, memory_id: str) -> None:
        return None

    def search(self, account_domain: str, user_id: str, memory_type: str, vector: list[float],
               label_ids: list[str], levels: list[str], limit: int, lo_ms: int | None = None,
               hi_ms: int | None = None) -> list[VectorHit]:
        return []

    def delete_user(self, account_domain: str, user_id: str) -> None:
        return None


# ---------------- 字段级存储加密（internals/storage.md §4） ----------------

class MasterKeyPort(Protocol):
    """主密钥包裹端口（KEK）：由外部 KMS 或本地主密钥实现，仅负责包裹与解包 32 字节每用户数据密钥（DEK）。"""

    key_version: str

    def wrap_key(self, raw_dek: bytes) -> str: ...

    def unwrap_key(self, wrapped_dek: str) -> bytes: ...


class FieldCipher(ABC):
    """存储层字段级透明加解密端口：仅在持久化序列化边界调用，领域层与应用层只见明文。"""

    enabled: bool = False

    @abstractmethod
    def encrypt(self, account_domain: str, user_id: str, scope: str, plaintext: str | None) -> str | None: ...

    @abstractmethod
    def decrypt(self, account_domain: str, user_id: str, scope: str, ciphertext: str | None) -> str | None: ...

    def erase_user(self, account_domain: str, user_id: str) -> None:
        """用户注销时销毁该用户的数据密钥并驱逐本实例缓存；默认无操作。"""
        return None


class NoopFieldCipher(FieldCipher):
    """默认空实现：未启用字段级加密时零开销原样透传。"""

    enabled: bool = False

    def encrypt(self, account_domain: str, user_id: str, scope: str, plaintext: str | None) -> str | None:
        return plaintext

    def decrypt(self, account_domain: str, user_id: str, scope: str, ciphertext: str | None) -> str | None:
        return ciphertext


NOOP_CIPHER = NoopFieldCipher()

