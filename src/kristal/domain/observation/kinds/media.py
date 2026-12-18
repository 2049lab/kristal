"""独立视觉与视频媒体的清洗规则包（internals/pipeline.md §6.6）：`media/image` 与 `media/video`。

1. `media/image`（单图 `ref` 或组图 `files`）：
   - 调用方已提供图片理解文本 `description`（单图在 `payload.description`，组图在 `files[i].description`）时直接采信，跳过模型调用；
   - 未提供时交由 `MediaAnalyzer`（默认 `SimpleMultimodalAnalyzer`）输出视觉与 OCR 文本；
   - 写入即闭合（`silence = 0`），无说话人单条 `entries`，常规组图合并为 1 段，密集多图按字数自动拆分为有序多段。
2. `media/video`（单视频 `ref` 或多视频 `files`）：
   - 调用方已提供分镜剧本 `script`（`segments: [{time_ms, text}]` 或 `text`）时直接采信，跳过模型调用；
   - 未提供时交由 `MediaAnalyzer`（默认 `SimpleMultimodalAnalyzer` 输出时间段+分镜内容，未来高级实现亦可输出图文多块）解析；
   - 写入即闭合（`silence = 0`），原视频母文件零拷贝保留，按累计时长（5 分钟）与字数（4,000 字）在分镜边界逻辑切段。
3. 空壳拦截：无调用方文本且分析未产出任何有效内容时返回空单元（未配模型标 `skipped`，理解失败标 `failed`），绝不生成仅含 `[图片]` / `[视频]` 的垃圾段。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from ... import timeutil
from ...access.labels import PermissionGroup
from ...models import ItemRecord, Kind
from ...ports import Generator, MediaClip
from ..model import (FILE_BLOCKS, RenderedSegment, Segment, SegmentDraft, SegmentPlan, TailState, Unit,
                     render_block_text)
from ..profiles import ObservationProfile
from ..strategies import SegmentationPolicy, SegmentRenderer, UnitExtractor
from .common import ItemThread, LlmUnderstander, TieredSummaryBuilder, _sources
from .document import DocumentRenderer, DocumentSegmentation

IMAGE_SCENE = "用户拍摄、截图或保存的图片（重点提炼画面中的核心事实、界面文字、报错或指标信息）"
VIDEO_SCENE = "一段视频的分镜画面与语音记录（重点概括视频中的关键场景、操作步骤、核心文字指标与结论）"


def is_image_item(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "image"


def is_video_item(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "video"


def _media_entries(payload: Mapping[str, Any]) -> list[tuple[int, bool, Mapping[str, Any]]]:
    files = payload.get("files")
    if isinstance(files, list) and files:
        return [(i, True, f) for i, f in enumerate(files) if isinstance(f, Mapping)]
    return [(0, False, payload)]


def _has_valid_script(sc: Any) -> bool:
    if not isinstance(sc, Mapping):
        return False
    segs = sc.get("segments")
    if isinstance(segs, list) and any(isinstance(s, Mapping) and str(s.get("text") or "").strip() for s in segs):
        return True
    return bool(isinstance(sc.get("text"), str) and sc["text"].strip())


def _item_context_hint(item: ItemRecord, f_obj: Mapping[str, Any], has_multi: bool, *,
                       include_top_desc: bool = True) -> str:
    p = item.payload or {}
    bits: list[str] = []
    title = str(p.get("title") or "").strip()
    if title:
        bits.append(f"标题：{title}")
    if include_top_desc:
        top_desc = str(p.get("description") or "").strip()
        if top_desc:
            bits.append(f"备注：{top_desc}")
    if has_multi and f_obj.get("name"):
        bits.append(f"文件：{f_obj['name']}")
    ctx = item.context or {}
    if isinstance(ctx, Mapping):
        bg = str(ctx.get("description") or ctx.get("background") or "").strip()
        if bg:
            bits.append(f"背景：{bg}")
    return "\n".join(bits)


class ImageUnits(UnitExtractor):
    """提取单图或组图为无说话人图像单元（自带 description 直接采信，缺省走 MediaAnalyzer）。"""

    def pending_media(self, item: ItemRecord) -> list[dict[str, Any]]:
        p = item.payload or {}
        pending: list[dict[str, Any]] = []
        for f_idx, has_multi, f_obj in _media_entries(p):
            own_desc = str((f_obj.get("description") if has_multi else p.get("description")) or "").strip()
            if own_desc:
                continue
            ref = f_obj.get("ref")
            if not isinstance(ref, Mapping):
                continue
            pending.append({
                "file_index": f_idx,
                "media_type": "image",
                "ref": dict(ref),
                "mime_type": str(f_obj.get("mime_type") or p.get("mime_type") or ""),
                "name": str(f_obj.get("name") or ""),
                "width": f_obj.get("width") if has_multi else p.get("width"),
                "height": f_obj.get("height") if has_multi else p.get("height"),
                "context": _item_context_hint(item, f_obj, has_multi, include_top_desc=has_multi),
            })
        return pending

    def extract(self, item: ItemRecord) -> list[Unit]:
        return self.extract_with_media(item, None)

    def extract_with_media(self, item: ItemRecord,
                           analyzed: Mapping[int, Sequence[MediaClip]] | None = None) -> list[Unit]:
        p = item.payload or {}
        at = timeutil.parse(item.occurred_at)
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)
        group = PermissionGroup.of(item)
        header = str(p.get("title") or "").strip()

        units: list[Unit] = []
        seq = 0
        for f_idx, has_multi, f_obj in _media_entries(p):
            ref = dict(f_obj["ref"]) if isinstance(f_obj.get("ref"), Mapping) else None
            if ref is None:
                continue
            loc = {"file_index": f_idx} if has_multi else {}
            own_desc = str((f_obj.get("description") if has_multi else p.get("description")) or "").strip()
            blocks: list[dict[str, Any]] = []
            if own_desc:
                b: dict[str, Any] = {"type": "image", "ref": ref, "description": own_desc}
                mime = f_obj.get("mime_type") or p.get("mime_type")
                if isinstance(mime, str) and mime:
                    b["mime_type"] = mime
                name = f_obj.get("name") if has_multi else None
                if isinstance(name, str) and name:
                    b["name"] = name
                for dim in ("width", "height"):
                    val = f_obj.get(dim) if has_multi else p.get(dim)
                    if isinstance(val, int) and not isinstance(val, bool):
                        b[dim] = val
                blocks.append(b)
            else:
                for clip in (analyzed or {}).get(f_idx) or ():
                    valid = [dict(cb) for cb in clip.blocks if (cb.get("description") or cb.get("text") or "").strip()]
                    blocks.extend(valid)

            for blk in blocks:
                rev = hashlib.sha1(
                    json.dumps([header, blk, loc], ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()[:16]
                units.append(Unit(
                    item.item_id, item.version, dict(loc), at, None, (blk,), group, offset, arrived,
                    content_rev=rev, seq=seq, context_header=header,
                ))
                seq += 1
        return units


class VideoUnits(UnitExtractor):
    """提取单视频或多视频为时间轴分镜单元（自带 script 直接采信，缺省走 MediaAnalyzer）。"""

    def pending_media(self, item: ItemRecord) -> list[dict[str, Any]]:
        p = item.payload or {}
        pending: list[dict[str, Any]] = []
        for f_idx, has_multi, f_obj in _media_entries(p):
            sc = f_obj.get("script") if has_multi else p.get("script")
            if _has_valid_script(sc):
                continue
            ref = f_obj.get("ref")
            if not isinstance(ref, Mapping):
                continue
            pending.append({
                "file_index": f_idx,
                "media_type": "video",
                "ref": dict(ref),
                "mime_type": str(f_obj.get("mime_type") or p.get("mime_type") or ""),
                "name": str(f_obj.get("name") or ""),
                "duration_ms": f_obj.get("duration_ms") if has_multi else p.get("duration_ms"),
                "width": f_obj.get("width") if has_multi else p.get("width"),
                "height": f_obj.get("height") if has_multi else p.get("height"),
                "context": _item_context_hint(item, f_obj, has_multi, include_top_desc=True),
            })
        return pending

    def extract(self, item: ItemRecord) -> list[Unit]:
        return self.extract_with_media(item, None)

    def extract_with_media(self, item: ItemRecord,
                           analyzed: Mapping[int, Sequence[MediaClip]] | None = None) -> list[Unit]:
        p = item.payload or {}
        base = timeutil.parse(item.occurred_at)
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)
        group = PermissionGroup.of(item)
        header = str(p.get("title") or "").strip()

        units: list[Unit] = []
        seq = 0
        file_offset_ms = 0
        for f_idx, has_multi, f_obj in _media_entries(p):
            ref = dict(f_obj["ref"]) if isinstance(f_obj.get("ref"), Mapping) else None
            if ref is None:
                continue
            mime = f_obj.get("mime_type") or p.get("mime_type")
            mime_str = mime if isinstance(mime, str) and mime else None
            fname = str(f_obj.get("name") or "").strip() if has_multi else ""
            dur_val = f_obj.get("duration_ms") if has_multi else p.get("duration_ms")
            dur_ms = int(dur_val) if isinstance(dur_val, int) and not isinstance(dur_val, bool) and dur_val > 0 else None
            width = f_obj.get("width") if has_multi else p.get("width")
            height = f_obj.get("height") if has_multi else p.get("height")
            loc_prefix = {"file_index": f_idx} if has_multi else {}

            sc = f_obj.get("script") if has_multi else p.get("script")
            if _has_valid_script(sc):
                segs = list(sc.get("segments") or [])
                if not segs and isinstance(sc.get("text"), str) and sc["text"].strip():
                    segs = [{"text": sc["text"].strip(), **({"time_ms": [0, dur_ms]} if dur_ms else {})}]
                max_end_ms = 0
                for seg in segs:
                    if not isinstance(seg, Mapping):
                        continue
                    txt = str(seg.get("text") or "").strip()
                    if not txt:
                        continue
                    tm = seg.get("time_ms")
                    if isinstance(tm, (list, tuple)) and len(tm) == 2:
                        span = [int(tm[0]), int(tm[1])]
                        max_end_ms = max(max_end_ms, span[1])
                        at = base + timedelta(milliseconds=file_offset_ms + span[0])
                        end = base + timedelta(milliseconds=file_offset_ms + span[1])
                        locator = {**loc_prefix, "time_ms": list(span)}
                    else:
                        span = None
                        at = base + timedelta(milliseconds=file_offset_ms)
                        end = None
                        locator = dict(loc_prefix)
                    blk: dict[str, Any] = {"type": "video", "ref": ref, "description": txt}
                    if mime_str:
                        blk["mime_type"] = mime_str
                    if fname:
                        blk["name"] = fname
                    if dur_ms is not None:
                        blk["duration_ms"] = dur_ms
                    if isinstance(width, int) and not isinstance(width, bool):
                        blk["width"] = width
                    if isinstance(height, int) and not isinstance(height, bool):
                        blk["height"] = height
                    if span is not None:
                        blk["time_ms"] = list(span)
                    rev = hashlib.sha1(
                        json.dumps([header, blk, locator], ensure_ascii=False, sort_keys=True).encode()
                    ).hexdigest()[:16]
                    units.append(Unit(
                        item.item_id, item.version, locator, at, end, (blk,), group, offset, arrived,
                        content_rev=rev, seq=seq, context_header=header,
                    ))
                    seq += 1
                file_offset_ms += dur_ms if dur_ms else (max_end_ms + 1000 if max_end_ms else 1000)
                continue

            max_end_ms = 0
            for clip in (analyzed or {}).get(f_idx) or ():
                blocks = tuple(dict(cb) for cb in clip.blocks if (cb.get("description") or cb.get("text") or "").strip())
                if not blocks:
                    continue
                if clip.time_ms is not None:
                    s_ms, e_ms = int(clip.time_ms[0]), int(clip.time_ms[1])
                    max_end_ms = max(max_end_ms, e_ms)
                    at = base + timedelta(milliseconds=file_offset_ms + s_ms)
                    end = base + timedelta(milliseconds=file_offset_ms + e_ms)
                    locator = {**loc_prefix, "time_ms": [s_ms, e_ms]}
                else:
                    at = base + timedelta(milliseconds=file_offset_ms)
                    end = None
                    locator = dict(loc_prefix)
                rev = hashlib.sha1(
                    json.dumps([header, blocks, locator], ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()[:16]
                units.append(Unit(
                    item.item_id, item.version, locator, at, end, blocks, group, offset, arrived,
                    content_rev=rev, seq=seq, context_header=header,
                ))
                seq += 1
            file_offset_ms += dur_ms if dur_ms else (max_end_ms + 1000 if max_end_ms else 1000)
        return units


@dataclass(frozen=True)
class VideoSegmentation(SegmentationPolicy):
    """视频分镜按累计时长与累计字数聚合成段，写入即闭合（silence = 0）：
    - 中短视频（<= target_duration 且 <= target_chars）：整条视频保持 1 个完整 Segment；
    - 长视频：按累计 5 分钟（300s）或 4,000 字在分镜边界切分为有序多段，原视频文件零物理拷贝。
    """

    target_duration: float = 300.0   # 【初值】单段软目标时长 5 分钟
    max_duration: float = 600.0      # 【初值】单段硬上限时长 10 分钟
    target_chars: int = 4000         # 【初值】单段软目标字数
    max_chars: int = 8000            # 【初值】单段硬上限字数
    silence: float = 0.0

    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan:
        ordered = sorted(units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator))
        groups: list[list[Unit]] = []
        cur: list[Unit] = []
        cur_chars = 0
        for u in ordered:
            u_chars = len(u.text)
            if cur:
                dur = (u.end - cur[0].at).total_seconds()
                file_changed = cur[-1].locator.get("file_index") != u.locator.get("file_index")
                soft = dur >= self.target_duration or cur_chars >= self.target_chars or (
                    file_changed and (dur >= 120.0 or cur_chars >= 1200)
                )
                hard = dur > self.max_duration or (cur_chars + u_chars) > self.max_chars
                if soft or hard:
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


class VideoRenderer(SegmentRenderer):
    """无说话人视频分镜渲染器：
    - `entries` 固定为单元素列表（带 `at`、`end_at`、按时间排列的 `video` 分镜块及未来可扩展的抽帧图文块）；
    - `text` 汇集视频标题与各时间段分镜文本（`[视频 MM:SS-MM:SS：分镜内容]`）。
    """

    def render(self, draft: SegmentDraft) -> RenderedSegment:
        units = sorted(draft.units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator))
        offset = units[0].utc_offset
        sources = _sources(units)

        blocks: list[dict[str, Any]] = []
        lines: list[str] = []
        for u in units:
            for b in u.content:
                cur = dict(b)
                if cur.get("type") == "text":
                    t = (cur.get("text") or "").strip()
                    if not t:
                        continue
                    lines.append(t)
                    blocks.append(cur)
                elif cur.get("type") in FILE_BLOCKS:
                    blocks.append(cur)
                    rendered = render_block_text(cur)
                    if rendered:
                        lines.append(rendered)

        body = "\n".join(x for x in lines if x)
        header = units[0].context_header.strip()
        full_text = f"# {header}\n\n{body}" if (header and body and not body.lstrip("# ").startswith(header)) else body

        first_src = sources[0] if sources else {"item_id": units[0].item_id}
        entry_src: dict[str, Any] = {"item_id": first_src["item_id"]}
        if "locator" in first_src:
            entry_src["locator"] = dict(first_src["locator"])

        entry: dict[str, Any] = {
            "at": timeutil.iso(draft.start),
            "end_at": timeutil.iso(draft.end),
            "content": blocks,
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


def image_profile(generator: Generator) -> ObservationProfile:
    """通用图片（`media/image`）清洗规则包。"""
    return ObservationProfile(
        name="image",
        selector="media/image",
        threads=ItemThread(),
        units=ImageUnits(),
        segmentation=DocumentSegmentation(),
        renderer=DocumentRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.image", scene=IMAGE_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=is_image_item,
        parallel_understand=True,
    )


def video_profile(generator: Generator) -> ObservationProfile:
    """通用视频（`media/video`）清洗规则包。"""
    return ObservationProfile(
        name="video",
        selector="media/video",
        threads=ItemThread(),
        units=VideoUnits(),
        segmentation=VideoSegmentation(),
        renderer=VideoRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.video", scene=VIDEO_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=is_video_item,
        parallel_understand=True,
    )
