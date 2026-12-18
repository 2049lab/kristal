"""媒体与通用文件的清洗规则包（internals/pipeline.md §6.6）：`media/image`、`media/video`、`media/file`。

遵循统一的「前置归一化为 `ContentBlock[]` + 后置共享 `blocks.py` 管线」设计：
- `media/image`：前置将单图 `ref` 或组图 `files` 归一化为有序 `image` `ContentBlock[]`；
- `media/video`：前置将单/多视频（及可选 `script` 分镜剧本）归一化为有序 `video` `ContentBlock[]`；
- `media/file`：前置经 `FileUnpacker`（默认 `XbergFileUnpacker`）将任意受支持文件（PDF / Office / 表格 / 网页 / 代码 / 图音视频）
  统一解包为有序 `(ContentBlock, locator)[]`；
- 后置三者 100% 共用 `UnifiedBlockExtractor` + `ContentBlockSegmentation` + `ContentBlockRenderer`。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ...models import ItemRecord, Kind
from ...ports import Generator, UnpackedBlock
from ..profiles import ObservationProfile
from .blocks import ContentBlockRenderer, ContentBlockSegmentation, UnifiedBlockExtractor
from .common import ItemThread, LlmUnderstander, TieredSummaryBuilder

IMAGE_SCENE = "用户拍摄、截图或保存的图片（重点提炼画面中的核心事实、界面文字、报错或指标信息）"
VIDEO_SCENE = "一段视频的分镜画面与语音记录（重点概括视频中的关键场景、操作步骤、核心文字指标与结论）"
FILE_SCENE = "一份解析后的文件材料（可能是 PDF/Office 文档、数据表格、网页、源代码或独立媒体文件，重点提炼核心主题、关键结论、结构化事实与数据）"

# 向后兼容别名
VideoSegmentation = ContentBlockSegmentation
VideoRenderer = ContentBlockRenderer


def is_image_item(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "image"


def is_video_item(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "video"


def is_file_item(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "file"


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


class ImageUnits(UnifiedBlockExtractor):
    """前置将 `media/image`（单图 `ref` 或组图 `files`）归一化为 `image` `ContentBlock[]`。"""

    def __init__(self):
        super().__init__(allow_media_placeholder_when_has_text=True)

    def raw_blocks(self, item: ItemRecord,
                   unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[UnpackedBlock]:
        p = item.payload or {}
        out: list[UnpackedBlock] = []
        for f_idx, has_multi, f_obj in _media_entries(p):
            ref = dict(f_obj["ref"]) if isinstance(f_obj.get("ref"), Mapping) else None
            if ref is None:
                continue
            loc = {"file_index": f_idx} if has_multi else {}
            b: dict[str, Any] = {"type": "image", "ref": ref}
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
            own_desc = str((f_obj.get("description") if has_multi else p.get("description")) or "").strip()
            if own_desc:
                b["description"] = own_desc
            out.append(UnpackedBlock(b, loc))
        return out


class VideoUnits(UnifiedBlockExtractor):
    """前置将 `media/video`（含可选 `script` 分镜剧本）归一化为 `video` `ContentBlock[]`。"""

    def __init__(self):
        super().__init__(allow_media_placeholder_when_has_text=False)

    def raw_blocks(self, item: ItemRecord,
                   unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[UnpackedBlock]:
        p = item.payload or {}
        out: list[UnpackedBlock] = []
        for f_idx, has_multi, f_obj in _media_entries(p):
            ref = dict(f_obj["ref"]) if isinstance(f_obj.get("ref"), Mapping) else None
            if ref is None:
                continue
            loc_prefix = {"file_index": f_idx} if has_multi else {}
            mime = f_obj.get("mime_type") or p.get("mime_type")
            mime_str = mime if isinstance(mime, str) and mime else None
            fname = str(f_obj.get("name") or "").strip() if has_multi else ""
            dur_val = f_obj.get("duration_ms") if has_multi else p.get("duration_ms")
            dur_ms = int(dur_val) if isinstance(dur_val, int) and not isinstance(dur_val, bool) and dur_val > 0 else None
            width = f_obj.get("width") if has_multi else p.get("width")
            height = f_obj.get("height") if has_multi else p.get("height")

            def _base_vblock() -> dict[str, Any]:
                vb: dict[str, Any] = {"type": "video", "ref": dict(ref)}
                if mime_str:
                    vb["mime_type"] = mime_str
                if fname:
                    vb["name"] = fname
                if dur_ms is not None:
                    vb["duration_ms"] = dur_ms
                if isinstance(width, int) and not isinstance(width, bool):
                    vb["width"] = width
                if isinstance(height, int) and not isinstance(height, bool):
                    vb["height"] = height
                return vb

            sc = f_obj.get("script") if has_multi else p.get("script")
            if _has_valid_script(sc):
                segs = list(sc.get("segments") or [])
                if not segs and isinstance(sc.get("text"), str) and sc["text"].strip():
                    segs = [{"text": sc["text"].strip(), **({"time_ms": [0, dur_ms]} if dur_ms else {})}]
                for seg in segs:
                    if not isinstance(seg, Mapping):
                        continue
                    txt = str(seg.get("text") or "").strip()
                    if not txt:
                        continue
                    vb = _base_vblock()
                    vb["description"] = txt
                    tm = seg.get("time_ms")
                    loc = dict(loc_prefix)
                    if isinstance(tm, (list, tuple)) and len(tm) == 2:
                        span = [int(tm[0]), int(tm[1])]
                        vb["time_ms"] = span
                        loc["time_ms"] = list(span)
                    out.append(UnpackedBlock(vb, loc))
            else:
                out.append(UnpackedBlock(_base_vblock(), dict(loc_prefix)))
        return out


class FileUnits(UnifiedBlockExtractor):
    """前置经 `FileUnpacker` 将任意受支持文件（PDF/Office/表格/网页/代码/图音视频）解包为 `ContentBlock[]`，
    后置完全复用与 `document/doc` 相同的块级多模态充实与切段逻辑。"""

    def pending_files(self, item: ItemRecord) -> list[dict[str, Any]]:
        p = item.payload or {}
        pending: list[dict[str, Any]] = []
        for f_idx, has_multi, f_obj in _media_entries(p):
            ref = f_obj.get("ref")
            if not isinstance(ref, Mapping) or not (ref.get("blob_id") or ref.get("url")):
                continue
            pending.append({
                "file_index": f_idx,
                "has_multi": has_multi,
                "ref": dict(ref),
                "mime_type": str(f_obj.get("mime_type") or p.get("mime_type") or ""),
                "name": str(f_obj.get("name") or ("" if has_multi else p.get("title")) or ""),
                "description": str((f_obj.get("description") if has_multi else p.get("description")) or "").strip(),
            })
        return pending

    def raw_blocks(self, item: ItemRecord,
                   unpacked: Mapping[int, Sequence[UnpackedBlock]] | None = None) -> list[UnpackedBlock]:
        if not unpacked:
            return []
        p = item.payload or {}
        out: list[UnpackedBlock] = []
        for f_idx, has_multi, f_obj in _media_entries(p):
            items_for_file = list(unpacked.get(f_idx) or ())
            own_desc = str((f_obj.get("description") if has_multi else p.get("description")) or "").strip()
            for idx_in_file, ub in enumerate(items_for_file):
                blk = dict(ub.block)
                # 若单图片文件通过 media/file 传入且调用方附带了 description，直接采信免调 MLLM
                if len(items_for_file) == 1 and idx_in_file == 0 and blk.get("type") == "image" \
                        and own_desc and not blk.get("description"):
                    blk["description"] = own_desc
                loc = dict(ub.locator)
                if has_multi:
                    loc["file_index"] = f_idx
                out.append(UnpackedBlock(blk, loc))
        return out


def image_profile(generator: Generator) -> ObservationProfile:
    """通用图片（`media/image`）清洗规则包。"""
    return ObservationProfile(
        name="image",
        selector="media/image",
        threads=ItemThread(),
        units=ImageUnits(),
        segmentation=ContentBlockSegmentation(),
        renderer=ContentBlockRenderer(),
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
        segmentation=ContentBlockSegmentation(),
        renderer=ContentBlockRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.video", scene=VIDEO_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=is_video_item,
        parallel_understand=True,
    )


def file_profile(generator: Generator) -> ObservationProfile:
    """通用原始文件（`media/file`）清洗规则包：前置解包成 `ContentBlock[]` 后与 `document/doc` 共用后置管线。"""
    return ObservationProfile(
        name="file",
        selector="media/file",
        threads=ItemThread(),
        units=FileUnits(),
        segmentation=ContentBlockSegmentation(),
        renderer=ContentBlockRenderer(),
        understander=LlmUnderstander(generator, "observation.understand.file", scene=FILE_SCENE),
        builder=TieredSummaryBuilder(),
        accepts=is_file_item,
        parallel_understand=True,
    )
