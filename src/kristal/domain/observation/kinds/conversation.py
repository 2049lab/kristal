"""对话类素材的清洗规则包（internals/pipeline.md §6.6）：消息格式相同、场景不同，各自声明一个规则包。

- 转写线 `conversation/transcript.*`：只有转写、没有音频的多人交谈，按录音场景切段（时长）；
- 聊天线 `conversation/chat.*`：人和人的即时聊天，按消息条数切段，聊天间隔长；
- 助手会话 `conversation/agent.session`：用户和 AI 助手的一次会话，一次会话就是一段（太长时按条数切）。

以下是转写线的说明，聊天和助手会话的拆单元方式相同。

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
from ..model import FILE_BLOCKS, Unit
from ..profiles import ObservationProfile
from ..strategies import UnitExtractor
from .common import (GapDurationSegmentation, ItemThread, LlmUnderstander, MessageCountSegmentation,
                     TieredSummaryBuilder, TimelineRenderer)


def _blocks(content: list[dict]) -> tuple[dict, ...]:
    """消息里保留的内容块：非空的文字（保留 format），加上图片、音频、视频、文件块（含 description / time_ms）；json 块不进入观察层。"""
    out = []
    for b in content:
        if b.get("type") == "text" and (b.get("text") or "").strip():
            tb = {"type": "text", "text": b["text"].strip()}
            if b.get("format"):
                tb["format"] = b["format"]
            out.append(tb)
        elif b.get("type") in FILE_BLOCKS:
            out.append(dict(b))
    return tuple(out)


class MessageUnits(UnitExtractor):
    """一条消息是一个 Unit。身份取法和语音线一致：role 为 user 的是用户本人，其次 sender.person_id；
    都没有的统一写成“其他人”（服务不自己认人）。

    with_assistant=True（聊天、助手会话）：role 为 assistant 的单元标成 assistant（写入时它已经归属到这个 app 的
    agent 人物，切段时按归属表换成 agent 的代号）；system、tool 消息不是对话内容，不展开。转写线保持原来的取法（False）。"""

    def __init__(self, with_assistant: bool = False):
        self.with_assistant = with_assistant

    def extract(self, item: ItemRecord) -> list[Unit]:
        # 每条消息按它自己的发生时间的偏移算本地时间（会话可能跨时区，concepts · 时间和时区）；
        # 存量数据的消息时间可能是 Z，那时用这条会话的偏移（和改动前一致）
        offset = timeutil.offset_of(item.occurred_at)
        arrived = timeutil.parse(item.updated_at)
        out: list[Unit] = []
        table = {str(pt["id"]): pt for pt in item.payload.get("participants") or [] if isinstance(pt, dict) and pt.get("id")}
        for i, m in enumerate(item.payload.get("messages") or []):
            if m.get("role") in ("system", "tool"):
                continue
            blocks = _blocks(m.get("content") or [])
            if not blocks or not m.get("at"):
                continue
            sender = m.get("sender") or {}
            user = m.get("role") == "user"
            assistant = self.with_assistant and m.get("role") == "assistant"
            part = table.get(str(sender.get("id"))) if sender.get("id") is not None else None
            pid = sender["person_id"] if "person_id" in sender else (part or {}).get("person_id")
            name = (sender.get("name") or (part or {}).get("name")) if pid else None
            speaker = ME if user else (pid or OTHERS)
            rev = hashlib.sha1(json.dumps([m["at"], m.get("role"), sender, blocks, m.get("visibility")],
                                          ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
            own = timeutil.offset_of(m["at"]) if timeutil.is_local_time(m["at"]) else offset
            out.append(Unit(item.item_id, item.version, {"message_id": str(m["id"])}, timeutil.parse(m["at"]), None,
                            blocks, PermissionGroup.of(item, m.get("visibility")), own, arrived, speaker=speaker,
                            speaker_name=None if user else name,
                            role="user" if user else "assistant" if assistant else "participant",
                            content_rev=rev, seq=i))
        return out


def transcript_profile(generator: Generator, segmentation: GapDurationSegmentation | None = None) -> ObservationProfile:
    """环境转写线的清洗规则包：除了展开方式，其余和语音线相同（同一套切段初值）。"""
    return ObservationProfile(
        name="transcript", selector="conversation/transcript.ambient", threads=ItemThread(), units=MessageUnits(),
        segmentation=segmentation or GapDurationSegmentation(), renderer=TimelineRenderer(merge_speaker=True),
        understander=LlmUnderstander(generator, "observation.understand.transcript"),
        builder=TieredSummaryBuilder())


CHAT_SCENE = "即时聊天（人和人在聊天软件里的对话，一条消息就是一条，可能断断续续）"
AGENT_SCENE = "用户和 AI 助手的一次会话（助手是 AI，不是人；助手的话是上下文，重点理解用户说了什么、要做什么）"
AGENT_SESSION_GAP = 7 * 24 * 3600   # 一次会话就是一段：间隔再长也不硬切【初值】


def chat_profile(generator: Generator, silence: float = 600) -> ObservationProfile:
    """聊天线的清洗规则包：按条数切段，一条消息渲染成一条，不合并同一个人连续的消息；
    群里或单聊里出现的 AI 助手（role=assistant）和助手会话一样归到 agent 人物。"""
    return ObservationProfile(
        name="chat", selector="conversation/chat.*", threads=ItemThread(), units=MessageUnits(with_assistant=True),
        segmentation=MessageCountSegmentation(silence=silence), renderer=TimelineRenderer(merge_speaker=False),
        understander=LlmUnderstander(generator, "observation.understand.chat", scene=CHAT_SCENE),
        builder=TieredSummaryBuilder())


def agent_session_profile(generator: Generator, silence: float = 600) -> ObservationProfile:
    """助手会话的清洗规则包：AI 助手是这个 app 的 agent 人物；一次会话按条数（60）与字数（30000）双重软上限切段，
    且在下一轮 user 提问前对齐完整 QA 边界。"""
    return ObservationProfile(
        name="agent_session", selector="conversation/agent.session", threads=ItemThread(),
        units=MessageUnits(with_assistant=True),
        segmentation=MessageCountSegmentation(
            gap=AGENT_SESSION_GAP, max_messages=60, max_chars=30000, align_user_turn=True, silence=silence
        ),
        renderer=TimelineRenderer(merge_speaker=False),
        understander=LlmUnderstander(generator, "observation.understand.agent_session", scene=AGENT_SCENE),
        builder=TieredSummaryBuilder())
