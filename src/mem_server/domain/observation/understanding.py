"""段的理解的提示词：一份现场记录，包括标题、场景和场面、摘要、话题清单、{{me}} 在场面里的样子、标签。对所有素材类型通用：不提“录音”“转写”，只说“这一段素材”。

理解是客观描述，服务于所有记忆类型，所以不判断“对人生叙事有多重要”——那是记忆层自己的事（concepts §6.2）。
话题清单（topics）是归事件的原料（docs/internals/life-events.md）：一段里的每一件事各一条，
用户自己的事和高影响领域的事一条都不能漏——实验里摘要 150 字、话题上限 8 条时，段尾一句“终极目标是全职交易”被挤掉了。
"""

from __future__ import annotations

from typing import Any

from ..ports import PromptSpec
from ..writing import FIDELITY, OBSERVE_ONLY, PEOPLE, READABLE, TITLE

MAX_TEXT_CHARS = 12000
MAX_TOPICS = 12

# 模型写中文，存储用代码（话题清单进 mem_segments.understanding）
MODES = {"发生": "happened", "谈到": "mentioned", "打算": "planned", "回忆": "recalled", "转述": "reported"}
SPANS = {"一句": "line", "几句": "few", "大半段": "most"}
WHOSE = ("me", "others", "third", "shared")
DOMAINS = {"健康": "health", "家人": "family", "工作变动": "job", "钱": "money", "住所": "home", "关系": "relationship",
           "法律": "legal", "学业": "study"}
MODE_NAMES = {v: k for k, v in MODES.items()}
SPAN_NAMES = {v: k for k, v in SPANS.items()}
DOMAIN_NAMES = {v: k for k, v in DOMAINS.items()}

SYSTEM = ("""【素材理解与打标】
你是用户人生的旁观者, 你将拿到一个人生活里真实留下的各种素材, 例如对话录音、视频、健康指标... 以下用 {{me}} 代指用户。
你需要理解这些素材, 并形成一份记录, 记录需要形成完整叙事, 包括发生了什么，谁说了什么，当时是什么场面，{{me}}在其中表现如何。
注意记录需要严格忠实于素材, 禁止揣测、编造或推测

<<OBSERVE>>

<<FIDELITY>>

<<PEOPLE>>
- 素材里的"其他人"的，是当前未确定身份的用户身边的人, 你可以根据素材内容来理解其身份, 比如"一位朋友", "一起开会的同事"等代称... 禁止擅自起名或起代号。
- 素材中的重要内容, 比如对话时的金句、文件中的重要原句、视频中重要片段的描述都需要记录下来, 作为记录的锚点。

<<READABLE>>

【话题】
素材中提到的事件或代码需要全部罗列: 
- {{me}}自己的相关事项必须全部罗列, 不论其篇幅大小。例如{{me}}的处境、决定、打算、目标、心情，{{me}}在推进的事...
- 下面 domains 中提到的大事, 就算是顺口一提或篇幅较小, 由于其非常重要也要单独列一条。
- 条数不够的时候，先保证上面两类都在。别人的经历、不在场的人的故事、讨论的内容和细节等，可以合成一条。
- 同一件事的几个方面不要拆成几条。寒暄、口头禅、太过细枝末节的技术细节等和用户经历、人生关联度不高的信息不算话题。

<<TITLE>>

【输出内容】
- title：不超过 30 个字。用于说明最重要的事件，比如"陪父亲去医院复查"、"午饭时和同事的闲聊"...
- scene：一两句话。写when、where、who、what、how...
- summary：不超过 300 个字，在理解素材和内容的基础上的一段完整叙事总结
- topics：这一段中的所有事件，按出现的先后排，最多 12 条。每条包含下面几项:
  - what：不超过 40 个字。用一句话写清楚这是谁的什么事、现在怎么样了
  - mode：从五个词里选一个。“发生”指这一段里正在发生的事，当场做的决定也算。“谈到”指讲起的现状、看法和别人的事。“打算”指计划和想做的事。
    “回忆”指过去发生的事。“转述”指转述别人说的话、听来的事和新闻。
  - whose：这是谁的事，从四个里选一个。me 是{{me}}自己的经历、处境、打算。others 是在场的其他人自己的事。
    third 是不在场的人或者机构的事，比如家人、朋友、公司、名人。shared 是{{me}}和在场的人一起的事，比如共同的项目。
  - span：这件事在这一段里占了多少，填“一句”“几句”或者“大半段”。
  - domains：这件事属于下面哪一类大事就标哪一类，可以标几类。大多数话题不属于任何一类，给空数组。
    健康（生病、受伤、检查结果、治疗）。家人（家人的大事，比如生病、婚育、去世、矛盾）。
    工作变动（入职、离职、被裁、升职、换团队、决定换方向。只是聊工作不算）。钱（大额的收入和支出、投资的亏赚、借贷、存钱的目标）。
    住所（搬家、买房、租房）。关系（恋爱、分手、结婚、和重要的人闹翻或者和好）。法律（纠纷、诉讼、违规）。学业（升学、考试、毕业、退学）。
  - quote：最能代表这件事的一句原话，不超过 30 个字，一个字都不能改。结巴的、有重复字的、看不懂的句子不要选。没有合适的就给空串。
- mood：用一句话写{{me}}在场面里的样子，并且写出你是从哪里看出来的，比如“大多在听，别人问到才回一两句”“说到交易时接连追问”。
  只写看得到的，不要下“心情不好”这样的判断。看不出来就给空串。
- tags：话题标签，最多 5 个。

只输出一个 JSON 对象，不要输出别的文字：
{"title": "…", "scene": "…", "summary": "…",
 "topics": [{"what": "…", "mode": "谈到", "whose": "me", "span": "几句", "domains": [], "quote": ""}],
 "mood": "…", "tags": ["…"]}""".replace("<<OBSERVE>>", OBSERVE_ONLY).replace("<<FIDELITY>>", FIDELITY)
    .replace("<<PEOPLE>>", PEOPLE).replace("<<READABLE>>", READABLE).replace("<<TITLE>>", TITLE))


def _render(p: dict[str, Any]) -> str:
    text = p["text"]
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + "\n……（后文省略）"
    parts = [f"素材类型：{p['material']}", f"时间：{p['time_range']}（用户当地时间）", f"人物表：\n{p['persons']}"]
    if p.get("progress"):
        parts.append(f"这条素材线之前的进展：\n{p['progress']}")
    parts.append(f"这一段素材：\n{text}")
    return "\n\n".join(parts)


def _cut(text: str, limit: int) -> str:
    """截断时不切开人物代号：截断点落在一个 {{…}} 中间时退到它前面。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if cut.rfind("{{") > cut.rfind("}}"):
        cut = cut[:cut.rfind("{{")]
    return cut.rstrip() + "……"


def _s(v: Any) -> str:
    return str(v or "").strip()


def _topics(raw: Any) -> list[dict[str, Any]]:
    """话题清单规整成存储的形状：取值不认识的退回默认（谈到 / me / 几句），领域只留认识的；没有 what 的丢掉。"""
    out = []
    for t in [x for x in raw or [] if isinstance(x, dict)][:MAX_TOPICS]:
        what = _s(t.get("what"))
        if not what:
            continue
        out.append({"what": _cut(what, 60), "mode": MODES.get(_s(t.get("mode")), "mentioned"),
                    "whose": _s(t.get("whose")) if _s(t.get("whose")) in WHOSE else "me",
                    "span": SPANS.get(_s(t.get("span")), "few"),
                    "domains": list(dict.fromkeys(DOMAINS[d] for d in t.get("domains") or [] if d in DOMAINS)),
                    "quote": _cut(_s(t.get("quote")), 40)})
    return out


def _parse(out: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    title, summary = _s(out.get("title")), _s(out.get("summary"))
    if not title or not summary:
        raise ValueError("缺少 title 或 summary")
    tags = [_s(t) for t in (out.get("tags") or []) if _s(t)][:5]
    # 话题清单可以为空（很短的一段，如只有一句“好的”）：不因为它重试，归事件时退回读原文
    return {"title": _cut(title, 40), "summary": _cut(summary, 800), "tags": tags, "scene": _cut(_s(out.get("scene")), 160),
            "topics": _topics(out.get("topics")), "mood": _cut(_s(out.get("mood")), 80)}


def _mock(p: dict[str, Any]) -> dict[str, Any]:
    lines = [ln for ln in p["text"].splitlines() if ln.strip()]
    # 按整行截取：按字符截会切断 {{P1}} 这样的人物代号；每行一个话题（最多 3 个），单测和本地联调能走通归事件
    body = [ln.split("] ", 1)[-1] for ln in lines[:3]]
    return {"title": f"{p['material_short']} {p['clock_range']}", "summary": "\n".join(lines[:2]),
            "tags": [p["material_short"]] if lines else [], "scene": "", "mood": "",
            "topics": [{"what": b[:40], "mode": "发生", "whose": "me", "span": "几句", "domains": [], "quote": ""}
                       for b in body if b]}


# 阶段由各清洗规则包声明（observation.understand.<profile>，见 LlmUnderstander），这里只是没指定时的名字
UNDERSTAND = PromptSpec(name="observation.understand", stage="observation.understand", system=SYSTEM, render=_render,
                        parse=_parse, mock=_mock, temperature=0.3, max_tokens=12000)
