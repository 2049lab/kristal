"""理解一段之前要交代清楚的两样东西（concepts §6.2）：素材从哪来（source_context），同一条素材线之前说了什么（前情）。

都由代码从已有的数据里取，不调模型：来源取自原文，前情取自这条线上已经保存的段。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

from .. import timeutil
from ..access.labels import strictness
from ..models import ItemRecord
from .model import Segment

BACKGROUND_CHARS = 12000        # 前情最多多少字【初值】
FULL_SHARE, SUMMARY_SHARE = 0.75, 0.9   # 前情写到总量的多少之前带要点、带摘要，剩下的留给更早的段的标题【初值】
MAX_ENV = 12                    # 环境信息最多几项【初值】
MAX_FILES = 20                  # 文件名最多几项【初值】
MAX_ROLES = 8                   # 角色种类上限
MAX_KEY_CHARS = 64              # 环境键名最长多少字【初值】
MAX_VALUE_CHARS = 200           # 来源里一个值最长多少字【初值】

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def _text(v: Any, limit: int = MAX_VALUE_CHARS) -> str:
    return str(v).strip()[:limit] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""


def _scalars(d: Any) -> dict[str, str]:
    """只留能直接读的键值（字符串、数字），嵌套的结构不要。"""
    if not isinstance(d, Mapping):
        return {}
    pairs = ((_text(k, MAX_KEY_CHARS), _text(v)) for k, v in d.items())
    return dict([(k, v) for k, v in pairs if k and v][:MAX_ENV])


def source_context_of(items: Sequence[ItemRecord], roles: Iterable[str]) -> dict[str, Any]:
    """一段的来源（Segment.source_context）。一段可能来自几条原文（一次录音的几个文件）：单值的取第一条有的，文件名和环境合起来。
    没有的键不写。"""
    out: dict[str, Any] = {}
    files: list[str] = []
    env: dict[str, str] = {}
    for it in items:
        p = it.payload or {}
        for key, value in (("origin", (it.source or {}).get("origin")), ("title", p.get("title")),
                           ("author", p.get("author")), ("url", p.get("url"))):
            if key not in out and (v := _text(value)):
                out[key] = v
        files += [n for f in [p, *(p.get("files") or [])] if isinstance(f, Mapping) and (n := _text(f.get("name")))]
        for k, v in _scalars(p.get("context_info")).items():
            if k not in env and len(env) < MAX_ENV:
                env[k] = v
    if files:
        out["file_names"] = list(dict.fromkeys(files))[:MAX_FILES]
    if env:
        out["env"] = env
    out["roles"] = list(dict.fromkeys(_text(r, MAX_KEY_CHARS) for r in roles if _text(r, MAX_KEY_CHARS)))[:MAX_ROLES]
    return out


_LABELS = (("origin", "来源系统"), ("title", "原始标题"), ("author", "作者"), ("url", "链接"))


def source_lines(ctx: Mapping[str, Any], app_name: str = "", metadata: Any = None, position: str = "") -> str:
    """来源写成给模型看的几行；metadata 是写入方的附加字段，只给模型参考，不存进段里。"""
    rows = [("写入方", app_name), *((label, ctx.get(key)) for key, label in _LABELS),
            ("文件名", "、".join(ctx.get("file_names") or [])),
            ("环境", "，".join(f"{k}={v}" for k, v in (ctx.get("env") or {}).items())),
            ("附加信息", "，".join(f"{k}={v}" for k, v in _scalars(metadata).items())), ("位置", position)]
    return "\n".join(f"- {label}：{value}" for label, value in rows if value)


def _entry(s: Segment, detail: int) -> str:
    """前情里的一段：detail 2 = 标题、摘要、要点；1 = 标题、摘要；0 = 只有标题。"""
    start = timeutil.local(s.start_at, s.utc_offset)
    head = f"[{start:%m-%d %H:%M}–{timeutil.hms(s.end_at, s.utc_offset)[:5]}] {s.title}"
    if detail == 0:
        return head
    return "\n".join([head, f"摘要：{s.summary}", *(f"- {p}" for p in (s.points if detail == 2 else ()))])


def background_of(earlier: Sequence[Segment], visibility: str, limit: int = BACKGROUND_CHARS) -> str:
    """同一条素材线上更早的段 → 前情，按时间排。离得越近给得越全：近的带摘要和要点，放不下时更早的只带摘要，再早只带标题。
    比当前段密级更严的不带：它的内容会经前情写进更宽的段。"""
    usable = [s for s in earlier if strictness(s.visibility) >= strictness(visibility)]
    caps = {2: limit * FULL_SHARE, 1: limit * SUMMARY_SHARE, 0: limit}
    out: list[str] = []
    used, detail = 0, 2
    for s in reversed(usable):
        while detail >= 0 and used + len(_entry(s, detail)) > caps[detail]:
            detail -= 1
        if detail < 0:
            break
        out.append(_entry(s, detail))
        used += len(out[-1])
    omitted = len(usable) - len(out)
    return "\n\n".join([*([f"（更早还有 {omitted} 段，从略）"] if omitted else []), *reversed(out)])


def section_paths(texts: Sequence[str]) -> list[str]:
    """一份文档按顺序切成的几段 → 每一段开头处在哪个章节下（“架构 > 存储”）；代码块里的 # 不是标题。
    文档各段并行理解，互相看不到，靠它知道自己在讲哪一部分。"""
    stack: list[tuple[int, str]] = []
    out: list[str] = []
    for text in texts:
        out.append(" > ".join(title for _, title in stack))
        fenced = False
        for line in text.splitlines():
            if _FENCE.match(line):
                fenced = not fenced
            elif not fenced and (m := _HEADING.match(line)):
                level = len(m.group(1))
                stack = [x for x in stack if x[0] < level] + [(level, m.group(2)[:60])]
    return out
