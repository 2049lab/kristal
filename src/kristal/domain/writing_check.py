# PROMPT_FLAG: 1（画像提示词文件）
"""去 AI 味的确定性检查和定点改句（docs/design/2026-11-20-de-ai-taste.md §4.1）。

写进提示词的规则模型会照样违反（“比喻一篇最多一处”，实际一章十几处），自查也查不出来，所以要一道不靠模型的检查：
scan 逐句找出 AI 味的强信号和弱信号；polish 把强信号所在的句子交给模型改，只改这几句，改完再查，仍不合格的让模型重改。
词表只放在这里，不进提示词：提示词里点名“不要写 X”，X 反而更容易出现。引号里的原话不查（那是当事人自己的话）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence

from .ports import GenerationError, Generator, PromptSpec


@dataclass(frozen=True)
class Hit:
    rule: str        # 规则名
    strong: bool     # 强信号：必须改；弱信号：叠加了才改，交给编辑判断
    sentence: str    # 命中的整句，和正文逐字一致
    match: str       # 命中的片段
    advice: str      # 给编辑的一句话：怎么改


@dataclass(frozen=True)
class _Rule:
    name: str
    pattern: re.Pattern[str]
    strong: bool
    advice: str
    escalate: int = 0    # 弱信号在一篇里出现到这么多次，全部升成强信号；0 表示不升


def _r(p: str) -> re.Pattern[str]:
    return re.compile(p)


METAPHORS = ("出手|出招|接住|接死|接过话头|拧了|拧到|拧在|动刀|一刀|见真章|拐了个弯|拐了一个弯|落定|定调|顶翻|顶到|底牌|"
             "咬上|拆掉|拆了.{0,3}门槛|门槛.{0,4}拆|过招|交锋|破局|筹码|缝合|开了.{0,2}口子|松口气|收口|亮剑|落子|赌桌|"
             "弹药|压舱石|地基|天花板|方法论|一盘棋|棋子|擂台|战场|赛道|齿轮|拼图|底色|画卷|注脚|里程碑|分水岭")

PROSE_RULES: tuple[_Rule, ...] = (
    _Rule("破折号", _r("——|—"), True, "把破折号去掉。可以用句号或者逗号断开，也可以把后半句写成完整的一句话。"),
    _Rule("不是X而是Y", _r("(不是|并非|不只是|不仅仅是|不仅是|不只|不仅|不在于)[^。！？；\n]{1,30}?[，,]\\s*(而是|而在于|更是|才是|是)"),
          True, "把否定的那半句删掉，直接说要说的。前后两半都是事实的话，改成两个普通的句子。"),
    _Rule("而不是", _r("，而不是|而非"), False, "被否定的那半句，如果没有人真的那样想过，就删掉。"),
    _Rule("揭示词", _r("真正|说到底|归根结底|本质上|说白了|其实是"), False, "把这个词删掉，直接写出判断。", escalate=2),
    _Rule("动作比喻", _r(METAPHORS), False, "这是一个比喻。改成当时实际发生的事，写谁做了什么、说了什么。", escalate=2),
    _Rule("反转揭示", _r("没想到|反倒|反过来|恰恰|偏偏"), False, "按事情发生的顺序直接讲，不要故意写得出人意料。", escalate=2),
    _Rule("格言句", _r("越[^，。；！？]{1,8}，?越|[^，。；]{1,6}归[^，。；]{1,6}，[^，。；]{1,6}归|与其[^，。；]{1,12}，?不如"),
          False, "这是一句对仗的格言。改成一句具体的话。", escalate=2),
    _Rule("后台用语", _r("素材|转写|记录里|记录显示|材料里|材料显示|从记录看"), True, "读者手里没有素材。把提到素材的话去掉，直接写事情。"),
    _Rule("黑话", _r("对齐|拉通|闭环|抓手|赋能|底层逻辑|内耗|讨好型|高敏感|安全感|情绪价值|边界感|执行力|颗粒度|心智"),
          True, "这是行话。改成具体做了什么、说了什么。"),
)

TITLE_RULES: tuple[_Rule, ...] = (
    _Rule("破折号", _r("——|—"), True, "标题里不要用破折号。"),
    _Rule("动作比喻", _r(METAPHORS), True, "标题里用了比喻。直接说人和事。"),
    _Rule("不是X而是Y", PROSE_RULES[1].pattern, True, "标题直接说事，把否定的那半句删掉。"),
    _Rule("双话题标题", _r("^聊.{1,14}与"), False, "标题里并排放了两个话题。改成这一段里最要紧的那件事，或者它的结果。"),
)

_ENDING = _r("意味着|说明了|这就是|才是|某种|真正|终于明白|这一刻")
_STUTTER = _r("(我|你|他|她|就|但是|就是|那个|然后|这个|对对|嗯)\\1")
_QUOTE = _r("“[^”]*”|「[^」]*」|『[^』]*』|‘[^’]*’|\"[^\"\n]*\"|'[^'\n]*'")
_SENT = _r("[^。！？；\n]*[。！？；]?[”’」』\"']?")
REPEAT_SPAN = 15        # 跨级重复：和下一级的正文有这么长的相同片段（不算引号里的原话）【初值】
MAX_QUOTES = 3          # 一章最多几句原话（8 个字以上的引语）【初值】


def _mask(text: str) -> str:
    """引号里的原话换成等长的占位符：位置不变，规则不查它们。"""
    return _QUOTE.sub(lambda m: m.group(0)[0] + "□" * (len(m.group(0)) - 2) + m.group(0)[-1], text)


def sentences(text: str) -> list[tuple[int, int]]:
    """逐句的 (起, 止)：按句号、问号、叹号、分号和换行切，句末的右引号跟着前一句。"""
    return [(m.start(), m.end()) for m in _SENT.finditer(text) if text[m.start():m.end()].strip()]


def _sentence_at(text: str, spans: list[tuple[int, int]], pos: int) -> str:
    for a, b in spans:
        if a <= pos < b:
            return text[a:b].strip()
    return text.strip()


def scan(text: str, kind: str = "prose", against: Iterable[str] = ()) -> list[Hit]:
    """kind：prose（正文）/ title（标题、一句话）。against：下一级的正文，月、年用来查有没有照抄下一级。"""
    text = text or ""
    masked = _mask(text)
    spans = sentences(text)
    rules = TITLE_RULES if kind == "title" else PROSE_RULES
    found: list[tuple[_Rule, int, str]] = [(r, m.start(), m.group(0)) for r in rules for m in r.pattern.finditer(masked)]
    counts: dict[str, int] = {}
    for r, _, _ in found:
        counts[r.name] = counts.get(r.name, 0) + 1
    hits = [Hit(r.name, r.strong or bool(r.escalate and counts[r.name] >= r.escalate), _sentence_at(text, spans, pos), m,
                r.advice) for r, pos, m in found]
    if kind != "title":
        hits += _paragraph_hits(text, masked) + _quote_hits(text, spans) + _repeat_hits(text, masked, spans, against)
    seen: set[tuple[str, str, str]] = set()
    out = []
    for h in hits:
        if (h.rule, h.sentence, h.match) not in seen:
            seen.add((h.rule, h.sentence, h.match))
            out.append(h)
    return out


def _paragraph_hits(text: str, masked: str) -> list[Hit]:
    """段尾点题：一段的最后一句在总结意义。"""
    out, pos = [], 0
    for para in masked.split("\n"):
        start, pos = pos, pos + len(para) + 1
        spans = sentences(para)
        if len(spans) < 2:
            continue
        a, b = spans[-1]
        m = _ENDING.search(para[a:b])
        if m:
            out.append(Hit("段尾点题", True, text[start + a:start + b].strip(), m.group(0),
                           "这是段尾的一句总结，删掉。它想说的意思如果有事实做依据，就挪到那件事旁边去说。"))
    return out


def _quote_hits(text: str, spans: list[tuple[int, int]]) -> list[Hit]:
    out, quotes = [], []
    for m in _QUOTE.finditer(text):
        body = m.group(0)[1:-1]
        if len(body) >= 8:
            quotes.append(m)
        s = _STUTTER.search(body)
        if s:
            out.append(Hit("引语口吃", True, _sentence_at(text, spans, m.start()), s.group(0),
                           "引的这句话里有结巴和重复的字。改成转述，或者只截取其中完整、看得懂的一句。"))
    if len(quotes) > MAX_QUOTES:
        out += [Hit("原话太多", False, _sentence_at(text, spans, q.start()), q.group(0)[:12],
                    f"一章里引的原话不要超过 {MAX_QUOTES} 句。只留最能看出人的，别的改成转述。") for q in quotes]
    return out


def _repeat_hits(text: str, masked: str, spans: list[tuple[int, int]], against: Iterable[str]) -> list[Hit]:
    others = [_mask(x) for x in against if x]
    if not others:
        return []
    out = []
    for a, b in spans:
        s = masked[a:b]
        for i in range(0, max(0, len(s) - REPEAT_SPAN + 1)):
            w = s[i:i + REPEAT_SPAN]
            if "□" not in w and any(w in o for o in others):
                out.append(Hit("照抄下一级", True, text[a:b].strip(), w, "这一句是从下面的章节里照搬来的。用自己的话概括，写明是哪几天的事就行。"))
                break
    return out


def metrics(text: str, against: Iterable[str] = ()) -> dict[str, Any]:
    """评测和对比实验用的客观指标：字数、破折号每千字、强 / 弱命中数、各规则的命中数。"""
    hits = scan(text, "prose", against)
    n = max(1, len(re.sub(r"\s", "", text or "")))
    by_rule: dict[str, int] = {}
    for h in hits:
        by_rule[h.rule] = by_rule.get(h.rule, 0) + 1
    return {"chars": n, "dash_per_k": round(len(re.findall("——|—", text or "")) * 1000 / n, 2),
            "strong": sum(h.strong for h in hits), "weak": sum(not h.strong for h in hits), "rules": by_rule}


# ---------------------------------------------------------------- 定点改句

EDIT_SYSTEM = """【你要做的事】
你是这篇文字的编辑。下面列出了正文里有问题的几句话，每句都写了问题是什么，还附了它前面一句和后面一句。请你只改这几句，别的不要动。

【怎么改】
- 意思和事实不能变。不能添新的事实、人物、时间和原话，原句里的事实也不能丢。
- 按每句后面写的问题来改。改成一句普通的话，主语要清楚，要说出当时实际发生了什么。改完要和前后两句接得上，但你只输出这一句。
- 有的句子删掉以后意思一点不少，比如多余的总结和点题的话。这样的句子 rewrite 写空串，表示删掉。
- 人物代号原样留着，比如 {{me}}、{{P1}}，两对花括号不要动，也不要换成名字或者“他”“她”。
- 引号里的原话不要改。

<<TASTE>>

只输出一个 JSON 对象：{"edits": [{"id": "s1", "rewrite": "…"}]}"""


def _edit_render(p: dict[str, Any]) -> str:
    rows = []
    for x in p["items"]:
        rows.append(f"[{x['id']}]（{x['field']}）{x['sentence']}\n  问题：{''.join(x['problems'])}"
                    + (f"\n  前一句：{x['before']}" if x.get("before") else "")
                    + (f"\n  后一句：{x['after']}" if x.get("after") else ""))
    return "要改的句子：\n\n" + "\n\n".join(rows)


_CODE = re.compile(r"\{\{\w+\}\}")


def _edit_parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    by_id = {x["id"]: x for x in p["items"]}
    edits, bad = {}, []
    for e in out.get("edits") or []:
        if not isinstance(e, dict) or str(e.get("id")) not in by_id:
            continue
        item, rw = by_id[str(e["id"])], str(e.get("rewrite") or "").strip()
        allowed = set(_CODE.findall(item["sentence"] + item.get("before", "") + item.get("after", "")))
        if set(_CODE.findall(rw)) - allowed:
            bad.append(f"{item['id']}：出现了原句和前后句里没有的人物代号")
            continue
        if not rw and item["field"] != "prose":
            bad.append(f"{item['id']}：标题、一句话不能删，要给出改后的样子")
            continue
        left = [h for h in scan(rw, item["kind"]) if h.strong]
        if left:
            bad.append(f"{item['id']}：改后仍有问题（{left[0].rule}：“{left[0].match}”，{left[0].advice}）")
            continue
        edits[item["id"]] = rw
    if bad:
        raise ValueError("；".join(bad))
    return {"edits": edits}


EDIT = PromptSpec(name="writing.edit", stage="writing.edit", system=EDIT_SYSTEM, render=_edit_render, parse=_edit_parse,
                  mock=lambda p: {"edits": []}, temperature=0.4, max_tokens=8000)


def edit_spec(stage: str, taste: str) -> PromptSpec:
    """改句用调用方的模型阶段（人生叙事用修正的阶段，画像用画像的阶段）；taste 是去 AI 味的公共块（writing.TASTE）。"""
    return replace(EDIT, stage=stage, system=EDIT_SYSTEM.replace("<<TASTE>>", taste))


def polish(gen: Generator, spec: PromptSpec, fields: Mapping[str, str], trace: str = "-",
           against: Sequence[str] = (), titles: Iterable[str] = ("title", "logline")) -> tuple[dict[str, str], dict[str, Any]]:
    """把各字段里的强信号所在的句子交给模型改，换回原文。fields：字段名 → 文字（正文按句，标题、一句话整条）。
    返回（改后的各字段, 诊断）。模型三次都改不合格（GenerationError）就保留原文：去 AI 味不能让整次生成失败。"""
    titles = set(titles)
    items, where = [], {}
    for name, text in fields.items():
        if not text:
            continue
        kind = "title" if name in titles else "prose"
        hits = [h for h in scan(text, kind, against if kind == "prose" else ()) if h.strong]
        if not hits:
            continue
        spans = [text[a:b].strip() for a, b in sentences(text)] if kind == "prose" else [text.strip()]
        for sent in dict.fromkeys(h.sentence for h in hits):
            i = spans.index(sent) if sent in spans else -1
            sid = f"s{len(items) + 1}"
            items.append({"id": sid, "field": "prose" if kind == "prose" else name, "kind": kind, "sentence": sent,
                          "problems": list(dict.fromkeys(f"{h.advice}" for h in hits if h.sentence == sent)),
                          "before": spans[i - 1] if i > 0 else "", "after": spans[i + 1] if 0 <= i < len(spans) - 1 else ""})
            where[sid] = (name, sent)
    info: dict[str, Any] = {"polish": len(items)}
    if not items:
        return dict(fields), info
    try:
        edits = gen.run(spec, {"items": items}, trace=trace)["edits"]
    except GenerationError:
        info["polish_failed"] = True
        return dict(fields), info
    out = dict(fields)
    for sid, rw in edits.items():
        name, sent = where[sid]
        if name in titles:
            out[name] = rw
        elif sent in out[name]:
            out[name] = out[name].replace(sent, rw, 1)
    out = {k: re.sub(r"[ \t]+\n", "\n", v).strip() if isinstance(v, str) else v for k, v in out.items()}
    info["polished"] = len(edits)
    return out, info
