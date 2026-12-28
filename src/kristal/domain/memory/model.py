"""记忆层的聚合和值对象（internals/pipeline.md §5.5）。所有记忆类型共用：类型专属内容只放在 data 里。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..access.labels import Label
from ..graph.directory import PersonCard

if TYPE_CHECKING:
    from ..observation.model import Segment


@dataclass(frozen=True)
class UserKey:
    account_domain: str
    user_id: str


@dataclass(frozen=True)
class InputSegment:
    """记忆模型看到的一段素材（BuildInput 的一项）。ref 是给模型的短标 cN，不暴露真实 ID。"""

    ref: str
    segment_id: str
    kind: str
    subtype: str
    material: str
    start_at: datetime
    end_at: datetime
    utc_offset: str
    title: str
    summary: str
    text: str
    persons: tuple[str, ...]
    person_hints: tuple[tuple[str, str], ...]
    label: Label
    line: str = ""  # 来自哪条素材线（observation_id）：同一时间的多条线要能分开、也能对上
    points: tuple[str, ...] = ()
    source: str = ""
    attention: str = "full"     # 认知透镜关注档位："index" | "full"
    directive: str = ""         # 认知透镜拼装的本段阅读指引
    thread_context: str = ""    # 本素材线组头前情（仅该素材线组首段存在跳段前序时填充）

    @staticmethod
    def of(ref: str, s: "Segment", material: str, text: str, *, attention: str = "full",
           directive: str = "", thread_context: str = "") -> "InputSegment":
        """Segment → 模型输入的一项：所有记忆类型共用。text 为空表示只给标题、摘要和要点。"""
        return InputSegment(ref, s.segment_id, s.kind, s.subtype, material, s.start_at, s.end_at, s.utc_offset,
                            s.title, s.summary, text, tuple(s.person_codes(bool(text))),
                            tuple(sorted(s.person_hints.items())), s.label, s.observation_id, tuple(s.points),
                            s.source_brief, attention, directive, thread_context)


@dataclass(frozen=True)
class BuildInput:
    """一个工作单元的**全部**模型输入：配料表按它算，所以模型看到的必须都在这里（concepts §6.5）。"""

    key: UserKey
    unit: str
    primary: tuple[InputSegment, ...] = ()        # 主要素材（如当天的段）
    context: tuple[InputSegment, ...] = ()        # 承接上下文（如前一个有内容那天的段摘要）
    children: tuple["MemoryRecord", ...] = ()     # 上卷时的下一级记忆
    persons: dict[str, PersonCard] = field(default_factory=dict)  # 人物表（社交图谱里查到的卡片）
    lines: dict[str, str] = field(default_factory=dict)  # 素材线 → 来源（哪个 app、哪种设备）：同类素材多端并行时分得开
    extra: dict[str, Any] = field(default_factory=dict)  # 类型专属的输入（如事件梗概的记录、关系），也算模型的输入
    extra_labels: tuple[Label, ...] = ()  # 只以短句进了输入的段的配料表（如日叙事前情里事件的记录），也算进配料表

    @property
    def empty(self) -> bool:
        return not self.primary and not self.children

    @property
    def label(self) -> Label:
        groups = set()
        for s in (*self.primary, *self.context):
            groups |= s.label.groups
        for c in self.children:
            groups |= c.label.groups
        for lab in self.extra_labels:
            groups |= lab.groups
        return Label(frozenset(groups))


@dataclass(frozen=True)
class MemoryDraft:
    """模型生成的结果：正文只用人物代号；sources 是 (segment_id, 这一段对这条记忆的重要程度)。"""

    content_template: str
    data: dict[str, Any]
    start_at: datetime
    end_at: datetime
    sources: tuple[tuple[str, float], ...]
    level: str = ""      # 类型自定义的过滤维度（人生叙事是层级 day / month / year），召回时按它筛
    index: int = 0       # 同一个工作单元里的第几条；同一位置重建 ID 不变
    # 生成过程的诊断（只放 ID、取值、计数，不放内容）：T4 记进日志，不存储、不对外，如选了哪个文风模板、修正的结论
    notes: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass
class MemoryRecord:
    """聚合根：同一（类型, 工作单元, 序号）唯一；built_revision 只增不减；配料表 = 输入的组的并集。"""

    memory_id: str
    account_domain: str
    user_id: str
    memory_type: str
    unit: str
    level: str
    content_template: str
    data: dict[str, Any]
    start_at: datetime
    end_at: datetime
    label_id: str
    label: Label
    sources: list[tuple[str, float]]
    built_revision: int
    version: int = 1
    created_at: str = ""
    updated_at: str = ""

    @staticmethod
    def id_of(key: UserKey, memory_type: str, unit: str, index: int = 0) -> str:
        h = hashlib.sha1(f"{key.account_domain}\n{key.user_id}\n{memory_type}\n{unit}\n{index}".encode()).hexdigest()
        return f"mem_{h[:24]}"

    @property
    def visibility(self) -> str:
        return self.label.visibility

    @property
    def time_key(self) -> tuple[int, str]:
        """排序和翻页的键：(开始时间毫秒, memory_id)，和存储里 start_ms 列一致。"""
        return int(self.start_at.timestamp() * 1000), self.memory_id

    def same_content(self, draft: MemoryDraft, label_id: str) -> bool:
        return (self.content_template, self.data, self.label_id, [tuple(s) for s in self.sources]) == (
            draft.content_template, draft.data, label_id, [tuple(s) for s in draft.sources])


@dataclass(frozen=True)
class Candidate:
    """一路召回给出的候选；rank 从 1 开始，融合只看名次不看分数。"""

    memory_id: str
    rank: int
    score: float = 0.0
    hint: str = ""  # 召回时顺带的线索（如语义命中的是第几块），给精排挑文本用；融合时保留第一个非空的
