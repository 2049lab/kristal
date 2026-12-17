"""语音线（internals/pipeline.md §6.2、§6.4）：调用方自带带身份的转写的音频。

只有“怎么把一条音频 Item 展开成 Unit”是音频特有的；切段、渲染、理解、摘要全部复用 common 里的通用策略。
服务不做 ASR、不识别说话人：身份取转写分段的 sender.person_id → participants[].person_id；
role 为 user 的就是用户本人（{{me}}）；都没有时统一写成“其他人”。没有转写的音频不进入观察层。
"""

from __future__ import annotations

from datetime import timedelta

from ... import timeutil
from ...access.labels import PermissionGroup
from ...graph.directory import ME, OTHERS
from ...models import ItemRecord, Kind
from ...ports import Generator
from ..model import Unit
from ..profiles import ObservationProfile
from ..strategies import UnitExtractor
from .common import GapDurationSegmentation, ItemThread, LlmUnderstander, TieredSummaryBuilder, TimelineRenderer


def is_audio(item: ItemRecord) -> bool:
    return item.kind is Kind.MEDIA and item.payload.get("media_type") == "audio"


class AudioUnits(UnitExtractor):
    def extract(self, item: ItemRecord) -> list[Unit]:
        p = item.payload
        segments = (p.get("transcript") or {}).get("segments") or []
        if not segments:
            return []
        parts = {pt.get("id"): pt for pt in p.get("participants") or [] if isinstance(pt, dict)}
        base = timeutil.parse(item.occurred_at)
        group = PermissionGroup.of(item)
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)
        ref = dict(p["ref"]) if isinstance(p.get("ref"), dict) else None
        mime = p.get("mime_type") if isinstance(p.get("mime_type"), str) and p.get("mime_type") else None
        out: list[Unit] = []
        whole = not any(s.get("time_ms") for s in segments)
        for i, seg in enumerate(segments):
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            sender = seg.get("sender") or {}
            part = parts.get(sender.get("id"), {})
            role = seg.get("role") or part.get("role") or "participant"
            pid = sender.get("person_id") or part.get("person_id")
            name = (sender.get("name") or part.get("name")) if pid else None
            speaker = ME if role == "user" else (pid or OTHERS)
            tm = seg.get("time_ms")
            if whole or not tm:
                at, end, locator, span = base, None, {}, None
            else:
                span = [int(tm[0]), int(tm[1])]
                at, end = base + timedelta(milliseconds=span[0]), base + timedelta(milliseconds=span[1])
                locator = {"time_ms": span}
            if ref is not None:
                block: dict = {"type": "audio", "ref": ref}
                if mime:
                    block["mime_type"] = mime
                if span is not None:
                    block["time_ms"] = list(span)
                block["description"] = text
            else:
                block = {"type": "text", "text": text}
            out.append(Unit(item.item_id, item.version, locator, at, end, (block,), group,
                            offset, arrived, speaker=speaker, speaker_name=name if speaker != ME else None,
                            role="user" if role == "user" else "participant", seq=i))
        return out


def audio_profile(generator: Generator, segmentation: GapDurationSegmentation | None = None) -> ObservationProfile:
    """语音线的清洗规则包。segmentation 可按部署配置调整 GAP / MAX / SILENCE（【初值】）。
    消费标准 media/audio（当前阶段支持自带 transcript 的音频产出带 time_ms 的自包含音频块；不配段内认人）。"""
    return ObservationProfile(
        name="audio", selector="media/audio", threads=ItemThread(), units=AudioUnits(),
        segmentation=segmentation or GapDurationSegmentation(), renderer=TimelineRenderer(merge_speaker=True),
        understander=LlmUnderstander(generator, "observation.understand.audio"), builder=TieredSummaryBuilder(),
        accepts=is_audio)
