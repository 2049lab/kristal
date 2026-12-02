"""人生叙事的检索规划（life_timeline.plan，proposal 2026-11-12 §6.2）：把一个问题拆成精确的周期和检索关键词。

规划只决定“去哪找”，不回答问题：输入是问题、今天的日期、最近几轮对话、人物表、近 3 年的年叙事（目录 + 正文），
输出周期（月或日）、关键词、层级。输出不返回给调用方；最终返回的叙事仍逐条按配料表判断。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from ....ports import PromptSpec

MAX_PERIODS = 20     # 【初值】
MAX_KEYWORDS = 5     # 【初值】
LEVELS = ("day", "month", "year", "event")
_PERIOD = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
_IN_TEXT = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")

SYSTEM = """你是一个个人记忆系统的检索规划员。系统为用户写了一部按年 / 月 / 日组织的人生叙事（日叙事写当天发生的事，
月叙事把一个月串起来，年叙事写这一年的经历和人物变化）。用户或替他办事的助手提了一个问题，你要决定去哪些日期找答案、
用哪些关键词在叙事正文里做语义检索。你不回答问题，只做规划。

【你能看到】
- 今天的日期；问题；最近几轮对话（帮你理解“那次”“上周”指什么）；
- 人物表：用户生活里的人（名字、和用户的关系、描述）；
- 近 3 年的年叙事：每年的标题、一句话、人物速写、每个月一行的目录、年叙事正文。用它们判断事情大概发生在哪个月、哪几天。

【怎么规划】
1. 周期 periods：最可能有答案的月（YYYY-MM）或日（YYYY-MM-DD），按可能性从高到低，最多 20 个。
   - 问题里有明确的时间（“上周三”“国庆”“去年 11 月”）：按今天的日期换算成具体的日或月。
   - 没有明确时间：根据年叙事的目录和正文判断发生在哪几个月；判断不了就不给周期，靠关键词检索。
   - 不要给今天之后的日期。
2. 关键词 keywords：1–5 个，用来在叙事正文里做语义检索，写成叙事里可能出现的说法（事件、地点、物件、话题、人和用户的关系），
   而不是问题原文的复述。**不写人名**：检索的正文里人名都被换成了“某人”或称呼，写人名对不上；问到某个人时，
   写这个人相关的事（如“和老朋友长谈”“大学同学”），或者借人物表把他换成和用户的关系。
3. 层级 levels：问具体某件事、某一天发生了什么 → ["day"]；问一段时间的变化、趋势、状态 → ["month"] 或 ["month", "year"]；
   问一件持续的事进展到哪了、来龙去脉（“找工作到哪一步了”“装修怎么样了”“和他的合作后来呢”）→ 加上 "event"（人生事件的梗概）；
   拿不准时 ["day", "month"]。
4. 只输出一个 JSON 对象，不要输出其他文字：
   {"periods": ["2026-11", "2026-11-08"], "keywords": ["……"], "levels": ["day"]}"""


def _render(p: dict[str, Any]) -> str:
    parts = [f"今天：{p['today']}", f"问题：{p['query']}"]
    if p.get("conversation"):
        parts.append("最近几轮对话：\n" + "\n".join(f"{'用户' if r == 'user' else '助手'}：{t}"
                                                   for r, t in p["conversation"]))
    if p.get("persons"):
        parts.append("人物表：\n" + "\n".join(
            f"- {x['name']}" + (f"（{x['relation']}）" if x.get("relation") else "") +
            (f"：{x['description']}" if x.get("description") else "") + ("【用户本人】" if x.get("me") else "") +
            (f"；人物内核：{x['core']}" if x.get("core") else "")
            for x in p["persons"]))
    for y in p.get("years") or []:
        lines = [f"## {y['period']}《{y['title']}》", f"一句话：{y['logline']}"]
        if y.get("portrait"):
            lines.append(f"人物速写：{y['portrait']}")
        lines += ["目录："] + [f"- {m['period']}《{m['title']}》{m['logline']}" for m in y.get("months") or []]
        lines.append(f"正文：{y['content']}")
        parts.append("\n".join(lines))
    if not p.get("years"):
        parts.append("（还没有年叙事）")
    return "\n\n".join(parts)


def _valid_period(s: str, today: date) -> bool:
    if not _PERIOD.match(s):
        return False
    try:
        y = int(s[:4])
        m = int(s[5:7]) if len(s) >= 7 else 1
        d = int(s[8:10]) if len(s) == 10 else 1
        start = date(y, m, d)
    except ValueError:
        return False
    return start <= today


def parse_plan(out: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """不合法的项丢掉；全都不合法（没有周期也没有关键词）当作规划失败。"""
    today = date.fromisoformat(payload["today"][:10])
    periods = [s for s in dict.fromkeys(str(x).strip() for x in out.get("periods") or [])
               if _valid_period(s, today)][:MAX_PERIODS]
    keywords = [k for k in dict.fromkeys(str(x).strip()[:40] for x in out.get("keywords") or []) if k][:MAX_KEYWORDS]
    levels = [lv for lv in dict.fromkeys(str(x).strip() for x in out.get("levels") or []) if lv in LEVELS] or ["day"]
    if not periods and not keywords:
        raise ValueError("没有可用的周期和关键词")
    return {"periods": periods, "keywords": keywords, "levels": levels}


def _mock(p: dict[str, Any]) -> dict[str, Any]:
    """确定性：问题里写了日期就用它；关键词就是问题本身。"""
    return {"periods": _IN_TEXT.findall(p["query"]), "keywords": [p["query"][:40]], "levels": ["day"]}


PLAN = PromptSpec(name="life_timeline.plan", stage="life_timeline.plan", system=SYSTEM, render=_render,
                  parse=parse_plan, mock=_mock, temperature=0.2, max_tokens=1024)
