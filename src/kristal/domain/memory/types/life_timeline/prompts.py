"""人生叙事的提示词（concepts §6.4“怎么写”，设计说明 docs/internals/life-timeline.md §6）。

第 10 版（2026-11-20，去 AI 味）。每一章（日、月、年）仍分三步，每一步只做一件事：
1. 立意（life_timeline.style）：动笔前想清楚这一章写哪件事：先定主线，再据此给素材里的经历分主次、选写法、定段落计划；
2. 落笔（life_timeline.write）：把这件事讲清楚，写出来要像一个了解{{me}}的人讲给另一个人听；
3. 修正（life_timeline.revise）：编辑当第一个读者，拿着自动检查（domain/writing_check）的结果改句，可以改标题；
   修正之后还有强信号的句子，再交给模型定点改（writing_check.polish）。

和第 9 版的区别：第 9 版要求每章写出转折、写成闭环、点出“对他意味着什么”，文风取法 14 位作家，结果平常的一天也被写出“被点醒”
“拐了个弯”，动作比喻和破折号扎堆，而提示词里的规则模型照样违反、自查也查不出来。这一版不再要求转折和意义，事情可以悬着、
可以有一条副线；写法收成 6 种；去 AI 味的规则交给确定性检查执行。以后发现新问题，先看是哪条原则没讲清楚、改那一条，
新的 AI 味句式加进 writing_check 的规则，不往提示词里追加反例原句。

用户是主角，所有人物用代号；只认通用的 Segment / 记忆结构，不为任何一种素材定制。
"""

from __future__ import annotations

import re
from typing import Any

from ....ports import PromptSpec
from ....writing import FIDELITY, OBSERVER, OBSERVER_BRIEF, PEOPLE, PROPORTION, READABLE, TASTE, TITLE
from ....writing_check import edit_spec, scan
from .styles import STYLE_BY_ID, STYLES, catalog

# ---------------------------------------------------------------- 公共块（每条原则只在一处出现）

_PURPOSE = """【人生叙事是什么】
你负责给{{me}}写人生叙事。每次写当天的日粒度人生叙事，之后日粒度叙事会上卷且月、年粒度叙事。书写人生叙事的素材是{{me}}生活里真实留下来的各种片段，包括谈话录音，和 AI Agent 的对话记录，文档，健康数据等等...
人生叙事不是清单或流水账，而是一份可阅读、可传播和分享的人生经历自传。所以要结合 {{me}} 在这段日子里{{me}}的目标、苦难、抉择经历、变化与成长进行书写。
"""

_FOCUS = """【叙事要点】
- 人生叙事就像小说或自传一样，一定要紧抓主线和冲突，沿着{{me}}在这段时间内的主线脉络进行书写。按照抓大放小的写作原则讲用户的人生经历和自传有节奏感和脉络感的书写出来。
- 忠实于素材, 如果基于素材确实能反映出用户人生经历中的演进、转折等节点，就绘声绘色的表述出来, 否则不用强行找转折，将人生经历忠实的写成普通的一段日子也非常好。
- 技术、业务、专业上的细枝末节不要展开，比如技术栈、接口、字段、配置、报错、术语。用一句平常的话说清楚{{me}}当时在做什么就够了。
  比如{{me}}一下午都在调一个调不通的接口，就写“下午一直在调一个接口，到傍晚才调通”，报错的内容不写。我们要描写的是用户的人生经历，所以细枝末节的小事需要经过理解并上卷到生活、人生层面。
"""

_CRAFT = """【叙事风格】
- 按时间的先后和事情的因果往下讲，让读者能够自然理解事情的发展、人生轨迹的演进
- 不重要的事件用小篇幅、概述带过去。重要的事件用长篇幅描述其场景，通过还原场景 比如当时谁在说、谁在听，谁说了什么，另一个人怎么回的、
  {{me}}是什么样子、有什么反应等等的细节表述方式，来增强这个重要事件的权重和立体感
- 原话只留最能体现人物特征的金句，这些语句往往对叙事、事件表达有正面作用
- 叙事要连贯并自然转折，叙事节奏要缓急自然，可读性强
- 一段里的事讲完了就停，不用在最后加一句点题、感慨或者预告。全篇停在事情实际停下来的地方，不要回头去呼应开头
- 日期和星期按照素材中的真实记录书写, 可以通过不同的表达方式来让叙事生动，但是不要自己推算或编造
- 适当使用语气词和合理的标点符合表达情绪
"""

_PEOPLE_NARR = """【叙事中的人物描写】
- 当遇到未知角色时，用几个字交代他是谁、和{{me}}是什么关系。
- 当人物表里标着“身份未知”的人时，你尝试根据场景和上下文、以及他说的话、做的事推断他是谁。正文里照样写他的代号，同时在 cast 里给他起一个 2 到 6 个字的称呼，填在 call 里。
- 当有的人没有角色表代号，但是能从场景和素材中推断其身份时，给他定一个称呼，比如先写“一位刚辞职的老朋友”，后面简称为“老友”。
  同样把他当成这一章的重要人物来写，写出他的处境、他说的要紧的话、他和{{me}}之间一来一回的话。没有代号的人不要放进 cast 和 state。{{me}}的经历和弧光通常不是{{me}}自己一个人能够表述或完成的，都是在与其他人或事件碰撞和冲突、交集的过程中迸发出来的。
- 人物表里，有的人名字下面跟着几行以“·”开头的字，那是这一章之前对这个人的了解。你可以用它来理解这个人为什么这么做、这一次和平时一样不一样。
  但是判断这一章里发生了什么时，只能以素材为准。"""

_EVENTS_USE = """【相关的人生事件】
素材里有时会附一份“涉及的事”清单。它是之前从{{me}}的全部人生素材里整理出来的人生事件，是一件一件持续在推进的事。
每个事件都带着前情和进展。几个事件按照前因后果排在一起。你可以用它来理解本章素材 并理解出这一章的事件在{{me}}的人生里属于哪一条事件线。
- 这一章的事接着前情往下写。前情用一句话交代来龙去脉就够了，不要复述，也不要把前情写成这一章里发生的事。
- 提到前情的时候，记录里用的是什么词你就用什么词，只转述事实，不加判断。记录里写的是聊了某个话题，就不要写成一个更重的结论。
- 开头写这一章自己的事。前情放到需要交代来由的地方，带一句就行。
- 主线还是从这一章的素材里找。“涉及的事”里没有的经历可以写，里面有的事也可以不写。
- 事件之间标着导致、促成、延续、牵制这样的关系，这些关系帮你看清前因后果。不要硬把它们写成“因为所以”的句子，没有标出来的关系不要自己编。"""

_PRINCIPLES_BASE = [PROPORTION, _FOCUS, _CRAFT, PEOPLE, _PEOPLE_NARR, READABLE, TITLE, TASTE]
_PRINCIPLES = "\n\n".join([PROPORTION, _FOCUS, _CRAFT, FIDELITY, PEOPLE, _PEOPLE_NARR, READABLE, TITLE, TASTE])

MOODS = ("高兴", "兴奋", "平静", "放松", "满足", "感激", "期待", "笃定", "专注", "忙", "着急", "担心", "紧张", "累", "烦",
         "低落", "难过", "失望", "委屈", "生气", "犹豫", "迷茫", "松了口气", "想念")

_TITLES = """- title：这一章叙事的title，不超过 16 个字，按【标题怎么起】来起，要像一本自传的章节标题。
- logline：经历日志, 是一句完整的话，不超过 40 个字，说清楚谁做了什么、结果怎么样。上一级的目录里只显示这一句，所以不看正文也要能看懂。
- mood：{{me}}的情绪推断, 从下面这些词里选一个或者两个，两个词中间用顿号隔开。按【尊重素材事实】判断：素材里看得出来才写，看不出来就给空串。
  可以选的词有""" + "、".join(MOODS) + "。"

_LEVEL = {
    "day": ("这是日粒度的人生叙事，参考的素材是这一天的用户全部生活片段。不同类型的素材会按照素材线的方式被排列好。一条素材线指一个相同采集源连续产生的一串和用户相关的信息，"
            "比如一次录音、一个和ai agent的会话..., 每条素材线都声明了它是什么、从哪里来、应该怎么读。"
            "所有的素材线中的片段会按照素材的开始时间排成一条时间线 方便阅读，每个片段标着它属于哪条线、和哪些片段是同一时间的。"
            "最后的附件是上一个有用户相关内容产出的那天的事件事实，和那天结束时不同角色(包括用户)的状态，这部分用来理解前情 在叙事时保证连贯度。ps: refs 用 c1、c2 这样的短标。",
            """【这一章节的叙事粒度是"日"，对用户当天的经历和生活进行描写】
日粒度人生叙事的目标是围绕着{{me}}这一天处在什么情况下、经历了什么、怎么应对的、事情最后的结束状态等来为用户的当天经历进行一个叙事书写。叙事中的时间线、故事线要明确，比如时间要写到具体的时候，e.g. 上午、午饭前、晚上十点。
上一个日叙事的内容用来理解前情和进行承接，简单声明“前一天刚做了什么”就够了，不用复述或添加细节。
同一时间段的多条素材线，是以不同视角记录{{me}}同一段生活的不同方面。需要进行综合理解后再进行叙事撰写, 
比如{{me}}一边开会一边让 AI 助手查资料，这是同一天同一时间段发生的不同类型的素材; 再比如同一时段有运动记录，说明{{me}}那时候在跑步。每种素材的阅读方式也已经附上。
ps: 有时在同一时段中会出现相同类型的不同素材线，那说明有相同的采集源在同时进行采集相同类型的内容(类型相同 内容不一定相同), 比如用户用两台手机, 都使用一个相同的app, 同时在不同位置开启录音。"""),
    "month": ("这是月粒度的人生叙事，素材是这个月里所有日粒度的人生叙事。ps: refs 用 d1、d2 这样的短标。",
              """【这一章节的叙事粒度是"月"，通过每天发生的事情和经历上卷得出这个月的经历和事件演进与变化】
注意月叙事不能写成每一天的摘要流水账, 日粒度的叙事是你的参考素材, 你需要理解用户在这一个月中经历了什么，做了什么，发生了什么，他自己的的处境和状态又是如何变化的。
还是和写自传叙事一样，描绘出用户本月的人生历程。
素材较少的时候，简要说明即可"""),
    "year": ("这是年粒度的人生叙事，素材是这年中所有月粒度的人生叙事。refs 用 d1、d2 这样的短标。",
             """【这一章节的叙事粒度是"月"，通过每月的人生经历上卷得出这年的经历和事件演进与变化】
按照抓大放小的写作原则, 不用事无巨细的进行描写。着重把这一年{{me}}在忙的几件大事，这些事情的变化和发展，{{me}}重要的经历和变化，{{me}}身边重要的人的经历和变化等用合适的叙事手法进行表述。ps: 每段经历都写明是在哪几个月(有时间概念)。
注意年叙事不能写成每一月的摘要流水账，月粒度的叙事是你的参考素材, 你需要理解用户在这一年中经历了什么，做了什么，发生了什么，他自己的的处境和状态又是如何变化的。
还是和写自传叙事一样，描绘出用户本年的人生历程。
素材较少的时候，简要说明即可"""),
}

_EXTRA_DAY = """【叙事正文以外的其他字段】
""" + _TITLES + """
- themes：人生主题，最多 3 个，比如“照顾家人”“努力工作”。不要写成话题标签。
- portrait：根据素材来对{{me}}画像 状态 做了什么进行准确简明的描述(可以进行合理推测)。
- cast：角色表中出现的配角(不管当前是否已知其身份)。每个角色简单的说明他是谁、他的身份、和{{me}}是什么关系、这一天的处境或者变化。角色表中没有配角时输出空数组即可。
- beats：这一天值得被记住的事，1 到 5 件，按时间排，每件一句话，refs 写出处。
- moments：让人高兴的小确幸，最多 3 条，没有就给空数组。highlights：最关键的几段素材的短标。weights：每段素材对这一章有多重要，0 到 1 之间的数。
- state：这一天结束的时候几个人各是什么状态，下一天的叙事要接着它写。{{me}}写一条，有代号的主要配角每人一条，总共最多 4 条。
  每条一两句话，写处境和看得出来的心态。心态按【尊重素材事实】判断：素材里看得出来才写，看不出来就只写处境。
出处的短标只能写在 refs、highlights、weights 里，别的地方不要出现。

只输出一个 JSON 对象：
{"title": "…", "logline": "…", "narrative": "…", "mood": "…", "themes": ["…"], "portrait": "…",
 "cast": [{"person": "{{P1}}", "call": "", "text": "…"}], "beats": [{"text": "…", "refs": ["c1"]}],
 "moments": [{"text": "…", "refs": ["c1"]}], "highlights": ["c1"], "weights": {"c1": 0.8},
 "state": [{"person": "{{me}}", "text": "…"}]}"""

_EXTRA_ROLLUP = """【叙事正文以外的其他字段】
""" + _TITLES + """
- themes：人生主题，最多 3 个，比如“照顾家人”“努力工作”。不要写成话题标签。
- cast：角色表中出现的配角(不管当前是否已知其身份)。每个角色简单的说明他是谁、他的身份、和{{me}}是什么关系、这一天的处境或者变化。角色表中没有配角时输出空数组即可。
- beats：这一天值得被记住的事，1 到 5 件，按时间排，每件一句话，refs 写出处。
- moments：让人高兴的小确幸，最多 3 条，没有就给空数组。highlights：最关键的几段素材的短标。

只输出一个 JSON 对象：
{"title": "…", "logline": "…", "narrative": "…", "mood": "…", "themes": ["…"], "portrait": "…",
 "cast": [{"person": "{{P1}}", "call": "", "text": "…"}], "beats": [{"text": "…", "refs": ["d1"]}],
 "moments": [{"text": "…", "refs": ["d1"]}], "highlights": ["d1"]}"""

# ---------------------------------------------------------------- 第一步：立意

_STYLE_TASK = """【立意: 叙事文风确定与故事梗概确立】
本次任务不写正文，主要是为接下来的正文书写做铺垫，阅读相关素材后 决定叙事的文学风格和故事梗概
<<LEVEL>>
将下列字段以 JSON 格式输出。

1. material: 阅读素材后, 说明这段日子里{{me}}主要经历了什么, 素材的质量和数量如何, 和用户一起共渡这段时间的有谁，这段时间里发生了哪些事情，他们又是如何演进和变化的，用户本人是如何成长何经历的，用户在这段时间的状态如何 是否和平时不一样。
2. custom 中的 theme 和 conflict
   theme: 用来描述主旨，说明这段经历中的事件主线是什么，背景和上下文是什么，进展如何(可以有多个重要事件 按照重要程度决定细节程度和篇幅)。
   conflict: 描述{{me}} 在事件主线中的经历以及心态变化和成长。
   如果没有满足条件的事件主线输出空字符串即可。
3. topics 和 storylines
   topics是用户从用户的人生材料/事件中蒸馏得到的叙事书写主题, 为接下来的叙事定好梗概和骨架, 按照[抓大放小]的原则判断, 关注用户的人生经历而不是细枝末节的小事, refs中可以将引用到的材料填入。
   每条topic可以定一个weight, 来表示topic的重要程度。叙事会沿着n条主线+n条支线的形式推进,topic和storylines负责分别蒸馏出主题和故事线。
4. template 和 why
   根据素材内容、事件内容和上下文进行文风模板选择, 从[可选写法]中选择一个, why 中说明选择理由
5. plan
   根据已经选择了的文风模板和确定了的故事线、主题进行叙事的节奏和框架plan。将叙事拆分成多段进行plan(类似作文前的草稿或大纲), 每一段写以下几项:
   role: 是这一段的作用 比如开头、叙事主体、点题... 即这一段在文章中的地位和作用
   content: 这段的主要内容
   就和作文前的草稿一样, 段落负责根据素材和事件的内容特征列好大纲, 将叙事以合理的节奏进行设计和排布
6. custom 里其他字段说明
   - keep：一定要写进正文的二次加工素材原始内容(e.g. 人物原话)或细节, 最多 5 条, 每条注明应该放在第几段。二次加工后的原始内容可以经过润色, 去掉口水词、重复等语病, 但是不能曲解原本含义, 且改后需要完整、独立、可读。
     这里的选择原则是最能体现人物特征的、或者最能影响事件发展的金句 (如果没有可以不选)
   - cut：不能写进正文中的内容, 这里主要是防止我们将和事件、经历、主线毫无关系的小事也记录进正文, 防止人生经历的可读性降低 陷入细节地狱。但是注意, 撬动或影响事件/主线/用户人生经历的小事还是有记录必要的
   - terms：需要保留的专有名词, 最多 3 个, 每个专有名词配一句说明和解释
   - people：这一章里出现的重要角色，最多 5 个, person 写代号，没有代号的人结合上下文给他一个称呼(e.g. 同事、朋友...)，整章用这一个称呼来代指角色。
     who 写他是谁、和{{me}}是什么关系。arc 写他在这一章里的处境或者变化
   - tone：根据素材/事件内容判定叙事风格, 一句话说明即可。notes: 补充说明和其他要去, 最多 5 条
   - length：使用此字段来大致约束叙事的丰富度, 叙事的丰富度主要还是取决于素材/事件内容, 当内容本身高价值时, 应该使用大篇幅进行描写, 内容本身价值不高、较为平淡时, 描述篇幅较少
7. events 事件
   - 当附加素材中包含{{me}}的"人生事件"时, 可以结合人生事件和本章的素材内容来规划接下来的叙事节奏, 例如事件E1与本章内容高度相关, 应该定位叙事主线

[可选写法]：
<<CATALOG>>

人物的写法：用户本人写 {{me}}，有代号的人写代号，比如 {{P1}}，保持这个template(两对花括号保留)

只输出一个 JSON 对象：
{"material": "…",
 "custom": {"theme": "…", "conflict": "", "keep": ["…"], "cut": ["…"], "terms": [{"term": "…", "plain": "…"}],
            "people": [{"person": "{{P1}}", "who": "…", "arc": "…"}], "tone": "…", "length": 600, "notes": ["…"]},
 "topics": [{"topic": "…", "refs": ["c1"], "weight": "主要"}],
 "storylines": [{"line": "…", "weight": "主线", "topics": ["…"], "arc": "…"}],
 "template": "<写法 id>", "why": "…",
 "plan": [{"role": "开头", "content": "…", "mode": "概述", "length": 150}],
 "events": [{"event": "E1", "role": "主线"}]}"""


def _style_system(level: str) -> str:
    task = _STYLE_TASK.replace("<<LEVEL>>", _LEVEL[level][0]).replace("<<CATALOG>>", catalog())
    return "\n\n".join([_PURPOSE, OBSERVER, PROPORTION, _FOCUS, _EVENTS_USE, _LEVEL[level][1], task])


# ---------------------------------------------------------------- 第二步：落笔

_WRITE_TASK = """【叙事正文书写】
你负责根据一批素材和内容来进行用户的人生经历的叙事正文编写, 你将拿到的素材内容包括:
- 文风模板: 前置根据相同素材内容规划确立的叙事风格, 类似大纲或草稿
- 话题和故事线: 前置根据相同素材内容确立的叙事中的主要topic和storylines
- 段落规划: 前置根据相同素材内容确立的叙事的段落规划(参考即可)
- 其他定制化要求
- 素材原始内容
参考段落规划, 有节奏感的按照叙事节奏来从头到尾完成用户的人生经历叙事编写。叙事要抓住主要的脉络、框架, 像当代作家一样 用转折、因果等各种手法 将叙事以动人的方式展示出来
"""


def _write_system(level: str) -> str:
    extra = _EXTRA_DAY if level == "day" else _EXTRA_ROLLUP
    return "\n\n".join([_PURPOSE, OBSERVER_BRIEF, _WRITE_TASK, _EVENTS_USE, _LEVEL[level][1], _PRINCIPLES, extra])


# ---------------------------------------------------------------- 第三步：修正

REVISE_SYSTEM = "\n\n".join([_PURPOSE, OBSERVER_BRIEF, """【叙事正文的review和修正】
你是{{me}}的人生叙事的读者和文章编辑, 你负责review {{me}}的人生叙事正文, 根据提供给你的相关材料, 从内容准确度和叙事风格两个角度来进行校验和修正。
你将收到的材料包括:
- 叙事的文风模板
- 叙事设计到的话题(topic)和故事线(storyline)
- 叙事书写前的段落规划
- 叙事的定制化要求
- 根据用户人生全局维护的角色表
- 叙事标题
- 叙事正文
你需要检查的是叙事正文中的逻辑是否闭环自洽, 叙事节奏是否合理连贯; 你不能修改的是原始事实; 一句话总结就是 你就像一个文学家一样 负责对原始内容进行校验和润色。

通读正文, 依次检查以下的校验项, 每一项打 1 到 5 分。3 分表示有明显的问题, 4 分表示基本没问题, 5 分表示挑不出毛病。
- 叙事重心: 叙事内容是否可读, 是否足够明确想表达的内容和主旨
- 取舍: 按[抓大放小]的规则进行检查, 是否过度描写了和主线、叙事节奏无关的琐碎小事, 从而降低正文叙事的可读性
- 可读性: 按 [可读性校验] 的规则进行检查, 确保叙事正文足够通顺自然, 叙事节奏、过度、衔接、矛盾、冲突等写作手法运用得当
- 描述细节校验: 对于重要内容和场景, 细节描述是否足够完整和精彩, 是否对人物的描述也足够细节
- 叙事文风模板校验: 叙事的正文风格和规划时选定的写法是否一致

每一项的判断可选项如下:
- pass: 每一项表现都不错(4分以上)
- edit: 逐句修改, 修改内容不多时(不超过20句)可以进行逐句修改, origin中填写需要修改的原句, rewrite中填写修改后的新句
- rewrite: 正文内容完全不可用, 严重不达标时进行正文重写, 在narrative中重新写出重写后的正文
ps: a.如果叙事标题、logline也不符合[标题怎么起]的设计规范, 就直接在title, logline中填写修改后的新值, 否则保留空串即可; 
b.在issues 里每条写明每项的问题和其在正文中的具体位置

只输出一个 JSON 对象：
{"scores": {"叙事重心": 4, "取舍": 4, "可读性": 4, "描述细节校验": 4, "叙事文风模板校验": 4},
 "issues": ["…"], "decision": "pass", "edits": [{"origin": "…", "rewrite": "…"}], "narrative": "", "title": "", "logline": ""}""",
                            "\n\n".join(_PRINCIPLES_BASE)])

REVIEW_DIMS = ("叙事重心", "取舍", "可读性", "描述细节校验", "叙事文风模板校验")
DECISIONS = ("pass", "edit", "rewrite")
WEIGHTS = ("主要", "次要", "琐碎")

# 修正之后还有强信号的句子，交给修正阶段的模型只改那几句（writing_check.polish）
EDIT = edit_spec("life_timeline.revise", TASTE)

# ---------------------------------------------------------------- 渲染


def _render_day_segment(s: dict[str, Any]) -> str:
    head = f"[{s['ref']} · {s['line']}] {s['time']}" if s.get("line") else f"[{s['ref']}] {s['time']} · {s['material']}"
    if s.get("with"):
        head += f"（同时：{'、'.join(s['with'])}）"
    rows = [head, f"标题：{s['title']}"]
    if s.get("source"):
        rows.append(f"来源：{s['source']}")
    if s.get("directive"):
        rows.append(f"阅读重点：{s['directive']}")
    rows.append(f"概括：{s['summary']}")
    if s.get("points"):
        rows.append("要点：\n" + "\n".join(f"- {pt}" for pt in s["points"]))
    if s.get("text"):
        rows.append(f"原文：\n{s['text']}")
    return "\n".join(rows)


def _render_folded_index_run(run: list[dict[str, Any]]) -> str:
    """同一条素材线内连续多段 index（无原文）：折叠为紧凑脉络块，同时保留各段短标 cN 供关键节点引用。"""
    t_start = run[0]["time"].split("–")[0]
    t_end = run[-1]["time"].split("–")[-1]
    line_tag = f" · {run[0]['line']}" if run[0].get("line") else ""
    head = f"[{run[0]['ref']}–{run[-1]['ref']}{line_tag} · 连续事项概览] {t_start}–{t_end}"
    if run[0].get("source"):
        head += f"｜来源：{run[0]['source']}"
    items = []
    for s in run:
        pts = "；".join(s.get("points") or ()) or s["summary"]
        items.append(f"- [{s['ref']}] {s['time']} 《{s['title']}》：{pts}")
    return head + "\n" + "\n".join(items)


def _material_day(p: dict[str, Any]) -> str:
    parts = [f"这一天：{p['period']}（用户当地时间）", f"人物表：\n{p['persons']}"]
    if p.get("previous"):
        prev = p["previous"]
        lines = "\n".join(f"- {s['time']} {s['title']}：{s['summary']}" for s in prev["segments"])
        states = "\n".join(f"- {x['person']}：{x['text']}" for x in prev.get("state") or [])
        parts.append(f"前一个有内容的日子（{prev['period']}，只用来承接）：\n事实：\n{lines}"
                     + (f"\n那天结束时人的状态：\n{states}" if states else ""))
    lines_dir = p.get("lines") or []
    line_meta = {x["ref"]: x for x in lines_dir}
    if lines_dir:
        parts.append("当天的素材线目录：\n" + "\n".join(
            f"{x['ref']} {x['name']}（{x['material']}）" + (f" · 来自 {x['source']}" if x.get("source") else "")
            + f" · {x['span']}，{x['count']} 段\n   是什么：{x['what']}\n   怎么读：{x['how']}" for x in lines_dir))
    if p.get("events"):
        parts.append(p["events"])

    # 按素材线（Observation）分组依次输出，避免多条并发素材线错落跳线；同线内连续 index 段自动折叠
    grouped: dict[str, list[dict[str, Any]]] = {}
    for s in p["segments"]:
        grouped.setdefault(s.get("line") or "_", []).append(s)

    line_sections: list[str] = []
    for lref, seg_list in grouped.items():
        sec_parts: list[str] = []
        if lref in line_meta:
            lm = line_meta[lref]
            src_tail = f" · 来自 {lm['source']}" if lm.get("source") else ""
            sec_parts.append(f"=== 素材线 {lref}：{lm['name']}（{lm['span']}，共 {len(seg_list)} 段{src_tail}）===")
        first_ctx = seg_list[0].get("thread_context") or ""
        if first_ctx:
            sec_parts.append(f"【同会话前情】（更早的段，仅作前因承接，不要当作本段新发生的事）：\n{first_ctx}")

        idx = 0
        while idx < len(seg_list):
            cur = seg_list[idx]
            is_idx_only = cur.get("attention") == "index" and not cur.get("text")
            if is_idx_only:
                end_idx = idx + 1
                while end_idx < len(seg_list) and seg_list[end_idx].get("attention") == "index" and not seg_list[end_idx].get("text"):
                    end_idx += 1
                if end_idx - idx >= 2:
                    sec_parts.append(_render_folded_index_run(seg_list[idx:end_idx]))
                    idx = end_idx
                    continue
            sec_parts.append(_render_day_segment(cur))
            idx += 1
        line_sections.append("\n\n".join(sec_parts))

    parts.append("当天的观察片段（按素材线分组，每条素材线内按时间排列）：\n\n" + "\n\n".join(line_sections))
    return "\n\n".join(parts)


def _material_rollup(p: dict[str, Any]) -> str:
    # 上一级以下一级的“聚合线”为主：标题、一句话、情绪、母题、速写、配角、关键节点；正文附在后面用来核对事实
    # （只给提要时，模型会把不同日子的细节张冠李戴）
    def chapter(c: dict[str, Any]) -> str:
        beats = "\n".join(f"  · {b}" for b in c.get("beats") or [])
        cast = "；".join(c.get("cast") or [])
        return (f"[{c['ref']}] {c['period']} 《{c['title']}》 {c.get('logline') or ''}\n情绪：{c['mood'] or '—'}；"
                f"母题：{'、'.join(c['themes']) or '—'}\n主角速写：{c.get('portrait') or '—'}\n配角：{cast or '—'}\n"
                f"关键节点：\n{beats or '  · —'}\n正文（用来核对事实，不要复述）：\n{c['narrative']}")
    chapters = "\n\n".join(chapter(c) for c in p["children"])
    events = f"\n\n{p['events']}" if p.get("events") else ""
    return f"这一{p['level_name']}：{p['period']}\n\n人物表：\n{p['persons']}{events}\n\n下级各章（按时间排列）：\n\n{chapters}"


def _material(p: dict[str, Any]) -> str:
    return _material_day(p) if "segments" in p else _material_rollup(p)


def _lines(xs: list[str]) -> str:
    return "\n".join(f"- {x}" for x in xs) or "—"


def _plan_text(st: dict[str, Any]) -> str:
    topics = [f"[{t['weight']}] {t['topic']}（{'、'.join(t['refs']) or '—'}）" for t in st["topics"]]
    lines = [f"[{x['weight']}] {x['line']}：{x['arc']}；话题：{'、'.join(x['topics']) or '—'}" for x in st["storylines"]]
    plan = [f"第 {i} 段【{x['role']}】{x['mode']}，约 {x['length']} 字\n  写什么：{x['content']}"
            for i, x in enumerate(st["plan"], 1)]
    return f"【话题盘点】\n{_lines(topics)}\n\n【故事线】\n{_lines(lines)}\n\n【段落计划】\n{_lines(plan)}"


def _custom_text(c: dict[str, Any]) -> str:
    terms = [f"{t['term']}：{t['plain']}" for t in c["terms"]]
    people = [f"{x['person']}：{x['who']}" + (f"；{x['arc']}" if x["arc"] else "") for x in c["people"]]
    return (f"主旨（theme）：{c['theme']}\n矛盾（conflict）：{c['conflict'] or '—'}\n必须写的（keep）：\n{_lines(c['keep'])}\n"
            f"可以不写的（cut）：\n{_lines(c['cut'])}\n保留的专有名词（terms）：\n{_lines(terms)}\n人物（people）：\n{_lines(people)}\n"
            f"语气（tone）：{c['tone'] or '—'}\n目标字数（length）：{c['length']}\n其他要求（notes）：\n{_lines(c['notes'])}")


def _style_head(p: dict[str, Any]) -> str:
    st = p["style"]
    return (f"【写法】\n{STYLE_BY_ID[st['template']].pack()}\n\n{_plan_text(st)}\n\n"
            f"【定制化要求】\n{_custom_text(st['custom'])}")


def _render_write(p: dict[str, Any]) -> str:
    return f"{_style_head(p)}\n\n【全部素材】\n{_material(p)}"


def children_texts(p: dict[str, Any]) -> list[str]:
    """月、年的下一级正文：自动检查用它查有没有照抄下一级。"""
    return [c["narrative"] for c in p.get("children") or [] if c.get("narrative")]


def check_text(narrative: str, title: str, logline: str, against: list[str]) -> str:
    """自动检查的结果，给修正步骤看：每句一行，标强弱、规则和怎么改。"""
    rows = [(h, "正文") for h in scan(narrative, "prose", against)]
    rows += [(h, "标题") for h in scan(title, "title")] + [(h, "一句话") for h in scan(logline, "title")]
    if not rows:
        return "（没有命中）"
    return "\n".join(f"- [{'强' if h.strong else '弱'}]（{where}）{h.sentence}\n  问题是{h.rule}，出在“{h.match}”。{h.advice}"
                     for h, where in rows)


def _render_revise(p: dict[str, Any]) -> str:
    d = p["draft"]
    return (f"{_style_head(p)}\n\n【人物表】\n{p['persons']}\n\n【标题和一句话】\n标题：{d['title']}\n"
            f"一句话：{d.get('logline') or '—'}\n\n【正文】\n{d['narrative']}\n\n【自动检查】\n"
            + check_text(d["narrative"], d["title"], d.get("logline") or "", children_texts(p)))


# ---------------------------------------------------------------- 解析


def _str(v: Any) -> str:
    return str(v or "").strip()


def _strs(v: Any, cap: int) -> list[str]:
    return [str(x).strip() for x in (v or []) if str(x).strip()][:cap]


def _int(v: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, n))


def _refs_of(p: dict[str, Any]) -> set[str]:
    return {s["ref"] for s in p.get("segments", [])} | {c["ref"] for c in p.get("children", [])}


def _dicts(v: Any) -> list[dict[str, Any]]:
    return [x for x in v or [] if isinstance(x, dict)]


def _parse_style(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    template = _str(out.get("template"))
    if template not in STYLE_BY_ID:
        raise ValueError(f"template 只能是这些 id 之一：{'、'.join(STYLE_BY_ID)}")
    refs = _refs_of(p)
    topics = [{"topic": _str(t.get("topic")), "refs": [r for r in _strs(t.get("refs"), 10) if r in refs],
               "weight": _str(t.get("weight")) if _str(t.get("weight")) in WEIGHTS else "次要"}
              for t in _dicts(out.get("topics")) if _str(t.get("topic"))][:40]
    storylines = [{"line": _str(x.get("line")), "weight": "主线" if _str(x.get("weight")) == "主线" else "副线",
                   "topics": _strs(x.get("topics"), 20), "arc": _str(x.get("arc"))}
                  for x in _dicts(out.get("storylines")) if _str(x.get("line"))][:3]
    plan = [{"role": _str(x.get("role")), "content": _str(x.get("content")),
             "mode": "场景" if _str(x.get("mode")) == "场景" else "概述", "length": _int(x.get("length"), 30, 1500, 200)}
            for x in _dicts(out.get("plan")) if _str(x.get("content"))][:6]
    if not topics or not storylines or not plan:
        raise ValueError("缺少 topics（话题盘点）、storylines（故事线）或 plan（段落计划）")
    c = out.get("custom") if isinstance(out.get("custom"), dict) else {}
    if not _str(c.get("theme")):
        raise ValueError("custom 缺少 theme（这一章的主旨）")
    custom = {
        "theme": _str(c["theme"]), "conflict": _str(c.get("conflict")),
        "keep": _strs(c.get("keep"), 5), "cut": _strs(c.get("cut"), 15),
        "terms": [{"term": _str(t.get("term")), "plain": _str(t.get("plain"))}
                  for t in _dicts(c.get("terms")) if t.get("term") and t.get("plain")][:3],
        "people": [{"person": _str(x.get("person")), "who": _str(x.get("who")), "arc": _str(x.get("arc"))}
                   for x in _dicts(c.get("people")) if x.get("person")][:5],
        "tone": _str(c.get("tone")), "length": _int(c.get("length"), 100, 2000, sum(x["length"] for x in plan)),
        "notes": _strs(c.get("notes"), 5),
    }
    return {"material": _str(out.get("material")), "topics": topics, "storylines": storylines, "template": template,
            "why": _str(out.get("why")), "plan": plan, "custom": custom,
            "events": _events(out.get("events"), set(p.get("event_refs") or ()))}


ROLES = {"主线": "main", "副线": "side", "提及": "mention"}


def _events(v: Any, refs: set[str]) -> list[dict[str, str]]:
    """这一章写到的事件（叙事 ↔ 事件，internals/life-events.md）：只认输入里有的短标，一个事件一条；主线最多一个，多的降成副线。"""
    out, seen, main = [], set(), False
    for x in _dicts(v):
        ref, role = _str(x.get("event")), ROLES.get(_str(x.get("role")), "mention")
        if ref not in refs or ref in seen:
            continue
        if role == "main":
            role, main = ("side", main) if main else ("main", True)
        seen.add(ref)
        out.append({"event": ref, "role": role})
    return out


def _refs_items(v: Any, refs: set[str], cap: int) -> list[dict[str, Any]]:
    return [{"text": _str(m["text"]), "refs": [r for r in _strs(m.get("refs"), 10) if r in refs]}
            for m in _dicts(v) if _str(m.get("text"))][:cap]


def _cast(v: Any) -> list[dict[str, str]]:
    out = []
    for c in _dicts(v):
        if _str(c.get("text")):
            code = _str(c.get("person")).removeprefix("{{").removesuffix("}}")
            if code and code != "me":
                out.append({"person_id": code, "call": _str(c.get("call"))[:24], "text": _str(c["text"])[:200]})
    return out[:8]


def _common(out: dict[str, Any], refs: set[str], moments_cap: int, themes_cap: int) -> dict[str, Any]:
    narrative, title = _str(out.get("narrative")), _str(out.get("title"))
    if not narrative or not title:
        raise ValueError("缺少 narrative 或 title")
    return {"title": title[:32], "logline": _str(out.get("logline"))[:80], "narrative": narrative,
            "mood": mood_of(out.get("mood")), "themes": _strs(out.get("themes"), themes_cap),
            "portrait": _str(out.get("portrait"))[:300], "cast": _cast(out.get("cast")),
            "beats": _refs_items(out.get("beats"), refs, 6), "moments": _refs_items(out.get("moments"), refs, moments_cap),
            "highlights": [r for r in _strs(out.get("highlights"), 10) if r in refs]}


def mood_of(v: Any) -> str:
    """情绪只认词表里的词（MOODS），最多两个；不在词表里的丢掉，一个都不剩就是空串。"""
    words = [w for w in re.split(r"[、，,/；;\s]+", _str(v)) if w in MOODS]
    return "、".join(dict.fromkeys(words[:2]))


def _parse_day(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    refs = _refs_of(p)
    res = _common(out, refs, 3, 3)
    weights = {}
    for r, w in (out.get("weights") or {}).items():
        try:
            if r in refs:
                weights[r] = min(1.0, max(0.0, float(w)))
        except (TypeError, ValueError):
            continue
    res["weights"] = weights
    res["state"] = [{"person": _str(x.get("person")), "text": _str(x.get("text"))[:200]}
                    for x in _dicts(out.get("state")) if _str(x.get("person")) and _str(x.get("text"))][:5]
    return res


def _parse_rollup(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    return _common(out, _refs_of(p), 5, 5)


def _parse_revise(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    decision = _str(out.get("decision")).lower()
    if decision not in DECISIONS:
        raise ValueError("decision 只能是 pass / edit / rewrite")
    edits = [{"origin": _str(e.get("origin")), "rewrite": _str(e.get("rewrite"))}
             for e in _dicts(out.get("edits")) if _str(e.get("origin"))]
    narrative = _str(out.get("narrative"))
    if decision == "edit" and not edits:
        raise ValueError("decision 为 edit 时要在 edits 里给出逐句修改")
    if decision == "rewrite" and not narrative:
        raise ValueError("decision 为 rewrite 时要在 narrative 里给出完整的新正文")
    scores = {}
    for k, v in (out.get("scores") or {}).items():
        try:
            scores[str(k)] = min(5.0, max(1.0, float(v)))
        except (TypeError, ValueError):
            continue
    heads = {k: _str(out.get(k)) for k in ("title", "logline")}
    heads = {k: v for k, v in heads.items() if v and not any(h.strong for h in scan(v, "title"))}
    return {"decision": decision, "edits": edits[:24], "narrative": narrative, "scores": scores,
            "issues": _strs(out.get("issues"), 10), **heads}


def apply_review(narrative: str, review: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """修正的结论落到正文上：通过原样返回；整体重写用新正文；按句替换逐条找原句替换，找不到的跳过（计数）。"""
    info: dict[str, Any] = {"review": review["decision"]}
    if review["scores"]:
        info["score"] = round(sum(review["scores"].values()) / len(review["scores"]), 2)
    if review["decision"] == "rewrite":
        return review["narrative"], info
    if review["decision"] == "pass":
        return narrative, info
    text, applied = narrative, 0
    for e in review["edits"]:
        if e["origin"] in text:
            text, applied = text.replace(e["origin"], e["rewrite"], 1), applied + 1
    info["edits"] = f"{applied}/{len(review['edits'])}"
    return text.strip(), info


# ---------------------------------------------------------------- mock（确定性，单测和本地联调用）


def _mock_style(p: dict[str, Any]) -> dict[str, Any]:
    first = (p.get("segments") or p.get("children"))[0]
    return {"material": "", "template": STYLES[0].id, "why": "",
            "topics": [{"topic": first["title"], "refs": [first["ref"]], "weight": "主要"}],
            "storylines": [{"line": first["title"], "weight": "主线", "topics": [first["title"]], "arc": ""}],
            "plan": [{"role": "开头", "content": first["title"], "mode": "概述", "length": 300}],
            "custom": {"theme": first["title"], "conflict": "", "keep": [], "cut": [], "terms": [], "people": [],
                       "tone": "", "length": 300, "notes": []},
            "events": [{"event": r, "role": "主线" if i == 0 else "副线"} for i, r in enumerate(p.get("event_refs") or [])]}


def _mock_cast(p: dict[str, Any]) -> list[dict[str, str]]:
    """人物表里的配角（短代号）都算出场：像真实模型一样把他们写进 cast。"""
    toks = re.findall(r"^- (\{\{P\d+\}\})：", p.get("persons") or "", re.M)
    return [{"person": t, "call": "", "text": f"{t} 和{{{{me}}}}一起出现"} for t in toks]


def _mock_day(p: dict[str, Any]) -> dict[str, Any]:
    segs = p["segments"]
    cast = _mock_cast(p)
    return {"title": segs[0]["title"], "logline": segs[0]["title"],
            "narrative": "{{me}}的这一天：" + "；".join(f"{s['time']} {s['summary']}" for s in segs) + "。"
                         + "".join(f"\n{c['person']} 也在。" for c in cast),
            "mood": "", "themes": [], "portrait": "", "cast": cast,
            "beats": [{"text": s["title"], "refs": [s["ref"]]} for s in segs],
            "moments": [], "highlights": [segs[0]["ref"]], "weights": {s["ref"]: 0.5 for s in segs}}


def _mock_rollup(p: dict[str, Any]) -> dict[str, Any]:
    ch = p["children"]
    return {"title": f"{p['period']} 的日子", "logline": f"{p['period']} 的 {len(ch)} 章",
            "narrative": "{{me}}的这段日子：\n" + "\n".join(f"{c['period']}：{c['narrative'].splitlines()[0]}" for c in ch),
            "mood": "", "themes": [], "portrait": "", "cast": _mock_cast(p),
            "beats": [{"text": c["title"], "refs": [c["ref"]]} for c in ch],
            "moments": [], "highlights": [c["ref"] for c in ch[:3]]}


def _mock_revise(p: dict[str, Any]) -> dict[str, Any]:
    return {"decision": "pass", "edits": [], "narrative": "", "scores": {}, "issues": []}


# ---------------------------------------------------------------- 提示词
# 三个阶段（LifeTimelineModel.stages）各自在模型配置里配模型、思考强度和 max_tokens：文风确认要想清楚结构和取舍；落笔、修正照着计划做

STYLE_DAY, STYLE_MONTH, STYLE_YEAR = (
    PromptSpec(name="life_timeline.style", stage="life_timeline.style", system=_style_system(level), render=_material,
               parse=_parse_style, mock=_mock_style, temperature=0.5, max_tokens=32000)
    for level in ("day", "month", "year"))
DAY = PromptSpec(name="life_timeline.day", stage="life_timeline.write", system=_write_system("day"), render=_render_write,
                 parse=_parse_day, mock=_mock_day, temperature=0.7, max_tokens=24000)
MONTH, YEAR = (
    PromptSpec(name="life_timeline.rollup", stage="life_timeline.write", system=_write_system(level), render=_render_write,
               parse=_parse_rollup, mock=_mock_rollup, temperature=0.6, max_tokens=24000)
    for level in ("month", "year"))
REVISE = PromptSpec(name="life_timeline.revise", stage="life_timeline.revise", system=REVISE_SYSTEM, render=_render_revise,
                    parse=_parse_revise, mock=_mock_revise, temperature=0.4, max_tokens=16000)
