"""人名的读音（按读音匹配人物）：ASR 很难把名字写对（“格兰”写成“格蓝”“戈兰”），读音却差不多。

- 名字、别名、spoken_names（用户补的英文名、常被听成的写法）都转成无声调的拼音键，如 张三 → zhangsan、格兰 → gelan；
  多音字保留几种读法（曾 → zeng / ceng），最多 MAX_READINGS 种；英文名小写去空格。
- 比较时把 ASR 常混的音归一（n/l、zh/z、ch/c、sh/s、an/ang、en/eng、in/ing），再允许拼音差一个字母（名字两个字以上时）。
- 只是线索：写入时按名字归属，匹配上多个人就不归（宁可不认）。
"""

from __future__ import annotations

import re
from itertools import product
from typing import Iterable

try:   # 中文名字转拼音是可选依赖（pip install "kristal[zh]"）；没装时按原文比较（英文名照常）
    from pypinyin import Style, pinyin
except ImportError:  # pragma: no cover
    Style = None

    def pinyin(text, style=None, heteronym=False, errors=None):
        return [[ch.lower()] for ch in text]

_NORMAL = Style.NORMAL if Style is not None else None

MAX_READINGS = 4        # 一个名字最多保留几种读法（多音字的组合）【初值】
_SEP = re.compile(r"[\s·•・_\-()（）]+")
# ASR 常混的音：按长的先换
_FUZZY = [("zh", "z"), ("ch", "c"), ("sh", "s"), ("ang", "an"), ("eng", "en"), ("ing", "in"), ("l", "n")]


def readings(name: str | None) -> set[str]:
    """一个名字的拼音键（无声调、小写、连写）；中英混写都行。括号里的另算一个名字（“罗梭(郑成钊)”）。"""
    out: set[str] = set()
    for part in [name or "", *re.findall(r"[（(]([^)）]+)[)）]", name or "")]:
        part = re.sub(r"[（(][^)）]*[)）]", "", part) if part == name else part
        text = _SEP.sub("", part).strip()
        if not text:
            continue
        syllables = pinyin(text, style=_NORMAL, heteronym=True, errors=lambda x: [x.lower()])
        combos = product(*[sorted(dict.fromkeys(s))[:2] for s in syllables])
        for i, c in enumerate(combos):
            if i >= MAX_READINGS:
                break
            out.add("".join(c).lower())
    return {r for r in out if r}


def fuzzy(key: str) -> str:
    for a, b in _FUZZY:
        key = key.replace(a, b)
    return key


def _within_one(a: str, b: str) -> bool:
    """编辑距离不超过 1。"""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = j = diff = 0
    while i < len(a) and j < len(b):
        if a[i] != b[j]:
            diff += 1
            if diff > 1:
                return False
            if len(a) == len(b):
                i += 1
            j += 1
        else:
            i += 1
            j += 1
    return diff + (len(b) - j) <= 1


def sounds_like(heard: str | None, names: Iterable[str | None]) -> bool:
    """听到的名字和这些名字读音对得上：拼音相同 → 归一后相同 → 归一后差一个字母（拼音 6 个字母以上才允许）。"""
    got = readings(heard)
    if not got:
        return False
    keys = set().union(*(readings(n) for n in names if n)) if names else set()
    if got & keys:
        return True
    fg, fk = {fuzzy(x) for x in got}, {fuzzy(x) for x in keys}
    if fg & fk:
        return True
    return any(len(a) >= 6 and _within_one(a, b) for a in fg for b in fk)


def spoken_hint(name: str | None, spoken: Iterable[str] = ()) -> str:
    """给模型看的读音提示：名字的拼音 + 用户补的写法，如“读音 gelan；也写作 Gran”。"""
    keys = sorted(readings(name))[:2]
    parts = [f"读音 {'/'.join(keys)}"] if keys else []
    extra = [s for s in spoken if s]
    if extra:
        parts.append("也写作 " + "、".join(extra))
    return "；".join(parts)


def _syllables(text: str) -> list[str]:
    """每个字一个音节（取第一种读法、归一）；非汉字的连续字母数字算一个。"""
    return [fuzzy(s[0].lower()) for s in pinyin(text, style=_NORMAL, errors=lambda x: [x.lower()]) if s and s[0]]


class Mentions:
    """一段文字里有没有“读音像”某个名字的地方（转写里把“格兰”写成了“格蓝”）。文字只转一次拼音。"""

    def __init__(self, text: str):
        self.text = text or ""
        self._syl = _syllables(self.text) if self.text else []

    def has(self, names: Iterable[str | None]) -> bool:
        for n in names:
            if not n or len(n) < 2:
                continue
            if n in self.text:
                return True
            target = _syllables(_SEP.sub("", re.sub(r"[（(][^)）]*[)）]", "", n)))
            if len(target) < 2:
                continue
            k = len(target)
            if any(self._syl[i:i + k] == target for i in range(len(self._syl) - k + 1)):
                return True
        return False
