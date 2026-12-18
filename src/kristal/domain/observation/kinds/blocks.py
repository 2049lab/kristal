"""统一的 `ContentBlock[]` 观察层后置管线核心（internals/pipeline.md §5.4、§6.6）。

设计准则：
所有非对话轮次型的静态与多模态资产（`document/note`、`document/doc`、`media/image`、`media/video`、`media/file`）
均遵循 **「前置风格化解包为有序 `(ContentBlock, locator)[]` → 后置统一块级充实、切段与渲染」** 的两阶段架构：

1. **前置解包（Unpack）**：各来源只需提供 `raw_blocks(item, unpacked)`，把自身载荷（富文本数组、单/多张图、单/多段视频、或经 `FileUnpacker` 解析出的 PDF/Office/表格/网页/代码/图音视频）统一转化为 `list[UnpackedBlock]`；
2. **块级多模态充实与展开（Enrich & Expand，`UnifiedBlockExtractor`）**：
   - `text` 块：对超大单块安全预拆，严格保护围栏代码块（```` ``` ````）与 Markdown 表格不断裂；
   - `image` / `video` / `audio` 块：若已带合法理解内容则直接采信（0 模型调用）；若缺理解文本则结合邻近段落上下文统一生成 `pending_media` 任务，将分析出的 `MediaClip[]`（单块描述、视频多场景 `time_ms` 分镜、或音频 `spk1/spk2` 转写）原地展开为 `Unit[]`；
   - 空壳防护：若整条原文包含有效正文文本或已理解媒体块，个别无法理解的附图允许退化为原位占位符；若整条原文 **0 正文且 0 有效理解块**，直接返回 `[]`（绝不生成仅含 `[图片]`/`[视频]`/`[文件]` 的垃圾段）；
3. **统一块级切段（`ContentBlockSegmentation`）**：写入即闭合（`silence = 0`），同时兼顾字数预算（4,000 / 8,000 字）、章节标题边界、图文亲和与音视频累计时长预算（5 / 10 分钟）；
4. **统一无说话人渲染（`ContentBlockRenderer`）**：输出单条无 `speaker` 的 `SegmentEntry`，自动合并连续文本块、维护持续型媒体 `end_at` 与 `pages` / `time_ms` / `file_index` 溯源坐标。
"""

from __future__ import annotations

import hashlib
import json
import re
from abc import abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from ... import timeutil
from ...access.labels import PermissionGroup
from ...models import ItemRecord
from ...ports import MediaClip, UnpackedBlock
from ..model import (FILE_BLOCKS, RenderedSegment, Segment, SegmentDraft, SegmentPlan, TailState, Unit,
                     render_block_text)
from ..strategies import SegmentationPolicy, SegmentRenderer, UnitExtractor
from .common import _sources

_HEADING_RE = re.compile(r"^#{1,6}\s+\S")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")


def is_heading_block(block: Mapping[str, Any]) -> bool:
    if block.get("type") != "text":
        return False
    first = str(block.get("text") or "").lstrip()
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


def split_large_markdown_block(block: Mapping[str, Any], *, split_over: int = 6000,
                               chunk_target: int = 3500) -> list[dict[str, Any]]:
    """正常粒度的 ContentBlock 原样保持；仅当单个 text 块超过 split_over 时按章节/段落安全预拆。"""
    if block.get("type") != "text":
        return [dict(block)]
    raw_text = str(block.get("text") or "").strip()
    if not raw_text:
        return []
    fmt = block.get("format")
    if len(raw_text) <= split_over:
        out: dict[str, Any] = {"type": "text", "text": raw_text}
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


def _neighbor_block_context(item: ItemRecord, blocks: Sequence[UnpackedBlock], idx: int) -> str:
    """提取第 idx 个媒体块前后的相邻文本块与标题备注，辅助多模态模型理解文档/文件中的插图或音视频。"""
    p = item.payload or {}
    lines: list[str] = []
    title = str(p.get("title") or "").strip()
    if title:
        lines.append(f"标题：{title[:120]}")
    desc = str(p.get("description") or "").strip()
    if desc and len(blocks) > 1:
        lines.append(f"备注：{desc[:160]}")
    ctx = item.context or {}
    if isinstance(ctx, Mapping):
        bg = str(ctx.get("description") or ctx.get("background") or "").strip()
        if bg:
            lines.append(f"背景：{bg[:160]}")
    for pos in range(max(0, idx - 2), min(len(blocks), idx + 2)):
        if pos == idx:
            continue
        b = blocks[pos].block
        if b.get("type") == "text" and str(b.get("text") or "").strip():
            tag = "上文" if pos < idx else "下文"
            lines.append(f"[{tag}] {str(b['text']).strip()[:350]}")
    return "\n".join(lines)[:1200]


def _format_audio_clip_blocks(clip: MediaClip) -> tuple[dict[str, Any], ...]:
    """当音频块出现在无说话人块级管线（如 media/file 或文档内嵌音频）时，把分离出的说话人代号（如 spk1）拼入描述前缀以防丢失。"""
    spk = (clip.speaker or "").strip()
    if not spk or spk == "unknown":
        return tuple(dict(cb) for cb in clip.blocks)
    out: list[dict[str, Any]] = []
    for cb in clip.blocks:
        d = dict(cb)
        desc = str(d.get("description") or "").strip()
        if d.get("type") == "audio" and desc and not desc.startswith(f"{spk}："):
            d["description"] = f"{spk}：{desc}"
        out.append(d)
    return tuple(out)


class UnifiedBlockExtractor(UnitExtractor):
    """统一的块级 `UnitExtractor` 基类：子类只需实现前置 `raw_blocks()`（及可选 `pending_files()`），
    后置的多模态需求扫描、时间片展开、超大 Markdown 安全预拆与空壳拦截全部在此统一完成。"""

    def __init__(self, *, split_over: int = 6000, chunk_target: int = 3500,
                 allow_media_placeholder_when_has_text: bool = True):
        self.split_over = split_over
        self.chunk_target = chunk_target
        self.allow_media_placeholder_when_has_text = allow_media_placeholder_when_has_text

    @abstractmethod
    def raw_blocks(self, item: ItemRecord,
                   unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[UnpackedBlock]: ...

    def pending_media(self, item: ItemRecord,
                      unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[dict[str, Any]]:
        blocks = self.raw_blocks(item, unpacked)
        pending: list[dict[str, Any]] = []
        for slot, ub in enumerate(blocks):
            b = ub.block
            btype = b.get("type")
            if btype not in ("image", "audio", "video"):
                continue
            if str(b.get("description") or "").strip():
                continue
            ref = b.get("ref")
            if not isinstance(ref, Mapping) or not (ref.get("blob_id") or ref.get("url")):
                continue
            pending.append({
                "file_index": slot,   # 以展开后的块槽位号作为缓存与回填索引，兼容单文件、多文件与文档内多插图
                "media_type": str(btype),
                "ref": dict(ref),
                "mime_type": str(b.get("mime_type") or ""),
                "name": str(b.get("name") or ""),
                "duration_ms": b.get("duration_ms"),
                "width": b.get("width"),
                "height": b.get("height"),
                "context": _neighbor_block_context(item, blocks, slot),
            })
        return pending

    def extract(self, item: ItemRecord) -> list[Unit]:
        return self.extract_with_media(item, None, None)

    def extract_with_media(self, item: ItemRecord,
                           analyzed: Mapping[int, Sequence[MediaClip]] | None = None,
                           unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[Unit]:
        blocks = self.raw_blocks(item, unpacked)
        if not blocks:
            return []

        base_at = timeutil.parse(item.occurred_at)
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)
        group = PermissionGroup.of(item)
        header = str((item.payload or {}).get("title") or "").strip()

        staged: list[tuple[bool, Unit]] = []   # (has_semantic_text, unit)
        seq = 0
        timeline_cursor_ms = 0

        for slot, ub in enumerate(blocks):
            b = ub.block
            if not isinstance(b, Mapping):
                continue
            btype = b.get("type")
            base_loc = dict(ub.locator) if ub.locator else {}

            if btype == "text":
                for sub in split_large_markdown_block(b, split_over=self.split_over, chunk_target=self.chunk_target):
                    rev = hashlib.sha1(
                        json.dumps([header, sub, base_loc], ensure_ascii=False, sort_keys=True).encode()
                    ).hexdigest()[:16]
                    u = Unit(
                        item.item_id, item.version, dict(base_loc),
                        base_at + timedelta(milliseconds=timeline_cursor_ms), None,
                        (sub,), group, offset, arrived, content_rev=rev, seq=seq, context_header=header,
                    )
                    staged.append((True, u))
                    seq += 1
                continue

            if btype not in FILE_BLOCKS:
                continue

            own_desc = str(b.get("description") or "").strip()
            if own_desc:
                clean_b = dict(b)
                tms = clean_b.get("time_ms")
                if isinstance(tms, (list, tuple)) and len(tms) == 2:
                    s_ms, e_ms = int(tms[0]), int(tms[1])
                    at = base_at + timedelta(milliseconds=timeline_cursor_ms + s_ms)
                    end = base_at + timedelta(milliseconds=timeline_cursor_ms + e_ms)
                    loc = {**base_loc, "time_ms": [s_ms, e_ms]}
                else:
                    at = base_at + timedelta(milliseconds=timeline_cursor_ms)
                    end = None
                    loc = dict(base_loc)
                rev = hashlib.sha1(
                    json.dumps([header, clean_b, loc], ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()[:16]
                staged.append((True, Unit(
                    item.item_id, item.version, loc, at, end, (clean_b,), group, offset, arrived,
                    content_rev=rev, seq=seq, context_header=header,
                )))
                seq += 1
                continue

            clips = list((analyzed or {}).get(slot) or ())
            if clips:
                max_clip_end = 0
                for clip in clips:
                    c_blocks = _format_audio_clip_blocks(clip) if btype == "audio" else tuple(dict(cb) for cb in clip.blocks)
                    valid_blocks = tuple(cb for cb in c_blocks if str(cb.get("description") or cb.get("text") or "").strip())
                    if not valid_blocks:
                        continue
                    if clip.time_ms is not None:
                        s_ms, e_ms = int(clip.time_ms[0]), int(clip.time_ms[1])
                        max_clip_end = max(max_clip_end, e_ms)
                        at = base_at + timedelta(milliseconds=timeline_cursor_ms + s_ms)
                        end = base_at + timedelta(milliseconds=timeline_cursor_ms + e_ms)
                        loc = {**base_loc, "time_ms": [s_ms, e_ms]}
                    else:
                        at = base_at + timedelta(milliseconds=timeline_cursor_ms)
                        end = None
                        loc = dict(base_loc)
                    rev = hashlib.sha1(
                        json.dumps([header, valid_blocks, loc], ensure_ascii=False, sort_keys=True).encode()
                    ).hexdigest()[:16]
                    staged.append((True, Unit(
                        item.item_id, item.version, loc, at, end, valid_blocks, group, offset, arrived,
                        content_rev=rev, seq=seq, context_header=header,
                    )))
                    seq += 1
                dur_val = b.get("duration_ms")
                if isinstance(dur_val, int) and not isinstance(dur_val, bool) and dur_val > 0:
                    timeline_cursor_ms += dur_val
                elif max_clip_end > 0:
                    timeline_cursor_ms += max_clip_end + 1000
                continue

            # 未产出描述的媒体/附件块：先记为占位候选；仅当整篇含有效语义内容时才原位保留占位，否则整篇返回 [] 防空壳段
            placeholder_b = dict(b)
            rev = hashlib.sha1(
                json.dumps([header, placeholder_b, base_loc], ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()[:16]
            staged.append((False, Unit(
                item.item_id, item.version, dict(base_loc),
                base_at + timedelta(milliseconds=timeline_cursor_ms), None,
                (placeholder_b,), group, offset, arrived, content_rev=rev, seq=seq, context_header=header,
            )))
            seq += 1

        has_any_semantic = any(ok for ok, _ in staged)
        if not has_any_semantic:
            return []
        if self.allow_media_placeholder_when_has_text:
            return [u for _, u in staged]
        return [u for ok, u in staged if ok]


def blocks_to_document_units(item: ItemRecord, raw_blocks: Sequence[tuple[dict[str, Any], dict[str, Any]]], *,
                             split_over: int = 6000, chunk_target: int = 3500) -> list[Unit]:
    """兼容辅助函数：直接将 `(ContentBlock, locator)` 列表转为 `Unit[]`。"""

    class _AdhocExtractor(UnifiedBlockExtractor):
        def raw_blocks(self, _item: ItemRecord, unpacked=None) -> list[UnpackedBlock]:
            return [UnpackedBlock(dict(b), dict(loc)) for b, loc in raw_blocks if isinstance(b, Mapping)]

    return _AdhocExtractor(split_over=split_over, chunk_target=chunk_target).extract(item)


@dataclass(frozen=True)
class ContentBlockSegmentation(SegmentationPolicy):
    """统一的 `ContentBlock[]` 聚合成段策略（写入即闭合，`silence = 0`）：
    - 文本/图文维度：累计满 `min_heading_chars` 遇新章节标题（`#`～`###`）优先换段，或满 `target_chars` 换段（紧跟文字后的配图未超 `max_chars` 时同段保留）；
    - 时长维度（含视频分镜或内嵌音频）：累计时长满 `target_duration`（5 分钟）换段，硬上限 `max_duration`（10 分钟）。
    """

    target_chars: int = 4000          # 【初值】单段软目标字数
    max_chars: int = 8000             # 【初值】单段硬上限字数
    min_heading_chars: int = 1200     # 【初值】遇新章节标题允许换段的最小已攒字数
    target_duration: float = 300.0    # 【初值】音视频分镜累计软目标时长（5 分钟）
    max_duration: float = 600.0       # 【初值】音视频分镜累计硬上限时长（10 分钟）
    silence: float = 0.0

    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan:
        ordered = sorted(units, key=lambda u: (u.seq, u.at, u.item_id, u.ref.locator))
        groups: list[list[Unit]] = []
        cur: list[Unit] = []
        cur_chars = 0

        for u in ordered:
            b0 = u.content[0] if u.content else {}
            btype = b0.get("type")
            is_static_media = btype in ("image", "file")
            u_chars = len(b0.get("text") or "") if btype == "text" else max(120, len(u.text))
            if cur:
                prev_b0 = cur[-1].content[0] if cur[-1].content else {}
                media_follows_text = is_static_media and prev_b0.get("type") == "text"
                dur = max(0.0, (max(x.end for x in cur) - cur[0].at).total_seconds())
                next_dur = max(dur, (u.end - cur[0].at).total_seconds())
                file_changed = (
                    "file_index" in cur[-1].locator and "file_index" in u.locator
                    and cur[-1].locator.get("file_index") != u.locator.get("file_index")
                    and (dur >= 120.0 or cur_chars >= 1200)
                )

                heading_cut = is_heading_block(b0) and cur_chars >= self.min_heading_chars
                size_cut = cur_chars >= self.target_chars and not (
                    media_follows_text and cur_chars + u_chars <= self.max_chars
                )
                dur_cut = dur >= self.target_duration
                hard_cut = (cur_chars + u_chars) > self.max_chars or next_dur > self.max_duration

                if heading_cut or size_cut or dur_cut or file_changed or hard_cut:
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


class ContentBlockRenderer(SegmentRenderer):
    """统一的无说话人块级渲染器（`document/*`、`media/{image,video,file}` 共用）：
    - `entries` 固定为单元素列表（连续纯 `text` 块以 `\\n\\n` 合并，图/音/视/文件块原位保留；存在时长跨度时附带 `end_at`）；
    - `text` 汇集标题脉络、Markdown 正文与媒体块的 `[类型：description]` 文本投影。
    """

    def render(self, draft: SegmentDraft) -> RenderedSegment:
        units = sorted(draft.units, key=lambda u: (u.seq, u.at, u.item_id, u.ref.locator))
        offset = units[0].utc_offset
        sources = _sources(units)

        merged_blocks: list[dict[str, Any]] = []
        text_parts: list[str] = []
        has_duration = draft.end > draft.start or any(u.end_at is not None for u in units)

        for u in units:
            for b in u.content:
                cur = dict(b)
                if cur.get("type") == "text":
                    t = str(cur.get("text") or "").strip()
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

        entry: dict[str, Any] = {"at": timeutil.iso(draft.start)}
        if has_duration:
            entry["end_at"] = timeutil.iso(draft.end)
        entry["content"] = merged_blocks
        entry["source"] = entry_src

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
