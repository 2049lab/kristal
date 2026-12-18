"""观察层的扩展点（internals/pipeline.md §5.3–5.4）：一类数据从 Item 到 Segment 的每一步都是一个可替换的策略。

编排（application/pipeline）只依赖这里的抽象，从来不出现“如果是音频就……”；让一种新数据进入观察层、
换一种分段方式，都是写一个实现类组进 ObservationProfile，不改编排。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from ..graph.directory import PersonCard
from ..models import ItemRecord
from ..ports import MediaClip, UnpackedBlock
from .model import ObservationState, RenderedSegment, Segment, SegmentDraft, SegmentPlan, TailState, Understanding, \
    Unit


class ThreadResolver(ABC):
    """归入哪条素材线。默认值在写入时已按 kind 补好（domain/capture/threads.py），这里可以再细分。"""

    @abstractmethod
    def thread_of(self, item: ItemRecord) -> str: ...


class UnitExtractor(ABC):
    """Item → 时间轴上的最小单元。返回空表示这条原文没有能进入观察层的内容。"""

    @abstractmethod
    def extract(self, item: ItemRecord) -> list[Unit]: ...

    def pending_files(self, item: ItemRecord) -> list[dict[str, Any]]:
        """返回需先由 FileUnpacker 前置解包为有序 ContentBlock[]（UnpackedBlock[]）的原始文件列表；默认为空。"""
        return []

    def pending_media(self, item: ItemRecord,
                      unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[dict[str, Any]]:
        """返回尚未自带理解文本、需交由多模态/ASR 分析器充实展开的块描述符列表；默认为空。"""
        return []

    def extract_with_media(self, item: ItemRecord,
                           analyzed: Mapping[int, Sequence[MediaClip]] | None = None,
                           unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[Unit]:
        """结合前置解包出的 UnpackedBlock[] 与多模态/ASR 解析出的 MediaClip[] 展开 Unit；默认退回 extract(item)。"""
        return self.extract(item)


class SegmentationPolicy(ABC):
    """在一条素材线的时间轴上切段：哪些单元组成闭合的段，哪些留在尾部等后续素材。"""

    @abstractmethod
    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan: ...

    @abstractmethod
    def affected(self, closed: Sequence[Segment], new_units: Sequence[Unit]) -> list[Segment]:
        """新单元会让哪些已闭合的段需要重切（时间重叠或挨得很近：段要接着往下长）。"""

    @abstractmethod
    def wake_after(self, tail: Sequence[Unit], tail_state: TailState, now: datetime) -> float:
        """尾部非空时，多少秒后再来看一次能不能闭合。"""


class SegmentRenderer(ABC):
    """段草稿 → 通用的清洗结果（条目、纯文本、专属数据、附件、来源）。确定性，不调模型。"""

    @abstractmethod
    def render(self, draft: SegmentDraft) -> RenderedSegment: ...


@dataclass(frozen=True)
class UnderstandContext:
    """理解一段时能参考的：这类素材的说明（context 合并后）、这条素材线之前的进展、人物表。"""

    material: str
    progress: str
    persons: dict[str, PersonCard]
    trace: str = "-"


class SegmentUnderstander(ABC):
    """理解一段：标题、摘要、标签。客观描述，不针对任何记忆类型。通常调模型。"""

    @abstractmethod
    def understand(self, seg: RenderedSegment, ctx: UnderstandContext) -> Understanding: ...


class ObservationBuilder(ABC):
    """Segment → Observation：维护素材线的分档摘要，并给生成下一段提供上下文。"""

    @abstractmethod
    def absorb(self, state: ObservationState, seg: Segment) -> ObservationState: ...

    @abstractmethod
    def context_for(self, state: ObservationState, visibility: str) -> str: ...

    def rebuild(self, segments: Sequence[Segment]) -> ObservationState:
        """从头重建（段被替代、密级变化时用）。默认按时间逐段 absorb。"""
        state = ObservationState()
        for s in sorted(segments, key=lambda s: s.start_at):
            state = self.absorb(state, s)
        return state
