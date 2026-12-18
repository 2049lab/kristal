"""订正的纯规则（concepts §8.5）：人物的增、删、合并、分离都是“把一组话改给一个人”。

- apply_attributions：T2 展开单元后，说话人以归属表为准（“谁说了哪句话”的唯一事实来源），订正过的改变段的身份；
- rewrite_items：改完归属之后，哪些原文要重新生成——只有“当时写进内容的谁做了什么”错了的才重写。
不碰存储，单测直接覆盖判断表。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable, Mapping, Sequence

from ..observation.model import Unit
from .directory import ME, OTHERS
from .persons import AttributionRecord


def _overlap(a: Sequence[int], b: Sequence[int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def apply_attributions(units: Iterable[Unit], attributions: Iterable[AttributionRecord], me_id: str | None) -> list[Unit]:
    """单元的说话人以归属表为准（谁说了哪句话的唯一事实来源）：消息按 message_id，音视频按时间区间重叠。
    - 写入时的归属（imported / inferred）：只换成人物代号，段的身份不变（只有显示名的说话人也有了代号，
      之后改名、合并都能跟着渲染）；原文里的显示名留作给模型的线索；
    - 用户订正过的（source = user）：再带上 corrected_speaker，段的身份随之改变，所在的段才会重写；
    - 其他人的话，归属和原文里写的身份不一样（说话人映射回填、沿用，concepts §8.3）：同样带上 corrected_speaker；
      原文里写着人物、归属表里却没有（映射改成了认不出）：改成其他人。
    归属给本人的写成 me。"""
    by_item: dict[str, list[AttributionRecord]] = {}
    for a in attributions:
        if a.role == "speaker":
            by_item.setdefault(a.item_id, []).append(a)
    out = []
    for x in units:
        hit = None
        for a in by_item.get(x.item_id, ()):
            if "message_id" in x.locator:
                if a.locator.get("message_id") == x.locator["message_id"]:
                    hit = a
                    break
            elif x.locator.get("time_ms") and a.locator.get("time_ms") and _overlap(x.locator["time_ms"], a.locator["time_ms"]):
                hit = a
                break
            elif "segment" in x.locator and a.locator.get("segment") == x.locator["segment"]:
                hit = a
                break
        if hit is None:
            if x.role == "participant" and x.speaker and x.speaker.startswith("p_"):
                # 原文里写着人物、归属表里没有：说话人映射改成了“认不出”（concepts §8.3）→ 退回分离标签（音频）或“其他人”（对话）
                fallback = x.speaker_tag or OTHERS
                out.append(replace(x, speaker=fallback, speaker_name=None, corrected_speaker=fallback))
            else:
                out.append(x)
            continue
        code = ME if hit.person_id == me_id else hit.person_id
        if hit.source != "user":
            if code == x.speaker:
                out.append(x)
            elif x.role == "participant":
                # 原文里这句话没写身份、或写的是另一个人，归属来自素材线上记下的最新身份（回填 / 沿用）：
                # 段的身份要带上它，说话人变了的段才会重写
                out.append(replace(x, speaker=code, corrected_speaker=code))
            else:
                out.append(replace(x, speaker=code))
            continue
        if code == x.speaker:
            out.append(x)  # 订正成和转写里一样的人：内容不变，段的身份也不变（改回原样时，旧段会复活）
            continue
        out.append(replace(x, speaker=code, speaker_name=None, role="user" if code == ME else "participant",
                           corrected_speaker=code))
    return out


def rewrite_items(moved: Iterable[AttributionRecord], co_segments: Mapping[str, Sequence[str]] | None = None,
                  extra_items: Iterable[str] = ()) -> set[str]:
    """改完归属后要重新生成的原文。
    - moved：说话人被改了的归属（分离、单句改、整组改、合并时改写的那几行）→ 它们所在的原文；
    - co_segments：合并时两人同时出现过的段 → 段的来源原文（当时被写成两个人）；
    - extra_items：调用方另外确定要重写的（如合并进本人时，被合并的人出现过的全部原文）。
    其余内容不重写：读取时代号跟着重定向渲染。"""
    out = {a.item_id for a in moved}
    for items in (co_segments or {}).values():
        out.update(items)
    out.update(extra_items)
    return out
