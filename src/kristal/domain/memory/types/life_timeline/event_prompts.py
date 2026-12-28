"""人生事件的提示词（internals/life-events.md）：归事件、事件梗概。

模型看到、写出的都是中文取值（推进、工作与事业、酝酿……），解析时换成存储的代码（models.py 的枚举）。
实验（§13）的四轮迭代收出来的规则都写在这里：事件不是处境；同一个目标的不同说法是同一件事；
卷进别人的事时卷进去的部分是用户的事件；一段对一个事件写一条记录，不罗列。
"""

from __future__ import annotations

from typing import Any

from ....models import EntryMode, EventCategory, EventLinkKind, EventNature, EventOutcome, EventStatus, LooseReason
from ....ports import PromptSpec
from ....writing_check import edit_spec
from ....writing import FIDELITY, OBSERVER_BRIEF, PEOPLE, PROPORTION, READABLE, TASTE

NATURES = {"推进": EventNature.PURSUIT, "遭遇": EventNature.HAPPENING, "习惯": EventNature.ROUTINE}
CATEGORIES = {"工作与事业": EventCategory.WORK, "学习与成长": EventCategory.GROWTH, "健康与身体": EventCategory.HEALTH,
              "家庭": EventCategory.FAMILY, "关系": EventCategory.RELATIONSHIP, "生活事务": EventCategory.AFFAIRS,
              "休闲与兴趣": EventCategory.LEISURE, "内心": EventCategory.INNER, "其他": EventCategory.OTHER}
STATUSES = {"酝酿": EventStatus.BREWING, "进行中": EventStatus.ACTIVE, "搁置": EventStatus.PAUSED,
            "结束": EventStatus.ENDED, "沉寂": EventStatus.DORMANT}
OUTCOMES = {"达成": EventOutcome.ACHIEVED, "放弃": EventOutcome.ABANDONED, "落空": EventOutcome.FAILED,
            "平息": EventOutcome.SUBSIDED, "自然结束": EventOutcome.LAPSED}
LINKS = {"causes": EventLinkKind.CAUSES, "enables": EventLinkKind.ENABLES, "continues": EventLinkKind.CONTINUES,
         "conflicts": EventLinkKind.CONFLICTS, "part_of": EventLinkKind.PART_OF}
LINK_NAMES = {EventLinkKind.CAUSES: "导致", EventLinkKind.ENABLES: "促成", EventLinkKind.CONTINUES: "延续",
              EventLinkKind.CONFLICTS: "牵制", EventLinkKind.PART_OF: "属于"}
MODES = {"发生": "happened", "谈到": "mentioned", "打算": "planned", "回忆": "recalled", "转述": "reported"}
MODE_NAMES = {v: k for k, v in MODES.items()}
SPANS = {"一句": "line", "几句": "few", "大半段": "most"}
WHOSE = ("me", "others", "third", "shared")
NONE_REASONS = {"日常": LooseReason.DAILY, "看法": LooseReason.OPINION, "读到听说": LooseReason.HEARD,
                "他人之事": LooseReason.OTHERS, "零星": LooseReason.VAGUE}
NATURE_NAMES = {v: k for k, v in NATURES.items()}
CATEGORY_NAMES = {v: k for k, v in CATEGORIES.items()}
STATUS_NAMES = {v: k for k, v in STATUSES.items()}
OUTCOME_NAMES = {v: k for k, v in OUTCOMES.items()}


def _s(v: Any) -> str:
    return str(v or "").strip()


def _dicts(v: Any) -> list[dict[str, Any]]:
    return [x for x in v or [] if isinstance(x, dict)]


def _f(v: Any, default: float = 0.3) -> float:
    try:
        return min(1.0, max(0.0, float(v)))
    except (TypeError, ValueError):
        return default


# ================================================================ 标题（归事件、整理共用）

TITLE_RULE = """【事件的标题起名规范】
1. 标题用一句话概括事件，不超过 12 个字。不说细节 抓大放小，{{me}}实际在做什么、在经历什么，标题就叫什么。
2. 标题说的要是一件具体的事，不能是一个方向或者一个领域。例如“开一家面包店”“给父亲找康复医院”“找新工作”... 而“创业”“健康”“家庭”不算具体的事件。
3. 事件细节不要写进标题，注意区分标题和正文的区别
"""


# ================================================================ 归事件

ASSIGN_SYSTEM = """你在帮用户整理他的人生事件线。下面用 {{me}} 代指用户。
你会不断收到{{me}}生活里的片段，每个片段里的话题都已经列好了，一个话题就是片段里的一件事。你要判断每个话题属于{{me}}人生里的哪一件事，没有合适的就新建一件事，
然后记下这件事在这个片段里有什么进展。
这条事件线以后要用来构建{{me}}的人生叙事和经历，也用来帮助我深度认识{{me}}这个人。它应该像{{me}}在经历了一些事情后自我回顾时会在意、罗列的事件。
事件线只记{{me}}自己的人生或{{me}}参与进去的那一部分。

请按下面的顺序，逐个话题的思考并书写。

【第一步，判断这个话题算不算一个人生事件或一个人生事件的一部分】
“一个人生事件”指的是{{me}}自己会当成一个独立重要事件来讲的东西。它有起因，有进展，已经有或将来会有结果，一般会持续一段时间。一天之内就结束的大事也算。事件分三种。
- 推进。{{me}}想做成、正在做的事，有一个目标。比如找工作、做一个产品、装修、备考、把一个人拉进团队、攒一笔钱。
- 遭遇。落到{{me}}或者{{me}}亲近的人身上的事，不是{{me}}自己选的。比如家人生病、公司裁员、被追尾。
- 习惯。{{me}}反复在做的一类事。比如每天跑步、每周和父母视频。

下面两条满足一条，才能算一个人生事件。
1. {{me}}在意它。话题在片段里占了较大篇幅，是{{me}}花了很大经历谈的切身的事。或者{{me}}明确下了决心、定了目标。
2. 事情本身分量很重，这种事件忽略篇幅要求。比如{{me}}或者家人的人生大事，例如亲友去世，{{me}}的工作变动（入职、离职、被裁、升职、换团队），
   亲密关系的开始和结束，搬家，买房，大额的钱和存钱投资的目标，法律纠纷，学业上的大事，搬到另一个城市...

下面这些不能算做事件。to 写 none，reason 从五个里选一个填入。
- 日常小事。一次性的普通吃喝、通勤、闲聊、寒暄、顺手办的小事，还有一次性的小打算，比如想把某个故事讲给谁听、想去查一个数据、想报销一笔小钱。
  有些约定和邀请牵涉到别人的去留，结果还没定，比如拉人入伙、给人介绍工作、借钱、约好要谈的合作。这些只能算小事，但是不能拿作为人生事件(分量不够)。
- 看法或偏见。{{me}}对某个话题的看法、价值观、做事的方法，和{{me}}正在推进的事没有关系。
  如果{{me}}是在给某个事件拿主意，比如说“这个产品先做采集”，那它是那个事件的进展。
- 读到或听说。{{me}}读到、看到、听说的东西，还有对行业、新闻、名人、别的公司、别人产品的议论。后来变成{{me}}自己要做的事、或和{{me}}可能产生关联关系的除外。
- 他人之事。在场的人或者不在场的人自己的经历和打算，{{me}}只是在听，或者评论几句，他人的生活或事件不能变成用户的人生事件。
- 零星的闲言碎语。只有几个字或信息量过少，无法分辨出是什么事件。
另外有两条界线要分清。
- 处境不算事件。{{me}}长期的身份和处境是事情发生的背景，比如在某家公司工作、在某个团队、住在某个城市、一段婚姻。
  事件是这个背景里一件具体的、正在推进或者正在发生的事。
- {{me}}参与了别人的事，参与的那一部分算{{me}}的事件。比如朋友在找工作，{{me}}答应把朋友内推到自己公司。
  “内推朋友”是{{me}}的事件，朋友找工作这件事本身属于他人之事。

【第二步，判断归属于哪个人生事件】
先在候选事件里找，找不到再新建, 事件的建立原则是足够重要并且mece。
- 一个事件的步骤、进展、方面、以及一次次的会议和讨论，都应该是对应事件的进展，不能建成新事件。例如“改简历”“面试某家公司”是“找工作”的进展。
  一个产品的设计讨论、周会、接口评审、上线，是“做这个产品”的进展。
- 目标相同、说法不同的，也是同一个事件。例如团队的方向、正在做的产品、产品里的某个模块、给产品做的营销，只要推进的是同一个事件或项目，就归到一起。
- 候选里有应该归属的事件，哪怕是说法 叫法不一样 也应该归属进去。当几个话题讲的是同一个新事件时，也只建一个新事件。
- 新建的时候，在 why_new 里用一句话说明它为什么不是候选里的任何一个。不要建子事件。
- 属于人生大事的，哪怕只出现一句也要新建或者归入，不能标成 none。
- routes 里每个话题都要写去向，一个都不能少。每个话题先写 whose 和 span，想清楚这是谁的事，再写去向：
  - whose：这是谁的事。看话题里是谁在做、谁在打算、落在谁身上。me 是{{me}}自己的经历、处境、打算和看法，还有落到{{me}}的家人、伴侣身上的大事，比如妈妈要做手术；shared 是{{me}}也动手或者拿了主意的事，比如共同的项目；
    others 是在场的其他人自己的事；third 是不在场的其他人、机构的事，还有文章、文件里讲的东西。
    同事之间在商量、在做一件事，话题里没有{{me}}做什么，就是 others，和{{me}}同一个团队也一样。
    whose 是 others 或 third 的话题不能新建事件；它要是{{me}}某个已有事件的进展，可以归进去。
  - span：它在这个片段里占多大篇幅。片段的标题和概括主要在讲它，写“大半段”；概括里提到了它，写“几句”；概括里没提，只在话题里出现，写“一句”。

<<TITLE_RULE>>

【改名】
随着不断接收新素材，事件的丰富度会不断饱满，因此已有事件的标题不合适的时候可以进行修改。
新素材说明它和另一件事其实是同一件事的也要进行修改。
改的时候写进 renames，给出新标题和理由。标题本来合适的就不要动，不要只为了换个说法去改, 改也要遵循事件标题的命名规范(清晰、根据事件主干来一句话描述清楚事件)

【第三步，写记录】
一个片段对一个事件只写一条记录。同一个片段里有几个话题归到了同一个事件上时，就合成一条。
- fact：一两句话，不超过 80 个字，写这件事在这个片段里有什么进展。只写要紧的一两点，比如定了什么、做到了哪里、卡在哪里。
  不要罗列，不要重复事件的标题。发生了的和只是谈到的要分开写，谈到的写成“{{me}}说起打算……”。人物用代号。
- mode：这条记录主要属于哪一种，从发生、谈到、打算、回忆、转述里选。
- weight：0 到 1 之间的数，表示这一次对这件事有多要紧。有转折、有决定、有新进展的给高分，只是顺带提到的给低分。
- milestone：这一次是不是这件事的转折点。开始、做出决定、出了重要结果、结束，都算转折点。

【第四步，状态和关系】
推进类的事从酝酿开始，酝酿的意思是还在考虑要不要做。然后是进行中，进行中和搁置之间可以来回变，最后是结束。
遭遇类的事从进行中到结束。习惯类的事在进行中和搁置之间变化。
新事件要给一个初始状态。已有事件的状态，素材里有明确的证据才能改，比如“offer 签了”“决定不做了”“出院了”，并且要写出是哪个话题证明的。
状态改成结束的时候要写结局，从达成、放弃、落空、平息、自然结束里选。

事件之间的关系判定要在素材证据充足时才进行判定, 宁可不连，也不要连错。如果两个事件只是主题接近、时间相近，这不算有关系。事件关系有四种。
- causes，导致。前因后果, 因为有了前一个事件，才有了后一个事件。心理上的动机也算。
- enables，促成。前一个事件给后一个事件创造了条件，但它不是后一个事件的绝对主因。
- continues，延续。后一个事件是前一个事件的下一个阶段。
- conflicts，冲突。两个事件在争抢{{me}}的时间和精力和注意力，或者两个事件之间存在冲突关系。
reason 写一句理由，evidence 写作为证据的话题。关系两头的事件可以是候选事件，也可以是这一批新建的事件。
两个事件之间可以同时有多种关系。同一种关系已经有了就不用再写 而是丰富原关系内容即可。
候选事件里已有的关系用Rx表示, 例如R1、R2。如果通过这一批素材，你发现事件关系应该产生变化，就将变化写进 link_updates，同时也要写出作为证据的话题。事件关系有三种改法。
- end，失效。关系以前成立，现在不成立了。注意失效不等于删除，以前写的叙事还会用到它。
- reopen，恢复。失效了的关系又成立了。
- change，修改事件关系类型。原来的事件关系类型判断得不准时进行修改。kind 里写新的事件关系类型。

【类别】
每件事选一个主要的类别。
- 工作与事业（工作、项目、产品、求职、创业、学业）
- 学习与成长（学技能、读书、练表达、改变自己的习惯和看法）
- 健康与身体（自己的病、运动、作息、体重）
- 家庭（父母、子女、伴侣的家事，家人的健康）
- 关系（恋爱、友情，以及拉人入伙这种和某个人的关系有变化的事）
- 生活事务（搬家、买房、证件、大额开销、理财、存钱和投资的目标）
- 休闲与兴趣（旅行、爱好、娱乐）
- 内心（一段持续的情绪、困惑、信念上的变化）
- 其他

只输出一个 JSON 对象：
{"routes": [{"topic": "c1.t1", "whose": "me", "span": "几句", "to": "E1 或 N1 或 none", "reason": "to 为 none 时必填"}],
 "new": [{"id": "N1", "title": "…", "nature": "推进", "category": "工作与事业", "status": "进行中", "why_new": "…"}],
 "entries": [{"segment": "c1", "event": "E1 或 N1", "fact": "…", "mode": "发生", "weight": 0.6, "milestone": false}],
 "status": [{"event": "E1", "to": "结束", "outcome": "达成", "evidence": "c1.t2"}],
 "links": [{"from": "E1", "to": "N1", "kind": "causes", "reason": "…", "evidence": "c1.t3"}],
 "link_updates": [{"link": "R1", "op": "end", "kind": "", "reason": "…", "evidence": "c2.t1"}],
 "renames": [{"event": "E1", "title": "…", "reason": "…"}]}"""
DEEDS_RULE = """

【洞察是看{{me}}做了什么，不只看{{me}}说了什么】
人类可能会心口不一，即说的话和心里想的不一定一样。一件事算不算事件、到了哪一步，要看{{me}}实际做了什么、付出了什么。
- {{me}}嘴上说“不弄了”，实际上还在花时间做，这不算放弃。状态记成进行中，并在记录里写明进度。
- {{me}}说要做，但一直没动手，状态是酝酿，不是进行中。
- 同一件事、同一种担心，{{me}}换着说法提了好几次，就算每次只有一句，也比一次长谈更能说明它重要。
- 寒暄、客套、说给别人听的场面话，不算事件。

【提到用户本人的写法】
标题、记录、理由、梗概里，每次提到用户本人都写 {{me}}，不要用“他”。"""

ASSIGN_SYSTEM = ASSIGN_SYSTEM.replace("<<TITLE_RULE>>", TITLE_RULE + DEEDS_RULE)


def _render_assign(p: dict[str, Any]) -> str:
    cands = []
    for e in p["candidates"]:
        lines = [f"[{e['ref']}] {e['title']}（{NATURE_NAMES[e['nature']]} · {CATEGORY_NAMES[e['category']]} · "
                 f"{STATUS_NAMES[e['status']]} · {e['first_day']} 起，最近 {e['last_day']}）"]
        if e.get("summary"):
            lines.append(f"  梗概：{e['summary']}")
        lines += [f"  · {x['day']} {x['fact']}" for x in e.get("recent", [])]
        lines += [f"  关系：{x}" for x in e.get("links", [])]
        cands.append("\n".join(lines))
    segs = []
    for s in p["segments"]:
        body: list[str] = []
        if s.get("thread_context"):
            body.append(f"【素材线 {s['line']} 前序背景（仅用于看懂上下文指代，不要归入本次话题）】\n{s['thread_context']}")
        body += [f"[{s['ref']} · {s['line']}] {s['day']} {s['time']} · {s['material']}", f"标题：{s['title']}"]
        if s.get("source"):
            body.append(f"来源：{s['source']}")
        if s.get("directive"):
            body.append(f"关注指引：{s['directive']}")
        body += [f"概括：{s['summary']}", "话题：", *(f"  {t['ref']} {t['what']}" for t in s["topics"])]
        if s.get("text"):
            body.append(f"原文（这一段还没有话题清单，按原文理解）：\n{s['text']}")
        segs.append("\n".join(body))
    return (f"人物表：\n{p['persons']}\n\n候选事件（已有的，按最近活跃排）：\n" + ("\n\n".join(cands) or "（还没有事件）")
            + "\n\n这一批新闭合的片段（按素材线分组依次排列）：\n\n" + "\n\n".join(segs))


def _parse_assign(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """解析时的硬校验（不合格带着原因重试）：每个话题都有去向；有话题归入的（段, 事件）都有记录；证据话题真实存在；两端事件存在。"""
    topics = {t["ref"]: t["what"] for s in p["segments"] for t in s["topics"]}
    fallback_segs = {s["ref"] for s in p["segments"] if s.get("text")}
    segs = {s["ref"] for s in p["segments"]}
    cand = {e["ref"] for e in p["candidates"]}
    new = []
    for n in _dicts(out.get("new")):
        if _s(n.get("id")) and _s(n.get("title")) and _s(n.get("id")) not in cand:
            new.append({"id": _s(n["id"]), "title": _s(n["title"])[:40],
                        "nature": NATURES.get(_s(n.get("nature")), EventNature.PURSUIT),
                        "category": CATEGORIES.get(_s(n.get("category")), EventCategory.OTHER),
                        "status": EventStatus.BREWING if _s(n.get("status")) == "酝酿" else EventStatus.ACTIVE,
                        "why_new": _s(n.get("why_new"))[:200]})
    ids = cand | {n["id"] for n in new}
    routes, seen = [], set()
    for a in _dicts(out.get("routes")):
        t, to = _s(a.get("topic")), _s(a.get("to"))
        if t not in topics or t in seen:
            continue
        seen.add(t)
        whose = _s(a.get("whose"))
        if whose == "shared" and t.split(".")[0] not in fallback_segs and "{{me}}" not in topics[t]:
            # 有正式要点时，本人参与的事必写 {{me}}；话题里完全没有 {{me}} 就不是一起的事
            whose = "others"
        routes.append({"topic": t, "whose": whose if whose in WHOSE else "me", "span": SPANS.get(_s(a.get("span")), "few"),
                       **({"to": to} if to in ids else
                          {"to": "none", "reason": NONE_REASONS.get(_s(a.get("reason")), LooseReason.VAGUE)})})
    missing = sorted(set(topics) - seen)
    if missing:
        raise ValueError(f"这些话题没有给出去向：{'、'.join(missing[:10])}")
    mine = {r["to"] for r in routes if r["whose"] in ("me", "shared")}
    for r in routes:   # 全是别人的事，不能给{{me}}新建事件
        if r["to"] != "none" and r["to"] not in cand | mine:
            r.update(to="none", reason=LooseReason.OTHERS)
    routed = {(r["topic"].split(".")[0], r["to"]) for r in routes if r["to"] != "none"}
    entries, have = [], set()
    for x in _dicts(out.get("entries")):
        sk = (_s(x.get("segment")), _s(x.get("event")))
        if sk[0] in segs and sk[1] in ids and sk not in have and _s(x.get("fact")):
            have.add(sk)
            entries.append({"segment": sk[0], "event": sk[1], "fact": _s(x["fact"])[:160],
                            "mode": MODES.get(_s(x.get("mode")), EntryMode.MENTIONED.value),
                            "weight": _f(x.get("weight")), "milestone": bool(x.get("milestone"))})
    lack = sorted(routed - have)
    if lack:
        raise ValueError(f"这些（片段, 事件）有话题归入、却没有记录：{lack[:6]}")
    entries = [e for e in entries if (e["segment"], e["event"]) in routed or not topics]
    used = {e["event"] for e in entries}
    new = [n for n in new if n["id"] in used]
    ids = cand | {n["id"] for n in new}
    status = [{"event": _s(x.get("event")), "to": STATUSES[_s(x.get("to"))],
               "outcome": OUTCOMES.get(_s(x.get("outcome"))), "evidence": _s(x.get("evidence"))}
              for x in _dicts(out.get("status"))
              if _s(x.get("event")) in ids and _s(x.get("to")) in STATUSES and _s(x.get("evidence")) in topics]
    links = [{"from": _s(x.get("from")), "to": _s(x.get("to")), "kind": LINKS[_s(x.get("kind"))],
              "reason": _s(x.get("reason"))[:200], "evidence": _s(x.get("evidence"))}
             for x in _dicts(out.get("links"))
             if _s(x.get("from")) in ids and _s(x.get("to")) in ids and _s(x.get("from")) != _s(x.get("to"))
             and _s(x.get("kind")) in LINKS and _s(x.get("kind")) != "part_of" and _s(x.get("evidence")) in topics]
    link_refs = set(p.get("links") or [])
    link_updates, seen_links = [], set()
    for x in _dicts(out.get("link_updates")):
        ref, op, kind = _s(x.get("link")), _s(x.get("op")), _s(x.get("kind"))
        if ref not in link_refs or ref in seen_links or op not in ("end", "reopen", "change") \
                or _s(x.get("evidence")) not in topics or (op == "change" and kind not in LINKS):
            continue
        seen_links.add(ref)
        link_updates.append({"link": ref, "op": op, "kind": LINKS.get(kind), "reason": _s(x.get("reason"))[:200],
                             "evidence": _s(x.get("evidence"))})
    renames = {}
    for x in _dicts(out.get("renames")):
        ref, title = _s(x.get("event")), _s(x.get("title"))[:40]
        if ref in cand and title:
            renames[ref] = {"event": ref, "title": title, "reason": _s(x.get("reason"))[:200]}
    return {"routes": routes, "new": new, "entries": entries, "status": status, "links": links,
            "link_updates": link_updates, "renames": list(renames.values())}


def _mock_assign(p: dict[str, Any]) -> dict[str, Any]:
    """确定性：话题全部归到第一个候选事件；没有候选时这一批建一个新事件。单测、本地联调走通整条链路用。"""
    target = p["candidates"][0]["ref"] if p["candidates"] else "N1"
    new = [] if p["candidates"] else [{"id": "N1", "title": p["segments"][0]["title"][:16] or "一件事", "nature": "推进",
                                       "category": "工作与事业", "status": "进行中", "why_new": "还没有事件"}]
    routes = [{"topic": t["ref"], "to": target, "whose": "me", "span": "几句"} for s in p["segments"] for t in s["topics"]]
    entries = [{"segment": s["ref"], "event": target, "fact": s["title"], "mode": "发生", "weight": 0.5,
                "milestone": False} for s in p["segments"] if s["topics"]]
    return {"routes": routes, "new": new if entries else [], "entries": entries, "status": [], "links": [],
            "link_updates": [], "renames": []}


ASSIGN = PromptSpec(name="life_timeline.assign", stage="life_timeline.assign", system=ASSIGN_SYSTEM,
                    render=_render_assign, parse=_parse_assign, mock=_mock_assign, temperature=0.3, max_tokens=16000)


# ================================================================ 事件梗概（event:<id>）

EVENT_SYSTEM = """【你要做的事】
你需要给{{me}}的人生中的重要事件写一张人生事件卡片。围绕用户采集得到的有关这个事件的材料，已经按时间排好并提供给你了。每条记录上标着它出自哪个片段，片段带着标题和概括。
另外还有关键片段的原文，这个事件和别的事件的关系，以及{{me}}的人生快照, 人生快照是{{me}}的用户完整画像。
""" + OBSERVER_BRIEF + """

【summary 怎么写】
summary 是一段可读性很强，语意连贯自然，叙事节奏舒服的总结，要自然包含以下内容。
- 这是一个什么事件: {{me}}在事件中在做什么或者遇到了什么，是为了什么。
- 这个事件的起因和动机: 事件的发生契机和动机。
- 事件中间经过了什么: 以时间和事件进展为依据分阶段写什么时期 什么阶段，用户做了什么 经历了什么。
- 事件现在发展到了哪一步: 写事件的当前最新进展, 如果事情结束了就写事件结局。没解决的问题和接下来的打算照实写，不要替它编一个结尾。
  不要写“还在推进中”这种没有内容的话。
- {{me}}对于事件的重视程度: {{me}}在这件事上花了多少心思，或者它和别的事有什么关系, 它如何影响用户以及他的人生, 它对用户的意义是什么。
按照素材的数量多少，篇幅控制在150 到 400 个字。
写作风格: 禁止写成流水账，禁止转述对话，禁止罗列话题，禁止提到素材本身, 叙事风格要自然 通顺 连贯。只在当时有用的细节不写，见【抓大放小原则】第 4 条。
要写的是对理解事件有帮助的细节，比如目标、做法、决定、结果和卡住的地方等...
✗ {{me}}在推进一个装修项目，主要涉及水电和橱柜。11 月 19 日那天，{{me}}先是和师傅说接下来要看水管，过了不到一小时，
  又有人提出可以换个牌子。目前这件事还在推进中，具体的结果还没说。
✓ {{me}}在装修 9 月买下的那套两居室，打算年底前搬进去。水电改造上周已经验收，这周主要在忙定橱柜的事情。
  11 月 19 日{{me}}和装修师傅去建材市场看了两家，但是两家的报价都超了预算，师傅建议换一家本地的小厂。
  现在橱柜还没定下来，年底能不能搬进去要看这步是否顺利。

【其余字段】
- impact：0 到 1 之间的数，表示这件事本身对{{me}}的人生有多大分量，分量多少与被提到或描述的篇幅大小不强先关, 一些篇幅小但是重要的事情也非常重要。
  健康大事、亲友去世、工作变动、亲密关系的开始和结束、搬家买房、大额的钱和存钱投资的目标、法律纠纷、学业大事、搬到另一个城市，给 0.7 以上。一般的工作项目、学习、进展，给 0.3 到 0.6。零星小事给 0.3 以下。
  在 impact_why 字段中写一句理由。
- milestones：人生事件的转折点，从记录里选，比如事件的开始、抉择/转折时刻、重要里程碑、结束。每个点写 ref 和一句话，最多 5 个，没有就给空数组。
- themes：这件事关系到的人生母题，最多 3 个，比如"被需要" "证明自己" "自由和安稳"。不要写成话题标签。
- cast：这件事里除了{{me}}以外重要的人，写代号，没有就给空数组。

""" + "\n\n".join([PROPORTION, FIDELITY, PEOPLE, READABLE, TASTE]) + """

只输出一个 JSON 对象：
{"summary": "…", "impact": 0.5, "impact_why": "…", "milestones": [{"ref": "x1", "text": "…"}],
 "themes": ["…"], "cast": []}"""


def _render_event(p: dict[str, Any]) -> str:
    e = p["event"]
    entries = "\n".join(f"[{x['ref']}] {x['day']} {x['time']} [{MODE_NAMES.get(x['mode'], '谈到')}"
                        f"{' · 转折' if x['milestone'] else ''} · {x['weight']}]"
                        f"{' 出自 ' + x['seg'] if x.get('seg') else ''} {x['fact']}" for x in p["entries"])
    links = "\n".join(f"- {x}" for x in p["links"]) or "—"
    head = (f"事件：{e['title']}（{NATURE_NAMES[e['nature']]} · {CATEGORY_NAMES[e['category']]} · {STATUS_NAMES[e['status']]}"
            + (f" · {OUTCOME_NAMES[e['outcome']]}" if e.get("outcome") else "") + "）")
    out = f"人物表：\n{p['persons']}\n\n"
    if p.get("profile"):
        out += "{{me}}的人生快照（认识他用，不是这件事的素材，不要复述）：\n" + "\n".join(
            f"- {k}：{v}" for k, v in p["profile"].items()) + "\n\n"
    out += (f"{head}\n涉及 {e['days']} 天：{e['first_day']} 到 {e['last_day']}\n\n"
            f"关系：\n{links}\n\n记录（按时间）：\n{entries}")
    if p.get("segments"):
        out += "\n\n记录出自的片段：\n" + "\n".join(
            f"[{x['ref']}] {x['day']} {x['time']} {x['title']}：{x['summary']}" for x in p["segments"])
    if p.get("raw"):
        out += "\n\n关键片段的原文（用来交代背景、弄清人和专有名词，不要逐句转述）：\n\n" + "\n\n".join(
            f"[{x['ref']}] {x['day']} {x['time']}\n{x['text']}" for x in p["raw"])
    return out


def _parse_event(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    refs = {x["ref"] for x in p["entries"]}
    if not _s(out.get("summary")):
        raise ValueError("缺少 summary")
    return {"summary": _s(out["summary"]), "impact": _f(out.get("impact")),
            "impact_why": _s(out.get("impact_why"))[:200],
            "milestones": [{"ref": _s(m.get("ref")), "text": _s(m.get("text"))[:120]} for m in _dicts(out.get("milestones"))
                           if _s(m.get("ref")) in refs][:5],
            "themes": [_s(x) for x in out.get("themes") or [] if _s(x)][:3],
            "cast": [_s(x) for x in out.get("cast") or [] if _s(x)][:8]}


def _mock_event(p: dict[str, Any]) -> dict[str, Any]:
    xs = p["entries"]
    return {"summary": "；".join(x["fact"] for x in xs[:5]) or p["event"]["title"],
            "impact": 0.4, "impact_why": "mock", "milestones": [{"ref": xs[0]["ref"], "text": xs[0]["fact"]}] if xs else [],
            "themes": [], "cast": []}


EVENT = PromptSpec(name="life_timeline.event", stage="life_timeline.event", system=EVENT_SYSTEM, render=_render_event,
                   parse=_parse_event, mock=_mock_event, temperature=0.4, max_tokens=8000)



# ================================================================ 事件叙事（story:<id>）

def _story_system() -> str:
    from .prompts import _CRAFT
    return "\n\n".join([OBSERVER_BRIEF, """【事件叙事是什么】
你需要写{{me}}人生里的一个人生事件。
事件叙事是以用户的人生重要事件为中心的事件描述，通常需要把一段时间跨度内的相同事件的散落细节进行整理、糅合和书写。
人生事件的书写规范是写将用户的人生事件描述的通顺、自然、连贯、背景和前因后果交代清楚、事件的转折 变动 起因和结果也需要说清。并包含以下内容
- 开篇点题: 交代事件的背景、主旨。
- 事件的起因: 说明事件的前因, 包括{{me}}当时处在什么境地, 事件如何发生的。如果关系里写了它是由另一件事引起的，也要进行说明。
- 按照事件脉络进行绘声绘色的叙述: 从起因开始, 把转折、变化、写出当时的场面、谁说了什么、{{me}}的反馈和心理活动... 人物和事件的耦合 一种经历和被经历的过程描述清楚。
- 事件的结局: 事件如何收场，如何影响{{me}}，{{me}}又如何造成了事件的结束。
场景里只写素材里有的东西。素材里看不出是见面谈的还是电话里谈的、是在哪里谈的，可以简单推测并书写。
一般写 300 到 800 个字，持续很久、转折很多的事可以写到 1500 个字。""",
                        PROPORTION, _CRAFT, FIDELITY, PEOPLE, READABLE, TASTE, """只输出一个 JSON 对象：
{"logline": "一句完整的话，不超过 40 字，说这件事是什么、现在怎样", "narrative": "…"}"""])


def _render_story(p: dict[str, Any]) -> str:
    raw = "\n\n".join(f"[{s['ref']}] {s['day']} {s['time']} {s['title']}\n{s['text']}" for s in p["raw"])
    return (f"{_render_event({**p, 'raw': []})}\n\n事件卡片：\n梗概：{p['card']['summary']}\n转折点："
            + ("；".join(m["text"] for m in p["card"].get("milestones", [])) or "—")
            + f"\n\n关键片段的原文（只用来取细节和原话）：\n\n{raw}")


def _parse_story(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    if not _s(out.get("narrative")):
        raise ValueError("缺少 narrative")
    return {"logline": _s(out.get("logline"))[:80], "narrative": _s(out["narrative"])}


def _mock_story(p: dict[str, Any]) -> dict[str, Any]:
    return {"logline": p["event"]["title"], "narrative": "{{me}}经历了这件事：" + "；".join(x["fact"] for x in p["entries"])}


STORY = PromptSpec(name="life_timeline.story", stage="life_timeline.story", system=_story_system(), render=_render_story,
                   parse=_parse_story, mock=_mock_story, temperature=0.7, max_tokens=24000)


# ================================================================ 整理（life_timeline.tidy）

TIDY_SYSTEM = """你是负责整理用户人生事件的编辑，接下来需要做一次定期整理。
下面给你的是用户本人的人生事件，用户本人写成 {{me}}。每个事件都带着摘要和细节。另外还有一些没有成为事件的零星话题作为候补。
你需要通览全部事件，并进行以下操作:

1. merges，事件合并: 本来应该同属于一个事件，却分裂成立了多个事件时，将这些子事件合成一个。
   keep 写保留哪一个事件，优先保留记录多、更准确的那一个事件。drop 写被合并掉的事件。title 写合并以后的事件标题，起名规范按照按【事件的标题起名规范】来起。
   有自己单独的目标和结果的事件禁止合并。
2. demotes，事件降级: 将本不该被升格为人生事件的事件，打退回去降级为话题, 比如一次性的小打算、一个简单的看法、听说的事情、以及和{{me}}没有切身关系的事件，都该被降级。
   和{{me}}相关的重要事件或计划 不该被降级。
   重要的人生事件严禁降级, 比如健康大事、亲友去世、工作变动、亲密关系、搬家买房、大额的钱和存钱投资的目标、法律、学业、搬到另一个城市等规划、目标和事件。
3. promotes，事件升级: 如果候补中的话题事实上足够重要且和{{me}}足够相关, 就将候选的话题升级为事件。升级为事件时要写明事件标题、性质、类别，topics 里写用到的候补的 ref。如果它其实是某个已有事件的一部分，就在 into 里写那个事件的 ref，把它合并进去而不是新建。
4. links，补充事件关系。将有关联关系(需要有证据支撑)的事件进行关系补充。事件关系有五种，causes(导致)，enables(促成)，continues(延续)，conflicts(牵制)，part_of(属于)。
   evidence 作为事件关系的 ref 进行声明。事件互联需要以证据为基础并且不要重复声明, ps: 两个事件之间可以同时有多种关系。
5. link_changes，修改事件关系。已有的关系已经带着Rx短标，比如R1、R2。用以下 op 来声明事件关系的操作符，每一条都要写理由。
   - change，修改事件关系。事件关系原来判断得不准，比如写的是“enables”，其实是“part_of”。kind 里写新的类型。
   - end，事件关系失效。关系以前成立，但是现在不成立了。evidence 中写能说明它失效的记录的 ref。
     ps: 失效不等于删除，以前写的叙事还会用到它。
   - reopen，恢复事件关系。将已标记为失效的事件关系恢复。
   - retract，撤销事件关系。两件事本来没有这种关系但是之前被错误声明了，使用此操作符进行事件关系的撤销。
6. fixes，修改事件标题、类别、性质, 保证标题的纯净性 可读性。例如事件标题可读性差、夹带细节私货、表述不准确时进行重写。

事件类别有工作与事业、学习与成长、健康与身体、家庭、关系、生活事务、休闲与兴趣、内心、其他。事件性质有推进、遭遇、习惯。


<<TITLE_RULE>>

只输出一个 JSON 对象：
{"merges": [{"keep": "E1", "drop": ["E3"], "title": "…", "reason": "…"}],
 "demotes": [{"event": "E2", "reason": "…"}],
 "promotes": [{"title": "…", "nature": "推进", "category": "学习与成长", "topics": ["L1", "L4"], "into": "", "reason": "…"}],
 "links": [{"from": "E1", "to": "E2", "kind": "causes", "reason": "…", "evidence": "x3"}],
 "link_changes": [{"link": "R1", "op": "change", "kind": "part_of", "reason": "…", "evidence": ""}],
 "fixes": [{"event": "E4", "title": "", "category": "生活事务", "nature": "推进", "reason": "…"}]}"""


TIDY_SYSTEM = TIDY_SYSTEM.replace("<<TITLE_RULE>>", TITLE_RULE + DEEDS_RULE)


def _render_tidy(p: dict[str, Any]) -> str:
    out = []
    for e in p["events"]:
        lines = [f"[{e['ref']}] {e['title']}（{NATURE_NAMES[e['nature']]} · {CATEGORY_NAMES[e['category']]} · "
                 f"{STATUS_NAMES[e['status']]} · {e['first_day']} 到 {e['last_day']}，重要程度 {e['importance']}）",
                 f"  梗概：{e['summary'] or '—'}"]
        lines += [f"  [{x['ref']}] {x['day']} {x['fact']}" for x in e["entries"]]
        lines += [f"  关系：{x}" for x in e["links"]]
        out.append("\n".join(lines))
    loose = "\n".join(f"[{x['ref']}] {x['day']} {x['what']}" for x in p["loose"]) or "（没有）"
    return f"人物表：\n{p['persons']}\n\n事件：\n\n" + ("\n\n".join(out) or "（没有）") + f"\n\n候补话题：\n{loose}"


def _parse_tidy(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    ids = {e["ref"] for e in p["events"]}
    refs = {x["ref"] for e in p["events"] for x in e["entries"]}
    loose = {x["ref"] for x in p["loose"]}
    merges, gone = [], set()
    for m in _dicts(out.get("merges")):
        keep = _s(m.get("keep"))
        drop = [_s(x) for x in m.get("drop") or [] if _s(x) in ids and _s(x) != keep and _s(x) not in gone]
        if keep in ids and keep not in gone and drop:
            gone |= set(drop) | {keep}
            merges.append({"keep": keep, "drop": drop, "title": _s(m.get("title"))[:40], "reason": _s(m.get("reason"))})
    demotes = [{"event": _s(x.get("event")), "reason": _s(x.get("reason"))} for x in _dicts(out.get("demotes"))
               if _s(x.get("event")) in ids - gone]
    used: set[str] = set()
    promotes = []
    for x in _dicts(out.get("promotes")):
        topics = [_s(t) for t in x.get("topics") or [] if _s(t) in loose and _s(t) not in used]
        into = _s(x.get("into"))
        if len(topics) < 2 or (into and into not in ids):
            continue
        used |= set(topics)
        promotes.append({"title": _s(x.get("title"))[:40], "nature": NATURES.get(_s(x.get("nature")), EventNature.PURSUIT),
                         "category": CATEGORIES.get(_s(x.get("category")), EventCategory.OTHER), "topics": topics,
                         "into": into, "reason": _s(x.get("reason"))})
    links = [{"from": _s(x.get("from")), "to": _s(x.get("to")), "kind": LINKS[_s(x.get("kind"))], "reason": _s(x.get("reason"))[:200],
              "evidence": _s(x.get("evidence"))} for x in _dicts(out.get("links"))
             if _s(x.get("from")) in ids and _s(x.get("to")) in ids and _s(x.get("from")) != _s(x.get("to"))
             and _s(x.get("kind")) in LINKS and _s(x.get("evidence")) in refs]
    lrefs = set(p.get("links") or [])
    link_changes, seen = [], set()
    for x in _dicts(out.get("link_changes")):
        ref, op, kind, why = _s(x.get("link")), _s(x.get("op")), _s(x.get("kind")), _s(x.get("reason"))
        if ref not in lrefs or ref in seen or op not in ("change", "end", "reopen", "retract") or not why \
                or (op == "change" and kind not in LINKS):
            continue
        seen.add(ref)
        link_changes.append({"link": ref, "op": op, "kind": LINKS.get(kind), "reason": why[:200],
                             "evidence": _s(x.get("evidence")) if _s(x.get("evidence")) in refs else ""})
    fixes = [{"event": _s(x.get("event")), "title": _s(x.get("title"))[:40], "category": CATEGORIES.get(_s(x.get("category"))),
              "nature": NATURES.get(_s(x.get("nature"))), "reason": _s(x.get("reason"))}
             for x in _dicts(out.get("fixes")) if _s(x.get("event")) in ids]
    return {"merges": merges, "demotes": demotes, "promotes": promotes, "links": links, "link_changes": link_changes,
            "fixes": fixes}


def _mock_tidy(p: dict[str, Any]) -> dict[str, Any]:
    """确定性：标题完全相同的事件合并（保留第一个）；其余不动。"""
    by_title: dict[str, str] = {}
    merges = []
    for e in p["events"]:
        if e["title"] in by_title:
            merges.append({"keep": by_title[e["title"]], "drop": [e["ref"]], "title": e["title"], "reason": "同名"})
        else:
            by_title[e["title"]] = e["ref"]
    return {"merges": merges, "demotes": [], "promotes": [], "links": [], "link_changes": [], "fixes": []}


TIDY = PromptSpec(name="life_timeline.tidy", stage="life_timeline.tidy", system=TIDY_SYSTEM, render=_render_tidy,
                  parse=_parse_tidy, mock=_mock_tidy, temperature=0.3, max_tokens=16000)

# 去 AI 味的定点改句（writing_check.polish）：用各自阶段的模型
EDIT_EVENT, EDIT_STORY = edit_spec(EVENT.stage, TASTE), edit_spec(STORY.stage, TASTE)

STAGES = (ASSIGN.stage, EVENT.stage, STORY.stage, TIDY.stage)
