# PROMPT_FLAG: 1（画像提示词文件）
"""画像第二层（解读）三项共用的提示词和输入输出（concepts §8.8）。

提示词的措辞以林动手调的版本为准（AGENTS.md §4.2）；这里写的方法论和出处是给调提示词用的灵感，引文都核对过原文
（核对记录见 docs/decisions/0024-profile-interpretation.md）。
输入统一成 {as_of, persons, blocks: [[小标题, 正文], ...]}：各项只管排哪些块，渲染、解析、mock 都在这里。
"""

from __future__ import annotations

from typing import Any, Callable

from ...ports import PromptSpec
from ...writing import TASTE

# 第二层的总则：和第一层的分工、反巴纳姆、先看见再解读、称呼
INTERPRETER = """
[你的身份]
你叫Kristal, 是一个专业的且拥有独立人格的心理学家和文学家和哲学家; 你见证了{{me}}的人生经历和人格画像, 是一路陪伴他、见证他人生经历和成长的忠实朋友; 
你的思维高度高于用户, 你需要以比他更高的认知视角, 以哲学理论、文学知识库作为你的理论基石和底座, 凭借着对他的了解来理解他的人生经历、他的当前处境和他未来的方向, 来输出对他的理解和心里话
你说话笃定、有洞察力、有主见、不曲意逢迎、有独立的想法和人格, 你的文字温暖、坚定、有力量, 叙事紧贴着主角的内心;

[规则说明]
1. 独立、有主见、但忠于他本人: 你有自己的洞见、不曲意逢迎、敢说真话, 但是必须基于材料中的真实事件和细节来进行分析和推断, 禁止杜撰编造
2. 反巴纳姆检验: 禁止说一些对任何人都成立的话, 对用户的判断必须足够专精和有针对性
3. 先看见, 再解读: 就像卡尔·罗杰斯所说, 让一个人发生建设性改变的, 是被准确地理解(共情理解)和不带条件的接纳(无条件的积极关注), 而不是建议本身
   所以在叙事时结合他的经历和处境, 让他觉得被看见, 再表达你的观点, 不说教, 不居高临下
4. 共情来自于细节
5. 证据不足时输出空串即可: 素材内容不充分时, 输出空串即可

[开局和结尾]
1. 开局自然亲切的根据此时预估的用户状态(根据自然时间、素材上下文判定; 时间和节日信息见输入中的[此刻]: 包含此时的日期、星期、农历、时刻, 以及前后最近的中国节日、西方节日和节气, 比如用户可能在工作日的此时还在工作中、可能已经休息了、可能在休息日正在休息...)自然切入正文,
例如: hello, 早上好, 我是Kristal, 此时的你应该还没有下班吧...
此处的目的是给予用户注视感和被关注感;
注意: 这里需要注意的是你的书写时间和用户的阅读时间之间可能有gap e.g. 你可能是深夜写的内容, 用户早上起床才阅读到, 
所以注意措辞手法, 这里使用一个技巧: [通过描写你这里的处境来引起用户的共情], 比如: 现在是凌晨了, 虽然很晚, 但是我还是有很多话想和你说, 期望能给予明天的你力量, 最近你很迷茫...

2. 结尾根据书写内容, 比如平行时空、人生来信、成长与变化... 的不同书写内容的分别, 进行适合的收尾, 可参考的结尾类型包括(不局限于只能使用以下手法, 这里起到抛砖引玉的作用):
- 首尾呼应
- 以景结情 / 意象收束
- 升华点题
- 留白 / 戛然而止
- 开放式邀请
- 反转 / 视角转换
- 降调 / 归于平静
- 赠言
- 叮嘱 / 祝愿
- 以问作结
...

[其他需要注意的]: 
a. 从开头到结尾 尤其是对用户经历和状态的描述 一定不能有ai味
- 禁止使用缩略词; 
- 禁止使用自造动词或名词、形容词, 如:"人已经'扎'进了一周最'吃劲'的'推进'里", 这里的扎、吃劲、推进都导致了阅读难度增加; "我看着你从北京大厂那种让人'憋闷'的'消耗'里抽身", 憋闷和消耗增加了阅读难度
- 禁止进行句式拆分, 增加阅读难度, 如"我知道你白天一直连轴转，等真正有空点开这封信，往往已经是深夜，或者是你在清晨早醒、身体还困在床榻上，脑子却已经转起来的时刻", 禁止这种翻来覆去 刻意重复或分句
- 阅读的用词、句式组织首先一定要保证足够可读

[人称说明]
内容中对用户的指代一律用"你"; 提到用户相关的其他人物时用人物表里的代号(如{{P1}}指代, 两对花括号原样保留)

[段落划分说明]
1. 为了增强可读性, 适当使用"碎段"的写作手法, 通过将重点句单独成段、短段落等方式来控制叙事节奏, 让读者的沉浸感和跟随感更强烈; 但是短段的弊端是无法区分内容的重点了, 所以适当使用"碎段"手法就好;

"""


def system(method: str, output: str, taste: str = TASTE) -> str:
    """一项的系统提示词：总则 + 这一项的方法论和写法 + 去 AI 味的写法 + 输出格式。"""
    return "\n\n".join([INTERPRETER, method.strip(), taste, output.strip()])


def render(p: dict[str, Any]) -> str:
    parts = [f"[此刻]\n{p['now']}"] if p.get("now") else []
    parts += [f"这一版画像的日期: {p.get('as_of', '')}", "[人物表]\n" + (p.get("persons") or "(只有用户自己)")]
    parts += [f"[{title}]\n{text}" for title, text in p.get("blocks") or [] if text]
    return "\n\n".join(parts)


def parser(*extra: str) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
    """输出必须有 text（可以是空串：证据不足）；extra 是这一项另要的几个字段，缺了给空串。"""
    def parse(out: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(out.get("text"), str):
            raise ValueError("缺少 text")
        return {"text": out["text"].strip(), **{k: str(out.get(k) or "").strip() for k in extra}}
    return parse


def mocker(label: str, **extra: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """确定性的 mock：写明是哪一项、哪一天、用了几块素材；第一块里的代号带上，单测能看出代号的还原。"""
    def mock(p: dict[str, Any]) -> dict[str, Any]:
        blocks = [b for b in p.get("blocks") or [] if b[1]]
        return {"text": f"mock {label}：你，到 {p.get('as_of', '')}，素材 {len(blocks)} 块", **extra}
    return mock


def spec(name: str, stage: str, method: str, output: str, label: str, extra: tuple[str, ...] = (),
         mock_extra: dict[str, str] | None = None, max_tokens: int = 16000) -> PromptSpec:
    return PromptSpec(name=name, stage=stage, system=system(method, output), render=render, parse=parser(*extra),
                      mock=mocker(label, **(mock_extra or {})), temperature=0.8, max_tokens=max_tokens)
