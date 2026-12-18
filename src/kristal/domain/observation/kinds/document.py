"""结构化文档类素材的清洗规则包（internals/pipeline.md §6.6）：`document/note` 与 `document/doc`。

前置从 `payload.content` 与 `payload.attachments` 读取有序 `ContentBlock[]`，
后置统一复用 `blocks.py` 的块级多模态展开充实、切段与无说话人渲染管线。
"""

from __future__ import annotations

from typing import Mapping, Sequence

from ...models import ItemRecord, Kind
from ...ports import Generator, UnpackedBlock
from ..profiles import ObservationProfile
from .blocks import (ContentBlockRenderer, ContentBlockSegmentation, UnifiedBlockExtractor,
                     blocks_to_document_units, split_large_markdown_block)
from .common import ItemThread, LlmUnderstander, TieredSummaryBuilder

NOTE_SCENE = "用户本人记录的个人笔记、随想或备忘（内容代表用户自己的思考、记录、计划或复盘）"
DOC_SCENE = "一份结构化的文档或参考资料（重点提炼该章节的核心主题、结论、事实与关键数据；若标有外部作者，注意区分作者观点与用户本人）"

# 向后兼容导出别名
DocumentSegmentation = ContentBlockSegmentation
DocumentRenderer = ContentBlockRenderer

__all__ = [
    "DOC_SCENE",
    "DocumentRenderer",
    "DocumentSegmentation",
    "DocumentUnits",
    "NOTE_SCENE",
    "blocks_to_document_units",
    "doc_profile",
    "note_profile",
    "split_large_markdown_block",
]


class DocumentUnits(UnifiedBlockExtractor):
    """提取 `document` 的 `payload.content` 及末尾 `payload.attachments` 为有序 `UnpackedBlock[]`。"""

    def raw_blocks(self, item: ItemRecord,
                   unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[UnpackedBlock]:
        payload = item.payload or {}
        out: list[UnpackedBlock] = []
        for b in payload.get("content") or []:
            if isinstance(b, dict):
                out.append(UnpackedBlock(dict(b), {}))
        for b in payload.get("attachments") or []:
            if isinstance(b, dict):
                out.append(UnpackedBlock(dict(b), {}))
        return out


def note_profile(generator: Generator) -> ObservationProfile:
    """个人笔记（`document/note`）清洗规则包。"""
    return ObservationProfile(
        name="note",
        selector="document/note",
        threads=ItemThread(),
        units=DocumentUnits(),
        segmentation=ContentBlockSegmentation(),
        renderer=ContentBlockRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.note", scene=NOTE_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=lambda item: item.kind is Kind.DOCUMENT,
        parallel_understand=True,
    )


def doc_profile(generator: Generator) -> ObservationProfile:
    """结构化文档（`document/doc`）清洗规则包。"""
    return ObservationProfile(
        name="doc",
        selector="document/doc",
        threads=ItemThread(),
        units=DocumentUnits(),
        segmentation=ContentBlockSegmentation(),
        renderer=ContentBlockRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.doc", scene=DOC_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=lambda item: item.kind is Kind.DOCUMENT,
        parallel_understand=True,
    )
