"""段内的人物识别（concepts §8.4、internals/pipeline.md §6.4）：一段素材里身份还没定的人，按上下文判断他是谁、叫什么。

只看文字（谁被点了名、谁接的话、怎么介绍自己），不看声音；声音的比对在身份比对接口（graph/identify_prompts）。
模型给判断，这里只做“物理上不可能”的检查（guard）：一个人只有一个结论，一个身份不给两个人。
是不是做这一步由清洗规则包决定（ObservationProfile.identities）：人机对话这类素材不需要认人，就不配。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

from ..graph.directory import real_name
from ..graph.phonetic import fuzzy, readings, sounds_like
from ..ports import PromptSpec
from .strategies import IdentityVerdict

MAX_TEXT_CHARS = 12000
MAX_NAME_CHARS = 20

SYSTEM = """你在整理一段多人交谈的记录。记录里有些说话人还不知道是谁（标着“身份未知”），请根据这一段的上下文判断他们是谁、叫什么。

【看什么】
- 别人怎么称呼他：“格兰，帮我看下这个”之后接话、照办的人，多半就是格兰；
- 他怎么介绍自己：“我是格兰”“我这边是财务的小周”；
- 别人怎么转述他：“刚才格兰说的那个方案”，而前面说方案的就是他。

【已经认识的人】
用户已经认识一些人（给了名字、读音、关系、描述）。记录是语音转写的，人名经常被写成同音的错别字
（格兰 → 葛兰、戈蓝、格蓝）：按读音对。读音一样、身份也说得通，就是同一个人，在 same_as 里写他的代号。
只是读音有点像、身份对不上（一个是同事，记录里这位却在聊家里的事），不要硬对。

【怎么写】
- same_as：他就是已经认识的哪个人，写那个人的代号；不是其中任何一个就写 null。
- name：记录里对他的称呼。按最可能的写法写；写了 same_as 也照样写上听到的称呼。
  泛称不算名字（老师、师傅、老板、帅哥、亲爱的、那个谁），只有泛称就写 null。
- evidence：依据的那句原话，照抄。
- 看不出来的人不用写，或两项都写 null。有依据就写，不用等十足的把握；没有依据不要猜。
- 一个身份未知的人只给一个结论；两个不同的说话人不要判成同一个人；不要把谁判成用户本人。
- 被点名之后下一个开口的人不一定就是被叫的人：看他说的内容是不是在回应。

只输出一个 JSON 对象，不要输出别的：
{"persons": [{"who": "{{P2}}", "same_as": "{{P5}} 或 null", "name": "称呼 或 null", "evidence": "原话"}]}"""


def _render(p: dict[str, Any]) -> str:
    text = p["text"]
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + "\n……（后文省略）"
    parts = [f"素材类型：{p['material']}", f"这一段里的人：\n{p['present']}",
             "要你判断的人（身份未知）：" + "、".join("{{" + c + "}}" for c in p["unresolved"])]
    if p.get("known"):
        parts.append(f"用户已经认识、这一段里还没对上号的人：\n{p['known']}")
    if p.get("progress"):
        parts.append(f"这条素材线之前的进展：\n{p['progress']}")
    parts.append(f"这一段素材：\n{text}")
    return "\n\n".join(parts)


def _code(v: Any) -> str | None:
    s = str(v or "").strip().removeprefix("{{").removesuffix("}}").strip()
    return None if not s or s.lower() in ("null", "none", "new") else s


def _parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    rows = out.get("persons")
    if not isinstance(rows, list):
        raise ValueError("缺少 persons")
    got = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        who, name = _code(r.get("who")), r.get("name")
        name = None if name is None or str(name).strip().lower() in ("", "null", "none") else str(name).strip()
        if who:
            got.append({"who": who, "same_as": _code(r.get("same_as")), "name": name,
                        "evidence": str(r.get("evidence") or "")[:200]})
    return {"persons": got}


_LINE = re.compile(r"^\[[^\]]*\]\s*\{\{(\w+)\}\}：(.*)$")
_CALLED = re.compile(r"^([^\s，,。！？!?：:]{2,6})[，,]")


def _mock(p: dict[str, Any]) -> dict[str, Any]:
    """确定性的替身（单测、本地联调）：上一句以“某某，”开头、下一句是身份未知的人接的话 → 他叫某某。
    名字和已认识的人读音对得上就是他。转写里自带的显示名不算依据（没有上下文印证）。"""
    todo = set(p["unresolved"])
    names: dict[str, str] = {}
    lines = [m.groups() for m in (_LINE.match(ln) for ln in p["text"].splitlines()) if m]
    for (_, said), (nxt, _) in zip(lines, lines[1:]):
        m = _CALLED.match(said.strip())
        if m and nxt in todo and nxt not in names:
            names[nxt] = m.group(1)
    out = []
    for who, name in names.items():
        hits = [k["code"] for k in p.get("known_names") or [] if sounds_like(name, k["names"])]
        out.append({"who": who, "same_as": hits[0] if len(hits) == 1 else None, "name": name, "evidence": "mock"})
    return {"persons": out}


IDENTIFY = PromptSpec(name="observation.identify", stage="observation.identify", system=SYSTEM, render=_render,
                      parse=_parse, mock=_mock, temperature=0.0, max_tokens=2048)


def _same_reading(a: str, b: str) -> bool:
    return bool({fuzzy(x) for x in readings(a)} & {fuzzy(x) for x in readings(b)})


def guard(verdicts: Iterable[IdentityVerdict], unresolved: Sequence[str], known: Iterable[str],
          present: Iterable[str]) -> list[IdentityVerdict]:
    """模型的判断照办，只挡掉物理上不成立的：
    - 只对这一段里身份没定的人下结论，每人一个（多给的只认第一个）；
    - same_as 必须是给出去的已认识的人，且他不在这一段里（在的话就成了一个身份给两个说话人）；
    - 两个人被判成同一个已认识的人、或被起了同一个名字（读音相同也算）：分不清谁是，都不认。"""
    todo, known, present = set(unresolved), set(known), set(present)
    out: dict[str, IdentityVerdict] = {}
    for v in verdicts:
        if v.code not in todo or v.code in out:
            continue
        same = v.same_as if v.same_as in known and v.same_as not in present and v.same_as != v.code else None
        name = real_name((v.name or "").strip())
        name = name if name and len(name) <= MAX_NAME_CHARS else None
        if same or name:
            out[v.code] = IdentityVerdict(v.code, same, name, v.evidence)
    rows = list(out.values())
    drop: set[str] = set()
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if (a.same_as and a.same_as == b.same_as) or \
                    (not a.same_as and not b.same_as and a.name and b.name and _same_reading(a.name, b.name)):
                drop |= {a.code, b.code}
    return [v for v in rows if v.code not in drop]
