"""结构化文档类素材的清洗规则包（internals/pipeline.md §6.6）：`document/note` 与 `document/doc`。

面向调用方已组织为有序 `ContentBlock[]` 的笔记与文档（而未解析的任意原始文件如 PDF/Word/HTML/代码走批次 3 `media/file`）：
- `document/note`：用户本人的第一手记录（备忘录、日记、随想、复盘）；
- `document/doc`：结构化长文档或参考资料（飞书/Notion 文档、技术方案、Wiki）。

核心规则：
1. 以 `ContentBlock` 为切分原子，写入即闭合（`silence = 0`，不等 10 分钟静默期）；
2. 对“懒人单超大块”（单个 `text` 块超过 `split_over_chars`）自动按 Markdown 标题与自然双换行安全预拆，严格保护代码块与表格不拦腰劈断；
3. 按块计算 `content_rev`：长文档局部编辑时，未改动的章节段哈希不变，跳过多模态与文本大模型重算；
4. 无说话人概念，每个 `Segment` 固定产出单条无 `speaker`/`role` 的 `SegmentEntry`，保持图文表原位混排，同时产出带文档标题脉络的纯文本 `Segment.text`。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from ... import timeutil
from ...access.labels import PermissionGroup
from ...models import ItemRecord, Kind
from ...ports import Generator
from ..model import FILE_BLOCKS, RenderedSegment, Segment, SegmentDraft, SegmentPlan, TailState, Unit, render_block_text
from ..profiles import ObservationProfile
from ..strategies import SegmentationPolicy, SegmentRenderer, UnitExtractor
from .common import ItemThread, LlmUnderstander, TieredSummaryBuilder, _sources

_HEADING_RE = re.compile(r"^#{1,6}\s+\S")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")

NOTE_SCENE = "用户本人记录的个人笔记、随想或备忘（内容代表用户自己的思考、记录、计划或复盘）"
DOC_SCENE = "一份结构化的文档或参考资料（重点提炼该章节的核心主题、结论、事实与关键数据；若标有外部作者，注意区分作者观点与用户本人）"


def _is_heading_block(block: dict[str, Any]) -> bool:
    if block.get("type") != "text":
        return False
    first = (block.get("text") or "").lstrip()
    return bool(_HEADING_RE.match(first))


def _atomic_markdown_pieces(text: str, max_piece: int) -> list[str]:
    """将超长 Markdown 拆为不破坏围栏代码块（```/~~~）与表格（连续 |...| 行）的逻辑片段。"""
    pieces: list[str] = []
    cur: list[str] = []
    in_fence: str | None = None
    in_table = False

    def flush() -> None:
        nonlocal cur, in_table
        chunk = "\n".join(cur).strip()
        if chunk:
            pieces.append(chunk)
        cur = []
        in_table = False

    for line in text.splitlines():
        stripped = line.strip()
        fence_m = _FENCE_RE.match(stripped)
        if in_fence is not None:
            cur.append(line)
            if fence_m and stripped.startswith(in_fence[:3]):
                in_fence = None
            continue
        if fence_m:
            in_fence = fence_m.group(1)
            if in_table:
                flush()
            cur.append(line)
            continue

        is_table_line = stripped.startswith("|") and stripped.endswith("|")
        if in_table and not is_table_line:
            flush()
        if is_table_line:
            if not in_table and cur:
                flush()
            in_table = True
            cur.append(line)
            continue

        if _HEADING_RE.match(stripped) and cur:
            flush()
            cur.append(line)
            continue

        if not stripped:
            if cur:
                flush()
            continue
        cur.append(line)

    if cur:
        flush()

    # 若某个无换行的极端超大纯文本段仍超过 2 * max_piece，按句号/换行安全切开（代码块与表格除外）
    final_pieces: list[str] = []
    for p in pieces:
        if len(p) <= max_piece * 2 or _FENCE_RE.match(p) or p.startswith("|"):
            final_pieces.append(p)
            continue
        pos = 0
        while pos < len(p):
            end = min(len(p), pos + max_piece)
            if end < len(p):
                for sep in ("\n", "。", "！", "？", ". ", "；", "; "):
                    hit = p.rfind(sep, pos + max_piece // 2, end)
                    if hit > pos:
                        end = hit + len(sep)
                        break
            sub = p[pos:end].strip()
            if sub:
                final_pieces.append(sub)
            pos = end
    return final_pieces


def split_large_markdown_block(block: dict[str, Any], *, split_over: int = 6000,
                               chunk_target: int = 3500) -> list[dict[str, Any]]:
    """正常粒度的 ContentBlock 原样保持；仅当单个 text 块超过 split_over 时按章节/段落安全预拆。"""
    if block.get("type") != "text":
        return [dict(block)]
    raw_text = (block.get("text") or "").strip()
    if not raw_text:
        return []
    fmt = block.get("format")
    if len(raw_text) <= split_over:
        out = {"type": "text", "text": raw_text}
        if fmt:
            out["format"] = fmt
        return [out]

    pieces = _atomic_markdown_pieces(raw_text, chunk_target)
    if len(pieces) <= 1:
        out = {"type": "text", "text": raw_text}
        if fmt:
            out["format"] = fmt
        return [out]

    grouped: list[dict[str, Any]] = []
    buf: list[str] = []
    buf_len = 0
    inferred_fmt = fmt or ("markdown" if any(_HEADING_RE.match(p) or p.startswith(("```", "|")) for p in pieces) else None)
    for p in pieces:
        if buf and (buf_len + len(p) > chunk_target or (_HEADING_RE.match(p) and buf_len >= 800)):
            b_dict: dict[str, Any] = {"type": "text", "text": "\n\n".join(buf)}
            if inferred_fmt:
                b_dict["format"] = inferred_fmt
            grouped.append(b_dict)
            buf, buf_len = [], 0
        buf.append(p)
        buf_len += len(p) + 2
    if buf:
        b_dict = {"type": "text", "text": "\n\n".join(buf)}
        if inferred_fmt:
            b_dict["format"] = inferred_fmt
        grouped.append(b_dict)
    return grouped


def blocks_to_document_units(item: ItemRecord, raw_blocks: Sequence[tuple[dict[str, Any], dict[str, Any]]], *,
                             split_over: int = 6000, chunk_target: int = 3500) -> list[Unit]:
    """通用的有序 (ContentBlock, locator) → Unit[] 转换，供批次 2 `document/*` 与批次 3 `media/file` 共用。"""
    at = timeutil.parse(item.occurred_at)
    offset = timeutil.offset_of(item.occurred_at)
    arrived = timeutil.parse(item.updated_at)
    group = PermissionGroup.of(item)
    doc_title = str((item.payload or {}).get("title") or "").strip()

    units: list[Unit] = []
    seq = 0
    for raw_b, raw_loc in raw_blocks:
        if not isinstance(raw_b, dict):
            continue
        btype = raw_b.get("type")
        loc = dict(raw_loc) if raw_loc else {}
        if btype == "text":
            for sub in split_large_markdown_block(raw_b, split_over=split_over, chunk_target=chunk_target):
                rev = hashlib.sha1(
                    json.dumps([doc_title, sub, loc], ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()[:16]
                units.append(Unit(
                    item.item_id, item.version, loc, at, None, (sub,), group, offset, arrived,
                    content_rev=rev, seq=seq, context_header=doc_title,
                ))
                seq += 1
        elif btype in FILE_BLOCKS:
            clean_b = dict(raw_b)
            rev = hashlib.sha1(
                json.dumps([doc_title, clean_b, loc], ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()[:16]
            units.append(Unit(
                item.item_id, item.version, loc, at, None, (clean_b,), group, offset, arrived,
                content_rev=rev, seq=seq, context_header=doc_title,
            ))
            seq += 1
    return units


class DocumentUnits(UnitExtractor):
    """提取 `document` 的 `payload.content` 及末尾 `payload.attachments` 为有序块单元。"""

    def __init__(self, split_over: int = 6000, chunk_target: int = 3500):
        self.split_over = split_over
        self.chunk_target = chunk_target

    def extract(self, item: ItemRecord) -> list[Unit]:
        payload = item.payload or {}
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for b in payload.get("content") or []:
            if isinstance(b, dict):
                pairs.append((b, {}))
        for b in payload.get("attachments") or []:
            if isinstance(b, dict):
                pairs.append((b, {}))
        return blocks_to_document_units(item, pairs, split_over=self.split_over, chunk_target=self.chunk_target)


@dataclass(frozen=True)
class DocumentSegmentation(SegmentationPolicy):
    """按 ContentBlock 边界聚合成段，写入即闭合（silence = 0）：
    - 中短篇（<= target_chars）：整篇保持 1 个完整 Segment；
    - 长篇：累计满 min_heading_chars 遇到新章节标题（# / ## / ###）优先换段，或累计满 target_chars 在块边界换段；
    - 图文亲和：紧跟在文字块后面的配图/音视频块只要未超 max_chars 尽量留在同一段。
    """

    target_chars: int = 4000        # 【初值】单段软目标字数
    max_chars: int = 8000           # 【初值】单段硬上限字数
    min_heading_chars: int = 1200   # 【初值】遇到新章节标题时允许换段的最小已攒字数
    silence: float = 0.0

    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan:
        ordered = sorted(units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator))
        groups: list[list[Unit]] = []
        cur: list[Unit] = []
        cur_chars = 0

        for u in ordered:
            b0 = u.content[0] if u.content else {}
            is_media = b0.get("type") in FILE_BLOCKS
            u_chars = len(b0.get("text") or "") if b0.get("type") == "text" else 120
            if cur:
                prev_b0 = cur[-1].content[0] if cur[-1].content else {}
                media_follows_text = is_media and prev_b0.get("type") == "text"
                heading_cut = _is_heading_block(b0) and cur_chars >= self.min_heading_chars
                size_cut = cur_chars >= self.target_chars and not (
                    media_follows_text and cur_chars + u_chars <= self.max_chars
                )
                hard_cut = cur_chars + u_chars > self.max_chars
                if heading_cut or size_cut or hard_cut:
                    groups.append(cur)
                    cur = []
                    cur_chars = 0
            cur.append(u)
            cur_chars += u_chars

        if cur:
            groups.append(cur)
        return SegmentPlan(tuple(SegmentDraft(tuple(g)) for g in groups), ())

    def affected(self, closed: Sequence[Segment], new_units: Sequence[Unit]) -> list[Segment]:
        if not new_units:
            return []
        return [s for s in closed if not s.superseded]

    def wake_after(self, tail: Sequence[Unit], tail_state: TailState, now: datetime) -> float:
        return 1.0


class DocumentRenderer(SegmentRenderer):
    """无说话人文档/文件渲染器：
    - `entries` 固定为单元素列表 `[{"at": ..., "content": [...], "source": ...}]`（连续相邻 text 块用 `\\n\\n` 合并，媒体块原位保留）；
    - `text` 汇集文档标题脉络、Markdown 正文与媒体块的 `[类型：description]`，供纯文本检索与记忆消费。
    """

    def render(self, draft: SegmentDraft) -> RenderedSegment:
        units = sorted(draft.units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator))
        offset = units[0].utc_offset
        sources = _sources(units)

        merged_blocks: list[dict[str, Any]] = []
        text_parts: list[str] = []
        for u in units:
            for b in u.content:
                cur = dict(b)
                if cur.get("type") == "text":
                    t = (cur.get("text") or "").strip()
                    if not t:
                        continue
                    text_parts.append(t)
                    if merged_blocks and merged_blocks[-1].get("type") == "text":
                        prev = merged_blocks[-1]
                        prev["text"] = f"{prev['text']}\n\n{t}"
                        if cur.get("format") == "markdown":
                            prev["format"] = "markdown"
                    else:
                        tb: dict[str, Any] = {"type": "text", "text": t}
                        if cur.get("format"):
                            tb["format"] = cur["format"]
                        merged_blocks.append(tb)
                elif cur.get("type") in FILE_BLOCKS:
                    merged_blocks.append(cur)
                    rendered_media = render_block_text(cur)
                    if rendered_media:
                        text_parts.append(rendered_media)

        body_text = "\n\n".join(p for p in text_parts if p)
        header = units[0].context_header.strip()
        if header and body_text and not body_text.lstrip("# ").startswith(header):
            full_text = f"# {header}\n\n{body_text}"
        else:
            full_text = body_text

        first_src = sources[0] if sources else {"item_id": units[0].item_id}
        entry_src: dict[str, Any] = {"item_id": first_src["item_id"]}
        if "locator" in first_src:
            entry_src["locator"] = dict(first_src["locator"])

        entry = {
            "at": timeutil.iso(units[0].at),
            "content": merged_blocks,
            "source": entry_src,
        }
        return RenderedSegment(
            entries=[entry],
            text=full_text,
            sources=sources,
            persons=[],
            person_hints={},
            start=draft.start,
            end=draft.end,
            utc_offset=offset,
            label=draft.label,
        )


def note_profile(generator: Generator) -> ObservationProfile:
    """个人笔记（`document/note`）清洗规则包。"""
    return ObservationProfile(
        name="note",
        selector="document/note",
        threads=ItemThread(),
        units=DocumentUnits(),
        segmentation=DocumentSegmentation(),
        renderer=DocumentRenderer(),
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
        segmentation=DocumentSegmentation(),
        renderer=DocumentRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.doc", scene=DOC_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=lambda item: item.kind is Kind.DOCUMENT,
        parallel_understand=True,
    )
