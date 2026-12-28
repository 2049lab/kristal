"""语音线（internals/pipeline.md §6.2、§6.4）：`media/audio`。

支持两条输入路径并统一产出带说话人代号（`me` / `p_x` / `spk1`, `spk2` / `unknown`）与 `time_ms` 的音频切片 `Segment`：
1. 调用方附带 `transcript`（单文件 `payload.transcript` 或多文件 `payload.files[i].transcript`）：
   - 结构合法即直接采信，跳过服务端 `[asr]`；
   - 说话人映射：`role="user"` 归本人（`{{me}}`）；带有效 `person_id` 归对应图谱人物；带 `sender.id`（如 `spk1`、`spk2`）保留其分离代号；
     调用方未做说话人分离、完全留空 `sender` 时标为 `"unknown"`；
2. 裸音频（未附带 `transcript`）：由专用 `[asr]` 说话人分离模型（如 `DashScopeAsrAnalyzer`）自动按声纹产出 `spk1`、`spk2` 时间段转写；
   离线未启用分析器时 `segmenting = skipped`；损坏/无任何有效语音文本时记 `failed`，绝不产出空壳 `[音频]` 段。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Mapping, Sequence

from ... import timeutil
from ...access.labels import PermissionGroup
from ...graph.directory import ME
from ...models import ItemRecord, Kind
from ...ports import Generator, MediaClip
from ..model import Unit
from ..profiles import ObservationProfile
from ..strategies import UnitExtractor
from .common import GapDurationSegmentation, ItemThread, LlmUnderstander, TimelineRenderer

UNKNOWN_SPEAKER = "unknown"


def _safe_speaker_tag(raw: Any) -> str | None:
    """规范化未绑定身份的说话人分离代号；禁止未验证的 sender.id 伪装成 me 或人物代号 p_*。"""
    s = str(raw or "").strip()
    if not s:
        return None
    if s == ME or s.startswith("p_"):
        return f"spk_{s}"
    return s


def is_audio(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "audio"


def _has_valid_transcript(tr: Any) -> bool:
    if not isinstance(tr, Mapping):
        return False
    segs = tr.get("segments")
    if isinstance(segs, list) and any(isinstance(s, Mapping) and str(s.get("text") or "").strip() for s in segs):
        return True
    return bool(isinstance(tr.get("text"), str) and tr["text"].strip())


def _audio_entries(payload: Mapping[str, Any]) -> list[tuple[int, bool, Mapping[str, Any]]]:
    files = payload.get("files")
    if isinstance(files, list) and files:
        return [(i, True, f) for i, f in enumerate(files) if isinstance(f, Mapping)]
    return [(0, False, payload)]


def _context_hint(payload: Mapping[str, Any], f_obj: Mapping[str, Any], has_multi: bool) -> str:
    bits: list[str] = []
    title = str(payload.get("title") or "").strip()
    if title:
        bits.append(f"标题：{title}")
    top_desc = str(payload.get("description") or "").strip()
    if top_desc:
        bits.append(f"说明：{top_desc}")
    if has_multi:
        f_desc = str(f_obj.get("description") or "").strip()
        if f_desc:
            bits.append(f"分片备注：{f_desc}")
    return "\n".join(bits)


class AudioUnits(UnitExtractor):
    def pending_media(self, item: ItemRecord, unpacked: Any = None) -> list[dict[str, Any]]:
        p = item.payload or {}
        pending: list[dict[str, Any]] = []
        for f_idx, has_multi, f_obj in _audio_entries(p):
            tr = f_obj.get("transcript") if has_multi else p.get("transcript")
            if _has_valid_transcript(tr):
                continue
            ref = f_obj.get("ref")
            if not isinstance(ref, Mapping):
                continue
            pending.append({
                "file_index": f_idx,
                "media_type": "audio",
                "ref": dict(ref),
                "mime_type": str(f_obj.get("mime_type") or p.get("mime_type") or ""),
                "name": str(f_obj.get("name") or ""),
                "duration_ms": f_obj.get("duration_ms") if has_multi else p.get("duration_ms"),
                "context": _context_hint(p, f_obj, has_multi),
            })
        return pending

    def extract(self, item: ItemRecord) -> list[Unit]:
        return self.extract_with_media(item, None)

    def extract_with_media(self, item: ItemRecord,
                           analyzed: Mapping[int, Sequence[MediaClip]] | None = None,
                           unpacked: Any = None) -> list[Unit]:
        p = item.payload or {}
        parts = {pt.get("id"): pt for pt in p.get("participants") or [] if isinstance(pt, dict)}
        base = timeutil.parse(item.occurred_at)
        group = PermissionGroup.of(item)
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)

        out: list[Unit] = []
        seq = 0
        file_offset_ms = 0

        for f_idx, has_multi, f_obj in _audio_entries(p):
            ref = dict(f_obj["ref"]) if isinstance(f_obj.get("ref"), Mapping) else None
            mime_raw = f_obj.get("mime_type") or p.get("mime_type")
            mime = mime_raw if isinstance(mime_raw, str) and mime_raw else None
            fname = str(f_obj.get("name") or "").strip() if has_multi else ""
            dur_val = f_obj.get("duration_ms") if has_multi else p.get("duration_ms")
            dur_ms = int(dur_val) if isinstance(dur_val, int) and not isinstance(dur_val, bool) and dur_val > 0 else None
            loc_prefix = {"file_index": f_idx} if has_multi else {}

            tr = f_obj.get("transcript") if has_multi else p.get("transcript")
            if _has_valid_transcript(tr):
                segs = list(tr.get("segments") or [])
                if not segs and isinstance(tr.get("text"), str) and tr["text"].strip():
                    segs = [{"text": tr["text"].strip(), **({"time_ms": [0, dur_ms]} if dur_ms else {})}]
                whole = not any(isinstance(s, Mapping) and s.get("time_ms") for s in segs)
                max_end_ms = 0
                for seg in segs:
                    if not isinstance(seg, Mapping):
                        continue
                    text = str(seg.get("text") or "").strip()
                    if not text:
                        continue
                    sender = seg.get("sender") if isinstance(seg.get("sender"), Mapping) else {}
                    raw_sid = str(sender.get("id") or "").strip() or None
                    sid = _safe_speaker_tag(raw_sid)
                    part = parts.get(raw_sid, {}) if raw_sid else {}
                    raw_role = seg.get("role") or part.get("role") or "participant"
                    role = "user" if raw_role == "user" else "participant"
                    pid = sender["person_id"] if "person_id" in sender else part.get("person_id")
                    name = (sender.get("name") or part.get("name")) if pid else None
                    fallback_spk = sid or UNKNOWN_SPEAKER
                    speaker = ME if role == "user" else (pid or fallback_spk)
                    spk_tag = None if role == "user" else fallback_spk

                    tm = seg.get("time_ms")
                    if whole or not tm:
                        at = base + timedelta(milliseconds=file_offset_ms)
                        end, locator, span = None, dict(loc_prefix), None
                    else:
                        span = [int(tm[0]), int(tm[1])]
                        max_end_ms = max(max_end_ms, span[1])
                        at = base + timedelta(milliseconds=file_offset_ms + span[0])
                        end = base + timedelta(milliseconds=file_offset_ms + span[1])
                        locator = {**loc_prefix, "time_ms": list(span)}

                    if ref is not None:
                        block: dict[str, Any] = {"type": "audio", "ref": ref}
                        if mime:
                            block["mime_type"] = mime
                        if fname:
                            block["name"] = fname
                        if dur_ms is not None:
                            block["duration_ms"] = dur_ms
                        if span is not None:
                            block["time_ms"] = list(span)
                        block["description"] = text
                    else:
                        block = {"type": "text", "text": text}
                    out.append(Unit(
                        item.item_id, item.version, locator, at, end, (block,), group,
                        offset, arrived, speaker=speaker, speaker_name=name if speaker != ME else None,
                        role=role, seq=seq, speaker_tag=spk_tag,
                    ))
                    seq += 1
                file_offset_ms += dur_ms if dur_ms else (max_end_ms + 1000 if max_end_ms else 1000)
                continue

            clips = list((analyzed or {}).get(f_idx) or ())
            max_end_ms = 0
            for clip in clips:
                if not any((b.get("description") or b.get("text") or "").strip() for b in clip.blocks):
                    continue
                c_role = clip.role or ("user" if clip.speaker == ME else "participant")
                c_speaker = clip.speaker or (ME if c_role == "user" else (clip.speaker_tag or UNKNOWN_SPEAKER))
                c_tag = None if c_speaker == ME else (clip.speaker_tag or (None if c_speaker.startswith("p_") else c_speaker))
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
                out.append(Unit(
                    item.item_id, item.version, locator, at, end, tuple(dict(b) for b in clip.blocks), group,
                    offset, arrived, speaker=c_speaker, speaker_name=clip.speaker_name if c_speaker != ME else None,
                    role=c_role, seq=seq, speaker_tag=c_tag,
                ))
                seq += 1
            file_offset_ms += dur_ms if dur_ms else (max_end_ms + 1000 if max_end_ms else 1000)

        return out


def audio_profile(generator: Generator, segmentation: GapDurationSegmentation | None = None) -> ObservationProfile:
    """语音线的清洗规则包：同时支持自带 transcript 的录音与经 MediaAnalyzer 自动转写的裸音频，保留说话人轮次与静默期闭合。"""
    return ObservationProfile(
        name="audio", selector="media/audio", threads=ItemThread(), units=AudioUnits(),
        segmentation=segmentation or GapDurationSegmentation(), renderer=TimelineRenderer(merge_speaker=True),
        understander=LlmUnderstander(generator, "observation.understand.audio"),
        accepts=is_audio,
    )
