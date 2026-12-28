"""人生事件的实体和规则（internals/life-events.md）：纯计算，不碰存储、不调模型。

- 实体：事件（身份和状态）、记录（一段对一个事件一条）、关系、候补话题；
- 规则：关注度、重要程度、按日期取状态、状态转移校验、沉寂、关系键；
- 归事件的一次调用：组输入（assign_payload）、把模型的输出落成要写的变化（resolve）。
事件的梗概和叙事是普通记忆（单元 event:<id>、story:<id>），见 life_timeline.py。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Sequence

from .... import timeutil
from ....graph.directory import PersonCodec
from ....models import EventCategory, EventLinkKind, EventNature, EventOutcome, EventStatus, LinkStatus, LooseReason
from ....observation.model import Segment

CONSUMER = "life_timeline.assign"      # 归事件消费 revision 日志的游标名（mem_consumer_cursors.consumer）
EVENT_PREFIX, STORY_PREFIX = "event:", "story:"
SPAN_WEIGHT = {"line": 0.2, "few": 0.5, "most": 1.0}   # 话题篇幅 → 关注度用的分量【初值】
DORMANT_DAYS = 30           # 进行中、搁置多久没有新记录算沉寂【初值】
CANDIDATE_DAYS = 60         # 候选事件：最近多少天活跃过的【初值】
MAX_CANDIDATES = 30         # 候选事件最多几个【初值】
MAX_BATCH_SEGMENTS = 8      # 归事件一次最多处理几段新段，读满了立即再投一张【初值】
FALLBACK_TEXT = 2000        # 没有话题清单的旧段：给原文的前多少字【初值】
RECENT_ENTRIES = 3          # 候选事件带最近几条记录【初值】
REVIVE_HOURS = 24           # 记录都没了的事件多久内还能被归回来（复活）【初值】


def event_unit(event_id: str) -> str:
    return EVENT_PREFIX + event_id


def story_unit(event_id: str) -> str:
    return STORY_PREFIX + event_id


def event_of_unit(unit: str) -> str | None:
    for p in (EVENT_PREFIX, STORY_PREFIX):
        if unit.startswith(p):
            return unit[len(p):]
    return None


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def from_ms(v: int) -> datetime:
    return datetime.fromtimestamp(v / 1000, timezone.utc)


# ---------------------------------------------------------------- 实体

@dataclass
class LifeEvent:
    """life_events 表的一行：身份和状态。梗概、影响度、转折点在 event:<id> 那条记忆里。"""

    event_id: str
    account_domain: str
    user_id: str
    title: str
    nature: EventNature
    category: EventCategory
    status: EventStatus
    outcome: EventOutcome | None = None
    status_log: list[dict[str, Any]] = field(default_factory=list)  # [{day, status, outcome, segment_id}] 按日期排
    first_ms: int | None = None
    last_ms: int | None = None
    days: int = 0
    attention: float = 0.0
    merged_into: str | None = None
    deleted: bool = False
    origin: str = ""
    version: int = 1
    created_ms: int = 0
    updated_ms: int = 0

    def status_at(self, before_day: date | None) -> tuple[EventStatus, EventOutcome | None]:
        """这件事在某一天之前的状态（写那一天的叙事时用，不用以后才知道的事）；None = 当前。日志为空时取当前列。"""
        if before_day is None or not self.status_log:
            return self.status, self.outcome
        st: tuple[EventStatus, EventOutcome | None] | None = None
        for x in self.status_log:
            if x["day"] < before_day.isoformat():
                st = (EventStatus(x["status"]), EventOutcome(x["outcome"]) if x.get("outcome") else None)
        return st if st is not None else (EventStatus(self.status_log[0]["status"]), None)

    def shown_status(self, now: datetime) -> EventStatus:
        """读取时的状态：进行中、搁置满 DORMANT_DAYS 天没有新记录显示成沉寂（不落库，整理时才落库）。"""
        if self.status in (EventStatus.ACTIVE, EventStatus.PAUSED) and self.last_ms is not None \
                and ms(now) - self.last_ms > DORMANT_DAYS * 86400 * 1000:
            return EventStatus.DORMANT
        return self.status


@dataclass
class EventEntry:
    """life_event_entries 表的一行：一段对一个事件的记录。段作废时删掉它的全部记录。"""

    segment_id: str
    event_id: str
    account_domain: str
    user_id: str
    local_day: date
    start_ms: int
    fact: str
    mode: str
    weight: float
    milestone: bool
    span: float
    topics: list[int]
    label_id: str
    from_event_id: str | None = None
    created_ms: int = 0


@dataclass
class EventLink:
    link_key: str
    account_domain: str
    user_id: str
    from_event_id: str
    to_event_id: str
    kind: EventLinkKind
    reason: str
    evidence: list[str]
    origin: str
    since_day: date
    created_ms: int = 0
    status: LinkStatus = LinkStatus.ACTIVE
    until_day: date | None = None
    history: list[dict[str, Any]] = field(default_factory=list)  # [{day, op, kind, reason, origin}]
    updated_ms: int = 0

    def live(self, lo: date, hi: date) -> bool:
        """在 [lo, hi] 这段时间里成立过：已经建立（since_day ≤ hi）、还没失效（until_day > lo）、不是误判撤销的。"""
        return self.status is not LinkStatus.RETRACTED and self.since_day <= hi \
            and (self.until_day is None or self.until_day > lo)


@dataclass
class LooseTopic:
    segment_id: str
    topic_idx: int
    account_domain: str
    user_id: str
    local_day: date
    what: str
    whose: str
    reason: LooseReason
    consumed: bool = False
    created_ms: int = 0


@dataclass
class LifeChapterLink:
    """life_event_chapters 表的一行：人生叙事的一章写到了哪个事件、什么分量（立意时判定）。"""

    memory_id: str
    event_id: str
    account_domain: str
    user_id: str
    unit: str
    role: str
    start_ms: int


def link_key(d: str, u: str, frm: str, to: str, kind: EventLinkKind) -> tuple[str, str, str]:
    """(link_key, from, to)：同一对事件、同一种关系只有一条；牵制无方向，按 ID 大小排好再算。"""
    if kind is EventLinkKind.CONFLICTS and to < frm:
        frm, to = to, frm
    return hashlib.sha1(f"{d}\n{u}\n{frm}\n{to}\n{kind}".encode()).hexdigest(), frm, to


# ---------------------------------------------------------------- 规则

def attention(entries: Sequence[EventEntry]) -> float:
    """关注度 = 0.4 × min(涉及天数 / 3, 1) + 0.6 × min(话题篇幅之和 / 3, 1)【初值】。"""
    if not entries:
        return 0.0
    days = len({e.local_day for e in entries})
    span = sum(e.span for e in entries)
    return round(min(1.0, 0.4 * min(days / 3, 1) + 0.6 * min(span / 3, 1)), 3)


def importance(attention_: float, impact: float | None) -> float:
    return round(max(attention_, impact or 0.0), 3)


_ALLOWED = {
    EventNature.PURSUIT: {EventStatus.BREWING: {EventStatus.ACTIVE, EventStatus.ENDED, EventStatus.PAUSED},
                          EventStatus.ACTIVE: {EventStatus.PAUSED, EventStatus.ENDED},
                          EventStatus.PAUSED: {EventStatus.ACTIVE, EventStatus.ENDED},
                          EventStatus.ENDED: {EventStatus.ACTIVE},
                          EventStatus.DORMANT: {EventStatus.ACTIVE, EventStatus.PAUSED, EventStatus.ENDED}},
    EventNature.HAPPENING: {EventStatus.ACTIVE: {EventStatus.ENDED, EventStatus.PAUSED},
                            EventStatus.PAUSED: {EventStatus.ACTIVE, EventStatus.ENDED},
                            EventStatus.ENDED: {EventStatus.ACTIVE},
                            EventStatus.DORMANT: {EventStatus.ACTIVE, EventStatus.ENDED}},
    EventNature.ROUTINE: {EventStatus.ACTIVE: {EventStatus.PAUSED},
                          EventStatus.PAUSED: {EventStatus.ACTIVE},
                          EventStatus.DORMANT: {EventStatus.ACTIVE, EventStatus.PAUSED}},
}


def can_transition(nature: EventNature, frm: EventStatus, to: EventStatus, outcome: EventOutcome | None) -> bool:
    """状态转移是否合法（§4.5）：酝酿只能以“放弃”结束（不能直接达成）；结束必须带结局；习惯没有结束；沉寂只由时间判定。"""
    if to is EventStatus.DORMANT or frm == to:
        return False
    if to not in _ALLOWED[nature].get(frm, set()):
        return False
    if to is EventStatus.ENDED:
        if outcome is None:
            return False
        if frm is EventStatus.BREWING and outcome is not EventOutcome.ABANDONED:
            return False
    return True


def initial_status(nature: EventNature, wanted: EventStatus) -> EventStatus:
    """新事件的初始状态：只有推进类可以从酝酿开始，其余都是进行中。"""
    return EventStatus.BREWING if nature is EventNature.PURSUIT and wanted is EventStatus.BREWING else EventStatus.ACTIVE


# ---------------------------------------------------------------- 归事件：组输入

def _clock(s: Segment) -> str:
    return f"{timeutil.hms(s.start_at, s.utc_offset)[:5]}–{timeutil.hms(s.end_at, s.utc_offset)[:5]}"


def segment_topics(s: Segment) -> list[str]:
    """段里的每件事（要点）就是一个待归的话题；没有要点的旧段用标题当一个话题，原文另给前 FALLBACK_TEXT 字。"""
    return s.points or [s.title]


@dataclass
class AssignInput:
    """一次归事件的输入：模型只看短标（候选 E1…、段 c1…、话题 c1.t1…），这里记下短标和真实 ID 的对应。"""

    payload: dict[str, Any]
    codec: PersonCodec
    events: dict[str, LifeEvent]           # 候选短标 → 事件
    segments: dict[str, Segment]           # 段短标 → 段
    topics: dict[str, tuple[Segment, int]] # 话题短标 → (段, 下标)
    links: dict[str, EventLink] = field(default_factory=dict)  # 关系短标 R1… → 已有的关系（模型可以让它失效、恢复、改类型）


def assign_payload(segs: Sequence[Segment], candidates: Sequence[LifeEvent], cards: dict[str, dict[str, Any]],
                   recent: dict[str, list[EventEntry]], links: Sequence[EventLink], persons: dict,
                   material: Callable[[Segment], str], lines: dict[str, str],
                   directives: dict[str, str] | None = None,
                   thread_contexts: dict[str, str] | None = None) -> AssignInput:
    """cards：候选事件的梗概卡片（event:<id> 记忆的 data），可能还没有；recent：每个候选最近几条记录。"""
    events = {f"E{i}": e for i, e in enumerate(candidates, 1)}
    ref_of = {e.event_id: r for r, e in events.items()}
    line_ref: dict[str, str] = {}
    cand = []
    link_refs: dict[str, EventLink] = {}
    ref_of_link: dict[str, str] = {}
    for l in links:
        if l.from_event_id in ref_of and l.to_event_id in ref_of and l.status is not LinkStatus.RETRACTED:
            ref_of_link[l.link_key] = f"R{len(link_refs) + 1}"
            link_refs[ref_of_link[l.link_key]] = l
    for r, e in events.items():
        card = cards.get(e.event_id) or {}
        lk = []
        for l in links:
            if e.event_id not in (l.from_event_id, l.to_event_id):
                continue
            other = l.to_event_id if l.from_event_id == e.event_id else l.from_event_id
            if other not in ref_of:
                continue
            arrow = f"{'→' if l.from_event_id == e.event_id else '←'}{l.kind.value} [{ref_of[other]}]"
            if l.status is LinkStatus.RETRACTED:
                lk.append(f"{arrow}：这条判断已撤销（误判，两件事没有这种关系），不要再建——{l.history[-1]['reason'] if l.history else ''}")
            elif l.status is LinkStatus.ENDED:
                lk.append(f"[{ref_of_link[l.link_key]}] {arrow}：{l.reason}（{l.since_day} 起，{l.until_day} 已失效）")
            else:
                lk.append(f"[{ref_of_link[l.link_key]}] {arrow}：{l.reason}（{l.since_day} 起）")
        xs = recent.get(e.event_id, [])
        cand.append({"ref": r, "title": e.title, "nature": e.nature, "category": e.category,
                     "status": e.status, "first_day": from_ms(e.first_ms).date().isoformat() if e.first_ms else "",
                     "last_day": from_ms(e.last_ms).date().isoformat() if e.last_ms else "",
                     "summary": card.get("summary", ""),
                     "recent": [{"day": x.local_day.isoformat(), "fact": x.fact} for x in xs[-RECENT_ENTRIES:]], "links": lk})
    seg_refs, topic_refs, out_segs = {}, {}, []
    for i, s in enumerate(segs, 1):
        ref = f"c{i}"
        seg_refs[ref] = s
        topics = []
        for j, what in enumerate(segment_topics(s), 1):
            tr = f"{ref}.t{j}"
            topic_refs[tr] = (s, j - 1)
            topics.append({"ref": tr, "what": what})
        line = line_ref.setdefault(s.observation_id, f"L{len(line_ref) + 1}")
        out_segs.append({"ref": ref, "line": line, "day": s.local_day.isoformat(), "time": _clock(s),
                         "material": material(s) + (f" · 来自 {lines[s.observation_id]}" if lines.get(s.observation_id) else ""),
                         "source": s.source_brief, "title": s.title, "summary": s.summary,
                         "directive": (directives or {}).get(s.segment_id, ""),
                         "thread_context": (thread_contexts or {}).get(s.segment_id, ""),
                         "topics": topics, "text": "" if s.points else (s.text or "")[:FALLBACK_TEXT]})
    codec = PersonCodec([c for s in segs for c in s.person_codes(False)],
                        {c: n for s in segs for c, n in s.person_hints.items()}, persons)
    payload = codec.encode_obj({"candidates": cand, "segments": out_segs})
    payload["persons"] = codec.table()
    payload["links"] = list(link_refs)
    return AssignInput(payload, codec, events, seg_refs, topic_refs, link_refs)


# ---------------------------------------------------------------- 归事件：模型输出 → 要写的变化

@dataclass
class AssignResult:
    new_events: list[LifeEvent] = field(default_factory=list)
    entries: list[EventEntry] = field(default_factory=list)
    status: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # (event_id, status_log 的一条)
    links: list[EventLink] = field(default_factory=list)
    loose: list[LooseTopic] = field(default_factory=list)
    renames: list[tuple[str, str]] = field(default_factory=list)  # (event_id, 新标题)：已有事件的标题不准时改名
    link_updates: list[dict[str, Any]] = field(default_factory=list)  # 对已有关系的 end / reopen / change（见 apply_link_ops）
    links_delete: list[str] = field(default_factory=list)            # 要删的关系行（证据全作废、改类型后旧键）
    rejected_status: int = 0

    @property
    def touched(self) -> set[str]:
        return {e.event_id for e in self.entries} | {eid for eid, _ in self.status} | \
            {l.from_event_id for l in self.links} | {l.to_event_id for l in self.links} | {eid for eid, _ in self.renames}


def resolve(inp: AssignInput, out: dict[str, Any], d: str, u: str, now_ms: int,
            new_id: Callable[[], str]) -> AssignResult:
    """模型的输出（已解析）→ 新事件、记录、状态变化、关系、候补。状态变化按规则校验，不合法的丢掉（计数进日志）。"""
    res = AssignResult()
    dec = inp.codec.decode
    ids = {r: e.event_id for r, e in inp.events.items()}
    first_seg: dict[str, Segment] = {}
    for x in out["entries"]:
        first_seg.setdefault(x["event"], inp.segments[x["segment"]])
    for n in out["new"]:
        eid = new_id()
        ids[n["id"]] = eid
        s = first_seg[n["id"]]
        st = initial_status(n["nature"], n["status"])
        res.new_events.append(LifeEvent(eid, d, u, dec(n["title"]), n["nature"], n["category"], st, None,
                                        [{"day": s.local_day.isoformat(), "status": st.value, "outcome": None,
                                          "segment_id": s.segment_id}],
                                        origin=f"assign:{s.segment_id}", created_ms=now_ms, updated_ms=now_ms))
    spans: dict[tuple[str, str], float] = {}
    topics_of: dict[tuple[str, str], list[int]] = {}
    for r in out["routes"]:
        s, idx = inp.topics[r["topic"]]
        if r["to"] == "none":
            res.loose.append(LooseTopic(s.segment_id, idx, d, u, s.local_day, segment_topics(s)[idx], r["whose"],
                                        r["reason"], created_ms=now_ms))
            continue
        k = (s.segment_id, ids[r["to"]])
        spans[k] = spans.get(k, 0.0) + SPAN_WEIGHT[r["span"]]
        topics_of.setdefault(k, []).append(idx)
    for x in out["entries"]:
        s, eid = inp.segments[x["segment"]], ids[x["event"]]
        k = (s.segment_id, eid)
        res.entries.append(EventEntry(s.segment_id, eid, d, u, s.local_day, ms(s.start_at), dec(x["fact"]), x["mode"],
                                      x["weight"], x["milestone"], round(spans.get(k, 0.5), 2), topics_of.get(k, []),
                                      s.label_id, created_ms=now_ms))
    nature = {e.event_id: e.nature for e in inp.events.values()} | {e.event_id: e.nature for e in res.new_events}
    current = {e.event_id: e.status for e in inp.events.values()} | {e.event_id: e.status for e in res.new_events}
    for x in out["status"]:
        eid = ids[x["event"]]
        s, _ = inp.topics[x["evidence"]]
        if not can_transition(nature[eid], current[eid], x["to"], x["outcome"]):
            res.rejected_status += 1
            continue
        current[eid] = x["to"]
        res.status.append((eid, {"day": s.local_day.isoformat(), "status": x["to"].value,
                                 "outcome": x["outcome"].value if x["outcome"] else None, "segment_id": s.segment_id}))
    for x in out.get("link_updates", []):
        s, _ = inp.topics[x["evidence"]]
        res.link_updates.append({"link": inp.links[x["link"]], "op": x["op"], "kind": x.get("kind"),
                                 "reason": dec(x["reason"]), "day": s.local_day, "evidence": s.segment_id,
                                 "origin": f"assign:{s.segment_id}"})
    for x in out.get("renames", []):
        e = inp.events[x["event"]]
        title = dec(x["title"])
        if title != e.title:
            res.renames.append((e.event_id, title))
    for x in out["links"]:
        s, _ = inp.topics[x["evidence"]]
        key, frm, to = link_key(d, u, ids[x["from"]], ids[x["to"]], x["kind"])
        res.links.append(EventLink(key, d, u, frm, to, x["kind"], dec(x["reason"]), [s.segment_id],
                                   f"assign:{s.segment_id}", s.local_day, now_ms))
    return res


def apply_status(e: LifeEvent, change: dict[str, Any]) -> None:
    """把一条状态变化并进事件：日志按日期排，当前状态取日志的最后一条。"""
    e.status_log = sorted([*e.status_log, change], key=lambda x: x["day"])
    last = e.status_log[-1]
    e.status = EventStatus(last["status"])
    e.outcome = EventOutcome(last["outcome"]) if last.get("outcome") else None


def refresh(e: LifeEvent, entries: Sequence[EventEntry], now_ms: int) -> None:
    """按全部记录重算事件时间、涉及天数、关注度；一条都没有了就标删除。沉寂的有了新记录回到进行中。"""
    if not entries:
        # 标删除但留着事件时间：原文覆盖、重切时旧段先作废、新段要等静默期满才闭合，这段时间里事件会暂时一条记录都没有；
        # 留着时间，它在 REVIVE_HOURS 内仍是候选，新段归回来时复活，事件的身份不变
        e.deleted, e.days, e.attention = True, 0, 0.0
    else:
        e.first_ms, e.last_ms = min(x.start_ms for x in entries), max(x.start_ms for x in entries)
        e.days, e.attention, e.deleted = len({x.local_day for x in entries}), attention(entries), False
        if e.status is EventStatus.DORMANT and now_ms - e.last_ms < DORMANT_DAYS * 86400 * 1000:
            apply_status(e, {"day": from_ms(e.last_ms).date().isoformat(), "status": EventStatus.ACTIVE.value,
                             "outcome": None, "segment_id": None})
    e.updated_ms = now_ms


def revivable(e: LifeEvent, now_ms: int) -> bool:
    """候选事件：没删除的；或者刚被删（记录都作废了）不到 REVIVE_HOURS 小时的。被合并的不是候选。"""
    return e.merged_into is None and (not e.deleted or now_ms - e.updated_ms < REVIVE_HOURS * 3600 * 1000)


def candidate_window(segs: Sequence[Segment]) -> int:
    """候选事件的时间下限（毫秒）：这批段最早的开始时间往前 CANDIDATE_DAYS 天（补传旧日子时也按段的时间，不按现在）。"""
    return ms(min(s.start_at for s in segs) - timedelta(days=CANDIDATE_DAYS))


# ---------------------------------------------------------------- 整理（§6）

TIDY_EVERY_DAYS = 7          # 两次整理至少隔几天【初值】
TIDY_EARLY_EVENTS = 10       # 上次整理后新建了这么多事件就提前整理【初值】
TIDY_EARLY_LOOSE = 50        # 或攒了这么多候补【初值】
TIDY_MAX_EVENTS = 40         # 一次整理给模型看几个事件（按重要程度）【初值】
TIDY_MAX_LOOSE = 200         # 一次给模型看几条候补【初值】
DEMOTE_MAX_IMPORTANCE = 0.5  # 护栏：模型只能退回重要程度低于它的事件【初值】
HIGH_IMPACT = 0.7            # 影响度不低于它的事件不退【初值】
RULE_DEMOTE_IMPORTANCE = 0.3 # 规则降级：只有一天、重要程度低于它、建了满 RULE_DEMOTE_DAYS 天、没有关系【初值】
RULE_DEMOTE_DAYS = 14


@dataclass
class TidyChanges:
    """一次整理要写的变化；在用户锁里一个事务写完（LifeEventRepo.apply_tidy）。"""

    events: list[LifeEvent] = field(default_factory=list)            # 整行写回（version 已加 1）
    entries_delete: list[tuple[str, str]] = field(default_factory=list)  # (segment_id, event_id)
    entries_upsert: list[EventEntry] = field(default_factory=list)
    links_delete: list[str] = field(default_factory=list)
    links_upsert: list[EventLink] = field(default_factory=list)
    loose_upsert: list[LooseTopic] = field(default_factory=list)
    loose_delete: list[tuple[str, int]] = field(default_factory=list)
    loose_consumed: list[tuple[str, int]] = field(default_factory=list)
    chapters_move: list[tuple[str, str]] = field(default_factory=list)   # (被合并的, 保留的)
    chapters_delete: list[str] = field(default_factory=list)            # 被退回的事件


def tidy_due(tidied_ms: int, now_ms: int, new_events: int, new_loose: int) -> bool:
    """该不该整理（不是定时任务，归事件跑完顺带检查）：满 TIDY_EVERY_DAYS 天且期间有新东西；或者攒够了。"""
    if new_events >= TIDY_EARLY_EVENTS or new_loose >= TIDY_EARLY_LOOSE:
        return True
    return (new_events or new_loose) > 0 and now_ms - tidied_ms >= TIDY_EVERY_DAYS * 86400 * 1000


def dormant_due(e: LifeEvent, now_ms: int) -> bool:
    return e.status in (EventStatus.ACTIVE, EventStatus.PAUSED) and e.last_ms is not None \
        and now_ms - e.last_ms > DORMANT_DAYS * 86400 * 1000


def rule_demote(e: LifeEvent, impact: float | None, has_links: bool, now_ms: int) -> bool:
    return e.days <= 1 and importance(e.attention, impact) < RULE_DEMOTE_IMPORTANCE and not has_links \
        and now_ms - e.created_ms >= RULE_DEMOTE_DAYS * 86400 * 1000 and (impact or 0) < HIGH_IMPACT


def may_demote(e: LifeEvent, impact: float | None) -> bool:
    """护栏：模型的退回只对不重要、影响度不高的事件生效（实验里整理的判断有波动）。"""
    return importance(e.attention, impact) < DEMOTE_MAX_IMPORTANCE and (impact or 0) < HIGH_IMPACT


def merge_entries(keep: str, drop_entries: Sequence[EventEntry], keep_entries: Sequence[EventEntry],
                  changes: TidyChanges) -> list[EventEntry]:
    """被合并事件的记录改挂到保留的事件上（原来的事件记在 from_event_id，合错了能拆回）；同一段在两边都有记录时合成一条。
    返回合并后保留的事件的全部记录。"""
    mine = {x.segment_id: x for x in keep_entries}
    for x in drop_entries:
        changes.entries_delete.append((x.segment_id, x.event_id))
        old = mine.get(x.segment_id)
        if old is None:
            moved = EventEntry(**{**x.__dict__, "event_id": keep, "from_event_id": x.event_id})
        else:
            moved = EventEntry(**{**old.__dict__, "fact": f"{old.fact}；{x.fact}", "weight": max(old.weight, x.weight),
                                  "milestone": old.milestone or x.milestone, "span": round(old.span + x.span, 2),
                                  "topics": sorted(set(old.topics) | set(x.topics))})
        mine[x.segment_id] = moved
        changes.entries_upsert.append(moved)
    return list(mine.values())


def relink(links: Sequence[EventLink], drop: str, keep: str, changes: TidyChanges) -> None:
    """端点是被合并事件的关系改到保留的事件上；变成自环的删掉。"""
    for l in links:
        if drop not in (l.from_event_id, l.to_event_id):
            continue
        changes.links_delete.append(l.link_key)
        frm = keep if l.from_event_id == drop else l.from_event_id
        to = keep if l.to_event_id == drop else l.to_event_id
        if frm == to:
            continue
        key, frm, to = link_key(l.account_domain, l.user_id, frm, to, l.kind)
        # 端点换成保留的事件，状态、失效日期、历史、证据都带过去
        changes.links_upsert.append(replace(l, link_key=key, from_event_id=frm, to_event_id=to))


# ---------------------------------------------------------------- 叙事读事件（§8.1、§8.3）

PRIOR_MILESTONES = 3   # 前情里最多几条转折【初值】
PRIOR_RECENT = 5       # 前情里最多几条最近的记录【初值】
_CHAIN_KINDS = (EventLinkKind.CAUSES, EventLinkKind.ENABLES, EventLinkKind.CONTINUES, EventLinkKind.PART_OF)
_LINK_WORD = {EventLinkKind.CAUSES: "导致", EventLinkKind.ENABLES: "促成", EventLinkKind.CONTINUES: "延续",
              EventLinkKind.PART_OF: "属于", EventLinkKind.CONFLICTS: "牵制"}
_NATURE_WORD = {EventNature.PURSUIT: "推进", EventNature.HAPPENING: "遭遇", EventNature.ROUTINE: "习惯"}
_CATEGORY_WORD = {EventCategory.WORK: "工作与事业", EventCategory.GROWTH: "学习与成长", EventCategory.HEALTH: "健康与身体",
                  EventCategory.FAMILY: "家庭", EventCategory.RELATIONSHIP: "关系", EventCategory.AFFAIRS: "生活事务",
                  EventCategory.LEISURE: "休闲与兴趣", EventCategory.INNER: "内心", EventCategory.OTHER: "其他"}
_STATUS_WORD = {EventStatus.BREWING: "酝酿", EventStatus.ACTIVE: "进行中", EventStatus.PAUSED: "搁置",
                EventStatus.ENDED: "结束", EventStatus.DORMANT: "沉寂"}


@dataclass
class EventsView:
    """一章（日 / 月 / 年）看到的事件：渲染好的“涉及的事”（人物用代号）、短标 → event_id、前情用到的段（算配料表）。"""

    text: str
    refs: dict[str, str]
    prior_segments: list[str]


def events_view(lo: date, hi: date, events: dict[str, LifeEvent], titles: dict[str, str], entries: Sequence[EventEntry],
                links: Sequence[EventLink], ref_of_segment: dict[str, str], day: bool) -> EventsView:
    """[lo, hi] 这个周期里出现过的事件，按前因后果排成链。entries 是这些事件的全部记录（这里按日期切成前情和周期内）。
    日：前情只取 lo 之前的记录、状态、关系（不用以后才知道的事）；“今天”标出处段的短标。月、年：列周期内的记录和转折。"""
    lo_s, hi_s = lo.isoformat(), hi.isoformat()
    by_event: dict[str, list[EventEntry]] = {}
    for x in sorted(entries, key=lambda x: (x.start_ms, x.segment_id)):
        by_event.setdefault(x.event_id, []).append(x)
    inside = {eid for eid, xs in by_event.items() if any(lo_s <= x.local_day.isoformat() <= hi_s for x in xs)
              and eid in events}
    if not inside:
        return EventsView("", {}, [])
    links = [l for l in links if l.live(lo, hi)]  # 这段时间里成立过的：没建立的、已失效的、撤销的都不用（不用以后才知道的事）
    order = sorted(inside, key=lambda e: max(x.start_ms for x in by_event[e] if x.local_day.isoformat() <= hi_s),
                   reverse=True)
    refs = {eid: f"E{i}" for i, eid in enumerate(order, 1)}
    prior: list[str] = []
    lines: list[str] = []
    shown: set[str] = set()

    def title(eid: str) -> str:
        return titles.get(eid) or events[eid].title

    def card(eid: str, pad: str) -> None:
        e, xs = events[eid], by_event[eid]
        before = [x for x in xs if x.local_day.isoformat() < lo_s]
        now = [x for x in xs if lo_s <= x.local_day.isoformat() <= hi_s]
        st, oc = e.status_at(lo if day else hi + timedelta(days=1))
        head = f"{pad}[{refs[eid]}] {title(eid)}（{_NATURE_WORD[e.nature]} · {_CATEGORY_WORD[e.category]} · "
        if before:
            head += f"{_STATUS_WORD[st]}{'，' + oc.value if oc else ''} · {before[0].local_day} 起，最近 {before[-1].local_day}）"
        else:
            head += ("这一天新出现）" if day else f"{_STATUS_WORD[st]} · 这段时间新出现）")
        lines.append(head)
        inner = pad + "    "
        if before:
            prior.extend(x.segment_id for x in before)
            lines.append(f"{inner}起点：{before[0].local_day} {before[0].fact}")
            ms_ = [x for x in before[1:] if x.milestone][-PRIOR_MILESTONES:]
            if ms_:
                lines.append(f"{inner}转折：" + "；".join(f"{x.local_day} {x.fact}" for x in ms_))
            rest = [x for x in before[1:] if x not in ms_][-PRIOR_RECENT:]
            if rest:
                lines.append(f"{inner}最近：" + "；".join(f"{x.local_day} {x.fact}" for x in rest))
        label = "今天" if day else "这段时间"
        lines.append(f"{inner}{label}：" + "；".join(
            (f"{x.fact}（{ref_of_segment[x.segment_id]}）" if day and x.segment_id in ref_of_segment
             else (x.fact if day else f"{x.local_day} {x.fact}")) for x in now))
        if day:
            st_now, _ = e.status_at(lo + timedelta(days=1))
            if before and st_now != st:
                lines.append(f"{inner}今天的状态变化：{_STATUS_WORD[st]} → {_STATUS_WORD[st_now]}")

    printed: set[str] = set()

    def walk(eid: str, pad: str) -> None:
        """链内按前因后果往下走；两件事之间有几种关系就列几行（每条关系只列一次），已经展开过的事件只写短标不再展开。"""
        if eid in shown:
            return
        shown.add(eid)
        card(eid, pad)
        for l in links:
            if eid not in (l.from_event_id, l.to_event_id) or l.link_key in printed:
                continue
            other = l.to_event_id if l.from_event_id == eid else l.from_event_id
            if other not in events:
                continue
            tag = f"[{refs[other]}] " if other in refs else ""
            if l.kind is EventLinkKind.CONFLICTS:
                printed.add(l.link_key)
                lines.append(f"{pad} ↔牵制 {tag}{title(other)}：{l.reason}")
                if other in inside:
                    walk(other, pad + "    ")
            elif l.from_event_id == eid:
                printed.add(l.link_key)
                if other in inside and other not in shown:
                    lines.append(f"{pad} └─{_LINK_WORD[l.kind]}→（{l.reason}）")
                    walk(other, pad + "    ")
                elif other in inside:
                    lines.append(f"{pad} └─{_LINK_WORD[l.kind]}→ {tag}{title(other)}（{l.reason}）")
                else:
                    lines.append(f"{pad} └─{_LINK_WORD[l.kind]}→ {title(other)}（{l.reason}；这段时间没有出现）")
            elif other not in inside:
                printed.add(l.link_key)
                lines.append(f"{pad} ←{_LINK_WORD[l.kind]}自 {title(other)}（{l.reason}）")
            elif other in shown:
                printed.add(l.link_key)
                lines.append(f"{pad} ←{_LINK_WORD[l.kind]}自 {tag}{title(other)}（{l.reason}）")

    roots = [e for e in order if not any(l.to_event_id == e and l.kind in _CHAIN_KINDS and l.from_event_id in inside
                                         for l in links)]
    for r in roots + order:
        if r not in shown:
            walk(r, "")
            lines.append("")
    head = ("今天涉及的事（按前因后果排列；前情只到昨天为止）：" if day else "这段时间涉及的事（按前因后果排列）：")
    return EventsView(head + "\n\n" + "\n".join(lines).strip(), {r: eid for eid, r in refs.items()},
                      list(dict.fromkeys(prior)))



# ---------------------------------------------------------------- 关系的生命周期（§3.1）

def _note(l: EventLink, day: date, op: str, reason: str, origin: str) -> None:
    l.history = [*l.history, {"day": day.isoformat(), "op": op, "kind": l.kind.value, "reason": reason, "origin": origin}]


def add_link(existing: dict[str, EventLink], new: EventLink, now_ms: int) -> EventLink | None:
    """新增或补证据：同一对事件、同一种关系只有一条（多种关系可以并存）。已有的：证据累加、理由更新、建立日期取更早的；
    失效后又有新证据且晚于失效日期 → 重新生效；误判撤销过的，只有拿出新证据才重新建（同样的证据不来回建删）。"""
    old = existing.get(new.link_key)
    if old is None:
        new.history = [{"day": new.since_day.isoformat(), "op": "created", "kind": new.kind.value, "reason": new.reason,
                        "origin": new.origin}]
        new.updated_ms = now_ms
        existing[new.link_key] = new
        return new
    fresh = [s for s in new.evidence if s not in old.evidence]
    if old.status is LinkStatus.RETRACTED:
        if not fresh:
            return None
        old.status, old.until_day = LinkStatus.ACTIVE, None
        _note(old, new.since_day, "created", new.reason, new.origin)
    elif old.status is LinkStatus.ENDED and old.until_day is not None and new.since_day >= old.until_day and fresh:
        old.status, old.until_day = LinkStatus.ACTIVE, None
        _note(old, new.since_day, "reopened", new.reason, new.origin)
    elif fresh:
        _note(old, new.since_day, "evidence", new.reason, new.origin)
    else:
        return None
    old.evidence = [*old.evidence, *fresh]
    old.reason = new.reason or old.reason
    old.since_day = min(old.since_day, new.since_day)
    old.updated_ms = now_ms
    return old


def apply_link_op(existing: dict[str, EventLink], link: EventLink, op: str, day: date, reason: str, origin: str,
                  evidence: str | None, kind: EventLinkKind | None, now_ms: int) -> tuple[list[EventLink], list[str]]:
    """对一条已有关系：end 失效（曾经成立、现在不成立，不删）/ reopen 恢复 / change 改类型（判断得更准了，原地改，键随类型变）/
    retract 误判撤销（两件事本来就没关系；留着防止反复建删，读取时不用）。返回 (要写的行, 要删的键)。"""
    l = existing.get(link.link_key, link)
    if evidence and evidence not in l.evidence:
        l.evidence = [*l.evidence, evidence]
    l.updated_ms = now_ms
    if op == "end" and l.status is LinkStatus.ACTIVE:
        l.status, l.until_day = LinkStatus.ENDED, day
        _note(l, day, "ended", reason, origin)
    elif op == "reopen" and l.status is LinkStatus.ENDED:
        l.status, l.until_day = LinkStatus.ACTIVE, None
        _note(l, day, "reopened", reason, origin)
    elif op == "retract" and l.status is not LinkStatus.RETRACTED:
        l.status = LinkStatus.RETRACTED
        _note(l, day, "retracted", reason, origin)
    elif op == "change" and kind is not None and kind is not l.kind and l.status is not LinkStatus.RETRACTED:
        key, frm, to = link_key(l.account_domain, l.user_id, l.from_event_id, l.to_event_id, kind)
        old_kind = l.kind
        moved = EventLink(key, l.account_domain, l.user_id, frm, to, kind, reason or l.reason, l.evidence, l.origin,
                          l.since_day, l.created_ms, l.status, l.until_day,
                          [*l.history, {"day": day.isoformat(), "op": "changed", "kind": kind.value,
                                        "reason": f"{old_kind.value} → {kind.value}：{reason}", "origin": origin}], now_ms)
        existing.pop(l.link_key, None)
        target = existing.get(key)
        if target is not None:  # 改成的那种关系已经有了：合成一条
            target.evidence = list(dict.fromkeys([*target.evidence, *moved.evidence]))
            target.history = [*target.history, *moved.history[len(l.history):]]
            target.since_day, target.updated_ms = min(target.since_day, moved.since_day), now_ms
            return [target], [l.link_key]
        existing[key] = moved
        return [moved], [l.link_key]
    else:
        return [], []
    existing[l.link_key] = l
    return [l], []


def drop_evidence(links: Sequence[EventLink], removed: set[str], now_ms: int) -> tuple[list[EventLink], list[str]]:
    """段作废：只去掉这些段的证据；证据全没了等于这条关系的依据没了，删掉（和误判一样，不是失效）。"""
    keep, gone = [], []
    for l in links:
        if not removed & set(l.evidence):
            continue
        rest = [s for s in l.evidence if s not in removed]
        if not rest:
            gone.append(l.link_key)
            continue
        l.evidence, l.updated_ms = rest, now_ms
        keep.append(l)
    return keep, gone
