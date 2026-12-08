# PROMPT_FLAG: 1（画像提示词文件）
"""成长与变化（含认知迭代）：把不同时间的你放在一起对照，写你变了什么、想法怎么一版版更新、什么始终没变。

取材：第一层几项的历史版本（按维度排成时间线）、压力曲线、你表达过的看法、一生的章节目录、重大事件、言行不一和重复两类信号、
往期写过的大纲和开头（不传往期全文，避免句式与腔调传染）。
不取人生经历（讲的是事，不是人的变化）、MBTI（静态标签）。最多每 7 天写一次，重大事件有了变化提前写。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Mapping

from ...ports import PromptSpec
from . import layout
from .base import Brief, InterpretationPiece, Sources
from .voice import spec

KEYS = ("situation", "disposition", "pursuits", "core", "self_story", "tension")   # 看变化的几项
MONTHS = 12               # 往回看几个月【初值】
MIN_SPAN_DAYS = 30        # 最早和最近的版本至少隔这么多天，才谈得上变化【初值】
BUDGET = 12000            # 时间线的字数预算【初值】
PAST_RUNS = 5             # 不重复最近几次的大纲和开头【初值】
OPENING_CHARS = 60

METHOD = """
[成长与变化]
你负责从一段时间的用户的经历洞悉出他的改变、成长, 在外部的激荡环境中他发生了什么变化, 又有什么始终没变。
这里的"变化"同时包含两层:
- 外部变化: 在这段时间内, 外界环境, 包括用户的处境、工作环境、生活环境、聚焦的事项、生活节奏、身边人比如家人的变化...
- 内部变化: 用户在这段时间中的自身变化, 对外物/其他人的变化, 内心变化以及认知迭代...

[哲学理论基础]
以下手法来自于心理学的理论基础, 有助于你更好的通过用户的经历和转变洞悉其内心的变化与成长, 矛盾与冲突; 以下哲学理论供你参考, 但不局限于仅能使用以下哲学理论基础, 这里起到抛砖引玉的作用, 请根据用户的特质进行使用:
1. 叙事认同: 依赖一个不断改写的人生故事, 把过去、现在、将来的变化串起来变成"我", 所以需要讲清楚用户从哪里来、碰上了什么事情、成长为了什么模样。
McAdams还区分了两种转折: 坏事里长出的好东西, 这种故事是"救赎序列"; 好东西被坏事毁掉, 这种故事是"污染序列";
两种故事都需要如实理解和分析: 有的成长是用痛苦和磨损换来的, 有的坚持事实上也只是在原地打转;

2. 主客体转换: 成长, 是学会去掌握和理解从前只能仰望的东西, 写认知迭代和用户成长时可以关注这样的转换: 以前是什么牵动 引领着用户, 引发他的向往和追求, 现在他又是怎么转变身份可以掌握曾经仰望的目标和愿望;

3. 两种"同一": 一种是始终如一的那些特质(idem); 一种是变了很多却仍然坚守着某些承诺的那个自己(ipse); 在描写用户的变化时 也要关注他身上的那些不变: 那些是浪花淘尽, 他身上却依旧遗留着的特质

4. 扬弃(黑格尔的 Aufhebung): 新的用户并没有抛弃或扔掉过去的自己, 而是保留着曾经的自己但是又超越了它, 所以不能写成"你终于告别了过去的自己", 因为人总是携带着过去的身影前进, 因此要写出旧的那一部分如何被带进了现在

5. 三种境界(王国维《人间词话》): "昨夜西风凋碧树，独上高楼，望尽天涯路"是立志; "衣带渐宽终不悔，为伊消得人憔悴"是苦求; "众里寻他千百度，蓦然回首，那人却在，灯火阑珊处"是顿悟
可以根据用户正处在的人生阶段来分析其心理;

[文学写作手法]
以下文学写作手法供你参考, 但不局限于仅能使用以下文学写作手法, 这里起到抛砖引玉的作用, 请根据用户的特质进行使用:
1. 一些经典的文学作品, 学习其中的叙事手段, 例如歌德的《威廉·迈斯特的学习时代》中的回望视角: 叙述者知道主人公后来成为了什么样的人, 回头看他的一路历程;
例如使用今昔对照的写作手法:把两个时间点的用户放进同一个画面里("九月的你会……，到了十一月，同样的事你……")，让变化自然呈现...

[输入信息说明]
- "演进"中描述的是用户画像中的不同特质在不同日期的表现, 最后一条代表最新的画像内容; 这里只列出了有过变化的画像item, 未列出的代表在这段时间内未发生大的变化;
- 用户的压力曲线、用户的观点和看法、用户的人生经历章节目录、用户的人生事件是你理解和洞察用户的基石;
- 信号中所指的"言行不一"指的是从用户的原始素材中提炼出的用户在表达和行动上有不一致的地方，"重复"是指用户多次重复的言行;

[写作内容]
根据上述说明对用户在这段时间内的成长与变化进行书写, 可以包含以下内容(不用罗列 而是在内容中尽量涉及), 文风亲切自然, 有共情感, 禁止列标题和条目: 
1. 这段时间内的外部变化、用户的内部变化, 变化是什么又如何发生 被什么推动, 又带来了什么结果, 如何看待这些变化
2. 用户在这段时间内的成长, 得到了什么 失去了什么 付出了什么代价, 这是真正的成长还是磨损
3. 在变化的环境中用户什么东西始终没变
4. 根据过去展望未来, 在未来的生活中, 用户可能会如何保持惯性, 这可能对他的未来生活产生什么影响 他又应该保持什么和注意什么

[书写开头]
你将看到上一次[成长与变化]内容的开头书写方式, 这一次不要沿用同样的开头方式

[留空条件]
当现有素材不够呈现出用户的成长与变化时, 输出空串即可

[格式说明]
1. 使用markdown格式; [成长与变化]不适用罗列标题的格式, 只对核心需要表达的内容和引用内容加粗即可

"""

OUTPUT = """[输出] 只输出一个 JSON 对象：
{
 "outline": "提纲, 列出用户的成长和变化item",
 "text": "成长与变化的正文; 素材内容不足时输出空串"
}"""


class Growth(InterpretationPiece):
    key = "growth"
    label = "成长与变化"
    stage = "person.interpret.growth"
    every = timedelta(days=7)

    def brief(self, src: Sources, done: Mapping[str, str | None]) -> Brief | None:
        versions = src.versions(KEYS + ("stress_index",), MONTHS)
        changed = [k for k in KEYS if len(layout.changed_versions(versions, k)) > 1]
        if not changed or layout.span_days(versions) < MIN_SPAN_DAYS:
            return None
        timeline = layout.evolution(versions, KEYS, BUDGET)
        events = src.material("events")
        blocks = [
            ["画像几项的演进(按维度，从早到晚)", timeline],
            ["压力曲线", layout.stress_line(versions + src.recent(("stress_index",), 14))],
            ["弧光(画像里现在的写法)", layout.profile_block(src.profile(["arc"]), ["arc"])],
            ["用户表达过的看法(按时间)", layout.materials_block(src.material("views"))],
            ["一生的章节目录", layout.materials_block(src.material("chapters"))],
            ["重大事件", layout.materials_block(events)],
            ["信号：言行不一和重复", layout.signs_block(src.signs(["gap", "repeat"]))],
        ]
        past = src.history(self.key, PAST_RUNS)
        if past:
            blocks.append(["往期[成长与变化]的大纲和开头(内容不要重复，开头换一种方式)",
                           layout.past_block(past, OPENING_CHARS, ("大纲", "outline"))])
        basis = [b for b in blocks if not b[0].startswith("往期")]
        return Brief.of({"as_of": src.as_of.isoformat(), "blocks": blocks}, basis, {"events": [m.text for m in events]})

    def spec(self) -> PromptSpec:
        return SPEC


SPEC = spec("person.interpret.growth", Growth.stage, METHOD, OUTPUT, Growth.label, ("outline",))
