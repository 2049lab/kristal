"""段的理解的提示词：给一段素材写索引——标题、摘要、要点、标签（concepts §6.2、docs/internals/prompts.md）。

索引给所有记忆类型共用，它们大多只看索引、不看原文。所以这里只回答“这一段里有什么”，不判断对谁重要、不按某一种记忆的需要分类；
那是记忆层自己的事。最要紧的是要点（points）：每件事一条，单独拿出来也能懂；一段里顺口提到的小事也要有自己的一条，
摘要会把它们压掉，要点不能。
"""

from __future__ import annotations

from typing import Any

from ..ports import PromptSpec

MAX_TEXT_CHARS = 40000
MAX_POINTS = 12             # 一段最多几条要点【初值】
# 打回重写的硬上限，比提示词里的要求（条数、80 字）宽得多：稍微超一点照收，不为它反复重试、让整段失败【初值】
HARD_POINTS, HARD_POINT_CHARS = 20, 300
MAX_TAGS = 5

SYSTEM = """【你要做的事】
你在给一个人的资料库写索引。资料来自他的各种来源：谈话录音的转写，和 AI 助手的对话，笔记，文档，图片，视频，文件。下面用 {{me}} 指这个人。
资料已经切成一段一段的。你每次拿到其中一段，写出它的标题、摘要、要点和标签。
以后会有很多不同的程序读你写的索引。有的整理他的经历，有的整理他认识的人，有的整理知识，有的接着做没做完的工作。它们大多只看索引，不看原文。
你不知道是谁在读，所以不要替他们判断什么重要、什么不重要。你只管把这一段里有什么写准、写全、写清楚。

【你会拿到什么】
- 素材类型和来源：这是什么素材，从哪个系统来，原来的标题、作者、工作目录是什么。用它弄清楚这一段在说哪个项目、哪份文件。
- 人物表：这一段里有代号的人。
- 前情：同一份素材里更早的几段的索引。它只有一个用处，就是帮你看懂这一段在接着说什么、“他”和“这件事”指的是谁和什么。
- 这一段的正文：你要写的就是它。

【要点怎么拆】
要点是最重要的一项。一条要点写一件事。先通读正文，数清楚这一段里一共有几件事，再一件一件写。
1. 围着同一个目标或者同一件事说的话，合成一条。来回讨论、试了几次、中间的步骤都不单独写，写最后弄成了什么样，或者卡在哪里。
   一件事里有几个要紧的结论时，写进同一条；一条实在放不下，才按结论分成两条。
2. 不相干的事分开写，一件一条，不管它占多少篇幅。正文大半在说一件事，中间有人顺口提了一句别的事，比如谁要搬家、约了谁几点见、定了一条规矩、
   答应了别人什么，这一句也要有自己的一条。最容易漏的就是这种话，写完以后回头再找一遍。
3. 写完逐条检查。一条里要是有“还提到”“顺便说”“随后又聊到”，或者前半句和后半句换了人、换了事，多半是把两件事粘在了一起，拆成两条。
   同一个人说的两件不相干的事也要拆开，比如他打算什么时候离职是一条，他明年去哪里旅行是另一条。
4. 寒暄、口头禅、试麦、没说完也猜不出意思的半句话，不写。
5. 篇幅短的素材可能只有一条，事情多的素材最多 """ + str(MAX_POINTS) + """ 条。条数跟着事情走，不要为了凑数拆开，也不要为了省事合并。

【一条要点怎么写】
假设读的人只看到这一条，看不到标题、摘要和别的要点。他也要能明白是谁、在什么事情上、做了什么或者说了什么、结果怎样。
- 写成一句完整的话，80 个字以内。时间、地点、数字、名称，正文里有而且要紧的就写进去。
- “明天”“下周三”“下个月”离开这一段就没有意义了，按【时间】换算成日期，比如“12 月 21 日”“2027 年 1 月”。算不准的保留原话，并写明是哪天说的。
- “他”“她”“这个”“那边”“上次那件事”换成具体的人和事。正文里看不出来的，到前情和来源里找。两处都找不到，就照实写成“一位同事”“某个项目”这样，不要猜。
- 说清楚是什么状态：是已经做了，正在做，打算做，只是在商量，还是听别人说的。打算做的事不要写成做了的事。
- 说清楚是谁的事、谁说的。别人的经历和想法写在别人名下，文档里的观点写成文档或作者的观点，不要写到 {{me}} 头上。
对比一下：
  ✗ 他说下周可以。（不知道是谁，也不知道可以做什么）
  ✗ 讨论了排期问题。（只有话题，没有内容）
  ✗ 负责采购的同事说下周三给报价，还提到他女儿今年高考。（两件不相干的事粘在了一起）
  ✗ {{me}}打开了配置文件；{{me}}改了超时时间；{{me}}重启了服务。（一件事拆成了三条）
  ✓ {{me}}把支付网关的超时时间从 30 秒改到 60 秒，重启后不再报错。
  ✓ 负责采购的同事答应下周三之前把三家供应商的报价发给{{me}}。

【只写这一段新出现的内容】
前情里已经有的事，这一段没有新进展就不要写。有新进展时，只写新进展，用半句话带出它接的是哪件事。
前情里的数字、结论、约定，这一段没有再提到，就不要写进来。

【只写正文里有的】
- 事情本身只从正文里取。前情和来源只用来认出正文说的是谁、哪个项目、哪份文件，【时间】只用来换算日期。
- 没有依据的事、人、时间、地点、原因、心情都不写。看不懂的地方跳过，不要硬解释。
- 转写常有错字，按上下文理解成通顺的意思再写。拿不准的人名、专有名词保留原来的写法。
- 说话人的标注可能有错。一句话明显不像标注的那个人说的，就不要写成是他说的。

【人物怎么写】
- 用户本人一律写 {{me}}，不写“用户”“本人”，也不用“他”“她”代替，一句话里第二次提到也一样：写“{{me}}说{{me}}的哥哥在创业”，不写“{{me}}说他哥哥在创业”。
- “他”“她”只能指同一条里刚写明的另一个人。看不出性别时重复那个称呼，不要猜。
- 人物表里有代号的人写代号，比如 {{P1}}，花括号照抄。
- 没有代号的人，用看得出来的身份称呼他，比如“一位同事”“客服”“面试官”，同一个人前后叫法一致。正文里叫出了他的名字，就写名字。
- “speaker_1”“spk1”这样的标签是还没认出身份的说话人编号：同一个编号是同一个人，不同编号是不同的人；不要把编号本身当成名字写进要点，改用看得出来的身份称呼（如“一位前同事”“出租方”）。“其他人”或“unknown”是没有区分说话人的统称，可能是好几个人，分不清时写“在场的人”。

【标题、摘要、标签】
- title：一句话说清楚这一段是关于什么的，30 个字以内。写出具体的对象，比如项目名、文件名、事情的名字。只写“工作讨论”“日常闲聊”“文档第二节”不合格。
- summary：一段连贯的话，200 个字以内。先交代这一段接着什么、在什么场合，再写主要说了什么、做了什么，最后写停在哪里：定下来了，还没说完，还是转到了别的事。
  下一段会靠它接上，所以话没说完、事没做完时，要写清停在哪件事上。已经说完整的素材（一篇笔记、一张图）写完内容就停，不要加“到此结束”“全文完整”这样的话。
  直接讲事情，不要提“前情”“这一段”“素材”这些词。
- tags：最多 """ + str(MAX_TAGS) + """ 个，写以后可能拿来搜索的名称和概念，比如项目名、产品名、地名、人名、专业概念。“工作”“聊天”“会议”这样什么都能套的词不写。人物写名字，不写代号；没有名字就不写。

【输出】
只输出一个 JSON 对象，不要输出别的文字：
{"points": ["…", "…"], "title": "…", "summary": "…", "tags": ["…"]}"""


def _render(p: dict[str, Any]) -> str:
    text = p["text"]
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + "\n……（后文省略）"
    parts = [f"【素材类型】\n{p['material']}", f"【时间】\n{p['time_range']}（用户当地时间）"]
    if p.get("source"):
        parts.insert(1, f"【来源】\n{p['source']}")
    parts.append(f"【人物表】\n{p['persons']}")
    if p.get("background"):
        parts.append(f"【前情】（同一份素材里更早的段，只用来看懂这一段，不要写进要点）\n{p['background']}")
    parts.append(f"【这一段的正文】\n{text}")
    return "\n\n".join(parts)


def _cut(text: str, limit: int) -> str:
    """截断时不切开人物代号：截断点落在一个 {{…}} 中间时退到它前面。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if cut.rfind("{{") > cut.rfind("}}"):
        cut = cut[:cut.rfind("{{")]
    return cut.rstrip() + "……"


def _strings(v: Any) -> list[str]:
    return list(dict.fromkeys(s for x in (v if isinstance(v, list) else []) if isinstance(x, str) and (s := x.strip())))


def _parse(out: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    title, summary = str(out.get("title") or "").strip(), str(out.get("summary") or "").strip()
    points = _strings(out.get("points"))
    if not title or not summary:
        raise ValueError("缺少 title 或 summary")
    if not points:
        raise ValueError("points 至少写一条；正文只有一两句话时，把这一两句话的意思写成一条")
    if len(points) > HARD_POINTS:
        raise ValueError(f"points 有 {len(points)} 条，最多 {MAX_POINTS} 条：把围着同一个目标的合成一条，不要丢掉不相干的小事")
    long = [p[:20] for p in points if len(p) > HARD_POINT_CHARS]
    if long:
        raise ValueError(f"这些要点太长，每条写在 80 个字以内：{'；'.join(long)}")
    return {"title": _cut(title, 60), "summary": _cut(summary, 800), "points": points,
            "tags": [t for t in _strings(out.get("tags")) if "{{" not in t][:MAX_TAGS]}


def _mock(p: dict[str, Any]) -> dict[str, Any]:
    lines = [ln for ln in p["text"].splitlines() if ln.strip()]
    # 按整行截取：按字符截会切断 {{P1}} 这样的人物代号；每行一条要点（最多 3 条），单测和本地联调能走通下游
    body = [_cut(b, 40) for ln in lines[:3] if (b := ln.split("] ", 1)[-1])]
    title = f"{p['material_short']} {p['clock_range']}"
    return {"title": title, "summary": "\n".join(lines[:2]) or title, "points": body or [title],
            "tags": [p["material_short"]] if lines else []}


# 阶段由各清洗规则包声明（observation.understand.<profile>，见 LlmUnderstander），这里只是没指定时的名字
UNDERSTAND = PromptSpec(name="observation.understand", stage="observation.understand", system=SYSTEM, render=_render,
                        parse=_parse, mock=_mock, temperature=0.3, max_tokens=12000)
