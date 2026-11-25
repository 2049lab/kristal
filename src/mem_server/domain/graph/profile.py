# PROMPT_FLAG: 1（画像提示词文件）
"""人物画像的结构（concepts §8.7）：两层。

- 底层 signs：有信号的时刻（他做的选择、反复出现的话和反应、表面和底下对不上的地方），每条带日期，只记事实；
- 上层几项（PROFILE_DIMENSIONS）：从信号里蒸馏出来的——他在把自己活成什么样的人、他怎么解释自己、别扭的地方、
  变化、和用户之间。上层不讲事，事只在 signs 里。
加一项上层 = 在 PROFILE_DIMENSIONS 里加一条：表不改。用户写过的项锁定（locked），模型不再覆盖；signs 只由服务写。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

TEXT, LIST, MBTI, SCORE = "text", "list", "mbti", "score"
SIGNS = "signs"
# 模型写中文，存储和对外用英文
# 提示词里的写法（2026-11-21 起：选择、重复、反常、逃避、言行不一）在前，给模型看以前的信号时用它；旧写法也认（存量和模型偶尔写旧词）
SIGN_KINDS = {"选择": "choice", "重复": "repeat", "反常": "unusual", "逃避": "unsaid", "言行不一": "gap",
              "反复": "repeat", "没说的": "unsaid", "言行之差": "gap"}
SIGNS_PER_UNIT = 6       # 一包材料（一种记忆类型的一个单元，如某一天的叙事）最多记几条信号【初值】
SIGNS_MAX = 40           # 一个人最多留几条信号，超了去掉最早的【初值】
SIGN_CHARS = 200         # 一条信号的存储上限（给模型的要求是 60 字以内）【初值】


# 压力指数的锚点（data-model StressIndex）：模型只给 0–100 的整数，档位名由代码按这里换算
STRESS_LEVELS: tuple[tuple[int, int, str, str], ...] = (
    (0, 20, "轻松", "没有明显的压力源或有明确ddl的外部目标、事件, 作息正常, 情绪松弛, 有余力做自己喜欢的事"),
    (21, 40, "平和", "有日常的工作和事项要处理, 但都在掌控中, 没有脱离掌控或用户能力, 或者时间紧迫的工作或事项, 节奏平和, 用户心态稳定"),
    (41, 60, "略有压力", "有明确的压力源(明确有截止日期的工作活事项、遇到的难题或卡点、人际关系中的困点), 会挂在心上念念不忘, 但凭借用户的能力还尚能应付"),
    (61, 80, "压力较大", "外部的压力源或用户的焦虑及内耗已经占据了用户的绝大部分注意力和时间, 身体或作息开始出现bad signal(睡眠不佳、头痛、饮食不佳), 情绪容易起伏, 明显需要宣泄和出口"),
    (81, 100, "严重透支", "外部压力源或用户的焦虑及内耗已经让用户濒临崩溃, 严重影响正常生活, 已经明显的作息问题或身体问题, 并且已经明显流露出无法坚持、痛苦不堪的情绪"),
)


@dataclass(frozen=True)
class ProfileDimension:
    key: str
    type: str            # text：一段话 / list：短语列表（现有的几项都是 text）
    label: str           # 中文名（给模型、文档看）
    guide: str           # 写什么
    user_only: bool = False      # 只有用户本人有
    others_only: bool = False    # 用户本人没有（如“和用户之间”）
    max_items: int = 6           # list 维度最多几条
    max_chars: int = 4000        # 存储的硬上限：上层是给人读的，不限字数，这里只防失控的输出


# 基础部分（人生快照里和记忆类型无关的那一层，concepts §8.7）：按 McAdams 的人格三层由外到内——
# 处境（他活在什么位置上）→ 性情（他通常是什么样的人）→ 在意与追求、张力（他想要什么、怕什么）→ 内核、他的说法、弧光（他怎么理解自己）
PROFILE_DIMENSIONS: tuple[ProfileDimension, ...] = (
    ProfileDimension("situation", TEXT, "处境", "描写他现在的生活, 处在人生的哪个阶段，人在哪里，做什么工作，身边最重要的人是谁，平时的生活节奏是什么样。"
                     "按照画像书写手法, 基于材料的事实进行理解和蒸馏, 禁止浮于表面, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华。写到“做什么工作、手上在推进什么事”就够了，某一天聊了什么、产品界面长什么样、做到第几步，这些细节不要写。不用说明证据或依据来源 只说结果和结论"),
    ProfileDimension("disposition", TEXT, "性格", "写他的性格、行事风格, 平时是什么样的人。他的说话风格，待人接物的方式; 不同处境, 比如人多的时候、和熟人在一起的时候、有压力的时候分别是什么样..."
                                                  "面对困难和低潮时的性格底色也需要描述: 观察他在面对苦难和压力时的应对方式, 比如是向外消化还是向内消化, 是直面困难还是急流勇退... 以此来确定他面临低谷和苦难时的性格底色"
                     "不用说明证据或依据来源 只说结果和结论, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华; 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 反复出现的表现更能印证他的性格"),
    ProfileDimension("emotional_state", TEXT, "情绪与压力", "写最近这段时间(几天到几周)他的情绪和压力指数, 观察这段时间里什么是他的外部压力源, 什么导致了他的内耗和焦虑, 什么占据了他绝大部分的注意力和时间, 他的休闲娱乐占比、身体和作息的正常程度...等信号来判定他在这段时间里的情绪和压力如何, 素材不足无法判断时输出空串即可"),
    ProfileDimension("stress_index", SCORE, "压力指数", "压力指数是一个(0,100)的整数，用于表述这段时间里用户的承压情况, 越接近 0 表示越轻松, 越接近 100 表示压力越大; 关键区间点说明: " + "; ".join(f"{lo}–{hi} {name}：{desc}" for lo, hi, name, desc in STRESS_LEVELS) + "。素材不足无法判断时输出空串即可"),
    ProfileDimension("pursuits", TEXT, "追求", "写他想要什么、恐惧什么。可以写他的目标，他看重的东西，他在意的人和事，他担心的事。"
                     "不用说明证据或依据来源 只说结果和结论, 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华;"),
    ProfileDimension("core", TEXT, "人物内核", "写他想把自己活成什么样的人，什么东西是他非常在意的人生锚点。不用说明证据或依据来源 只说结果和结论, 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华"),
    ProfileDimension("self_story", TEXT, "自我剖析", "尝试代入他的角色和立场, 通过对他的理解描述如果是他的话 会怎么解构和理解自己。不用说明证据或依据来源 只说结果和结论, 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华"),
    ProfileDimension("flaws", TEXT, "弱点与盲区", "认识论中提到人们存在[别人看得到、自己看不到]的认识盲区; 亚里士多德说美德是两种极端之间的中道，多数弱点其实是长处推过了头;  "
                                                  "从他的经历和画像、性格特点中得出他可能会让自己反复犯错和吃亏、尚未意识到的盲区 以及在人际交往、事项推进、生活中自己尚未意识到的性格弱点。荣格说人不是靠想象光明而觉醒，而是靠看见自己的阴影: 写盲区弱点是为了让这个人更完整, 而不是为了审判他。按照画像书写手法, 基于材料的事实进行理解和蒸馏, 禁止浮于表面, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华, 素材不足无法判断时输出空串即可"),
    ProfileDimension("tension", TEXT, "张力", "写他的矛盾和冲突, 他内心深处的冲突和挣扎。写他想要什么但又害怕什么。他的目标、野心, 他期望自己成为一个什么样的人 走在什么样的道路上, 现实和愿望之间的矛盾与冲突。不用说明证据或依据来源 只说结果和结论, 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华"),
    ProfileDimension("relating", TEXT, "关系模式", "写他在人际交往和生活中是什么样的人。例如参照依恋理论: 他在人际交往中习惯靠近还是保持距离, 需要的时候会不会开口求助, 发生冲突时是针尖对麦芒还是回避, 关系僵化时是冷战还是主动缓和... 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 禁止浮于表面, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华, 素材不足无法判断时输出空串即可", user_only=True),
    ProfileDimension("arc", TEXT, "人物弧光", "写他的变化、闪光点和人物弧光, 如果没有保持空串即可。不用说明证据或依据来源 只说结果和结论, 按照画像书写手法, 基于材料的事实进行理解和蒸馏, 不要基于零碎的事件和细节进行强行声明 要进行理解、推测和升华"),
    ProfileDimension("with_user", TEXT, "人物和主角的关系", "写他在和{{me}}的这段关系里是什么位置, 他如何看待{{me}}, 如何理解和{{me}}的关系, 如何和{{me}}相处, 有什么共同的目标、愿景; 有什么冲突、矛盾...",
                     others_only=True),
    ProfileDimension("mbti", MBTI, "MBTI 人格类型", "根据用户的人生经历和人生事件、言行推测得到的他的人格类型(见[MBTI 人格类型])", max_chars=600),
)
BY_KEY: dict[str, ProfileDimension] = {d.key: d for d in PROFILE_DIMENSIONS}
META = "_meta"   # 这一版的来路：{trigger: {memory_type, unit}, changed: [项]}
DERIVED = "derived"   # 来源：记忆类型用代码从自己的数据里算的节（不调模型，用户不能改）


def section_key(memory_type: str, key: str) -> str:
    """记忆类型声明的节在画像里的键：带记忆类型前缀、用下划线连接（如 life_timeline_experience），不同记忆类型的节互不覆盖
    （只有声明它的记忆类型能写）。不用点：模型会把带点的键当成路径写成嵌套对象，调用方取字段也容易出错。"""
    return f"{memory_type}_{key}"


def is_section(key: str) -> bool:
    """不是基础项、不是信号和 _meta 的，就是记忆类型的节。"""
    return key not in BY_KEY and key not in ("signs", META)
SOURCES = ("user", "imported", "inferred")


def dims_for(person_type: str) -> list[ProfileDimension]:
    is_user = person_type == "user"
    return [d for d in PROFILE_DIMENSIONS if not (d.user_only and not is_user) and not (d.others_only and is_user)]


_SENTENCE_END = re.compile(r"[。！？；](?:[”’」』）)])?")


_FULL_DATE = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日")
# 边界只看 ASCII（\w 会把汉字也算进去，“和2026-11-09都”就转不了）；版本号、id 里的不动
_ISO_DATE = re.compile(r"(?<![A-Za-z0-9_.-])(\d{4})-(\d{1,2})-(\d{1,2})(?![A-Za-z0-9_.-])")
_CJK = r"[\u4e00-\u9fff，。、；：！？“”（）]"
_CODE_SPACES = re.compile(rf"(?<={_CJK})[ \t]+(?=\{{\{{)|(?<=\}}\}})[ \t]+(?={_CJK})")


def tidy(text: str, year: int | None = None) -> str:
    """模型写的画像收个尾：日期统一写成“11 月 10 日”（和这一年不同的才带年份，“2025 年 3 月 2 日”）；
    人物代号和汉字之间不留空格（“{{me}} 讲” → “{{me}}讲”，否则渲染出来是“我 讲”）。"""
    def date(y: str | None, m: str, d: str) -> str:
        head = f"{int(y)} 年 " if y and (year is None or int(y) != year) else ""
        return f"{head}{int(m)} 月 {int(d)} 日"
    text = _ISO_DATE.sub(lambda m: date(m.group(1), m.group(2), m.group(3)), text or "")
    text = _FULL_DATE.sub(lambda m: date(m.group(1), m.group(2), m.group(3)), text)
    return _CODE_SPACES.sub("", text)


def clip(text: str, limit: int) -> str:
    """超长时截到上限以内最后一个完整的句子（。！？；，带上后面的右引号）；一个完整的句子都没有才退到逗号。
    不在人物代号 {{…}} 中间截断。正常情况下用不到：给模型的字数（words）远小于这个上限。"""
    if len(text) <= limit:
        return text
    head = text[:limit]
    opened = head.rfind("{{")
    if opened > head.rfind("}}"):        # 截点落在代号里：退到代号前面
        head = head[:opened]
    ends = [m.end() for m in _SENTENCE_END.finditer(head)]
    if ends:
        return head[:ends[-1]]
    cut = max(head.rfind(c) for c in "，、")
    return (head[:cut] if cut > 0 else head).rstrip("，、；")


def clean_value(dim: ProfileDimension, value: Any) -> Any:
    """按维度类型规整：text 是一段非空字符串，list 是去重的非空短语，mbti 是 MbtiType；不合格返回 None（不写）。"""
    if dim.type == MBTI:
        return clean_mbti(value)
    if dim.type == SCORE:
        return clean_score(value)
    if dim.type == TEXT:
        if isinstance(value, list):
            value = "；".join(str(v) for v in value if v)
        s = str(value or "").strip()
        return clip(s, dim.max_chars) or None
    items = value if isinstance(value, list) else ([value] if value else [])
    out = list(dict.fromkeys(clip(str(v).strip(), dim.max_chars) for v in items if str(v or "").strip()))
    return out[:dim.max_items] or None


def visible(profile: Mapping[str, Any] | None, person_type: str) -> dict[str, Any]:
    """对外的画像（最新一版人生快照）：基础部分（登记过、适用于这类人物的项，按登记顺序）、各记忆类型声明的节（键带前缀）、
    signs、这一版的来路 _meta。"""
    profile = profile or {}
    out = {d.key: profile[d.key] for d in dims_for(person_type) if isinstance(profile.get(d.key), dict)
           and profile[d.key].get("value") not in (None, "", [])}
    out.update({k: v for k, v in sorted(profile.items()) if is_section(k) and isinstance(v, dict)
                and v.get("value") not in (None, "", [])})
    if signs_of(profile):
        out[SIGNS] = profile[SIGNS]
    if isinstance(profile.get(META), dict):
        out[META] = profile[META]
    return out


def values_of(profile: Mapping[str, Any] | None, keys: Iterable[str] | None = None) -> dict[str, Any]:
    """只取上层的内容（给模型）：项 → value。signs 不在里面。"""
    want = set(keys) if keys is not None else None
    return {k: v["value"] for k, v in (profile or {}).items()
            if k != SIGNS and isinstance(v, dict) and v.get("value") not in (None, "", []) and (want is None or k in want)}


# ---------------- 底层：信号 ----------------

def signs_of(profile: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    entry = (profile or {}).get(SIGNS)
    return [dict(x) for x in (entry or {}).get("value") or [] if isinstance(x, dict)] if isinstance(entry, dict) else []


def clean_signs(raw: Any, day: str, source: str = "", unit: str = "") -> list[dict[str, Any]]:
    """模型从一包材料里挑的信号 → 存储的形状 {day, kind, what, source, unit}；类别不认识、内容为空的丢掉，
    最多 SIGNS_PER_UNIT 条。source、unit 是这包材料的来路（哪种记忆类型的哪个单元）。"""
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict):
            continue
        kind = SIGN_KINDS.get(str(x.get("kind") or "").strip()) or (
            str(x.get("kind")) if x.get("kind") in SIGN_KINDS.values() else None)
        what = clip(str(x.get("what") or "").strip(), SIGN_CHARS)
        if kind and what:
            out.append({"day": day, "kind": kind, "what": what, "source": source, "unit": unit})
    return out[:SIGNS_PER_UNIT]


def with_signs(profile: Mapping[str, Any] | None, signs: list[dict[str, Any]], now: str) -> dict[str, Any]:
    """把信号列表写回画像：按日期排、超过 SIGNS_MAX 去掉最早的；一条都没有就去掉这个键。"""
    out = {k: dict(v) for k, v in (profile or {}).items() if isinstance(v, dict) and k not in (SIGNS, META)}
    if isinstance((profile or {}).get(META), dict):
        out[META] = dict(profile[META])
    keep = sorted(signs, key=lambda x: x.get("day") or "")[-SIGNS_MAX:]
    if keep:
        out[SIGNS] = {"value": keep, "source": "inferred", "updated_at": now}
    return out


def of_unit(sign: Mapping[str, Any], source: str, unit: str) -> bool:
    return sign.get("source") == source and sign.get("unit") == unit


def replace_unit(signs: list[dict[str, Any]], source: str, unit: str, new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """这包材料（来源, 单元）名下的信号整体换成新的：同一个单元重跑不重复；新的为空就是删掉这一组。
    别的记忆类型、别的单元记下的信号不动。"""
    return [x for x in signs if not of_unit(x, source, unit)] + list(new)


def apply_distilled(old: Mapping[str, Any] | None, values: Mapping[str, Any], signs: list[dict[str, Any]] | None,
                    origin: tuple[str, str] | None, dims: Iterable[ProfileDimension], now: str,
                    derived: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """一次更新的结果写进画像（人生快照的下一版）：
    - 模型写的项（dims：基础部分 + 触发它的记忆类型声明的、由模型写的节）只改给了的，没给的照旧——“不改”是一种选择；锁定的不动；
      给了空串的是“材料撑不起、还看不出来”：这一项去掉（上一版可能是一句“目前只看到……”，不是画像内容）；
    - derived：触发它的记忆类型用代码算的节，整项替换（空就去掉）；
    - origin =（来源, 单元）不为空时，这一组信号换成 signs。
    有变化时记下这一版的来路（_meta）。返回 (新画像, 变了的项)。"""
    out = {k: dict(v) for k, v in (old or {}).items() if isinstance(v, dict)}
    changed = []
    for dim in dims:
        cur = out.get(dim.key) or {}
        if cur.get("locked"):
            continue
        if values.get(dim.key) == "":
            if dim.key in out:
                out.pop(dim.key)
                changed.append(dim.key)
            continue
        v = clean_value(dim, values.get(dim.key))
        if v is not None and cur.get("value") != v:
            out[dim.key] = {"value": v, "source": "inferred", "updated_at": now}
            changed.append(dim.key)
    for key, v in (derived or {}).items():
        cur = out.get(key) or {}
        if v in (None, "", [], {}):
            if key in out:
                out.pop(key)
                changed.append(key)
        elif cur.get("value") != v:
            out[key] = {"value": v, "source": DERIVED, "updated_at": now}
            changed.append(key)
    if origin is not None:
        before = signs_of(out)
        after = replace_unit(before, origin[0], origin[1], signs or [])
        if after != before:
            changed.append(SIGNS)
        out = with_signs(out, after, now)
    meta = (old or {}).get(META)
    if changed:
        meta = {"trigger": {"memory_type": origin[0], "unit": origin[1]} if origin else None, "changed": changed}
    if meta:
        out[META] = meta
    return out, changed


def clear_inferred(old: Mapping[str, Any] | None, now: str) -> dict[str, Any]:
    """信号一条都不剩了（这个人的话都被订正走了）：模型写的上层也去掉，用户锁定的留着。"""
    return {k: dict(v) for k, v in (old or {}).items() if isinstance(v, dict) and k != SIGNS and v.get("locked")}


def apply_update(old: Mapping[str, Any] | None, update: Mapping[str, Any], person_type: str, source: str,
                 now: str, lock: bool = False) -> tuple[dict[str, Any], list[str]]:
    """把一批维度的新值写进画像。模型写（source != user）时跳过 locked 的维度；用户写时锁定。
    update 里值为 None 的维度：用户写 = 清空并解锁；模型写 = 不动。返回 (新画像, 实际变化的维度)。"""
    out = {k: dict(v) for k, v in (old or {}).items() if isinstance(v, dict)}
    allowed = {d.key: d for d in dims_for(person_type)}
    changed = []
    for key, value in update.items():
        dim = allowed.get(key)
        if dim is None:
            continue
        cur = out.get(key) or {}
        if source != "user" and cur.get("locked"):
            continue
        if value is None:
            if source == "user" and key in out:
                out.pop(key)
                changed.append(key)
            continue
        v = clean_value(dim, value)
        if v is None:
            continue
        entry = {"value": v, "source": source, "updated_at": now}
        if lock or (source == "user"):
            entry["locked"] = True
        if cur.get("value") != v or cur.get("locked") != entry.get("locked"):
            out[key] = entry
            changed.append(key)
    return out, changed


def merge_two(keep: Mapping[str, Any] | None, gone: Mapping[str, Any] | None,
              now: str = "") -> tuple[dict[str, Any], list[str]]:
    """合并两人时的画像：信号合在一起；上层两边 locked 的都保留（保留的人优先），其余先取保留的人的。
    返回 (合并后的画像, 待重新蒸馏的项)：交给画像任务用合并后的信号重写。"""
    keep, gone = dict(keep or {}), dict(gone or {})
    out: dict[str, Any] = {}
    for key in dict.fromkeys([*keep, *gone]):
        if key == SIGNS:
            continue
        a, b = keep.get(key) or {}, gone.get(key) or {}
        if a.get("locked"):
            out[key] = dict(a)
        elif b.get("locked"):
            out[key] = dict(b)
        elif a:
            out[key] = dict(a)
        elif b:
            out[key] = dict(b)
    stale = [k for k, v in out.items() if not v.get("locked")]
    seen, signs = set(), []
    for x in [*signs_of(keep), *signs_of(gone)]:
        k = (x.get("source"), x.get("unit"), x.get("what"))
        if k not in seen:
            seen.add(k)
            signs.append(x)
    return with_signs(out, signs, now), stale


def locked_values(profile: Mapping[str, Any] | None) -> dict[str, Any]:
    """用户写的维度（模型只能照着，不能改）：维度 → 内容。"""
    return {k: v["value"] for k, v in (profile or {}).items() if k != SIGNS and isinstance(v, dict) and v.get("locked")}


# ---------------- MBTI 人格类型（data-model MbtiType） ----------------
# 四个维度的含义参照 Myers & Briggs Foundation 对偏好的定义（myersbriggs.org “The MBTI Preferences”）；
# 类型名、分组、一句话特点参照 16Personalities 中文版的人格类型目录（16personalities.com/ch/类型描述），改写成我们的说法。
# 这些都是固定说明，不让模型写；模型只判断每个维度偏哪一边、写依据。
MBTI_AXES: tuple[tuple[str, tuple[tuple[str, str, str, str], tuple[str, str, str, str]]], ...] = (
    ("EI", (("E", "Extraversion", "外向", "精力从和人、和外部世界打交道里来，注意力自然朝外，边做边想、边说边想"),
            ("I", "Introversion", "内向", "精力从自己的想法和内心世界里来，注意力自然朝内，先想清楚再说、再做"))),
    ("SN", (("S", "Sensing", "实感", "更信具体、实际、亲眼看到的事实和经验，关注眼前怎么落地"),
            ("N", "iNtuition", "直觉", "更看整体、联系和可能性，关注事情能变成什么、背后的意义"))),
    ("TF", (("T", "Thinking", "思考", "做决定先看客观逻辑、对错和因果，就事论事"),
            ("F", "Feeling", "情感", "做决定先看人和关系、自己和别人的感受与价值"))),
    ("JP", (("J", "Judging", "判断", "喜欢把事情定下来、按计划推进，有结论才踏实"),
            ("P", "Perceiving", "知觉", "喜欢保持开放、留余地，随新的信息和情况调整"))),
)
MBTI_GROUPS = {"NT": "分析家", "NF": "外交家", "SJ": "守卫者", "SP": "探索者"}
MBTI_TYPES: dict[str, tuple[str, str]] = {
    "INTJ": ("架构师", "富有想象力、善于战略思考，凡事先有通盘的计划，习惯把复杂的事理成一套体系再动手"),
    "INTP": ("逻辑学家", "爱发明、好钻研，对知识的渴望没有尽头，喜欢把一个想法拆开看它为什么成立"),
    "ENTJ": ("指挥官", "大胆、有想象力、意志坚定的带头人，总能找到出路，找不到就自己开一条"),
    "ENTP": ("辩论家", "聪明、好奇的思考者，喜欢接受智力上的挑战，常通过争论来检验想法"),
    "INFJ": ("提倡者", "安静而有分寸，却能鼓舞人，是不知疲倦的理想主义者，做事看重意义和原则"),
    "INFP": ("调停者", "有诗意、善良、乐于助人，总想为好的事出一份力，很在意事情是否合乎自己的价值"),
    "ENFJ": ("主人公", "有感染力、能鼓舞人的带头人，善于把人聚在一起，关心身边每个人的成长"),
    "ENFP": ("活动家", "热情、有创意、善于交际的自由灵魂，想法多，总能找到让人高兴的理由"),
    "ISTJ": ("物流师", "务实、看重事实，说到做到，可靠是他最大的标签"),
    "ISFJ": ("守护者", "忠诚、温暖，默默照顾身边的人，随时准备护着自己在乎的人"),
    "ESTJ": ("管理者", "出色的组织者，管事也管人，讲规矩、讲效率，喜欢把事情安排得井井有条"),
    "ESFJ": ("执政官", "富有同情心、善于交际、人缘好，总是乐于帮忙，在意大家相处得好不好"),
    "ISTP": ("鉴赏家", "大胆而务实的实践者，擅长摆弄工具和动手解决问题，喜欢弄明白东西是怎么运转的"),
    "ISFP": ("冒险家", "灵活、有魅力的艺术型人，乐于探索和体验新事物，跟着自己的感受和审美走"),
    "ESTP": ("企业家", "聪明、精力充沛、观察敏锐，享受有挑战、有刺激的生活，遇事先动起来再说"),
    "ESFP": ("表演者", "随性、活力十足、热情洋溢，有他在的地方很少冷场，享受当下"),
}


def mbti_group(t: str) -> str:
    return MBTI_GROUPS.get(t[1:3] if t[1] == "N" else t[1] + t[3], "")


def clean_mbti(value: Any) -> dict[str, Any] | None:
    """模型给的 {EI: {pick, why}, SN: …, TF: …, JP: …}（或已规整过的值）→ MbtiType。四个维度都要判断出来，有一个不合格就整项不要。"""
    if not isinstance(value, Mapping):
        return None
    given = value.get("axes")
    if isinstance(given, list):  # 已规整过的值（上一版）
        given = {str(a.get("axis")): a for a in given if isinstance(a, Mapping)}
    else:
        given = value
    axes = []
    for axis, poles in MBTI_AXES:
        x = given.get(axis)
        pick = str((x.get("pick") if isinstance(x, Mapping) else x) or "").strip().upper()[:1]
        pole = next((p for p in poles if p[0] == pick), None)
        if pole is None:
            return None
        why = clip(str(x.get("why") or "").strip(), 300) if isinstance(x, Mapping) else ""
        axes.append({"axis": axis, "pick": pole[0], "word": pole[1], "name": pole[2], "meaning": pole[3], "why": why})
    t = "".join(a["pick"] for a in axes)
    name, summary = MBTI_TYPES[t]
    return {"type": t, "name": name, "group": mbti_group(t), "summary": summary, "axes": axes}


def mbti_text(v: Mapping[str, Any]) -> str:
    """给人读、给模型看的一行：INTJ（架构师，分析家）：I 内向——…；N 直觉——…"""
    bits = "；".join(f"{a['pick']} {a['name']}" + (f"——{a['why']}" if a.get("why") else "") for a in v.get("axes") or [])
    return f"{v.get('type', '')}（{v.get('name', '')}，{v.get('group', '')}）：{bits}"


def display(value: Any) -> str:
    """画像一项的文字形式：一段话原样；列表用分号连；MBTI 写成一行。"""
    if isinstance(value, Mapping) and "type" in value and "axes" in value:
        return mbti_text(value)
    if isinstance(value, Mapping) and "score" in value:
        return f"{value['score']}（{value.get('level', '')}）"
    if isinstance(value, list):
        return "；".join(str(v) for v in value)
    return str(value or "")


def clean_score(value: Any) -> dict[str, Any] | None:
    """压力指数：模型给的整数（或上一版的 {score, level}）→ {score, level}；不是 0–100 的数就不要。"""
    v = value.get("score") if isinstance(value, Mapping) else value
    try:
        n = round(float(str(v).strip()))
    except (TypeError, ValueError):
        return None
    if not 0 <= n <= 100:
        return None
    return {"score": n, "level": next(name for lo, hi, name, _ in STRESS_LEVELS if lo <= n <= hi)}
