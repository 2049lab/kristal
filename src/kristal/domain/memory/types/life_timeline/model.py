# PROMPT_FLAG: 1（画像提示词文件）
"""人生叙事 life_timeline（concepts §6.4、internals/pipeline.md §7）：年 / 月 / 日三级，日由 Segment、月由日、年由月写成。

只依赖通用的 Segment 和记忆结构：任何 kind 的素材进入观察层后都会自动成为叙事的线索，不需要改这里。
"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Callable, Literal, Sequence

from pydantic import BaseModel, Field

from .... import timeutil
from ....graph.directory import ME, PersonCard, PersonCodec
from ....graph.profile import BY_KEY
from ....models import EventStatus, LifeLevel, LinkStatus, LooseReason, MemoryType
from ....observation.catalog import note_of
from ....observation.model import SegmentChange
from ....errors import invalid_request
from ....ports import Generator
from ....writing_check import polish
from ...base import (RRF, InterpretationMaterial, MemoryModel, MemoryQuery, MemoryReader, ProfileMaterial, ProfileRequest,
                    ProfileSection, ProfileSubject,
                    RecallQuery, RecallRoute,
                    RecallScope)
from ...model import BuildInput, Candidate, InputSegment, MemoryDraft, MemoryRecord, UserKey
from .plan import PLAN
from .event_prompts import (ASSIGN, CATEGORY_NAMES, EDIT_EVENT, EDIT_STORY, EVENT, LINK_NAMES,
                                          NATURE_NAMES, OUTCOME_NAMES, STATUS_NAMES, STORY, TIDY)
from .events import (DORMANT_DAYS, EVENT_PREFIX, STORY_PREFIX, LifeChapterLink, event_of_unit, event_unit,
                                   events_view, from_ms, importance, story_unit)
from .prompts import (DAY, EDIT, MONTH, REVISE, STYLE_DAY, STYLE_MONTH, STYLE_YEAR, YEAR, apply_review,
                                    children_texts)

PRIMARY_TEXT_BUDGET = 100000   # 当天所有段的原文合计上限（字符），超出的段只给标题和概括【初值】
CONTEXT_SEGMENTS = 12           # 前一个有内容那天最多带几段摘要【初值】
PROFILE_RAW_CHARS = 80000       # 给画像供料：现场记录最多多少字【初值】
WEEKDAYS = "一二三四五六日"
EVENT_PROFILE_DIMS = ("situation", "pursuits", "core", "self_story", "tension")  # 写事件卡片时对照的人生快照几项


class LifeTimelineParams(BaseModel):
    # event：人生事件的梗概（internals/life-events.md）；不传问题时默认仍只读日叙事
    levels: list[Literal["day", "month", "year", "event"]] = Field(default_factory=lambda: ["day"], min_length=1)
    lookback_days: int = Field(7, ge=1, le=3650)


HEAT_FULL_SEGMENTS = 10  # 一天有这么多段，素材量算满【初值】


def heat(scores: Sequence[float], coverage: float) -> float:
    """一章有多“热”，0–1，日、月、年同一把尺子：0.8 × 最重要的 3 项的平均分 + 0.2 × 素材量（0–1）【初值】。
    原来是各段权重之和：段越多越大，跨天、跨月没法比。"""
    top = sorted((min(1.0, max(0.0, float(x))) for x in scores), reverse=True)[:3]
    peak = sum(top) / len(top) if top else 0.0
    return round(0.8 * peak + 0.2 * min(1.0, max(0.0, coverage)), 3)


def unit_of(level: LifeLevel, period: str) -> str:
    return f"{level}:{period}"


def split_unit(unit: str) -> tuple[LifeLevel, str]:
    level, period = unit.split(":", 1)
    return LifeLevel(level), period


_PERIOD_FORMATS = ((4, LifeLevel.YEAR, "%Y"), (7, LifeLevel.MONTH, "%Y-%m"), (10, LifeLevel.DAY, "%Y-%m-%d"))


def unit_of_period(period: str) -> str:
    """对外的周期（api.md §9：`2026` / `2026-11` / `2026-11-09`，格式决定层级）→ 工作单元；格式不对 400。"""
    for n, level, fmt in _PERIOD_FORMATS:
        if len(period) == n:
            try:
                datetime.strptime(period, fmt)
            except ValueError:
                break
            return unit_of(level, period)
    raise invalid_request(f"周期格式不对：{period}（应为 2026、2026-11 或 2026-11-09）")


CHAPTER_LEVELS = tuple(x.value for x in LifeLevel)


def _day_of(ms_: int | None) -> str:
    return from_ms(ms_).date().isoformat() if ms_ else ""


def _input_only(sources: Sequence[tuple[str, float]], segment_ids: Sequence[str]) -> list[tuple[str, float]]:
    """只作为承接、前情进了输入的段（前一天的段摘要、事件前情的记录）也记进来源，权重 0：指定条目的 deny / once
    按来源找用到这条原文的记忆（concepts §6.5），不记进来就挡不住。它们的配料表已经算进去了（context、extra_labels）。"""
    have = {s for s, _ in sources}
    return [(s, 0.0) for s in dict.fromkeys(segment_ids) if s not in have]


def _chapter_events(payload: dict[str, Any], inp: BuildInput) -> list[dict[str, str]]:
    """立意判定的“这一章写到的事件”：短标换回 event_id。"""
    refs = inp.extra.get("event_refs", {})
    return [{"event_id": refs[x["event"]], "role": x["role"]} for x in payload["style"].get("events", []) if x["event"] in refs]


def _clock(s: InputSegment) -> str:
    return f"{timeutil.hms(s.start_at, s.utc_offset)[:5]}–{timeutil.hms(s.end_at, s.utc_offset)[:5]}"


def _three_steps(gen: Generator, style_spec, write_spec, payload: dict[str, Any],
                 trace: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """立意 → 落笔 → 修正 → 定点改句（life_timeline_prompts 模块说明）。修正只改正文、标题和一句话，其余结构化字段沿用落笔的结果；
    修正之后正文、标题里还有去 AI 味的强信号，交给模型只改那几句（writing_check.polish）。
    返回（结果, 诊断）：诊断只有写法 id、修正结论、分数、替换计数和改句数，进 T4 日志。"""
    payload["style"] = gen.run(style_spec, payload, trace=trace)
    draft = gen.run(write_spec, payload, trace=trace)
    review = gen.run(REVISE, {**payload, "draft": draft}, trace=trace)
    text, info = apply_review(draft["narrative"], review)
    out = {**draft, "narrative": text or draft["narrative"], **{k: review[k] for k in ("title", "logline") if review.get(k)}}
    fixed, more = polish(gen, EDIT, {k: out.get(k) or "" for k in ("narrative", "title", "logline")}, trace,
                         children_texts(payload))
    return {**out, **{k: v for k, v in fixed.items() if v}}, {"style": payload["style"]["template"], **info, **more}


def _line_directory(segs: Sequence[InputSegment],
                    sources: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """当天的素材线目录：按第一次出现的先后编号 L1、L2……，每条写它是什么、来自哪里、怎么读、覆盖的时段。
    返回（目录, 段的短标 → 素材线短标）。多端同时录音、录音和运动记录并行时，模型靠它知道哪些段是同一时间的不同侧面。"""
    order: dict[str, list[InputSegment]] = {}
    for s in segs:
        order.setdefault(s.line, []).append(s)
    out, line_of = [], {}
    for i, (oid, xs) in enumerate(order.items(), 1):
        ref, note = f"L{i}", note_of(xs[0].kind, xs[0].subtype)
        line_of.update({s.ref: ref for s in xs})
        lo, hi = min(xs, key=lambda s: s.start_at), max(xs, key=lambda s: s.end_at)
        out.append({"ref": ref, "name": note.name, "material": xs[0].material, "source": sources.get(oid, ""),
                    "what": note.what, "how": note.how, "count": len(xs),
                    "span": f"{timeutil.hms(lo.start_at, lo.utc_offset)[:5]}–{timeutil.hms(hi.end_at, hi.utc_offset)[:5]}"})
    return out, line_of


def _concurrent(s: InputSegment, segs: Sequence[InputSegment], line_of: dict[str, str]) -> list[str]:
    """和这一段时间重叠的、别的素材线的段（短标）：同一条线的段前后相接，不算。"""
    return [x.ref for x in segs if line_of[x.ref] != line_of[s.ref] and x.start_at < s.end_at and s.start_at < x.end_at]


def _rollup_codes(children: Sequence[MemoryRecord]) -> list[str]:
    """上卷的输入里出现的人物：下级正文里的代号 + 下级配角速写里的人。"""
    return list(dict.fromkeys([*(c for ch in children for c in PersonCodec.codes_in(ch.content_template)),
                               *(x["person_id"] for ch in children for x in ch.data.get("cast", []))]))


def _last_day(children: Sequence[MemoryRecord]) -> date | None:
    """上卷时最后一个有叙事的日子（用户当地的日期）：日的周期就是日期；月取它目录里最后一天，没有目录时取月末。"""
    if not children:
        return None
    period = str(children[-1].data.get("period") or "")
    if len(period) == 10:
        return date.fromisoformat(period)
    days = [str(c.get("period") or "") for c in children[-1].data.get("children") or []]
    if days and len(days[-1]) == 10:
        return date.fromisoformat(days[-1])
    y, m = map(int, period.split("-")) if len(period) == 7 else (children[-1].end_at.year, children[-1].end_at.month)
    return date(y, m, monthrange(y, m)[1])


class TimelineRoute(RecallRoute):
    """按时间范围和层级取节点，按时间从近到远排名：没有问题时只走这一路。"""

    name = "timeline"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        levels = list(q.params.get("levels") or ["day"])
        recs = store.by_time(q.key, q.memory_type, scope.label_ids, q.time_lo, q.time_hi, levels, q.limit,
                             scope.exclude)
        recs.sort(key=lambda r: r.start_at, reverse=True)
        return [Candidate(r.memory_id, i + 1) for i, r in enumerate(recs)]


CHUNK_CHARS = 800       # 向量索引里正文一块最长多少字【初值】
CHUNK_MIN = 80          # 比它短的段落并到下一段【初值】


def _slices(text: str) -> list[str]:
    """按 CHUNK_CHARS 切长段落；切点落在人物代号 {{…}} 中间时退到它前面，不把代号切断。"""
    out, i = [], 0
    while i < len(text):
        j = min(len(text), i + CHUNK_CHARS)
        cut = text[i:j]
        if j < len(text) and cut.rfind("{{") > cut.rfind("}}"):
            j = i + cut.rfind("{{") or j
        out.append(text[i:j])
        i = j
    return out


def paragraphs(text: str) -> list[str]:
    """正文 → 段落块：按换行分段，过短的并到下一段，过长的按 CHUNK_CHARS 切。在模板（带人物代号）上切，
    写索引和精排时各自渲染，块的序号两边一致（不随名字长短变）。"""
    out: list[str] = []
    buf = ""
    for para in (p.strip() for p in text.splitlines()):
        if not para:
            continue
        buf = f"{buf}\n{para}" if buf else para
        if len(buf) >= CHUNK_MIN:
            out += _slices(buf)
            buf = ""
    if buf:
        if out and len(out[-1]) + len(buf) <= CHUNK_CHARS:
            out[-1] = f"{out[-1]}\n{buf}"
        else:
            out.append(buf)
    return out


MAX_EXACT_UNITS = 400   # 精确路一次最多取多少个工作单元【初值】
SEMANTIC_FANOUT = 4     # 语义路取 limit × 它个块，再按记忆聚合【初值】
PLAN_YEARS = 3          # 规划看近几年的年叙事【初值】
_ORDER = {LifeLevel.DAY: 0, LifeLevel.MONTH: 1, LifeLevel.YEAR: 2}


def _period_level(period: str) -> LifeLevel:
    return {4: LifeLevel.YEAR, 7: LifeLevel.MONTH}.get(len(period), LifeLevel.DAY)


def units_of_periods(periods: Sequence[str], levels: Sequence[str]) -> list[str]:
    """规划给的周期 → 要取的工作单元：同级就是它；月要日 → 这个月的每一天；年要月 → 12 个月；
    日要月 / 年、月要年 → 它所在的上一级。年要日（365 天）不展开，靠语义路。"""
    out: list[str] = []
    for p in periods:
        own = _period_level(p)
        for lv in (LifeLevel(x) for x in levels if x in CHAPTER_LEVELS):  # 事件没有周期，精确路不取
            if lv is own:
                out.append(unit_of(own, p))
            elif _ORDER[lv] > _ORDER[own]:
                out.append(unit_of(lv, p[:7] if lv is LifeLevel.MONTH else p[:4]))
            elif own is LifeLevel.MONTH and lv is LifeLevel.DAY:
                y, m = map(int, p.split("-"))
                out += [unit_of(lv, date(y, m, d).isoformat()) for d in range(1, monthrange(y, m)[1] + 1)]
            elif own is LifeLevel.YEAR and lv is LifeLevel.MONTH:
                out += [unit_of(lv, f"{p}-{m:02d}") for m in range(1, 13)]
    return list(dict.fromkeys(out))[:MAX_EXACT_UNITS]


def _in_scope(r: MemoryRecord, q: RecallQuery, scope: RecallScope, levels: Sequence[str]) -> bool:
    return (r.label_id in scope.label_ids and r.memory_id not in scope.exclude and r.level in levels
            and (q.time_lo is None or r.end_at >= q.time_lo) and (q.time_hi is None or r.start_at < q.time_hi))


class ExactRoute(RecallRoute):
    """规划给的周期 → 按工作单元精确取；按时间从近到远排名。"""

    name = "exact"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        levels = list(q.params.get("levels") or ["day"])
        units = units_of_periods(q.params.get("periods") or [], levels)
        if not units:
            return []
        recs = [r for r in store.of_units(q.key, q.memory_type, units) if _in_scope(r, q, scope, levels)]
        recs.sort(key=lambda r: r.time_key, reverse=True)
        return [Candidate(r.memory_id, i + 1) for i, r in enumerate(recs[:q.limit * SEMANTIC_FANOUT])]


class SemanticRoute(RecallRoute):
    """规划给的关键词（没有就用问题本身）→ 向量检索正文的块，按记忆聚合（取最高分）；hint 记下命中的块。"""

    name = "semantic"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        text = " ".join(q.params.get("keywords") or []) or (q.query or "")
        if not text:
            return []
        levels = list(q.params.get("levels") or ["day"])
        if q.params.get("planned") and "event" not in levels:
            levels.append("event")
        hits = store.semantic(q.key, q.memory_type, text, scope.label_ids, levels, q.limit * SEMANTIC_FANOUT,
                              q.time_lo, q.time_hi)
        best: dict[str, Any] = {}
        for h in hits:
            if h.memory_id not in scope.exclude and (h.memory_id not in best or h.score > best[h.memory_id].score):
                best[h.memory_id] = h
        order = sorted(best.values(), key=lambda h: -h.score)
        return [Candidate(h.memory_id, i + 1, h.score, str(h.chunk)) for i, h in enumerate(order)]


ONGOING_MAX = 5          # 快照里“正在经历的事”最多几件【初值】
MAJOR_IMPORTANCE = 0.7   # “重大事件清单”：重要程度不低于它的事件【初值】
JUNCTURE_MIN_IMPORTANCE = 0.75  # 解读的候选岔口：重要程度不低于它的重大事件【初值】
JUNCTURES_MAX = 5        # 候选岔口最多几个【初值】
INTERPRET_EVENTS_MAX = 20   # 给解读的重大事件最多几件【初值】
INTERPRET_VIEWS_MAX = 60    # 给解读的看法最多几条（最近的）【初值】
RECENT_LOOKBACK_DAYS = 7    # 给来信看最近多少天内的活跃日叙事【初值】
RECENT_ACTIVE_DAYS_MAX = 3  # 给来信最多带最近几个活跃日的生活切片【初值】


def _with_profiles(reader: MemoryReader, key: UserKey, codes: Sequence[str],
                   as_of: date | None) -> dict[str, PersonCard]:
    """人物卡片 + 用户本人 as_of 当天或之前的画像快照（concepts §8.7）。"""
    codes = list(dict.fromkeys([*codes, ME]))
    cards = reader.persons(key, codes)
    if as_of is None or not cards:
        return cards
    me = [c for c, card in cards.items() if card.is_user]
    got = reader.profiles(key, me, as_of) if me else {}
    return {c: replace(card, profile=got[c]) if got.get(c) else card for c, card in cards.items()}


def own_chars(text: str, tokens: frozenset[str] | set[str]) -> int:
    """段的正文每行 `[HH:MM:SS] {{代号}}：话`：这几个代号自己说了多少字。"""
    n = 0
    for line in (text or "").splitlines():
        if not line.startswith("[") or "] " not in line:
            continue
        who, sep, said = line.split("] ", 1)[1].partition("：")
        if sep and who in tokens:
            n += len(said.strip())
    return n


def _decode_cast(codec: PersonCodec, cast: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """模型写的配角（短代号）→ 存储（长代号）；这次输入里没有的人丢掉。"""
    out = []
    for c in cast:
        code = codec.long(c["person_id"])
        if code and code != "me":
            out.append({"person_id": code, "call": c["call"], "text": codec.decode(c["text"])})
    return out


class LifeTimelineModel(MemoryModel):
    narration = "third"  # 旁观者的第三人称小说体
    memory_type = MemoryType.LIFE_TIMELINE
    # 读哪些素材：先消费第一期已接入观察层的环境转写与音频，后续标准类型验证信噪比后再逐步放开
    sources = ("conversation/transcript.ambient", "media/audio")
    params_model = LifeTimelineParams
    default_limit = 20
    debounce_seconds = 1800
    # 立意、落笔（日和月、年上卷共用）、修正；读取时的检索规划
    stages = (STYLE_DAY.stage, DAY.stage, REVISE.stage, PLAN.stage, ASSIGN.stage, EVENT.stage, STORY.stage, TIDY.stage)
    wait_for_consumers = ("life_timeline.assign", "social_graph.extract")
    retrieval_task = "Given a question about someone's life, retrieve passages from their life story that answer it"
    assign_delay = 1800     # 段闭合后多久归事件（防抖：30 分钟里闭合的段一次归完）【初值】
    event_debounce = 300    # 事件被碰到后多久重写梗概【初值】
    story_debounce = 10800  # 梗概变了多久重写事件叙事（一个事件一天大约重写一次）【初值】
    story_min_days = 3      # 事件叙事的门槛：涉及几天以上【初值】
    story_min_importance = 0.6  # 或重要程度不低于它【初值】
    story_raw_budget = 30000    # 事件叙事给原文的预算（字）：先给转折点的段，再按分量【初值】
    event_raw_budget = 12000    # 梗概给原文的预算（字）：只有一句话的记录交代不清背景和来龙去脉，要看原文【初值】

    def __init__(self, debounce_seconds: float | None = None, assign_delay: float | None = None,
                 event_debounce: float | None = None, story_debounce: float | None = None):
        """人生事件线（internals/life-events.md）总是维护。事件的三个节奏不单独配置，按记忆重建防抖（KRISTAL_PIPELINE_DEBOUNCE_SECONDS，
        默认 1800 秒即 30 分钟）等比缩放：归事件 1 倍、梗概 1/6 倍、事件叙事 6 倍（默认即 30 分钟、5 分钟、3 小时）；单测、脚本可以直接给值。"""
        if debounce_seconds is not None:
            self.debounce_seconds = debounce_seconds
            self.assign_delay, self.event_debounce = debounce_seconds, debounce_seconds / 6
            self.story_debounce = 6 * debounce_seconds
        if assign_delay is not None:
            self.assign_delay = assign_delay
        if event_debounce is not None:
            self.event_debounce = event_debounce
        if story_debounce is not None:
            self.story_debounce = story_debounce
        self.followups = {"life_timeline.assign": self.assign_delay}

    def debounce(self, unit: str) -> float:
        if unit.startswith(STORY_PREFIX):
            return self.story_debounce
        return self.event_debounce if unit.startswith(EVENT_PREFIX) else self.debounce_seconds

    def change(self, record: MemoryRecord, typ: str) -> dict[str, Any]:
        """事件这一类的记忆不发 memory.*（调用方拿着 ID 去 life_timeline:get 取不到）：发 life_event.updated / deleted。"""
        eid = event_of_unit(record.unit)
        if eid is None:
            return super().change(record, typ)
        gone = typ == "memory.deleted" and record.unit.startswith(EVENT_PREFIX)  # 事件叙事被删（门槛之下）不是事件没了
        return {"type": "life_event.deleted" if gone else "life_event.updated", "event_id": eid}

    # ---------------- 生产 ----------------
    def affected_units(self, changes: Sequence[SegmentChange]) -> set[str]:
        """新段 → 开始时间在用户时区所在的那一天；作废的段 → 它原来所在的那一天。跨天的段挂在开始那天。"""
        return {unit_of(LifeLevel.DAY, timeutil.local_day(c.start_at, c.utc_offset).isoformat()) for c in changes}

    def parents(self, unit: str) -> set[str]:
        """日 → 月 → 年；事件的梗概 → 事件叙事。"""
        if unit.startswith(EVENT_PREFIX):
            return {story_unit(event_of_unit(unit))}
        if event_of_unit(unit):
            return set()
        level, period = split_unit(unit)
        if level is LifeLevel.DAY:
            return {unit_of(LifeLevel.MONTH, period[:7])}
        if level is LifeLevel.MONTH:
            return {unit_of(LifeLevel.YEAR, period[:4])}
        return set()

    def reads_memories(self, unit: str) -> bool:
        """月、年读下一级；事件读自己的记录（整理合并时 revision 不变），都不能按素材 revision 判“已是最新”。"""
        return bool(event_of_unit(unit)) or split_unit(unit)[0] is not LifeLevel.DAY

    def gather(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        if unit.startswith(EVENT_PREFIX):
            return self._gather_event(key, unit, reader)
        if unit.startswith(STORY_PREFIX):
            return self._gather_story(key, unit, reader)
        level, period = split_unit(unit)
        if level is LifeLevel.DAY:
            return self._gather_day(key, unit, date.fromisoformat(period), reader)
        if level is LifeLevel.MONTH:
            y, m = map(int, period.split("-"))
            units = [unit_of(LifeLevel.DAY, date(y, m, d).isoformat()) for d in range(1, monthrange(y, m)[1] + 1)]
        else:
            units = [unit_of(LifeLevel.MONTH, f"{period}-{m:02d}") for m in range(1, 13)]
        children = sorted(reader.memories(key, self.memory_type, units), key=lambda r: r.start_at)
        # 这个周期涉及的事：下级章节写到的事件（章节关系表），列这个周期里的记录和转折，前情只到周期开始之前
        lo = date.fromisoformat(f"{period}-01" if level is LifeLevel.MONTH else f"{period}-01-01")
        hi = date(lo.year, lo.month, monthrange(lo.year, lo.month)[1]) if level is LifeLevel.MONTH else date(lo.year, 12, 31)
        repo = reader.life_events()
        ids = [c.event_id for c in repo.chapters_of_memories(key.account_domain, key.user_id, [c.memory_id for c in children])] \
            if repo is not None and children else []
        extra, labels = self._events_input(key, reader, lo, hi, False, ids, {})
        # 月、年：画像取这个周期里最后一个有叙事的日子为止的快照（用户当地的日期，从下级的周期取，不按某个固定时区换算）
        return BuildInput(key, unit, children=tuple(children),
                          persons=_with_profiles(reader, key, _rollup_codes(children), _last_day(children)),
                          extra=extra, extra_labels=labels)

    # ---- 给人物画像供料：日叙事每次写成后，用这一天的叙事 + 他在场的段的现场记录 ----
    profile_guide = """你将拿到的材料是某一天的用户素材:
- 叙事: 这是基于用户这一天的真实经历写成的故事。
- 用户正在经历的事件: 可能没有此项, 这是基于用户的采集素材和他的人生履历记下来的他人生中一件一件持续在推进的事，带着前情、这一天的进展和事件之间的因果。
  可以通过事件看出用户在意什么、从他的人生经历看出来他是如何一步一步走到今天的。前情是以前的事，不要当成这一天的新证据。
- 章节目录、重大事件清单、他出现过的事件: 可能没有此项, 它们用来写"用户的人生经历" 和 "和用户一起经历的事" 这两节，不是这一天的新证据。
- 现场记录: 这是采集到的用户一天经历的真实录音转写，每一行的格式是“[时间] 说话人：转写语句”。原话最可靠，但转写会有错字，断句会乱，有时还会把话记到别人名下。
  如果一大段话明显不像是一个人说的，就不要当成他的话。只看这一页的主人说的那几行，别人说的话不要算到用户头上。
- 他在谈话里说起以前的事，要记成“说起某件事”，不要写成这一天发生的事。"""

    def profile_requests(self, unit: str, record: MemoryRecord) -> list[ProfileRequest]:
        """日叙事写成（每次重写都算）：仅更新用户本人（me）的深度心理画像；身边其他角色由 social_graph 维护。"""
        if event_of_unit(unit):
            return []
        level, _ = split_unit(unit)
        if level is not LifeLevel.DAY:
            return []
        return [ProfileRequest((ME,), unit)]

    def profile_input_version(self, key: UserKey, unit: str, reader: MemoryReader) -> str | None:
        """画像的材料都跟着这一天的日叙事走（叙事、它用到的段、涉及的事）：段变了叙事就重写，ID、生成依据的 revision、版本跟着变。
        日叙事已不存在（要撤回这一天的信号）时返回 None，交给画像任务读当前信号自行判断，不缓存“空输入已完成”。"""
        if event_of_unit(unit) or split_unit(unit)[0] is not LifeLevel.DAY:
            return None
        found = reader.memories(key, self.memory_type, [unit])
        return f"{found[0].memory_id}@{found[0].built_revision}@{found[0].version}" if found else None

    def profile_material(self, key: UserKey, unit: str, subject: ProfileSubject,
                         reader: MemoryReader) -> ProfileMaterial | None:
        if not subject.is_user or event_of_unit(unit):
            return None
        level, period = split_unit(unit)
        if level is not LifeLevel.DAY:
            return None
        day = date.fromisoformat(period)
        segs = sorted((s for s in reader.segments_on_day(key, day)
                       if not s.superseded and self.consumes(s.kind, s.subtype, s.owner_app_id)),
                      key=lambda s: (s.start_at, s.segment_id))
        if not segs:
            return None
        if sum(len(s.text or "") for s in segs) > PROFILE_RAW_CHARS:
            own = {s.segment_id: own_chars(s.text, subject.tokens) for s in segs}
            keep, n = set(), 0
            for s in sorted(segs, key=lambda s: -own[s.segment_id]):
                if keep and n + len(s.text or "") > PROFILE_RAW_CHARS:
                    continue
                keep.add(s.segment_id)
                n += len(s.text or "")
            segs = [s for s in segs if s.segment_id in keep]
        mems = reader.memories(key, self.memory_type, [unit])
        sections = [("叙事（别人写的转述）", mems[0].content_template)] if mems and mems[0].content_template else []
        repo = reader.life_events()
        ids = list(dict.fromkeys(x.event_id for x in repo.entries_on_day(key.account_domain, key.user_id, day))) \
            if repo is not None else []
        extra, _ = self._events_input(key, reader, day, day, True, ids, {})
        if extra.get("events"):  # 事件只是额外的结构化材料：叙事和现场记录照旧给（internals/life-events.md）
            sections.append(("涉及的事（系统整理的事件线）", extra["events"]))
        sections += self._experience_material(key, day, subject, reader)
        sections.append(("现场记录（语音转写的原话）", "\n".join(s.text or "" for s in segs)))
        return ProfileMaterial(day.isoformat(), f"{day.month} 月 {day.day} 日 星期{WEEKDAYS[day.weekday()]}",
                               tuple(sections))

    def _experience_material(self, key: UserKey, day: date, subject: ProfileSubject,
                             reader: MemoryReader) -> list[tuple[str, str]]:
        """写本人“人生经历”用的素材（只取这一天为止的）：这一生的章节目录和重大事件清单。"""
        if not subject.is_user:
            return []
        out: list[tuple[str, str]] = []
        chapters = self._chapter_lines(key, day, reader)
        if chapters:
            out.append(("这一生的章节目录（年、月叙事，到这一天为止）", "\n".join(chapters)))
        events = self._events_until(key, day, reader)
        major = [(e, c) for e, c in events if importance(e.attention, c.get("impact")) >= MAJOR_IMPORTANCE]
        if major:
            out.append(("重大事件清单（改写人生经历时都要提到）", "\n".join(
                f"- {c.get('title') or e.title}（{_day_of(e.first_ms)} 起，最近 {_day_of(e.last_ms)}）" for e, c in major)))
        return out

    def _chapter_lines(self, key: UserKey, day: date, reader: MemoryReader) -> list[str]:
        """这一生的章节目录：近几年的年、月叙事的标题和一句话，到这一天为止，按时间排。"""
        units = [unit_of(LifeLevel.YEAR, str(y)) for y in range(day.year - 3, day.year + 1)] + \
            [unit_of(LifeLevel.MONTH, f"{y}-{m:02d}") for y in range(day.year - 3, day.year + 1) for m in range(1, 13)
             if (y, m) <= (day.year, day.month)]
        chapters = sorted((m for m in reader.memories(key, self.memory_type, units)
                           if m.data.get("period", "9") <= day.isoformat()), key=lambda m: m.data.get("period", ""))
        return [f"- {m.data.get('period')}《{m.data.get('title', '')}》{m.data.get('logline', '')}" for m in chapters]

    # ---------------- 给画像的第二层（解读）供料（concepts §8.8、internals/profile.md §7） ----------------
    INTERPRETATION_GUIDES = {
        "chapters": "用户的人生经历中的对应年、月叙事的标题和一句话，是用户这段时间中的人生经历",
        "events": "用户的人生事件: 从前到后按照重要度从高到低的顺序排列",
        "views": "用户曾经表达或流露出的看法与观点",
        "junctures": "用户人生经历中重要的十字路口、人生分岔路口",
        "recent_days": "用户最近几天的真实生活场景节点、情绪与小确幸瞬间，用来捕捉当下的具体生活细节与烟火气",
    }

    def interpretation_material(self, key: UserKey, subject: ProfileSubject, kind: str, as_of: date,
                                reader: MemoryReader) -> InterpretationMaterial | None:
        """人生叙事能给解读的五类材料（只给本人，只用 as_of 当天为止的）：章节目录、重大事件、他说过的看法、候选的岔口、近期生活切片。"""
        if not subject.is_user:
            return None
        if kind == "chapters":
            title, lines = "用户人生经历中的年、月叙事", self._chapter_lines(key, as_of, reader)
        elif kind == "events":
            title, lines = "用户的人生事件(按时间排列)", self._major_event_lines(key, as_of, reader)
        elif kind == "views":
            title, lines = "用户曾经表达或流露出的看法与观点(按时间排列)", self._view_lines(key, as_of, reader)
        elif kind == "junctures":
            title, lines = "用户人生经历中重要的十字路口、人生分岔路口", self._juncture_cards(key, as_of, reader)
        elif kind == "recent_days":
            title, lines = "最近几天的真实生活现场与细节", self._recent_day_lines(key, as_of, reader)
        else:
            return None
        return InterpretationMaterial(kind, title, "\n".join(lines), self.INTERPRETATION_GUIDES[kind]) if lines else None

    def _recent_day_lines(self, key: UserKey, as_of: date, reader: MemoryReader) -> list[str]:
        units = [unit_of(LifeLevel.DAY, (as_of - timedelta(days=k)).isoformat())
                 for k in range(RECENT_LOOKBACK_DAYS, -1, -1)]
        recs = sorted((m for m in reader.memories(key, self.memory_type, units)
                       if m.data.get("period", "9") <= as_of.isoformat()),
                      key=lambda m: m.data.get("period", ""))[-RECENT_ACTIVE_DAYS_MAX:]
        blocks = []
        for m in recs:
            d = m.data or {}
            head = f"[{d.get('period', m.unit)}《{d.get('title', '')}》]"
            if d.get("mood"):
                head += f"（情绪：{d['mood']}）"
            lines = [head]
            if d.get("logline"):
                lines.append(f"概述：{d['logline']}")
            beats = [b.get("text", "").strip() for b in (d.get("beats") or [])[:6] if isinstance(b, dict) and b.get("text")]
            moments = [x.get("text", "").strip() for x in (d.get("moments") or [])[:4] if isinstance(x, dict) and x.get("text")]
            if beats:
                lines += [f"- 场景：{t}" for t in beats]
            elif m.content_template:
                lines.append(m.content_template[:600])
            if moments:
                lines += [f"- 生活瞬间：{t}" for t in moments]
            blocks.append("\n".join(lines))
        return ["\n\n".join(blocks)] if blocks else []

    def _major_event_lines(self, key: UserKey, as_of: date, reader: MemoryReader) -> list[str]:
        rows = [(e, c) for e, c in self._events_until(key, as_of, reader)
                if importance(e.attention, c.get("impact")) >= MAJOR_IMPORTANCE]
        return [f"- {e.title}（{NATURE_NAMES.get(e.nature, e.nature)} · {CATEGORY_NAMES.get(e.category, e.category)}；"
                f"{_day_of(e.first_ms)} 起，最近 {_day_of(e.last_ms)}；{self._status_text(e, as_of)}）：{c.get('summary', '')}"
                for e, c in rows[:INTERPRET_EVENTS_MAX]]

    @staticmethod
    def _status_text(e: Any, as_of: date) -> str:
        status, outcome = e.status_at(as_of + timedelta(days=1))
        return STATUS_NAMES.get(status, status) + (f" · {OUTCOME_NAMES.get(outcome, outcome)}" if outcome else "")

    def _view_lines(self, key: UserKey, as_of: date, reader: MemoryReader) -> list[str]:
        repo = reader.life_events()
        if repo is None:
            return []
        xs = [x for x in repo.loose(key.account_domain, key.user_id, None, INTERPRET_VIEWS_MAX * 2, [LooseReason.OPINION], True)
              if x.whose in ("me", "shared") and x.local_day <= as_of and x.what]
        return [f"- {x.local_day.isoformat()}：{x.what}" for x in sorted(xs[:INTERPRET_VIEWS_MAX], key=lambda x: x.created_ms)]

    def _juncture_cards(self, key: UserKey, as_of: date, reader: MemoryReader) -> list[str]:
        """候选岔口：重要程度够的事件里，有过状态转折（两次以上状态变化）、有结局或有转折点的；按重要程度和事后提起的次数排，
        最多 JUNCTURES_MAX 个。每个给：标题、性质、时间、状态变化、结局、梗概、转折点、之后又提起、相关的事。"""
        repo = reader.life_events()
        if repo is None:
            return []
        events = [(e, c) for e, c in self._events_until(key, as_of, reader)
                  if importance(e.attention, c.get("impact")) >= JUNCTURE_MIN_IMPORTANCE]
        if not events:
            return []
        entries: dict[str, list] = {}
        for x in repo.entries_of(key.account_domain, key.user_id, [e.event_id for e, _ in events]):
            if x.local_day <= as_of:
                entries.setdefault(x.event_id, []).append(x)
        scored = []
        for e, c in events:
            log = [x for x in e.status_log if x.get("day", "") <= as_of.isoformat()]
            xs = entries.get(e.event_id, [])
            turns = [x for x in xs if x.milestone]
            recalled = [x for x in xs if str(x.mode) == "recalled"]
            if len(log) < 2 and not any(x.get("outcome") for x in log) and not (turns and recalled):
                continue
            scored.append((importance(e.attention, c.get("impact")) + 0.05 * len(recalled), e, c, log, turns, recalled))
        scored.sort(key=lambda r: -r[0])
        scored = scored[:JUNCTURES_MAX]
        titles = {e.event_id: e.title for _, e, *_ in scored}
        links = [x for x in repo.links_of(key.account_domain, key.user_id, list(titles)) if x.status == LinkStatus.ACTIVE]
        others = repo.get_many(key.account_domain, key.user_id,
                               [i for x in links for i in (x.from_event_id, x.to_event_id) if i not in titles])
        name = {**{i: e.title for i, e in others.items()}, **titles}
        cards = []
        for _, e, c, log, turns, recalled in scored:
            lines = [f"[{e.title}]（{NATURE_NAMES.get(e.nature, e.nature)} · {CATEGORY_NAMES.get(e.category, e.category)}；"
                     f"{_day_of(e.first_ms)} 起，最近 {_day_of(e.last_ms)}；现在：{self._status_text(e, as_of)}）"]
            if c.get("summary"):
                lines.append(f"梗概：{c['summary']}")
            if log:
                lines.append("状态变化：" + " → ".join(
                    f"{x['day']} {STATUS_NAMES.get(x['status'], x['status'])}"
                    + (f"（{OUTCOME_NAMES.get(x['outcome'], x['outcome'])}）" if x.get("outcome") else "") for x in log))
            lines += [f"转折点：{x.local_day.isoformat()} {x.fact}" for x in sorted(turns, key=lambda x: x.start_ms)[:5]]
            if recalled:
                lines.append(f"之后又提起：{len(recalled)} 次（" + "、".join(
                    dict.fromkeys(x.local_day.isoformat() for x in sorted(recalled, key=lambda x: x.start_ms))) + "）")
            rel = [f"{LINK_NAMES.get(x.kind, x.kind)}：{name.get(x.to_event_id if x.from_event_id == e.event_id else x.from_event_id, '')}"
                   for x in links if e.event_id in (x.from_event_id, x.to_event_id)]
            if rel:
                lines.append("相关的事：" + "；".join(r for r in rel if not r.endswith("：")))
            cards.append("\n".join(lines))
        return ["\n\n".join(cards)] if cards else []

    def _events_until(self, key: UserKey, day: date, reader: MemoryReader) -> list[tuple[Any, dict[str, Any]]]:
        """这一天之前开始的事件和它的梗概（没有梗概的不算），按开始时间排。"""
        repo = reader.life_events()
        if repo is None:
            return []
        evs = [e for e in repo.list(key.account_domain, key.user_id, [], [], None, None, "first_asc", None, 500)
               if e.first_ms is not None and _day_of(e.first_ms) <= day.isoformat()]
        cards = {m.data.get("event_id"): m.data for m in reader.memories(key, self.memory_type,
                                                                          [event_unit(e.event_id) for e in evs])}
        return [(e, cards[e.event_id]) for e in evs if e.event_id in cards]

    def profile_sections(self, subject: ProfileSubject) -> list[ProfileSection]:
        """人生快照里人生叙事负责的两节（仅用户本人）：人生经历（模型写）+ 正在经历的事（代码从事件线算）。"""
        if not subject.is_user:
            return []
        return [ProfileSection("experience", "人生经历", "model",
                               "按阶段写他的人生经历和重大转折或变化。越早的阶段写得越概括，越近的写得越具体。阶段按“这一生的章节目录”来分，"
                               "“重大事件清单”里的事都要提到。只写他自己的经历，而且要忠实材料, 例如他谈到的公司不等于他待过的公司，别人讲的履历也不是他的履历或经历，但是他基于此的反馈、共鸣是他的真实感受。"
                               "材料不足、无法推断不出来的早年经历不用写即可, 不要写“材料中提及”“不明”“更早的经历材料里没有”这样说明材料情况的话。"
                               "这一节以前写过的话，只改这次材料影响到的变更部分，别的按照上一版内容保持即可，但是注意修改也要保持叙事连贯通顺。只有改变了他人生走向的事，才算这一节的新认识"),
                ProfileSection("ongoing", "正在经历的事", "code", compute=self._ongoing)]

    def _ongoing(self, key: UserKey, unit: str, subject: ProfileSubject, reader: MemoryReader, as_of: date) -> list:
        """“正在经历的事”：as_of 那天还没结束的事件（状态按 status_log 取那天的：酝酿、进行中、搁置；满 30 天没有记录的沉寂不算），
        按重要程度、最近活跃排，最多 ONGOING_MAX 件；每件标题、状态、开始日期、那天为止最近一条进展。配角只算他在配角名单里的。
        不调模型：事件线就是这份信息的事实来源。"""
        repo = reader.life_events()
        if repo is None:
            return []
        events = self._events_until(key, as_of, reader)
        if not subject.is_user:
            events = [(e, c) for e, c in events if set(c.get("cast", [])) & subject.codes]
        entries: dict[str, list] = {}
        for x in repo.entries_of(key.account_domain, key.user_id, [e.event_id for e, _ in events]):
            if x.local_day <= as_of:
                entries.setdefault(x.event_id, []).append(x)
        rows = []
        for e, c in events:
            xs = entries.get(e.event_id)
            if not xs:
                continue
            status, _ = e.status_at(as_of + timedelta(days=1))
            if status not in (EventStatus.BREWING, EventStatus.ACTIVE, EventStatus.PAUSED):
                continue
            last = max(xs, key=lambda x: x.start_ms)
            if (as_of - last.local_day).days > DORMANT_DAYS:
                continue
            rows.append((importance(e.attention, c.get("impact")), last.start_ms, {
                "event_id": e.event_id, "title": e.title, "status": status.value, "since": min(x.local_day for x in xs).isoformat(),
                "latest": last.fact, "latest_day": last.local_day.isoformat()}))
        rows.sort(key=lambda r: (-r[0], -r[1]))
        return [r[2] for r in rows[:ONGOING_MAX]]

    def chapter_links(self, record: MemoryRecord) -> list[LifeChapterLink] | None:
        """叙事的一章写到了哪些事件（立意时判定，存在 data.events）→ 章节关系表的行；事件、事件叙事不是章节，返回 None。"""
        if record.level not in CHAPTER_LEVELS:
            return None
        return [LifeChapterLink(record.memory_id, x["event_id"], record.account_domain, record.user_id, record.unit,
                                x["role"], int(record.start_at.timestamp() * 1000)) for x in record.data.get("events", [])]

    def aliases(self, record: MemoryRecord) -> dict[str, str]:
        return {c["person_id"]: c["call"] for c in record.data.get("cast", []) if c.get("call")}

    def ready(self, key: UserKey, unit: str, reader: MemoryReader) -> bool:
        """日：这一天的素材线都闭合了、且声明的上游消费者（归事件、社交图谱提取）都处理完这天的段才写；月、年、事件随时可以。"""
        if event_of_unit(unit):
            return True
        level, period = split_unit(unit)
        if level is not LifeLevel.DAY:
            return True
        day = date.fromisoformat(period)
        return reader.open_threads(key, day, self.consumes) == 0 and self.events_assigned(key, day, reader)

    def wait_reason(self, key: UserKey, unit: str, reader: MemoryReader) -> str:
        if event_of_unit(unit) or split_unit(unit)[0] is not LifeLevel.DAY:
            return ""
        day = date.fromisoformat(split_unit(unit)[1])
        out = []
        if (n := reader.open_threads(key, day, self.consumes)):
            out.append(f"还开着的素材线 {n} 条")
        segs = [s for s in reader.segments_on_day(key, day) if self.consumes(s.kind, s.subtype, s.owner_app_id)]
        if segs:
            top = max(s.revision for s in segs)
            for consumer, cur in self.lagging_consumers(key, top, reader):
                out.append(f"等待上游 {consumer}：游标 {cur}，这一天的段最大 revision {top}")
        return "；".join(out)

    def events_assigned(self, key: UserKey, day: date, reader: MemoryReader) -> bool:
        """这一天的段是否已被所有已启用的上游消费者（归事件、社交图谱提取）处理完。"""
        segs = [s for s in reader.segments_on_day(key, day) if self.consumes(s.kind, s.subtype, s.owner_app_id)]
        if not segs:
            return True
        return not self.lagging_consumers(key, max(s.revision for s in segs), reader)

    def _gather_day(self, key: UserKey, unit: str, day: date, reader: MemoryReader) -> BuildInput:
        # 段落库时已按自己的时区算好挂在哪一天（Segment.local_day），直接按这一天取
        segs = [s for s in reader.segments_on_day(key, day) if self.consumes(s.kind, s.subtype, s.owner_app_id)]
        segs.sort(key=lambda s: (s.start_at, s.seq, s.segment_id))
        primary, budget = [], PRIMARY_TEXT_BUDGET
        share = budget // max(1, len(segs))
        for i, s in enumerate(segs, 1):
            text = s.text if len(s.text) <= max(share, 2000) else s.text[:max(share, 2000)] + "……"
            if budget <= 0:
                text = ""
            budget -= len(text)
            primary.append(InputSegment.of(f"c{i}", s, reader.material(s), text))
        context: list[InputSegment] = []
        if segs:
            # 承接只看前一个有内容那天的素材摘要，不看那天写好的叙事：配料表不逐日累积，错误不跨天传递（§6.4）
            before = reader.segments_before(key, segs[0].start_at, CONTEXT_SEGMENTS * 3)
            days = [s.local_day for s in before]
            prev_day = max((d for d in days if d < day), default=None)
            prev = [s for s, d in zip(before, days) if d == prev_day][-CONTEXT_SEGMENTS:]
            context = [InputSegment.of(f"p{i}", s, reader.material(s), "") for i, s in enumerate(prev, 1)]
        # 承接的第二类信息：前一天叙事结束时人的状态（只取这个结构化字段，不取正文）；前一天变了不级联重写（next-steps 待讨论）
        prev_mem = reader.memories(key, self.memory_type, [unit_of(LifeLevel.DAY, prev_day.isoformat())]) \
            if segs and prev_day else []
        # 今天涉及的事：今天有记录的事件，前情只到昨天（记录、状态、关系都按日期截断，不用以后才知道的事）
        repo = reader.life_events()
        ids = list(dict.fromkeys(x.event_id for x in repo.entries_on_day(key.account_domain, key.user_id, day))) \
            if repo is not None and segs else []
        extra, labels = self._events_input(key, reader, day, day, True, ids, {s.segment_id: p.ref for s, p in zip(segs, primary)})
        codes = [c for s in (*primary, *context) for c in s.persons] + extra.get("codes", [])
        # 日：画像取前一天为止的快照——这一天的快照是用这一天的叙事写的，不能反过来当它的背景
        return BuildInput(key, unit, primary=tuple(primary), context=tuple(context), children=tuple(prev_mem),
                          persons=_with_profiles(reader, key, codes, day - timedelta(days=1) if segs else None),
                          lines=reader.lines(key, segs) if segs else {}, extra=extra, extra_labels=labels)

    def _events_input(self, key: UserKey, reader: MemoryReader, lo: date, hi: date, day: bool, ids: Sequence[str],
                      ref_of_segment: dict[str, str]) -> tuple[dict[str, Any], tuple]:
        """(extra, 前情记录的出处段的配料表)。extra：events（渲染好的“涉及的事”）、event_refs（短标 → event_id）、codes。"""
        repo = reader.life_events()
        if repo is None or not ids:
            return {}, ()
        d, u = key.account_domain, key.user_id
        events = {k: e for k, e in repo.get_many(d, u, ids).items() if not e.deleted and not e.merged_into}
        if not events:
            return {}, ()
        entries = [x for x in repo.entries_of(d, u, list(events)) if x.local_day <= hi]
        links = repo.links_of(d, u, list(events))
        others = repo.get_many(d, u, [x for l in links for x in (l.from_event_id, l.to_event_id) if x not in events])
        allev = {**{k: e for k, e in others.items() if not e.deleted and not e.merged_into}, **events}
        links = [l for l in links if l.from_event_id in allev and l.to_event_id in allev]
        view = events_view(lo, hi, allev, {}, entries, links, ref_of_segment, day)  # 标题取事件表里的（唯一一份）
        if not view.text:
            return {}, ()
        prior = [s for s in reader.segments_by_ids(key, view.prior_segments, light=True) if not s.superseded]
        codes = sorted({c for c in PersonCodec.codes_in(view.text)})
        return ({"events": view.text, "event_refs": view.refs, "codes": codes, "prior_segments": [s.segment_id for s in prior]},
                tuple(s.label for s in prior))

    def generate(self, inp: BuildInput, gen: Generator, trace: str = "-") -> list[MemoryDraft]:
        if inp.empty:
            return []
        if inp.unit.startswith(EVENT_PREFIX):
            return [self._event(inp, gen, trace)]
        if inp.unit.startswith(STORY_PREFIX):
            return [self._story(inp, gen, trace)]
        level, period = split_unit(inp.unit)
        return [self._day(inp, period, gen, trace) if level is LifeLevel.DAY else
                self._rollup(inp, level, period, gen, trace)]

    def _day(self, inp: BuildInput, period: str, gen: Generator, trace: str) -> MemoryDraft:
        segs = inp.primary
        codec = PersonCodec([c for s in (*segs, *inp.context) for c in s.persons],
                            {c: n for s in segs for c, n in s.person_hints}, inp.persons)
        d = date.fromisoformat(period)
        lines, line_of = _line_directory(segs, inp.lines)
        payload: dict[str, Any] = {
            # 日期和星期直接给全（含“本月第几个星期几”），模型不用自己推算（推算常错）
            "period": f"{period} 星期{WEEKDAYS[d.weekday()]}（{d.month} 月的第 {(d.day - 1) // 7 + 1} 个星期{WEEKDAYS[d.weekday()]}）",
            "lines": lines,
            "segments": [{"ref": s.ref, "line": line_of[s.ref], "time": _clock(s), "material": s.material,
                          "title": s.title, "summary": s.summary, "text": s.text,
                          "with": _concurrent(s, segs, line_of)} for s in segs],
            "events": inp.extra.get("events", ""), "event_refs": list(inp.extra.get("event_refs", {})),
        }
        if inp.context:
            c0 = inp.context[0]
            payload["previous"] = {"period": timeutil.local_day(c0.start_at, c0.utc_offset).isoformat(),
                                   "segments": [{"time": _clock(s), "title": s.title, "summary": s.summary}
                                                for s in inp.context],
                                   "state": [x for ch in inp.children for x in ch.data.get("state", [])]}
        # 模型只看短代号（P1、P2）：先编码全部输入，人物表最后生成（编码时遇到的代号都要进表）
        payload = codec.encode_obj(payload)
        payload["persons"] = codec.table()
        out, notes = _three_steps(gen, STYLE_DAY, DAY, payload, trace)
        by_ref = {s.ref: s for s in segs}
        weights = {by_ref[r].segment_id: w for r, w in out["weights"].items()}
        sources = sorted(((s.segment_id, round(weights.get(s.segment_id, 0.3), 3)) for s in segs),
                         key=lambda x: -x[1])
        own = [w for _, w in sources]  # 热度只看当天的段；承接、前情的段权重 0，只为溯源和指定条目的权限
        sources += _input_only(sources, [s.segment_id for s in inp.context] + inp.extra.get("prior_segments", []))
        data = {
            "level": LifeLevel.DAY.value, "period": period, "title": codec.decode(out["title"]),
            "logline": codec.decode(out["logline"]), "mood": out["mood"], "themes": out["themes"], "portrait": codec.decode(out["portrait"]),
            "cast": _decode_cast(codec, out["cast"]),
            "beats": [{"text": codec.decode(b["text"]), "segment_ids": [by_ref[r].segment_id for r in b["refs"]]}
                      for b in out["beats"]],
            "moments": [{"text": codec.decode(m["text"]), "segment_ids": [by_ref[r].segment_id for r in m["refs"]]}
                        for m in out["moments"]],
            "heat": heat(own, min(1.0, len(segs) / HEAT_FULL_SEGMENTS)),
            "highlights": [{"segment_id": by_ref[r].segment_id, "title": by_ref[r].title} for r in out["highlights"]],
            # 这一天结束时人的状态：交给下一天承接（人物用代号存，读取时渲染）
            "state": [{"person": codec.decode(x["person"]), "text": codec.decode(x["text"])} for x in out["state"]],
            "events": _chapter_events(payload, inp),
        }
        return MemoryDraft(codec.decode(out["narrative"]), data, segs[0].start_at, max(s.end_at for s in segs),
                           tuple(sources), level=LifeLevel.DAY.value, notes=notes)

    # ---- 事件的梗概（event:<id>）：输入是它的全部记录、出处段的标题和概括、关键段的原文、关系；配料表 = 记录的出处段 ----
    def _gather_event(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        repo, eid = reader.life_events(), event_of_unit(unit)
        if repo is None:
            return BuildInput(key, unit)
        d, u = key.account_domain, key.user_id
        ev = repo.get_many(d, u, [eid]).get(eid)
        if ev is None or ev.deleted or ev.merged_into:
            return BuildInput(key, unit)  # 空：已有的梗概删除
        entries = repo.entries_of(d, u, [eid])
        segs = {s.segment_id: s for s in reader.segments_by_ids(key, [x.segment_id for x in entries], light=True)}
        entries = [x for x in entries if x.segment_id in segs and not segs[x.segment_id].superseded]
        if not entries:
            return BuildInput(key, unit)
        # 关键段的原文（先转折点，再按分量，预算 event_raw_budget 字）：一句话的记录看不出背景、专有名词、人是谁
        order = [x.segment_id for x in sorted(entries, key=lambda x: (-x.milestone, -x.weight))]
        full = {s.segment_id: s for s in reader.segments_by_ids(key, list(dict.fromkeys(order))[:20])}
        texts, budget = {}, self.event_raw_budget
        for sid in dict.fromkeys(order):
            t = (full.get(sid).text if full.get(sid) else "") or ""
            if t and (not texts or len(t) <= budget):
                texts[sid] = t
                budget -= len(t)
        primary = tuple(InputSegment.of(f"s{i}", segs[sid], "", texts.get(sid, ""))
                        for i, sid in enumerate(dict.fromkeys(x.segment_id for x in entries), 1))
        links = repo.links_of(d, u, [eid])
        others = repo.get_many(d, u, [x for l in links for x in (l.from_event_id, l.to_event_id) if x != eid])
        link_lines = []
        for l in links:
            other = others.get(l.to_event_id if l.from_event_id == eid else l.from_event_id)
            if other is None or other.deleted or l.status is LinkStatus.RETRACTED:
                continue
            arrow = f"—{LINK_NAMES[l.kind]}→" if l.from_event_id == eid else f"←{LINK_NAMES[l.kind]}—"
            ended = f"（{l.until_day} 起已不成立）" if l.status is LinkStatus.ENDED else ""
            link_lines.append(f"{arrow} {other.title}：{l.reason}{ended}")
        codes = [c for s in primary for c in s.persons]
        # 认识这个人用的人生快照（他是谁、处在什么境地、在意什么）：判断这件事在他人生里的位置时对照，不当素材复述
        profile = (reader.profiles(key, [ME], max(x.local_day for x in entries), EVENT_PROFILE_DIMS) or {}).get(ME) or {}
        return BuildInput(key, unit, primary=primary, persons=reader.persons(key, codes),
                          extra={"event": ev, "entries": entries, "links": link_lines, "profile": profile})

    def _gather_story(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        """事件叙事：够分量的事件才写（涉及 story_min_days 天以上或重要程度 ≥ story_min_importance），门槛之下返回空（删掉已有的）。
        输入：梗概卡片、全部记录、关系、关键片段的原文（先转折点的段，再按分量，预算 story_raw_budget 字）；不读日叙事。"""
        eid = event_of_unit(unit)
        base = self._gather_event(key, event_unit(eid), reader)
        if base.empty:
            return BuildInput(key, unit)
        ev, entries = base.extra["event"], base.extra["entries"]
        cards = reader.memories(key, self.memory_type, [event_unit(eid)])
        if not cards:
            return BuildInput(key, unit)
        card = cards[0].data
        if ev.days < self.story_min_days and importance(ev.attention, card.get("impact")) < self.story_min_importance:
            return BuildInput(key, unit)
        picked, budget = [], self.story_raw_budget
        full = {s.segment_id: s for s in reader.segments_by_ids(
            key, [x.segment_id for x in sorted(entries, key=lambda x: (-x.milestone, -x.weight))][:20])}
        for x in sorted(entries, key=lambda x: (-x.milestone, -x.weight)):
            s = full.get(x.segment_id)
            if s is None or s.segment_id in picked or (picked and len(s.text or "") > budget):
                continue
            picked.append(s.segment_id)
            budget -= len(s.text or "")
        primary = tuple(replace(s, text=full[s.segment_id].text if s.segment_id in picked else "")
                        for s in base.primary)
        return replace(base, unit=unit, primary=primary, extra={**base.extra, "card": card})

    def _story(self, inp: BuildInput, gen: Generator, trace: str) -> MemoryDraft:
        ev, entries, card = inp.extra["event"], inp.extra["entries"], inp.extra["card"]
        by_seg = {s.segment_id: s for s in inp.primary}
        codec = PersonCodec([c for s in inp.primary for c in s.persons], {}, inp.persons)
        days = sorted({x.local_day for x in entries})
        payload = codec.encode_obj({
            "event": {"title": ev.title, "nature": ev.nature, "category": ev.category,
                      "status": ev.status, "outcome": ev.outcome, "days": len(days), "first_day": days[0].isoformat(),
                      "last_day": days[-1].isoformat()},
            "entries": [{"ref": f"x{i}", "day": x.local_day.isoformat(), "time": _clock(by_seg[x.segment_id]),
                         "mode": x.mode, "milestone": x.milestone, "weight": round(x.weight, 2), "fact": x.fact}
                        for i, x in enumerate(entries, 1)],
            "links": inp.extra["links"], "card": {"summary": card.get("summary", ""), "milestones": card.get("milestones", [])},
            "profile": {BY_KEY[k].label: v for k, v in (inp.extra.get("profile") or {}).items() if k in BY_KEY and v},
            "raw": [{"ref": s.ref, "day": timeutil.local_day(s.start_at, s.utc_offset).isoformat(), "time": _clock(s),
                     "title": s.title, "text": s.text} for s in inp.primary if s.text]})
        payload["persons"] = codec.table()
        out = gen.run(STORY, payload, trace=trace)
        fixed, _ = polish(gen, EDIT_STORY, {"narrative": out["narrative"], "logline": out["logline"]}, trace)
        out = {**out, **{k: v for k, v in fixed.items() if v}}
        weights: dict[str, float] = {}
        for x in entries:
            weights[x.segment_id] = max(weights.get(x.segment_id, 0.0), x.weight)
        data = {"event_id": ev.event_id, "period": days[0].isoformat(), "title": ev.title,
                "logline": codec.decode(out["logline"])}
        return MemoryDraft(codec.decode(out["narrative"]), data, min(s.start_at for s in inp.primary),
                           max(s.end_at for s in inp.primary), tuple(sorted(weights.items(), key=lambda x: -x[1])),
                           level="story")

    def _event(self, inp: BuildInput, gen: Generator, trace: str) -> MemoryDraft:
        ev, entries = inp.extra["event"], inp.extra["entries"]
        by_seg = {s.segment_id: s for s in inp.primary}
        codec = PersonCodec([c for s in inp.primary for c in s.persons], {}, inp.persons)
        refs = {f"x{i}": x for i, x in enumerate(entries, 1)}
        days = sorted({x.local_day for x in entries})
        seg_day = lambda s: timeutil.local_day(s.start_at, s.utc_offset).isoformat()  # noqa: E731
        payload = codec.encode_obj({
            "event": {"title": ev.title, "nature": ev.nature, "category": ev.category, "status": ev.status,
                      "outcome": ev.outcome, "days": len(days), "first_day": days[0].isoformat(),
                      "last_day": days[-1].isoformat()},
            "entries": [{"ref": r, "seg": by_seg[x.segment_id].ref, "day": x.local_day.isoformat(),
                         "time": _clock(by_seg[x.segment_id]), "mode": x.mode, "milestone": x.milestone,
                         "weight": round(x.weight, 2), "fact": x.fact} for r, x in refs.items()],
            "segments": [{"ref": s.ref, "day": seg_day(s), "time": _clock(s), "title": s.title, "summary": s.summary}
                         for s in inp.primary],
            "raw": [{"ref": s.ref, "day": seg_day(s), "time": _clock(s), "text": s.text} for s in inp.primary if s.text],
            "links": inp.extra["links"],
            "profile": {BY_KEY[k].label: v for k, v in (inp.extra.get("profile") or {}).items() if k in BY_KEY and v}})
        payload["persons"] = codec.table()
        out = gen.run(EVENT, payload, trace=trace)
        fixed, _ = polish(gen, EDIT_EVENT, {"summary": out["summary"]}, trace)
        out = {**out, **{k: v for k, v in fixed.items() if v}}
        weights: dict[str, float] = {}
        for x in entries:
            weights[x.segment_id] = max(weights.get(x.segment_id, 0.0), x.weight)
        # period：事件开始那天（向量索引的 period 列最长 16 个字符，不能放工作单元 event:<id>）
        # 标题只有一份：事件表里的（归事件、整理改名），梗概不自己改（life-events.md §2）
        data = {"event_id": ev.event_id, "period": days[0].isoformat(), "title": ev.title,
                "summary": codec.decode(out["summary"]),
                "impact": out["impact"], "impact_why": codec.decode(out["impact_why"]),
                "milestones": [{"text": codec.decode(m["text"]), "day": refs[m["ref"]].local_day.isoformat(),
                                "segment_ids": [refs[m["ref"]].segment_id]} for m in out["milestones"]],
                "themes": out["themes"], "cast": [c for c in (codec.long(x) for x in out["cast"]) if c and c != "me"]}
        return MemoryDraft(data["summary"], data, min(s.start_at for s in inp.primary), max(s.end_at for s in inp.primary),
                           tuple(sorted(weights.items(), key=lambda x: -x[1])), level="event")

    def _rollup(self, inp: BuildInput, level: LifeLevel, period: str, gen: Generator, trace: str) -> MemoryDraft:
        children = inp.children
        refs = {f"d{i}": c for i, c in enumerate(children, 1)}
        # 人物表：正文和配角速写里的代号都要有（只看正文时，配角里的代号会被当成输入里没有的人）；
        # 图谱里没有的人，用下级配角速写里最近的一条当描述，让模型知道他是谁
        seen = {x["person_id"]: x for ch in children for x in ch.data.get("cast", [])}
        sketches = {c: PersonCard(c, description=(f"下级章节里的称呼：{x['call']}；" if x.get("call") else "")
                                  + f"下级章节里的样子：{x['text']}") for c, x in seen.items()}
        codec = PersonCodec(_rollup_codes(children), directory={**sketches, **inp.persons})
        payload = {"level_name": "月" if level is LifeLevel.MONTH else "年", "period": period,
                   "children": [{"ref": r, "period": c.data.get("period"), "title": c.data.get("title", ""),
                                 "mood": c.data.get("mood", ""), "themes": c.data.get("themes", []),
                                 "portrait": c.data.get("portrait", ""), "logline": c.data.get("logline", ""),
                                 "beats": [b["text"] for b in c.data.get("beats", [])],
                                 "cast": [f"{{{{{x['person_id']}}}}}：{x['text']}" for x in c.data.get("cast", [])],
                                 "narrative": c.content_template} for r, c in refs.items()],
                   "events": inp.extra.get("events", ""), "event_refs": list(inp.extra.get("event_refs", {}))}
        payload = codec.encode_obj(payload)
        payload["persons"] = codec.table()
        month = level is LifeLevel.MONTH
        out, notes = _three_steps(gen, STYLE_MONTH if month else STYLE_YEAR, MONTH if month else YEAR, payload, trace)
        weights: dict[str, float] = {}
        for c in children:
            for sid, w in c.sources:
                weights[sid] = max(weights.get(sid, 0.0), w)
        first_hl = {r: [h["segment_id"] for h in c.data.get("highlights", [])[:1]] for r, c in refs.items()}
        data = {
            "level": level.value, "period": period, "title": codec.decode(out["title"]),
            "logline": codec.decode(out["logline"]), "mood": out["mood"],
            "themes": out["themes"], "portrait": codec.decode(out["portrait"]),
            "cast": _decode_cast(codec, out["cast"]),
            "beats": [{"text": codec.decode(b["text"]), "memory_ids": [refs[r].memory_id for r in b["refs"]],
                       "periods": [refs[r].data.get("period") for r in b["refs"]]} for b in out["beats"]],
            "moments": [{"text": codec.decode(m["text"]), "segment_ids": [s for r in m["refs"] for s in first_hl[r]]}
                        for m in out["moments"]],
            "heat": heat([c.data.get("heat", 0) for c in children],
                         len(children) / (monthrange(*map(int, period.split("-")))[1] if level is LifeLevel.MONTH else 12)),
            "highlights": [h for r in out["highlights"] for h in refs[r].data.get("highlights", [])[:1]],
            # 下一级的目录：按时间列全，不靠模型挑；看上一级就知道每个子周期发生了什么、状态怎样，逐行下钻
            "children": [{"memory_id": c.memory_id, "period": c.data.get("period"), "title": c.data.get("title", ""),
                          "logline": c.data.get("logline", ""), "mood": c.data.get("mood", ""),
                          "heat": c.data.get("heat", 0)} for c in children],
            "events": _chapter_events(payload, inp),
        }
        sources = sorted(weights.items(), key=lambda x: -x[1])
        sources += _input_only(sources, inp.extra.get("prior_segments", []))
        return MemoryDraft(codec.decode(out["narrative"]), data, children[0].start_at,
                           max(c.end_at for c in children), tuple(sources), level=level.value, notes=notes)

    # ---------------- 消费 ----------------
    def routes(self) -> list[RecallRoute]:
        return [TimelineRoute()]

    def plan(self, q: RecallQuery, store: MemoryQuery) -> dict[str, Any]:
        """带问题时：模型看人物表和近 3 年的年叙事（目录 + 正文），拆出周期、关键词、层级（life_timeline_plan）。
        规划失败或超时：原样返回组合规则的参数，recall 退回按时间。"""
        params = dict(q.params)
        if not q.query:
            return params
        now = q.now or timeutil.now()
        today = timeutil.local(now, q.utc_offset).date()  # 用户当地的今天：问题里的“昨天”“上周”按它算
        years = sorted(store.of_units(q.key, self.memory_type,
                                      [unit_of(LifeLevel.YEAR, str(today.year - i)) for i in range(PLAN_YEARS)]),
                       key=lambda r: r.start_at)
        payload = {"today": f"{today.isoformat()} 星期{WEEKDAYS[today.weekday()]}", "query": q.query,
                   "conversation": [list(t) for t in q.conversation],
                   # 人物内核（画像的 core）帮模型把“那个想回老家的同事”这类说法对上人；不放代号（规划只看名字）
                   "persons": [{"name": p.name or "", "relation": p.relation_to_user or "", "description": p.description or "",
                                "me": p.is_user, "core": str(p.profile.get("core") or "")}
                               for p in store.persons(q.key) if p.name or p.is_user],
                   "years": [self._year_for_plan(r, store.renderer(r)) for r in years]}
        out = store.plan(PLAN, payload, q.trace)
        if out is None:
            return params
        return {**params, **out, "planned": True}

    @staticmethod
    def _year_for_plan(r: MemoryRecord, render: Callable[[str], str]) -> dict[str, Any]:
        d = r.data
        return {"period": d.get("period", ""), "title": render(d.get("title", "")), "logline": render(d.get("logline", "")),
                "portrait": render(d.get("portrait", "")), "content": render(r.content_template),
                "months": [{"period": c.get("period", ""), "title": render(c.get("title", "")),
                            "logline": render(c.get("logline", ""))} for c in d.get("children", [])]}

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        """规划过：精确 + 语义两路 RRF；两路都没有结果（如语义检索不可用、周期里没有叙事）时退回时间路。
        带问题但规划失败：时间路 + 语义路（用问题原文检索），很早以前的事也能找到。不带问题：时间路。"""
        if not scope.label_ids:
            return []
        if q.params.get("planned"):
            fused = RRF().fuse({r.name: r.recall(q, scope, store) for r in (ExactRoute(), SemanticRoute())})
            if fused:
                return fused
        elif q.query:
            return RRF().fuse({r.name: r.recall(q, scope, store) for r in (TimelineRoute(), SemanticRoute())})
        return TimelineRoute().recall(q, scope, store)

    def chunks(self, record: MemoryRecord, render: Callable[[str], str]) -> list[str]:
        """第 0 块：周期、标题、一句话、情绪、母题；之后正文按段落各一块（过短的并到下一段，过长的按 CHUNK_CHARS 切）。
        事件：标题 + 梗概一块。"""
        d = record.data
        if record.level == "event":
            return [f"{render(d.get('title', ''))}：{render(d.get('summary', ''))}"]
        head = "；".join(x for x in (d.get("period", ""), render(d.get("title", "")), render(d.get("logline", "")),
                                    d.get("mood", ""), "、".join(d.get("themes") or [])) if x)
        return [head] + [render(p) for p in paragraphs(record.content_template)]

    def rerank_text(self, record: MemoryRecord, render: Callable[[str], str], hint: str = "") -> str:
        """周期 + 标题 + 一句话 + 语义命中的那一块（没有就正文开头）。"""
        d = record.data
        parts = paragraphs(record.content_template)  # 和 chunks 在同一份模板上切，hint 的块号对得上
        body = render(parts[int(hint) - 1] if hint.isdigit() and 1 <= int(hint) <= len(parts) else record.content_template)
        return f"{d.get('period', '')}《{render(d.get('title', ''))}》{render(d.get('logline', ''))}\n{body[:CHUNK_CHARS]}"

    def order(self, records: list[MemoryRecord]) -> list[MemoryRecord]:
        return sorted(records, key=lambda r: (r.start_at, r.memory_id))

    def present(self, record: MemoryRecord, render: Callable[[str], str]) -> dict[str, Any]:
        data = dict(record.data)
        if record.level == "story":
            return {**data, "title": render(data.get("title", "")), "logline": render(data.get("logline", ""))}
        if record.level == "event":
            return {**data, "title": render(data.get("title", "")), "summary": render(data.get("summary", "")),
                    "impact_why": render(data.get("impact_why", "")),
                    "milestones": [{**m, "text": render(m["text"])} for m in data.get("milestones", [])],
                    "cast": [{"person_id": c, "name": render("{{" + c + "}}")} for c in data.get("cast", [])]}
        data["title"] = render(data.get("title", ""))
        data["moments"] = [{**m, "text": render(m["text"])} for m in data.get("moments", [])]
        data["beats"] = [{**b, "text": render(b["text"])} for b in data.get("beats", [])]
        data["portrait"] = render(data.get("portrait", ""))
        if "state" in data:
            data["state"] = [{"person": render(x["person"]), "text": render(x["text"])} for x in data["state"]]
        data["logline"] = render(data.get("logline", ""))
        data["cast"] = [{**c, "name": render("{{" + c["person_id"] + "}}"), "text": render(c["text"])}
                        for c in data.get("cast", [])]
        if "children" in data:
            data["children"] = [{**c, "title": render(c["title"]), "logline": render(c["logline"])}
                                for c in data["children"]]
        return data

    def time_window(self, params: BaseModel, now: datetime) -> tuple[datetime | None, datetime | None]:
        return now - timedelta(days=params.lookback_days), None  # type: ignore[attr-defined]
