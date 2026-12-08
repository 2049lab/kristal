"""社交图谱的领域规则（docs/concepts.md §8）：人物、样本、关系、归属，代号渲染，置信度分档。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

PERSON_TYPES = ("user", "human", "agent")
SOURCES = ("user", "imported", "memory", "inferred")
MODALITIES = ("voice", "face", "body")
ROLES = ("speaker", "mentioned", "present")
SAMPLE_KINDS = ("anchor", "observed")

# 置信度分档：高 → 归属并显示名字；中 → 归属但不显示名字；低 → 不归属到已有人物
HIGH_CONFIDENCE = 0.8
MID_CONFIDENCE = 0.5
SAMPLE_USABLE_QUALITY = 0.6
# 每个人物、每种模态的样本上限（internals/storage.md §2）【初值】
ANCHOR_LIMIT = 10
OBSERVED_LIMIT = 20
OBSERVED_PER_ITEM = 3

# 用户本人在观察、记忆里写成 {{me}}（domain/graph/directory.py），读取时和真实代号一样渲染
TOKEN = re.compile(r"\{\{(me|p_[A-Za-z0-9_]+)\}\}")
ANONYMOUS = "某人"


def confirmed(source: str, confidence: float | None) -> bool:
    """来源是用户、调用方或社交图谱记忆提取，或推断置信度够高，才算身份已确认、可以显示名字。"""
    return source in ("user", "imported", "memory") or (confidence or 0) >= HIGH_CONFIDENCE


def stable_id(prefix: str, *parts: str) -> str:
    """由业务键确定的 ID：多个实例并发创建同一个对象（本人、同一条原文里的同一个未知说话人）得到同一个 ID。"""
    return f"{prefix}_{hashlib.sha1(chr(10).join(parts).encode()).hexdigest()[:20]}"


def me_key(domain: str, user: str) -> str:
    return hashlib.sha1(f"{domain}\n{user}\nme".encode()).hexdigest()


def locator_key(locator: dict[str, Any]) -> str:
    return json.dumps(locator, sort_keys=True, separators=(",", ":"))


def where_key(item_id: str, locator: dict[str, Any], role: str) -> str:
    """归属的唯一键：原文里的一处、一种角色只有一个归属。"""
    return hashlib.sha1(f"{item_id}\n{locator_key(locator)}\n{role}".encode()).hexdigest()


@dataclass
class PersonRecord:
    person_id: str
    account_domain: str
    user_id: str
    person_type: str
    source: str
    created_at: str
    updated_at: str
    name: str | None = None
    aliases: list[str] = field(default_factory=list)
    description: str | None = None
    relation_to_user: str | None = None
    confidence: float | None = None
    merged_into: str | None = None
    deleted: bool = False
    appearance: str | None = None
    appearance_source: str | None = None
    voice_traits: str | None = None
    voice_traits_source: str | None = None
    profile: dict[str, Any] = field(default_factory=dict)   # 当前画像：维度 → {value, source, locked, updated_at}
    profile_version: int = 0
    profile_since: str | None = None                        # 有比最新快照更早的证据没吸收（YYYY-MM-DD）
    last_seen_ms: int | None = None
    spoken_names: list[str] = field(default_factory=list)   # 名字常被听成的写法、英文名（按读音匹配用）

    @property
    def confirmed(self) -> bool:
        return confirmed(self.source, self.confidence)

    @property
    def me_key(self) -> str | None:
        return me_key(self.account_domain, self.user_id) if self.person_type == "user" else None

    @property
    def visible(self) -> bool:
        return not self.deleted and not self.merged_into

    @property
    def all_names(self) -> list[str]:
        return [n for n in [self.name, *self.aliases, *self.spoken_names] if n]

    def matches_name(self, text: str) -> bool:
        return any(n == text for n in self.all_names)

    def sounds_like(self, text: str) -> bool:
        """读音对得上（ASR 把名字听写错时用；只是线索）。"""
        from .phonetic import sounds_like
        return sounds_like(text, self.all_names)


@dataclass
class SampleRecord:
    """一个样本：锚点（用户注册或确认）或观察样本（比对、订正时留下，只用来比对和描述）。"""

    sample_id: str
    person_id: str
    modality: str
    quality: float
    created_at: str
    ref: dict[str, Any] | None = None
    from_: dict[str, Any] | None = None     # {item_id, locator}
    account_domain: str = ""
    user_id: str = ""
    kind: str = "anchor"
    media: str = "audio"
    duration_ms: int | None = None
    reason: str | None = None
    origin: str | None = None

    @property
    def usable(self) -> bool:
        return self.kind == "anchor" and self.quality >= SAMPLE_USABLE_QUALITY

    def to_dict(self, reason: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"sample_id": self.sample_id, "modality": self.modality, "kind": self.kind}
        if self.ref:
            out["ref"] = self.ref
        if self.from_:
            out["from"] = self.from_
        out.update({"quality": round(self.quality, 2), "usable": self.usable})
        if not self.usable:
            out["reason"] = reason or self.reason or ("观察样本，只用来比对" if self.kind == "observed"
                                                      else "质量不够：时长太短或有杂音")
        out["created_at"] = self.created_at
        return out


@dataclass
class RelationRecord:
    relation_id: str
    account_domain: str
    user_id: str
    from_person_id: str
    to_person_id: str
    type: str
    source: str
    created_at: str
    description: str | None = None
    confidence: float | None = None
    deleted: bool = False

    @property
    def pair_key(self) -> str:
        return hashlib.sha1("\n".join([self.account_domain, self.user_id, self.from_person_id, self.to_person_id,
                                       self.type]).encode()).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"relation_id": self.relation_id, "from_person_id": self.from_person_id,
                               "to_person_id": self.to_person_id, "type": self.type}
        if self.description:
            out["description"] = self.description
        out["source"] = self.source
        if self.source == "inferred" and self.confidence is not None:
            out["confidence"] = round(self.confidence, 2)
        out["created_at"] = self.created_at
        return out


@dataclass
class AttributionRecord:
    """原文某处归属到哪个人物。cluster_id 是说话人槽位（原文 + 调用方的 key，如 spk1）：同一个声音、同一张脸
    串成一组，订正时可以整组改。“谁说了哪句话”以这张表为准（用户订正过的 source = user，写入永不覆盖）。"""

    attribution_id: str
    item_id: str
    locator: dict[str, Any]
    role: str
    person_id: str
    source: str
    cluster_id: str | None = None
    confidence: float | None = None
    account_domain: str = ""
    user_id: str = ""
    item_version: int = 1
    updated_at: str = ""

    @property
    def where_key(self) -> str:
        return where_key(self.item_id, self.locator, self.role)


SELF_THIRD = "你"   # 旁观者视角的记忆（人生叙事、事件、人生快照）里对用户本人的统一称呼（concepts §6.6）


def render(template: str | None, lookup: Callable[[str], "PersonRecord | None"],
           third_person: bool = False, aliases: dict[str, str] | None = None) -> str | None:
    """把 `{{p_3}}` 换成人物当前的名字；身份未确认、已删除或没有名字的，用这份内容自己给的称呼（aliases，
    如人生叙事里“那位刚辞职的老同学”），没有称呼时换成“某人”。
    用户本人默认显示成“我”（段、原文这类第一人称的记录）；third_person（旁观者的第三人称：人生叙事、事件、人生快照）时
    统一显示成“你”（本人的名字只用于认人与资料展示，concepts §6.6）。"""
    if template is None:
        return None

    def sub(m: re.Match) -> str:
        p = lookup(m.group(1))
        if p is not None and not p.deleted and p.person_type == "user":
            return SELF_THIRD if third_person else "我"
        if p is None or p.deleted or not p.name or not p.confirmed:
            if m.group(1) == "me":
                return SELF_THIRD if third_person else "我"
            return (aliases or {}).get(m.group(1)) or ANONYMOUS
        return p.name

    return TOKEN.sub(sub, template)


def template_ids(template: str | None) -> list[str]:
    return list(dict.fromkeys(TOKEN.findall(template or "")))


def to_template(text: str, persons: list[PersonRecord]) -> str:
    """把正文里出现的已知人名换成代号（用户本人换成 {{me}}）。名字长的先换，避免“张三丰”被“张三”截断。"""
    names = sorted(((n, "me" if p.person_type == "user" else p.person_id)
                    for p in persons if not p.deleted
                    for n in [p.name, *p.aliases] if n and (p.person_type != "user" or len(n) >= 2)),
                   key=lambda x: -len(x[0]))
    for n, pid in names:
        text = text.replace(n, "{{" + pid + "}}")
    return text


MAX_REL_DESC_PARTS = 5      # 单条 memory 关系边最多保留几句增量说明【初值】
MAX_REL_DESC_CHARS = 300    # 单条 memory 关系边说明总字符上限【初值】
_PUNCT_STRIP = " \t\r\n。；;，,！!？?"


def _norm_clause(text: str) -> str:
    return re.sub(r"[\s，,。；;、“”\"'（）()]+", "", text or "")


def append_relation_desc(existing: str | None, delta: str | None,
                         max_parts: int = MAX_REL_DESC_PARTS, max_chars: int = MAX_REL_DESC_CHARS) -> str | None:
    """将新发现的关系增量短句去重追加到既有说明上：子串已存在则跳过，超集则原地升级，超出上限保留首句背景 + 最新增量。"""
    parts = [p.strip(_PUNCT_STRIP) for p in re.split(r"[；;\n]+", existing or "") if p.strip(_PUNCT_STRIP)]
    incoming = [p.strip(_PUNCT_STRIP) for p in re.split(r"[；;\n]+", delta or "") if p.strip(_PUNCT_STRIP)]
    for item in incoming:
        ni = _norm_clause(item)
        if not ni:
            continue
        replaced = False
        skip = False
        for idx, cur in enumerate(parts):
            nc = _norm_clause(cur)
            if ni in nc:
                skip = True
                break
            if nc and nc in ni:
                parts[idx] = item
                replaced = True
                break
        if not skip and not replaced:
            parts.append(item)
    if not parts:
        return None
    if len(parts) > max_parts:
        parts = [parts[0], *parts[-(max_parts - 1):]]
    while len(parts) > 1 and len("；".join(parts)) > max_chars:
        parts.pop(1 if len(parts) > 2 else 0)
    joined = "；".join(parts)
    return joined[:max_chars]


def choose_relation_type(old_from: str, old_to: str, old_type: str,
                         new_from: str, new_to: str, new_type: str) -> tuple[str, str, str]:
    """选择更新后的 (from_id, to_id, type)：若新词只是旧具体关系词的截短子串（如“同项目同事”→“同事”）则保留原具体词，否则随新定位更新。"""
    nt = (new_type or "").strip()[:64]
    if not nt:
        return old_from, old_to, old_type
    if old_type and nt in old_type and len(nt) < len(old_type):
        return old_from, old_to, old_type
    return new_from, new_to, nt

