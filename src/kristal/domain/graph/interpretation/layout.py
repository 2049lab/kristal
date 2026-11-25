"""解读的素材怎么排（各项共用）：变化要按维度排成时间线才看得出来，逐份快照平铺看不出演进。"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .. import profile as prof
from ...memory.base import InterpretationMaterial

# 信号的类别：存储用英文，给模型看中文（同第一层提示词里的写法）
SIGN_LABELS = {"choice": "选择", "repeat": "重复", "unusual": "反常", "unsaid": "逃避", "gap": "言行不一"}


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


def changed_versions(versions: Sequence[tuple[str, Mapping[str, Any]]], key: str) -> list[tuple[str, Any]]:
    """一项在这几版里有过的不同写法：相邻两版一样的只留早的那一版。"""
    out: list[tuple[str, Any]] = []
    for day, values in versions:
        v = values.get(key)
        if v in (None, "", []):
            continue
        if not out or out[-1][1] != v:
            out.append((day, v))
    return out


def evolution(versions: Sequence[tuple[str, Mapping[str, Any]]], keys: Sequence[str], budget: int) -> str:
    """按维度排的时间线：每一项列出它的几种写法（带日期，最后一种是现在），只有一种写法的项不列（没变过）。
    超过 budget 字时，每一项先去掉中间的版本，保留最早和最近的。"""
    rows = {k: changed_versions(versions, k) for k in keys}
    rows = {k: v for k, v in rows.items() if len(v) > 1}

    def render() -> str:
        return "\n\n".join(f"[{label_of(k)}的演进]\n" + "\n".join(
            f"- {day}{'(现在)' if i == len(v) - 1 else ''}：{text_of(val)}" for i, (day, val) in enumerate(v))
            for k, v in rows.items())
    text = render()
    while len(text) > budget and any(len(v) > 2 for v in rows.values()):
        k = max(rows, key=lambda x: len(rows[x]))
        rows[k] = [rows[k][0], *rows[k][2:]] if len(rows[k]) > 2 else rows[k]
        text = render()
    return text


def span_days(versions: Sequence[tuple[str, Any]]) -> int:
    from datetime import date
    if len(versions) < 2:
        return 0
    return (date.fromisoformat(versions[-1][0]) - date.fromisoformat(versions[0][0])).days


def stress_line(versions: Iterable[tuple[str, Mapping[str, Any]]]) -> str:
    """压力指数的曲线：一版一个点（日期 分数 档位）。"""
    pts = []
    for day, values in versions:
        v = values.get("stress_index")
        if isinstance(v, Mapping) and "score" in v:
            pts.append(f"{day} {v['score']} {v.get('level', '')}".strip())
    return " → ".join(dict.fromkeys(pts))


def signs_block(signs: Iterable[Mapping[str, Any]]) -> str:
    return "\n".join(f"- {s.get('day')}({SIGN_LABELS.get(str(s.get('kind')), s.get('kind'))}){s.get('what')}" for s in signs)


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
