"""解读的素材怎么排（各项共用）。"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .. import profile as prof
from ...memory.base import InterpretationMaterial

def label_of(key: str) -> str:
    dim = prof.BY_KEY.get(key)
    return dim.label if dim else {"life_timeline_experience": "人生经历", "life_timeline_ongoing": "正在经历的事"}.get(key, key)


def text_of(value: Any) -> str:
    """一项的文字形式；正在经历的事这类对象数组一件一行。"""
    if isinstance(value, list) and value and isinstance(value[0], Mapping):
        return "\n".join(f"- {x.get('title', '')}({x.get('status', '')}，{x.get('since', '')} 起)：{x.get('latest', '')}"
                         f"({x.get('latest_day', '')})" for x in value)
    return prof.display(value)


def profile_block(values: Mapping[str, Any], keys: Sequence[str]) -> str:
    """当前画像里的几项，按给的顺序；没有的项不写。"""
    return "\n\n".join(f"[{label_of(k)}]\n{text_of(values[k])}" for k in keys if values.get(k) not in (None, "", []))


def materials_block(items: Iterable[InterpretationMaterial]) -> str:
    """记忆类型供的材料：小标题、读法、正文。"""
    return "\n\n".join(f"[{m.title}]" + (f"(怎么读：{m.guide})" if m.guide else "") + f"\n{m.text}" for m in items)


def mbti_brief(value: Any) -> str:
    """MBTI 只给类型和四个字母各选了哪个（用来决定怎么跟他说话，不是写进信里的标签）。"""
    if not isinstance(value, Mapping) or not value.get("type"):
        return ""
    picks = "、".join(f"{a.get('axis')}={a.get('pick')}" for a in value.get("axes") or [] if isinstance(a, Mapping))
    return f"{value['type']}({picks})" if picks else str(value["type"])


def opening(text: str | None, n: int) -> str:
    """正文的开头 n 个字（换行压成空格）：给下一次看，开头不重复。"""
    return " ".join((text or "").split())[:n]


def past_block(past: Iterable[Any], n: int, *fields: tuple[str, str]) -> str:
    """往期结果（PieceState，从近到远）：每份一段，写日期、开头和这一项另记的几样（(小标题, 属性名)，如引文在 note、大纲在 outline）。"""
    rows = []
    for i, x in enumerate(past, 1):
        lines = [f"{i}. {x.based_on}", f"- 开头：{opening(x.value, n)}"]
        lines += [f"- {label}：{getattr(x, attr) or '(没有)'}" for label, attr in fields]
        rows.append("\n".join(lines))
    return "\n\n".join(rows)
