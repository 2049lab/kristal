"""标准素材类型的白话说明（concepts §4 推荐清单）：给模型看“这是什么、怎么读”。

kind/subtype 的名字只对写代码的人有意义；模型要知道“环境录音记下的不一定是对他说的话”“运动记录只有数字”，
才能把同一时间的多条素材线合起来理解。平台维护，推荐清单里加一个标准类型时同步加一条；
自定义类型（x.<app>.…）和没登记的标准类型退回 kind 的说明，写入方的 context 另外拼在后面。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TypeNote:
    name: str   # 短名，如“环境录音”
    what: str   # 这是什么
    how: str    # 怎么读：哪部分可靠、容易在哪看错


_TALK = "说话人标注可能有错，按语义判断谁说的；转写会有错字，按上下文理解"

_KINDS = {
    "conversation": TypeNote("对话", "几方之间一来一回的消息", "每条消息标了是谁说的；只有用户本人说的、做的才是他的经历"),
    "document": TypeNote("文档", "以文字为主的一份完整内容", "是他读到、写下或收藏的东西，不等于他经历的事"),
    "media": TypeNote("音视频或图片", "录下或拍下的媒体，附带转写或描述", "转写和描述是机器生成的，会有错"),
    "event": TypeNote("记录", "设备或系统自动记下的一件事、一个读数", "只有数字和时间，没有感受；用来佐证和补充他当时在做什么"),
    "custom": TypeNote("业务数据", "写入方自定义的数据", "字段含义以写入方的说明为准"),
}

STANDARD: dict[str, TypeNote] = {
    "conversation/transcript.ambient": TypeNote(
        "环境录音转写", "随身或放在身边的设备录下的声音转写",
        "记下的不一定是对他说的，他没开口的部分可能只是旁边的人在说话；" + _TALK),
    "conversation/agent.session": TypeNote(
        "和 AI 助手的对话", "用户和一个 AI 助手（编程助手、聊天助手等）的主会话",
        "反映他当时在做什么、在想什么；助手说的话不是他的经历，也不是和人的交往"),
    "document/note": TypeNote("笔记", "他自己写下的笔记或灵感备忘", "是他自己的话，最能反映他在想什么"),
    "document/doc": TypeNote("文档", "他导入或编辑的一份结构化图文文档", "结合来源和标题区分是他自己写的还是外部参考资料"),
    "media/image": TypeNote("图片", "他拍摄、截图或保存的图片（照片、图表、设计图等）", "结合标题和画面说明理解图片的场景与用途"),
    "media/audio": TypeNote("音频", "他录下或上传的一段音频（会议/通话/环境录音、语音备忘等）", _TALK),
    "media/video": TypeNote("视频", "他拍下或保存的一段视频文件", "结合分镜画面说明和台词理解视频记录的场景"),
    "media/file": TypeNote("原始文件", "独立原始文件（如 PDF、Office、表格）拆解出的内容切片", "结合文件名、标题和来源判断是否为外部资料"),
}


def note_of(kind: str, subtype: str) -> TypeNote:
    """先找标准类型的说明，没有就用 kind 的；kind 也不认识时给一个通用的说明。"""
    return STANDARD.get(f"{kind}/{subtype}") or _KINDS.get(kind) or TypeNote("素材", "一类素材", "按写入方的说明理解")
