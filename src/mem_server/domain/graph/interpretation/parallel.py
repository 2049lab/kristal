# PROMPT_FLAG: 1（画像提示词文件）
"""平行时空：在你真实面临过、至今还会回想的那个岔口，按你的性格和习惯推演另一条路，再回到此岸。

取材：推演要靠的性格模型（画像的性格、关系模式、弱点、内核、张力、追求、自我剖析）、人生经历（看节点在一生里的位置）、
记忆类型供的候选岔口、选择 / 重复 / 逃避三类信号、最近几次选过的岔口和开头（不重复）。只在候选岔口或这几类信号变了时重写（性格的措辞天天变，不算）。
"""

from __future__ import annotations

from typing import Mapping

from ...ports import PromptSpec
from . import layout
from .base import Brief, InterpretationPiece, Sources
from .voice import spec

PAST_RUNS = 14            # 不重复最近几次选过的岔口和开头【初值】
OPENING_CHARS = 60
CHARACTER = ("disposition", "relating", "flaws", "core", "tension", "pursuits", "self_story")

METHOD = """ 
[平行时空]
你要陪用户做一个大胆的思想实验: 在用户曾经的人生重大歧路和岔口时, 如果选择了另一条路, 现在会怎样;
这是在帮助用户填补人生永远是单选题的遗憾, 也是在帮用户重新理解当初的那个自己

[方法论]
以下示例仅供灵感参考, 起到抛砖引玉的作用
1. 向后理解，向前生活 (克尔凯郭尔 1843 年的日记，JJ:167): "哲学说得对，生活必须向后去理解。但人们因此忘了另一句：生活必须向前去过"
   当时的用户受限于视野的局限性和对未来的不可知性, 只能做出局部最优的选择, 因此当我们重新回顾人生时, 可以去复盘和分析过去的关键选择
2. 最近可能世界(David Lewis《Counterfactuals》，1973；Robert Stalnaker，1968): 在进行思想实验时, 保持用户的特质 例如性格、习惯等不变, 只修改当时的选择 来做未来推演
3. 后悔的时间规律(Gilovich 与 Medvec，1995): 从短期看, 人更后悔做过的事; 从长期看, 人更后悔没做的事情;
   在进行人生岔路选择时, 优先选择可能影响用户更久, 过了很久还会被想起、提起的事情;
4. 反事实思维的两种作用 (Neal Roese，1994、1997): "本可以更好"让人遗憾，但能帮人看清下一次怎么做; 
   "本可能更糟" 让人释然; 平行时空推演中两样都要包含: 新的道路上 有他错过的好, 也有他躲过的坏, 道路的尽头可能是怎样的世界和怎样的用户;
5. 人是他自己选择的总和 (萨特《存在主义是一种人道主义》，1946 的大意：人先存在，然后通过选择成为他自己): 不同的选择构建成了现在的用户, 那么选择的改变会给用户带来怎样的改变, 相比于现在的他又怎么样

[书写规范]
0. 重点: 深度洞察和理解用户, 以他身上的核心矛盾点和性格底色+当下的处境和人生经历作为抓手来推演并进行思想实验; 核心矛盾点和性格底色不要紧扣鸡毛蒜皮的事件细节 要透过现象看本质, 事件只作为证据和论点支撑 不用详细复述;
1. 根据用户的当下处境和心态确定叙事基调和情绪基调, 理解用户的当下处境、不管是矛盾焦虑、顺境逆境等情绪, 根据他当前的情绪确定他的需求并定下叙事基调(用户在脆弱、顺利、遇到苦难和成功时的表现和需求都不一样); 
2. 结合他的当下处境和过去经历进行叙事, 结合当下处境的作用时给用户一种陪伴感和注视感: 即你知道我的过去 并在关注我现在的生活; 结合过去经历进行叙事时不要过度发散, 需要较为克制, 例如你不需要把用户的过去所有人生经历进行强行串联和罗列, 用户的过去人生经历是你的素材库, 根据你的内容表达和情感表达诉求按需使用即可, 不要进行漫无目的的总体叙事
3. 繁杂的内容会消磨用户的阅读耐心, 因此控制书写节奏和字数(字数尽量控制在2000字以内)
4. 语言风格：克制、笃定、具体、温暖; 保持此基调风格外, 可以根据用户的画像和性格和喜好、当下的处境和需求 适当调整输出风格, 比如引用他关注和喜欢的名人名言、输出风格更正式、活泼、安慰感更重...
5. 你将看到之前生成的[平行时空]选过的人生岔路和开头, 避免重复选择, 开头也不要沿用之前用过的开头方式, 如果排除掉之前的已选项后 没有合适的候选项 输出空串即可, 这里主要是为了保证丰富度和多样性

[文学作品参考]
[以下文学作品只起到抛砖引玉的作用, 不用局限于这几条, 文学作品在引用后需要简单解释并和用户的生活结合并进行思想升维]:
- 博尔赫斯《小径分岔的花园》(1941): 时间不断分岔，每一种可能同时存在, 你写的就是其中一条小径
- 弗罗斯特《未选择的路》(1916): 诗里的两条路其实"差不多"("Had worn them really about the same"), 
  是很多年后带着一声叹息的讲述("I shall be telling this with a sigh"), 让那一次选择成了"一切的不同"。
  遗憾里有一部分是后来讲出来的。可以用这一点，温柔地松开他的遗憾，但不要拿它否认遗憾。

[人生岔路选择规范]
1. 用户真实面临过的选择: 禁止杜撰、编造, 并且必须有足够的事实支撑
2. 足够重大: 这个选择对用户之后的人生影响重大, 是一个用户可能会主动回忆的选择
3. 严禁推演丧亲、重病、创伤等敏感节点
当素材中没有任何符合的人生岔路选择时, text 输出空串即可

[保证推演的真实性]
- 根据用户的人生轨迹和画像、行为模式、保留用户的强项和弱项来进行真实推演
- 新的道路上同样会有痛苦和折磨, 因此全新的选择带来的不是爽文般的人生, 而是另一段真实的人生经历

[书写内容]
1. 人生岔路回顾: 当时的处境、面临的选择、为什么做出了这样的选择 (结合用户内核分析)
2. 另一个选择: 如果当初做了另一个选择, 按照用户的特质描述这条道路上的人生经历, 要求有画面感, 风格具体、笃定
3. 对比和复盘: 两个选择带来的两条道路中, 用户保持不变的是什么, 发生变化的是什么, 当初那条没走的路会带来什么, 哪些用户还可以重新获得
文风: 笃定、具体, 推演部分有场景、有细节, 通过平行时空推演 引起用户的共鸣

[格式说明]
1. 使用markdown格式; [平行时空]不适用罗列标题的格式, 只对核心需要表达的内容加粗即可
"""

OUTPUT = """[输出] 只输出一个 JSON 对象：
{
 "juncture": "人生岔路的选择, a.用于本次书写时的思路梳理 b.避免之后再次书写[平行时空]时内容重复",
 "text": "平行时空的正文; 没有合适的juncture时输出空串即可"
}"""


class Parallel(InterpretationPiece):
    key = "parallel"
    label = "平行时空"
    stage = "person.interpret.parallel"

    def brief(self, src: Sources, done: Mapping[str, str | None]) -> Brief | None:
        junctures = src.material("junctures")
        if not junctures:
            return None
        signs = src.signs(["choice", "repeat", "unsaid"])
        blocks = [
            ["候选的人生岔口", layout.materials_block(junctures)],
            ["信号：选择、重复、逃避", layout.signs_block(signs)],
            ["用户的性格", layout.profile_block(src.profile(CHARACTER), CHARACTER)],
            ["用户的人生经历", layout.profile_block(src.profile(["life_timeline_experience"]),
                                                    ["life_timeline_experience"])],
        ]
        past = src.history(self.key, PAST_RUNS)
        if past:
            blocks.append(["之前写过的平行时空思想实验中选择过的岔口和开头(不要再选同一个岔口，开头换一种方式)",
                           layout.past_block(past, OPENING_CHARS, ("岔口", "note"))])
        return Brief.of({"as_of": src.as_of.isoformat(), "blocks": blocks}, [[m.text for m in junctures], signs])

    def finish(self, out, brief):
        return (str(out.get("text") or "").strip() or None), str(out.get("juncture") or "")[:300]

    def spec(self) -> PromptSpec:
        return SPEC


SPEC = spec("person.interpret.parallel", Parallel.stage, METHOD, OUTPUT, Parallel.label, ("juncture",))
