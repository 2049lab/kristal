"""社交图谱记忆的线索实体、仓储契约与消歧准入纯规则（internals/social-graph.md）。

纯计算与协议定义，不依赖外部存储和模型：
- SocialClue：一段素材对一个角色的一条完整线索；
- 三要素准入（meets_three_elements）：是谁 + 叫什么 + 和用户什么关系 三项齐全才允许新建角色；
- 已有角色对齐辅助（match_existing_person）：名字/别名精确匹配 → 同音错字匹配（关系不冲突）→ 唯一关系槽位匹配。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping, Protocol, Sequence

from ....graph.directory import real_name
from ....graph.persons import PersonRecord, append_relation_desc
from ....models import ClueMode, TieStrength

CONSUMER = "social_graph.extract"
PERSON_PREFIX = "person:"
MAX_BATCH_SEGMENTS = 8          # 一次 extract 最多处理几段新段，读满了立即再投一张【初值】
CLUE_RAW_BUDGET = 24000         # T4 写一个人物记忆卡时附带的重点段原文总字数上限【初值】
TIDY_INTERVAL_MS = 7 * 86400 * 1000
TIDY_MIN_CLUES = 25

TIE_ORDER = {TieStrength.CORE: 0, TieStrength.CLOSE: 1, TieStrength.FAMILIAR: 2, TieStrength.DISTANT: 3}

# 唯一性极强的亲属称谓：即使没出现本名，本身就是稳定专属称谓，可作为合法名字注册
UNIQUE_KINSHIP = frozenset({
    "妈妈", "母亲", "老妈", "爸爸", "父亲", "老爸", "老婆", "妻子", "媳妇", "老公", "丈夫",
    "外婆", "姥姥", "外公", "姥爷", "奶奶", "爷爷", "岳父", "岳母", "公公", "婆婆",
})

# 泛指或情绪化代称：不能作为新建人物的 name（只能用来对齐已有角色）
_VAGUE_CALL = re.compile(
    r"^(我?(的|那个|一个|某位|某个)?(傻逼|奇葩|前|现|直属|大)?(老板|领导|上级|主管|经理|同事|朋友|好朋友|老朋友|发小|"
    r"同学|老同学|室友|客户|合作方|老师|医生|司机|师傅|外卖员|快递员|路人|网友|对象|男朋友|女朋友)|"
    r"对方|别人|大家|朋友们|同事们|家里人|那个人|某人)$"
)


def person_unit(person_id: str) -> str:
    return f"{PERSON_PREFIX}{person_id}"


def person_of_unit(unit: str) -> str | None:
    return unit[len(PERSON_PREFIX):] if unit.startswith(PERSON_PREFIX) and len(unit) > len(PERSON_PREFIX) else None


def clean_call_name(name: str | None) -> str | None:
    """清洗候选人物名字：去掉泛称、说话人编号和纯角色代称；保留真实姓名、昵称、外号及唯一亲属称谓。"""
    s = (real_name(name) or "").strip()
    if not s or len(s) > 32:
        return None
    if s in UNIQUE_KINSHIP:
        return s
    if _VAGUE_CALL.match(s):
        return None
    return s


def meets_three_elements(name: str | None, relation_to_user: str | None, identity: str | None) -> bool:
    """三要素准入标准（concepts §6.4.2）：是谁（identity）+ 叫什么（name）+ 和用户什么关系（relation_to_user）同时明确。"""
    valid_name = clean_call_name(name)
    rel = (relation_to_user or "").strip()
    ident = (identity or "").strip()
    if not valid_name or not rel or not ident:
        return False
    if rel in ("未知", "不明", "路人", "陌生人", "无关人员"):
        return False
    return True


def normalize_relation_slot(rel: str | None) -> str:
    """归一常见唯一关系槽位，辅助把“傻逼老板”“我直属领导”对齐到已有唯一老板节点。"""
    s = (rel or "").strip()
    if not s:
        return ""
    for canonical, words in (
        ("boss", ("老板", "直属上级", "直属领导", "主管", "leader", "老大")),
        ("mother", ("妈妈", "母亲", "老妈", "我妈")),
        ("father", ("爸爸", "父亲", "老爸", "我爸")),
        ("spouse", ("老婆", "妻子", "老公", "丈夫", "伴侣", "爱人", "女朋友", "男朋友", "对象")),
    ):
        if any(w in s.lower() for w in words):
            return canonical
    return ""


def relations_conflict(a: str | None, b: str | None) -> bool:
    """两个关系明显分属互斥大类（如一个是家人、一个是上级同事）时返回 True，避免同音异人误合。"""
    sa, sb = normalize_relation_slot(a), normalize_relation_slot(b)
    if sa and sb and sa != sb:
        return True
    family = ("妈", "爸", "父母", "老婆", "老公", "妻", "夫", "姐", "哥", "弟", "妹", "婆", "爷", "奶", "舅", "姨", "叔", "姑", "表", "堂")
    work = ("老板", "上级", "领导", "同事", "下属", "客户", "主管", "经理", "总监")
    ra, rb = (a or ""), (b or "")
    fa, fb = any(w in ra for w in family), any(w in rb for w in family)
    wa, wb = any(w in ra for w in work), any(w in rb for w in work)
    return (fa and wb) or (fb and wa)


def match_existing_person(name: str | None, relation_to_user: str | None, raw_ref: str | None,
                          roster: Sequence[PersonRecord]) -> PersonRecord | None:
    """在模型未给 existing_code 或给错时，按确定性多重信号在现有角色表中查找唯一匹配：
    1. 名字 / 别名 / spoken_names 精确相等（唯一且关系不冲突）；
    2. 读音模糊匹配（如“张散 / 张伞” → “张三”，唯一且关系不冲突）；
    3. 唯一关系槽位匹配（如指代“傻逼老板”、角色表里只有一个老板节点）。"""
    humans = [p for p in roster if p.visible and p.person_type == "human"]
    candidates_text = [t.strip() for t in (name, raw_ref) if t and t.strip()]
    for text in candidates_text:
        exact = [p for p in humans if p.matches_name(text) and not relations_conflict(relation_to_user, p.relation_to_user)]
        if len(exact) == 1:
            return exact[0]
    cleaned = clean_call_name(name)
    if cleaned and len(cleaned) >= 2:
        phonetic_hits = [p for p in humans if p.sounds_like(cleaned)
                         and not relations_conflict(relation_to_user, p.relation_to_user)]
        if len(phonetic_hits) == 1:
            return phonetic_hits[0]
    slot = normalize_relation_slot(relation_to_user) or normalize_relation_slot(raw_ref) or normalize_relation_slot(name)
    if slot:
        slot_hits = [p for p in humans if normalize_relation_slot(p.relation_to_user) == slot
                     or normalize_relation_slot(p.description) == slot]
        if len(slot_hits) == 1 and (not cleaned or not slot_hits[0].name or slot_hits[0].sounds_like(cleaned)):
            return slot_hits[0]
    return None


@dataclass
class SocialClue:
    """kristal_social_clues 表的一行：一段素材对一个人物的一条完整线索。"""

    segment_id: str
    person_id: str
    account_domain: str
    user_id: str
    local_day: date
    start_ms: int
    mode: ClueMode
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    weight: float = 0.5
    milestone: bool = False
    label_id: str = ""
    from_person_id: str | None = None
    created_ms: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.local_day, str):
            self.local_day = date.fromisoformat(self.local_day)
        self.mode = ClueMode(self.mode)
        self.weight = min(1.0, max(0.0, float(self.weight)))

    @property
    def attributes(self) -> Mapping[str, Any]:
        v = self.detail.get("attributes")
        return v if isinstance(v, Mapping) else {}

    @property
    def relation_signal(self) -> str:
        return str(self.detail.get("relation_signal") or "")

    @property
    def quotes(self) -> list[str]:
        v = self.detail.get("quotes")
        return [str(x) for x in v if x] if isinstance(v, list) else []

    @property
    def co_persons(self) -> list[str]:
        v = self.detail.get("co_persons")
        return [str(x) for x in v if x] if isinstance(v, list) else []

    @property
    def peer_relations(self) -> list[dict[str, str]]:
        v = self.detail.get("peer_relations")
        return [dict(x) for x in v if isinstance(x, Mapping) and x.get("to_person_id") and x.get("type")] \
            if isinstance(v, list) else []


def merge_clue_pair(a: SocialClue, b: SocialClue, target_person_id: str) -> SocialClue:
    """同一段里两条线索合并到同一个人物（如跨角色合并时）：保留更重要的一条为主，合并细节、引文与关联关系。"""
    hi, lo = (a, b) if a.weight >= b.weight else (b, a)
    summary = hi.summary if lo.summary in hi.summary else f"{hi.summary}；{lo.summary}".strip("；")
    attrs = {**lo.attributes, **hi.attributes}
    rel_sig = hi.relation_signal or lo.relation_signal
    quotes = list(dict.fromkeys([*hi.quotes, *lo.quotes]))[:4]
    co = [c for c in dict.fromkeys([*hi.co_persons, *lo.co_persons]) if c != target_person_id]
    seen_rel: dict[str, dict[str, str]] = {}
    for r in [*lo.peer_relations, *hi.peer_relations]:
        other_id = r["to_person_id"]
        if other_id == target_person_id:
            continue
        if other_id in seen_rel:
            prev = seen_rel[other_id]
            merged_desc = append_relation_desc(prev.get("description"), r.get("description")) or ""
            seen_rel[other_id] = {"to_person_id": other_id, "type": r["type"] or prev["type"], "description": merged_desc}
        else:
            seen_rel[other_id] = dict(r)
    detail = {"attributes": attrs, "relation_signal": rel_sig, "quotes": quotes,
              "co_persons": co, "peer_relations": list(seen_rel.values())}
    return SocialClue(
        segment_id=hi.segment_id, person_id=target_person_id, account_domain=hi.account_domain, user_id=hi.user_id,
        local_day=min(a.local_day, b.local_day), start_ms=min(a.start_ms, b.start_ms), mode=hi.mode,
        summary=summary, detail=detail, weight=max(a.weight, b.weight), milestone=a.milestone or b.milestone,
        label_id=hi.label_id, from_person_id=hi.from_person_id or lo.person_id, created_ms=max(a.created_ms, b.created_ms),
    )


def tidy_due(tidied_ms: int, now_ms: int, clues_since: int) -> bool:
    if clues_since <= 0:
        return False
    if clues_since >= TIDY_MIN_CLUES:
        return True
    return (now_ms - tidied_ms) >= TIDY_INTERVAL_MS


@dataclass(frozen=True)
class SocialGraphState:
    extracted_rev: int = 0
    tidied_ms: int = 0
    tidy_batch: str | None = None
    updated_ms: int = 0


class SocialGraphRepo(Protocol):
    """社交图谱记忆的线索与进度仓储（内存实现与 MySQL/SQLite 实现共用契约）。"""

    def clues_of(self, d: str, u: str, person_ids: Sequence[str]) -> list[SocialClue]: ...
    def clues_of_segments(self, d: str, u: str, segment_ids: Sequence[str]) -> list[SocialClue]: ...
    def clues_of_user(self, d: str, u: str) -> list[SocialClue]: ...
    def state(self, d: str, u: str) -> SocialGraphState: ...
    def count_clues_since(self, d: str, u: str, since_ms: int) -> int: ...
    def apply_extract(self, d: str, u: str, removed_segments: Sequence[str], upserts: Sequence[SocialClue],
                      extracted_rev: int, now_ms: int) -> None: ...
    def mark_tidied(self, d: str, u: str, batch_id: str, now_ms: int) -> None: ...
    def merge_person(self, d: str, u: str, source_person_id: str, target_person_id: str) -> list[str]: ...
    def delete_person(self, d: str, u: str, person_id: str) -> int: ...
    def delete_user(self, d: str, u: str) -> int: ...
