"""转写线（internals/pipeline.md §6.6）：只有转写、没有音频的多人交谈，`conversation/transcript.*`。

和语音线是同一种素材，只是写法不同：每句话是一条消息（绝对时间 `at`、说话人、文字），没有音频文件，段里没有原声附件。
切段、渲染、理解、摘要全部复用 common 里的通用策略，只有“消息 → Unit”是这里的。

对话按消息 `id` 合并：续写时原文版本 + 1，但没变的消息内容相同。Unit 的 `content_rev` 取消息内容的摘要，
段的身份按它算，所以续写后已经闭合的段身份不变、不重新生成，只处理新来的消息。
"""

from __future__ import annotations

import hashlib
import json

from ... import timeutil
from ...access.labels import PermissionGroup
from ...graph.directory import ME, OTHERS
from ...models import ItemRecord
from ...ports import Generator
from ..model import Unit
from ..profiles import ObservationProfile
from ..strategies import UnitExtractor
from .common import GapDurationSegmentation, ItemThread, LlmUnderstander, TieredSummaryBuilder, TimelineRenderer


class MessageUnits(UnitExtractor):
    """一条消息是一个 Unit。身份取法和语音线一致：role 为 user 的是用户本人，其次 sender.person_id；
    都没有的统一写成“其他人”（服务不自己认人，decisions/0016）。"""

    def extract(self, item: ItemRecord) -> list[Unit]:
        # 每条消息按它自己的发生时间的偏移算本地时间（会话可能跨时区，concepts · 时间和时区）；
        # 存量数据的消息时间可能是 Z，那时用这条会话的偏移（和改动前一致）
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)
        out: list[Unit] = []
        table = {str(pt["id"]): pt for pt in item.payload.get("participants") or [] if isinstance(pt, dict) and pt.get("id")}
        for m in item.payload.get("messages") or []:
            blocks = tuple({"type": "text", "text": b["text"].strip()} for b in m.get("content") or []
                           if b.get("type") == "text" and (b.get("text") or "").strip())
            if not blocks or not m.get("at"):
                continue
            sender = m.get("sender") or {}
            user = m.get("role") == "user"
            part = table.get(str(sender.get("id"))) if sender.get("id") is not None else None
            pid = sender["person_id"] if "person_id" in sender else (part or {}).get("person_id")
            name = (sender.get("name") or (part or {}).get("name")) if pid else None
            speaker = ME if user else (pid or OTHERS)
            rev = hashlib.sha1(json.dumps([m["at"], m.get("role"), sender, blocks, m.get("visibility")],
                                          ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
            own = timeutil.offset_of(m["at"]) if timeutil.is_local_time(m["at"]) else offset
            out.append(Unit(item.item_id, item.version, {"message_id": str(m["id"])}, timeutil.parse(m["at"]), None,
                            blocks, PermissionGroup.of(item, m.get("visibility")), own, arrived, speaker=speaker,
                            speaker_name=None if user else name, role="user" if user else "participant",
                            content_rev=rev))
        return out


def transcript_profile(generator: Generator, segmentation: GapDurationSegmentation | None = None) -> ObservationProfile:
    """转写线的清洗规则包：除了展开方式，其余和语音线相同（同一套切段初值）。
    不配段内认人（identities）：服务不自己判断说话人是谁（decisions/0016）；策略实现还在 common.LlmIdentityResolver。"""
    return ObservationProfile(
        name="transcript", selector="conversation/transcript.*", threads=ItemThread(), units=MessageUnits(),
        segmentation=segmentation or GapDurationSegmentation(), renderer=TimelineRenderer(merge_speaker=True),
        understander=LlmUnderstander(generator, "observation.understand.transcript"),
        builder=TieredSummaryBuilder())
