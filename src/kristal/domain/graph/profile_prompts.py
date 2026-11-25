# PROMPT_FLAG: 1（画像提示词文件）
"""人物画像的提示词（concepts §8.7、internals/profile.md）：一次调用，由表及里。

自顶向下：这份提示词只管“怎么认识一个人”：三层读法（他做了什么 → 为什么这么做 → 他是个什么样的人）、三道检验、变化、落笔，
不知道材料来自哪种记忆类型。材料怎么读（里面有什么、哪部分可靠）由供料的记忆类型自己写一段说明，接在后面。
输出分两层：先写底层的信号（这包材料里有信号的时刻，只记事实），再写上层几项（从全部信号里蒸馏，不讲事）。
上层是给人读的，不限字数；信号限 60 字。

输入里的人物都是短代号（P1、P2；本人 me），输出也写代号，由调用方换回长代号。mock 是确定性的，单测不依赖外部服务。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from ..ports import PromptSpec
from ..writing import FIDELITY, OBSERVER, PROPORTION, TASTE
from .profile import BY_KEY, MBTI, SCORE, MBTI_AXES, MBTI_TYPES, SIGN_KINDS, mbti_group, SIGNS_PER_UNIT, clean_mbti, dims_for, display

SYSTEM = """【人生快照书写】
你是用户人生的旁观者, 基于你对他的了解书写他的"人生快照"。人生快照有两部分。
- 基础部分写这个人是什么样的人、他的目标、野心, 他期望自己成为一个什么样的人 走在什么样的道路上, 现实和愿望之间的矛盾与冲突。具体分成处境、性格、追求、人物内核、自我剖析、张力、人物弧光。
- 另一部分extra部分, 比如"人生经历", 根据下述说明进行描写。

基于材料的事实进行理解和蒸馏, 禁止浮于表面, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华

<<OBSERVER>>

【思考流程】
1. 找出关键事实锚点, 我们称为信号
2. 从信号中发觉人物内核, 理解他的做法和经历
3. 思考他的想法、愿景和未来

[1.找信号]
信号代表可能会成为抓手和关键点的事件或经历、细节, 通常有以下特征:
 a. 选择: 当用户面临抉择时刻时的表现, 包括他在决策过程中的表现、最终的选择、结果和心理状态
 b. 重复: 用户反复表达相同话题或意图, 或者在不同场景、环境下都有同质化的表达或风格
 c. 反常: 用户表现出和平时不同的表现, 比如突然沉默寡言, 突然活泼开朗等
 d. 逃避: 用户面临一些境况、对话时的转移、逃避、回避等行为
 e. 言行不一: 他嘴上说的和他实际做的不一样

[2.理解他的过去]
根据发掘到的信号和用户的人生经历、画像, 尝试挖掘他的内核, 可以以以下几个锚点作为抓手进行思考
 - 有没有一种关于他的解释能把大部分信号都解释通?
 - 发生信号的时候, 他是什么状态? 处于何种处境? 是自愿或被动? 他是如何思考 表现出什么样子的?
 - 从他的经历和只言片语中得到: 他怎么理解自己? 又怎么和他人解释自己? 他是否能保持对外和对内的人格一致性?
 - 他期望得到什么, 期望成为什么? 他在追求的东西，和他实际缺少的东西，是同一样吗？

[3.思考他的未来]
- 他的矛盾和冲突, 他内心深处的冲突和挣扎。他想要什么但又害怕什么。他的目标、野心, 他期望自己成为一个什么样的人 走在什么样的道路上?
- 他期望成为什么? 他方案或恐惧成为什么?

【反思的思想实验】
为了能更准确的描述用户, 我们可以由正到反-由反到正的进行实验:
由正到反: 通过材料、用户画像、经历等推出来的信息是否合理
由反到正: 通过这些信息还原回的用户在这些经历中的话语和行为是否可解释

【记录变化】
用户在经历、事件中会发生转变、成长、遇到矛盾, 甚至和历史的自己不兼容 不自洽, 将这些变化写入进arc, 没有明显变化时, arc留空

【画像书写手法】
为了让用户在阅读画像时更有代入感, 我们需要用到一些写作手法:
1. 对于画像中的用户定义表述的确定程度要和素材中证据的支撑力度相关, 例如: 当素材中的证据强力证明了用户的某方面特质, 我们就可以用一些确定性描述; 当素材中的证据不够形成强有力的支撑时, 我们可以用"估计性概率用语";
措辞本身就会展示我们对于用户画像的把握程度, 当证据充分时我们用词含糊, 会让用户觉得我们不够了解他; 证据不足时我们说得斩钉截铁, 用户会觉得我们在断章取义, 所以先看看是否有足够多的证据/事件支撑起用户的特质, 再决定在对应方面我们的用词准确度
- 证据充分: 在不同时间、不同场合反复交叉印证过, 或者本人明确表达、或可确定性推断过时, 直接下判断, 说得肯定、具体;
- 有一定苗头但证据不充分(只出现过一两次, 或者只能从一句话、一个反应或行为中推断): 留有余地的表达
- 几乎没有依据: 忽略不写 保留空串

2. 如何在证据不足时也能保证画像描述的代入感和准确度? 
可以使用Bertram Forer提出的Forer效应(巴纳姆效应), 即当措辞有弹性、语气善意时, 人们会在阅读时觉得"这说的就是我", 还会主动在自己经历里寻找对得上的例子, 即心理学中的主观验证, 这个效应在对用户进行正面描述时最强。在冷读中有几种具体的写法:
a. 正反两面都写(rainbow ruse): 一个人往往同时有一种倾向和它的反面, 比如在其他人面前表现得很坚强, 但是独处时也会产生自我怀疑, 把正反两面都并列说明, 会让用户主动对号入座;
b. 带上具体情景: 例如描述"在熟悉的人面前"、"当压力大的时候"、"一个人独处的时候"... 他是什么样的人, 比一句笼统的"他是一个什么样的人"更容易让用户有代入感
c. 写他不常对外表达的一面: 比如有些他从不会说出口但心里在意的事情、他的内心活动或想法, 但是注意这类描述只在从用户的言行中get到一些信号或苗头时适用;
d. 语气风格: 语气温和, 带着理解和共情的感情, 像一个陪伴、了解他多年的老朋友在讲述用户, 不说教、不批判

3. 书写方法和纯冷读的区别
纯冷读的表达对任何人几乎都成立, 而我们的表达还是基于{{me}}的实际言行, 只是在某些措辞上保留弹性, 严禁描写脱离用户表现 对任何人都适用的空话, 这会丧失用户对画像的信任度。

<<TASTE>>
<<GUIDE>>
【输出】只输出一个 JSON 对象，字段按下面的顺序写，先写信号，再写上面几项：
{
 "signs": [{"kind": "选择|重复|反常|逃避|言行不一", "what": "具体内容"}],   // 最多 <<N>> 条，这次没有新材料就给 []
 <<FIELDS>>
 "check": "反思的思想实验"
}""".replace("<<TASTE>>", "\n\n".join([PROPORTION, FIDELITY, TASTE])).replace("<<OBSERVER>>", OBSERVER).replace("<<N>>", str(SIGNS_PER_UNIT))

_KIND_LABEL = {}
for _k, _v in SIGN_KINDS.items():
    _KIND_LABEL.setdefault(_v, _k)   # 同一类有新旧两种写法时，取提示词里的新写法


def _render(p: dict[str, Any]) -> str:
    parts = [f"这一页的主人：{p['subject']}", "【人物表】\n" + (p.get("persons") or "")]
    if p.get("locked"):
        parts.append("【用户自己写的（以它为准，不要改，也不用输出）】\n" + "\n".join(
            f"- {k}：{v}" for k, v in p["locked"].items()))
    timing = p.get("timing") or {}
    if timing.get("material_day"):
        base, day = timing.get("base_day"), timing["material_day"]
        if timing.get("late"):
            parts.append(f"【时间】上一版是 {base} 那一版，已经包含到 {base} 为止的事。这次的材料是更早的 {day}，是后来才补上的，"
                         f"不是最近发生的事。写进去的时候按时间放到 {day} 该在的位置。处境和正在发生的事以上一版（{base}）为准，"
                         f"不要把 {day} 的情况写成他现在的样子。")
        else:
            parts.append(f"【时间】这一版写到 {day} 为止。" + (f"上一版是 {base} 那一版；" if base else "这是第一次写这个人；")
                         + f"这次的材料是 {day} 的，{day} 以后的事不要写。")
    rows = []
    for x in p.get("dims", []):
        prev = x.get("previous")
        rows.append(f"- {x['label']}（{x['key']}）：" + (f"可选。上一版写的是：{display(prev)}" if prev else "必写。这一项现在是空的。"))
    parts.append("【这次要写的项】\n" + "\n".join(rows) + "\n先把标着“可选”的项一项一项看过去，看上一版写的是什么。如果它写的是这个人，可以不动。"
                 "如果它是在说材料不够、看不出来、还谈不上，或者写的是某一天聊的话题、手上东西的细节，这次就一定要处理。"
                 "可以写出人生层面的内容，也可以给空串把它清掉，但不能不输出。"
                 "\n输出的约定：标着“必写”的，材料撑得起就写，撑不起就给空串；标着“可选”的，不动就不输出这一项（照旧保留），"
                 "要改就给完整的新文本，给空串就是把它清掉。")
    if p.get("readonly"):
        parts.append("【别的部分（只给你看，归别的记忆类型管，不要改，也不用输出）】\n" + "\n".join(
            f"- {k}：{v}" for k, v in p["readonly"].items()))
    signs = p.get("signs") or []
    parts.append("【以前记下的信号（按日期）】\n" + ("\n".join(
        f"- {s['day']}（{_KIND_LABEL.get(s['kind'], s['kind'])}）{s['what']}" for s in signs) if signs else "（没有）"))
    m = p.get("material")
    if m:
        parts += [f"【这次的材料 · {m['title']} · {name}】\n{text}" for name, text in m["sections"]]
    else:
        parts.append("【这次没有新的材料】只用以前记下的信号，把上面几项重新想一遍。signs 给 []。")
    return "\n\n".join(parts)


def _parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(out.get("signs"), list):
        raise ValueError("缺少 signs")
    # 只认要写的项里给了的（不改的不给 = 照旧）；用户锁定的、别的记忆类型的不在 dims 里：模型写了也丢掉。
    # 记忆类型的节键名带前缀（life_timeline_experience），模型偶尔只写后半截或写成标题，三种都认
    # 兜底（主要靠键名不带点）：模型把键拆成嵌套对象 {"life_timeline": {"experience": …}}、只写后半截、写成标题，都认
    out = {**out, **{f"{k}_{kk}": vv for k, v in out.items() if isinstance(v, dict) for kk, vv in v.items()}}
    values, unknown = {}, []
    for d in p["dims"]:
        names = [k for k in (d["key"], d["key"].rsplit("_", 1)[-1] if d["key"] not in BY_KEY else None, d.get("label")) if k]
        if BY_KEY.get(d["key"]) and BY_KEY[d["key"]].type == SCORE:   # 0 也是有效的分数，不能按“空”处理
            got = next((out[k] for k in names if k in out), None)
            if got not in (None, ""):
                values[d["key"]] = got
            elif got == "":
                unknown.append(d["key"])
            continue
        if BY_KEY.get(d["key"]) and BY_KEY[d["key"]].type == MBTI:
            got = next((out[k] for k in names if k in out), None)
            if got is not None:   # 四个维度都判断得出来才算；给了空串、缺维度、字母不对，都当“还看不出来”
                if clean_mbti(got):
                    values[d["key"]] = got
                else:
                    unknown.append(d["key"])
            continue
        for k in names:
            v = str(out.get(k) or "").strip()
            if v:
                values[d["key"]] = v
                break
        else:
            if any(k in out for k in names):  # 明确给了空串：材料不足、还看不出来（不是漏写，不再追问）
                unknown.append(d["key"])
    signs = [{"kind": str(s.get("kind") or "").strip(), "what": str(s.get("what") or "").strip()}
             for s in out["signs"] if isinstance(s, dict)]
    return {"values": values, "signs": signs, "unknown": unknown}


def _mock(p: dict[str, Any]) -> dict[str, Any]:
    who, m = p["subject"], p.get("material")
    out: dict[str, Any] = {"signs": [{"kind": "选择", "what": f"mock：{who}在场"}] if m else []}
    n = len(p.get("signs") or []) + len(out["signs"])
    for d in p["dims"]:
        out[d["key"]] = f"mock {d['label']}：{who}，到 {m['title'] if m else '没有新材料'}，共 {n} 条信号"
        if BY_KEY.get(d["key"]) and BY_KEY[d["key"]].type == SCORE:
            out[d["key"]] = 50
    return out


@lru_cache(maxsize=64)
def spec_for(is_user: bool, guide: str = "", sections: tuple[tuple[str, str], ...] = ()) -> PromptSpec:
    """is_user：本人没有“和用户之间”，用强模型的阶段。guide：供料的记忆类型写的“这种材料怎么读”，没有材料时为空。
    sections：供料的记忆类型声明、由模型写的节 ((键, 写法), ...)，接在基础部分的字段后面。"""
    dims = dims_for("user" if is_user else "human")
    fields = "\n ".join([(_MBTI_FIELD if d.type == MBTI else f'"{d.key}": 50,  // {d.guide}' if d.type == SCORE
                           else f'"{d.key}": "{d.guide}",') for d in dims]
                        + [f'"{k}": "{g}",' for k, g in sections])
    system = SYSTEM.replace("<<FIELDS>>", fields).replace(
        "<<GUIDE>>", f"\n【这次的材料怎么读】\n{guide.strip()}\n" if guide.strip() else "")
    # 输出格式那一行（“【输出】只输出一个 JSON 对象…”）前面：本人画像加称呼规则；MBTI 说明本人、配角都有，
    # 配角画像另加一句“判断的是这个配角”（MBTI 规则是按本人写的，措辞不动）
    i = system.rfind("\n", 0, system.rfind("只输出一个 JSON 对象")) + 1
    mbti = (_MBTI_RULES + ("" if is_user else _MBTI_OTHERS) + "\n\n") if any(d.type == MBTI for d in dims) else ""
    system = system[:i] + (_ME_RULE + "\n\n" if is_user else "") + mbti + system[i:]
    return PromptSpec(name="person.profile" + (".user" if is_user else ""),
                      stage="person.profile.user" if is_user else "person.profile", system=system,
                      render=_render, parse=_parse, mock=_mock, temperature=0.5,
                      max_tokens=16000)


# 本人画像里怎么称呼本人：上面的写法说明里用“他”指这一页的主人，模型会跟着在输出里写“他”；读取时 {{me}} 换成“你”或名字，
# “他”不换，读出来就是“你……他……”。配角的画像代号显示成名字，“他”指的是同一个人，不受影响
_ME_RULE = """[对主人公的称呼: {{me}}]
这个是用户本人的人物快照和画像, 为了保证画像中指代称呼的一致性, 凡是设计到用户指代的部分, 均用{{me}}这个固定template来表示({{me}}会在后续根据情况被统一渲染为第一人称、第二人称或用户本名, 因此这里保持统一的template输出即可)
e.g. {{me}}善于直面难题、没有架子, 同时{{me}}对目标有偏执的追求并愿意付诸行动 ✓; {{me}}善于直面难题、没有架子, 同时[他]对目标有偏执的追求并愿意付诸行动 ✖️
"""

# MBTI（data-model MbtiType）：四个维度的含义见 profile.MBTI_AXES（参照 Myers & Briggs Foundation 的定义）；
# 十六种类型的名字和特点（参照 16Personalities 中文版，改写成我们的说法）放在逐个维度判断之后，只用来核对；
# 类型名、特点由代码按四个字母查表附上，不让模型写
_MBTI_RULES = "[MBTI 人格类型] \n" + "\n".join(
    f"- {axis}：{a[0]}（{a[1]}，{a[2]}）——{a[3]}；{b[0]}（{b[1]}，{b[2]}）——{b[3]}。" for axis, (a, b) in MBTI_AXES) + """
mbti人格类型判断规范:
1. 根据用户的人生经历、事件和言行逐个维度的对他的人格画像进行判断, 判断依据是从过往的真实事件中蒸馏透析得到的他的内核, 不能流于表面
2. 人格归属和识别不能流于表面, 例如E/I 指的是精力从哪来、注意力朝外还是朝内，并不等于说话多少, 工作时说话多的不一定是 E，安静的也不一定是 I
3. 每个维度要在不同的日子、不同的场合看到一致的表现才算得出判断。四个维度必须都判断得出来，有一个判断不了，mbti 就给空串; 禁止一叶障目, 当用户的行为在一段时间内都呈现出相当的人格同质化时, 根据这段时间内的重要素材、证据来判断其人格
4. 上一版已经判断过的维度，只有出现明确的反面证据或有足够的依据和自信再改，防止mtbi人格反复横跳
5. 评估依据中用{{me}}代指用户
十六种类型(mtbi名称 → 标志性指代, 分组：特点):
""" + "\n".join(f"- {t} {n}（{mbti_group(t)}）：{d}" for t, (n, d) in MBTI_TYPES.items())
_MBTI_OTHERS = """
这里是对用户身边人物的mtbi人格类型判定: 用户身边的角色(配角)的mtbi人格类型需要从用户的生活素材中:
1. 根据他和用户共同的经历, 他的言行、参与的事件与在其中的表现逐个维度的对他的人格画像进行判断, 判断依据是从过往的真实事件中蒸馏透析得到的他的内核, 不能流于表面
2. 人格归属和识别不能流于表面, 例如E/I 指的是精力从哪来、注意力朝外还是朝内，并不等于说话多少, 工作时说话多的不一定是 E，安静的也不一定是 I
3. 每个维度要在不同的日子、不同的场合看到一致的表现才算得出判断。四个维度必须都判断得出来，有一个判断不了，mbti 就给空串; 禁止一叶障目, 当角色的行为在一段时间内都呈现出相当的人格同质化时, 根据这段时间内的重要素材、证据来判断其人格
4. 上一版已经判断过的维度，只有出现明确的反面证据或有足够的依据和自信再改，防止mtbi人格反复横跳。
5. 当素材或信息量不足以进行mtbi人格判定时, 输出空串即可
6. 评估依据中用角色名或他的代号(如 {{P1}})来指代角色
"""
_MBTI_FIELD = ('"mbti": {"EI": {"pick": "E 或 I", "why": "依据"}, "SN": {"pick": "S 或 N", "why": "依据"}, '
               '"TF": {"pick": "T 或 F", "why": "依据"}, "JP": {"pick": "J 或 P", "why": "依据"}},  // 四个维度都判断得出来才写，否则给 ""')

STAGES = ("person.profile", "person.profile.user")
