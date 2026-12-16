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
    "conversation/agent.session": TypeNote(
        "和 AI 助手的对话", "用户和一个 AI 助手（编程助手、聊天助手等）的会话",
        "反映他当时在做什么、在想什么；助手说的话不是他的经历，也不是和人的交往"),
    "conversation/chat.im": TypeNote(
        "聊天记录", "用户和别人在即时通讯里的文字聊天", "对方不在现场；消息的时间是发出的时间"),
    "conversation/support.ticket": TypeNote(
        "客服工单", "用户和客服之间的来回", "是他办的一件事务，客服是陌生人"),
    "conversation/transcript.meeting": TypeNote(
        "会议转写", "一场会议的语音转写，每句话一条", _TALK),
    "conversation/transcript.call": TypeNote(
        "通话转写", "一通电话的语音转写，每句话一条", "对方不在现场；" + _TALK),
    "conversation/transcript.ambient": TypeNote(
        "环境录音", "随身或放在身边的设备一直开着录下的周围的声音转写",
        "记下的不一定是对他说的，他没开口的部分可能只是旁边的人在说话；" + _TALK),
    "media/recording.meeting": TypeNote("会议录音", "一场会议的录音和转写", _TALK),
    "media/recording.call": TypeNote("通话录音", "一通电话的录音和转写", "对方不在现场；" + _TALK),
    "media/recording.ambient": TypeNote(
        "环境录音", "随身或放在身边的设备一直开着录下的周围的声音和转写",
        "记下的不一定是对他说的，他没开口的部分可能只是旁边的人在说话；" + _TALK),
    "media/screen.screenshot": TypeNote("截图", "他屏幕上某一刻的画面和描述", "说明他当时在看什么、用什么，不等于他做了什么"),
    "media/screen.video": TypeNote("录屏", "他屏幕上一段时间的画面和描述", "说明他当时在看什么、用什么"),
    "media/photo": TypeNote("照片", "他拍下或保存的照片和描述", "拍下的东西往往是他在意或觉得新鲜的"),
    "media/image": TypeNote("图片", "他保存或上传的图片（图表、设计图、扫描件等）", "结合标题和说明理解图片的用途"),
    "media/audio": TypeNote("音频", "他保存或上传的一段音频文件", "可能是备忘录音、播客或音频素材"),
    "media/video": TypeNote("视频", "他拍下或保存的一段视频文件", "结合标题和说明理解视频记录的场景"),
    "media/file": TypeNote("原始文件", "未拆解正文的独立文件（如 PDF、表格、压缩包）", "作为原始附件保存，结合文件名和说明理解"),
    "document/web.article": TypeNote("网页文章", "他打开过的一篇网页文章", "是他读到的，不是他经历的"),
    "document/web.clip": TypeNote("网页剪藏", "他从网页剪藏或划线摘录的片段", "往往是他觉得有参考价值、特意留存的内容"),
    "document/web.video_page": TypeNote("视频页面", "他打开过的一个视频页面", "是他看的，不是他经历的"),
    "document/web.chat": TypeNote("网页对话", "他在网页上和别人或 AI 的一段对话", "只有他说的部分是他的想法"),
    "document/paper": TypeNote("论文", "他读的一篇论文", "说明他在研究或关心什么"),
    "document/doc": TypeNote("文档", "他导入或编辑的一份结构化文档", "结合来源和标题区分是他自己写的还是外部资料"),
    "document/note": TypeNote("笔记", "他自己写下的笔记", "是他自己的话，最能反映他在想什么"),
    "event/health.heart_rate": TypeNote("心率", "一段时间里的心率读数", "偏高可能是运动、紧张或生病，要结合同一时间的其他素材判断"),
    "event/health.blood_pressure": TypeNote("血压", "血压读数", "只是读数，不自己下诊断"),
    "event/health.workout": TypeNote("运动记录", "一次运动的类型、时长、距离、心率", "只有数字，没有感受"),
    "event/health.sleep": TypeNote("睡眠记录", "一晚睡眠的起止时间与时长指标", "只有客观读数，结合次日状态理解"),
    "event/app.usage": TypeNote("应用使用", "他打开、使用某个应用的记录", "说明他把时间花在了哪里"),
    "event/location.visit": TypeNote("到访地点", "他到过某个地点、待了多久", "说明他当时人在哪里"),
}


def note_of(kind: str, subtype: str) -> TypeNote:
    """先找标准类型的说明，没有就用 kind 的；kind 也不认识时给一个通用的说明。"""
    return STANDARD.get(f"{kind}/{subtype}") or _KINDS.get(kind) or TypeNote("素材", "一类素材", "按写入方的说明理解")
