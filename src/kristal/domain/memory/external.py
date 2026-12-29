"""外部记忆框架的接入（docs/internals/external-memory.md）：把开源记忆框架（mem0 等）当成 Kristal 的一种记忆类型。

存储和检索走外部框架自己的逻辑；权限、溯源、审计、注销由 Kristal 在外层统一保证。

- 工作单元是**命名空间** `ns:<label_id>`（用户 × 配料表）：同一个配料表的段写进外部框架的同一个命名空间，
  密级不同的内容不会被外部框架合并。
- T4 产出的是这个命名空间的**账本记录**：配料表就是命名空间的配料表，读取时的权限判定、审计原样适用；
  账本记着同步到的 revision、每个单元的内容版本和它在外部框架里产生的记忆 ID。
- 变化按单元比对，分成 added / rewritten / recut / withdrawn。added、rewritten 交给子类的 apply（怎么写由框架决定，
  比如写反例交给它自己消化冲突）；recut 什么都不做；withdrawn 必须真正删掉（按 ID 删，删不了就重建命名空间）。

子类只实现 apply、search、drop，按需覆盖 to_messages、delete_ids、namespace_of。
"""

from __future__ import annotations

import hashlib
import json
from abc import abstractmethod
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, ClassVar, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, ValidationError

from .. import timeutil
from ..graph.directory import ME, PersonCard
from ..observation.model import FILE_BLOCKS, Segment, SegmentChange, render_content_text
from ..ports import Generator
from .base import MemoryModel, MemoryReader, RecallQuery, RecallScope, MemoryQuery
from .lens import EXTERNAL_FACT_FACET
from .model import BuildInput, Candidate, MemoryDraft, MemoryRecord, UserKey

UNIT_PREFIX = "ns:"
USER_LABEL = "用户"            # 用户本人没有名字时的叫法
LEDGER_MAX_UNITS = 50_000   # 一个命名空间的账本最多记这么多单元，超过告警（以后按时间拆分命名空间）【初值】
CHANGES_PAGE = 1000          # 一次读多少条段变化
SEARCH_SCAN = 50             # 带问题读取时最多查多少个命名空间【初值】

ADDED, REWRITTEN, RECUT, WITHDRAWN = "added", "rewritten", "recut", "withdrawn"


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExternalParams(BaseModel):
    """组合规则里外部记忆类型的参数：min_score 过滤精排得分低于阈值的无关命中（按需采用）。"""

    model_config = ConfigDict(extra="forbid")
    min_score: float = 0.0


@dataclass(frozen=True)
class ExternalUnit:
    """一个单元（一条消息、一句话、一段切片）交给外部框架时的样子。"""

    ref: str                          # 单元引用：原文 ID + 原文里的位置，同一个单元在新旧段里不变
    segment_id: str
    at: datetime
    utc_offset: str
    speaker: str | None               # 人物代号（me / p_3）或分离标签 / “其他人”
    speaker_name: str                 # 已换成名字的说话人
    role: str | None                  # user / participant / assistant / None（静态无轮次切片）
    text: str                         # 文字；文件块写成占位
    content: tuple[dict[str, Any], ...]   # 原样的内容块（含图片、音视频 time_ms、文件），多模态框架可以自己取用
    rev: str                          # 内容版本：内容、说话人、角色、起止时间与来源的摘要
    end_at: datetime | None = None    # 精确结束时间（语音句、视频片段、整段切片）；瞬时消息为 None
    observation_id: str = ""          # 所属素材线 ID（跨 Segment 串联同一场会话/录音/文档）
    seq: int = 0                      # 所属 Segment 在 Observation 内的顺序号
    kind: str = ""                    # 素材大类（conversation / document / media / event / custom）
    subtype: str = ""                 # 素材子类型（如 agent.session / transcript.ambient / audio / note / doc）
    owner_app_id: str = ""            # 写入应用 ID
    origin: str = ""                  # 来源系统或设备标识（Item.source.origin，如 claude_code / glasses）
    source_context: dict[str, Any] = field(default_factory=dict)

    @property
    def end(self) -> datetime:
        return self.end_at if self.end_at is not None and self.end_at >= self.at else self.at

    @property
    def files(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") in FILE_BLOCKS and b.get("ref")]


@dataclass(frozen=True)
class ExternalChange:
    kind: str                         # added / rewritten / withdrawn（recut 不交给子类）
    ref: str
    new: ExternalUnit | None = None
    old: ExternalUnit | None = None
    old_ids: tuple[str, ...] = ()     # 旧版在外部框架里产生的记忆 ID


@dataclass(frozen=True)
class ExternalHit:
    """外部框架的一条检索结果：文字、分数、来自哪些单元或外部文档/事件 ID（基类据此对到段）、框架特有的字段。"""

    text: str
    score: float = 0.0
    refs: tuple[str, ...] = ()
    id: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    source_ids: tuple[str, ...] = ()


@dataclass
class Ledger:
    """账本（账本记录的 data）：namespace、同步到的 revision、单元引用 → {rev, ids, seg, at}。"""

    namespace: str
    revision: int = 0
    units: dict[str, dict[str, Any]] = field(default_factory=dict)

    @staticmethod
    def of(record: MemoryRecord | None, namespace: str) -> "Ledger":
        if record is None:
            return Ledger(namespace)
        d = record.data
        return Ledger(d.get("namespace") or namespace, int(d.get("revision") or 0), dict(d.get("units") or {}))

    def written(self, ref: str) -> bool:
        """这个单元已经写进外部框架了（重试时子类据此跳过）。"""
        return ref in self.units

    def to_dict(self) -> dict[str, Any]:
        return {"namespace": self.namespace, "revision": self.revision, "units": self.units}


def unit_ref(entry: Mapping[str, Any], idx: int = 0) -> str:
    src = entry.get("source") or {}
    loc = src.get("locator")
    if loc:
        return f"{src.get('item_id')}#{json.dumps(loc, ensure_ascii=False, sort_keys=True)}"
    return f"{src.get('item_id')}#{idx}"


def _rev(entry: Mapping[str, Any], origin: str = "") -> str:
    body: list[Any] = [entry.get("content"), entry.get("speaker"), entry.get("role"), entry.get("at")]
    if entry.get("end_at") and entry.get("end_at") != entry.get("at"):
        body.append(entry.get("end_at"))
    if origin:
        body.append(origin)
    return hashlib.sha1(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _seg_rev(text: str, start_at: datetime, end_at: datetime | None, origin: str = "") -> str:
    body: list[Any] = [text, timeutil.iso(start_at)]
    if end_at is not None and end_at != start_at:
        body.append(timeutil.iso(end_at))
    if origin:
        body.append(origin)
    return hashlib.sha1(json.dumps(body, ensure_ascii=False).encode()).hexdigest()[:16]


def _text(content: Sequence[Mapping[str, Any]], *, spoken: bool = False) -> str:
    return render_content_text(content, spoken=spoken)


def _speaker_label(speaker: str | None, role: str | None, card: PersonCard | None) -> str:
    if card is not None:
        if card.name:
            return card.name
        if card.aliases:
            return card.aliases[0]
        if card.relation_to_user:
            return card.relation_to_user
    if speaker == ME:
        return USER_LABEL
    if speaker and not str(speaker).startswith("p_"):
        return str(speaker)
    return "参会者" if role == "participant" else (USER_LABEL if role == "user" else "")


def _render_point_tokens(text: str, persons: Mapping[str, PersonCard]) -> str:
    if not text or "{{" not in text:
        return text

    def sub(m: Any) -> str:
        code = m.group(1)
        card = persons.get(code)
        return _speaker_label(code, "user" if code == ME else "participant", card) or USER_LABEL

    from ..graph.persons import TOKEN
    return TOKEN.sub(sub, text)


def _is_turn_segment(s: Segment) -> bool:
    return str(s.kind) == "conversation" or (str(s.kind) == "media" and s.subtype == "audio")


def units_of(segment: Segment, persons: Mapping[str, PersonCard]) -> list[ExternalUnit]:
    """段 → 交给外部框架的消费单元：
    - index 档（entries/text 已由认知透镜清空，仅保留 points）：将要点渲染为紧凑无角色事实单元（不伪造为 user 原话）；
    - full 档对话/多说话人：按轮次提取（保留原始 role、speaker、精确 end_at 及媒体块 description/time_ms）；
    - full 档无说话人切片：直接消费整段 Segment.text。"""
    src_ctx = dict(segment.source_context or {})
    origin = str(src_ctx.get("origin") or "").strip()
    common_kw: dict[str, Any] = {
        "observation_id": segment.observation_id,
        "seq": segment.seq,
        "kind": str(segment.kind),
        "subtype": segment.subtype,
        "owner_app_id": segment.owner_app_id,
        "origin": origin,
        "source_context": src_ctx,
    }
    if not segment.entries and not (segment.text or "").strip() and segment.points:
        rendered_pts = "\n".join(f"- {_render_point_tokens(p, persons)}" for p in segment.points)
        rev = _seg_rev(rendered_pts, segment.start_at, segment.end_at, origin)
        return [ExternalUnit(f"pts:{segment.segment_id}", segment.segment_id, segment.start_at, segment.utc_offset,
                             None, "", None, rendered_pts, (), rev, end_at=segment.end_at, **common_kw)]
    has_turns = str(segment.kind) == "conversation" or any(e.get("speaker") for e in segment.entries)
    if not has_turns:
        txt = (segment.text or "").strip()
        if not txt:
            return []
        all_blocks = tuple(b for e in segment.entries for b in (e.get("content") or []))
        rev = _seg_rev(txt, segment.start_at, segment.end_at, origin)
        return [ExternalUnit(f"seg:{segment.segment_id}", segment.segment_id, segment.start_at, segment.utc_offset,
                             None, "", None, txt, all_blocks, rev, end_at=segment.end_at, **common_kw)]
    out = []
    for i, e in enumerate(segment.entries):
        speaker = e.get("speaker")
        card = persons.get(speaker) if speaker else None
        name = _speaker_label(speaker, e.get("role"), card)
        at_dt = timeutil.parse(e["at"])
        raw_end = e.get("end_at")
        end_dt = timeutil.parse(raw_end) if raw_end else None
        out.append(ExternalUnit(unit_ref(e, i), segment.segment_id, at_dt, segment.utc_offset, speaker,
                                name, e.get("role"), _text(e.get("content") or [], spoken=bool(speaker)),
                                tuple(e.get("content") or []), _rev(e, origin), end_at=end_dt, **common_kw))
    return out


def classify(ledger: Ledger, changes: Sequence[SegmentChange], segments: Mapping[str, list[ExternalUnit]],
             old_units: Mapping[str, ExternalUnit]) -> tuple[list[ExternalChange], dict[str, ExternalUnit], list[str]]:
    """按 revision 顺序回放段变化，和账本比对：返回 (交给子类的变化, 回放后当前有效的单元, 只是重切的单元)。
    segments：涉及的段的单元；old_units：账本里被动到的单元原来的样子（从它所在的段里取）。"""
    current: dict[str, ExternalUnit | None] = {}
    touched: set[str] = set()
    for c in sorted(changes, key=lambda c: c.revision):
        for u in segments.get(c.segment_id, []):
            touched.add(u.ref)
            if c.op == SegmentChange.ADD:
                current[u.ref] = u
            elif current.get(u.ref, None) is not None and current[u.ref].segment_id == c.segment_id:
                current[u.ref] = None
            elif u.ref not in current and ledger.units.get(u.ref, {}).get("seg") == c.segment_id:
                current[u.ref] = None
    out: list[ExternalChange] = []
    recut: list[str] = []
    alive: dict[str, ExternalUnit] = {}
    for ref in sorted(touched):
        now, before = current.get(ref, None), ledger.units.get(ref)
        if ref not in current:            # 只在作废的段里出现过、账本里也不是它：和这个命名空间无关
            continue
        if now is not None:
            alive[ref] = now
        if before is None:
            if now is not None:
                out.append(ExternalChange(ADDED, ref, new=now))
        elif now is None:
            out.append(ExternalChange(WITHDRAWN, ref, old=old_units.get(ref), old_ids=tuple(before.get("ids") or ())))
        elif now.rev == before.get("rev"):
            recut.append(ref)
        else:
            out.append(ExternalChange(REWRITTEN, ref, new=now, old=old_units.get(ref),
                                      old_ids=tuple(before.get("ids") or ())))
    return out, alive, recut


class ExternalMemoryModel(MemoryModel):
    """外部记忆框架的基类（模板方法）：编排在这里，子类只和外部框架打交道。"""

    params_model = ExternalParams
    config_model: ClassVar[type[BaseModel]] = NoOptions
    default_enabled = False                 # 外部框架默认不启用：部署方在 [memory_types.<名字>] 里显式打开
    sources = ("*/*",)
    facet = EXTERNAL_FACT_FACET
    debounce_seconds = 1800                 # 【初值】
    narration = "first"
    # True：改写时基类先按 ID 删掉旧版产生的外部记忆，再把新版交给 apply（适合只新增、不修改的框架，如 mem0 2.x）；
    # False：旧版 ID 随 rewritten 交给 apply，怎么处理由子类决定（如写反例）
    rewrite_replaces: ClassVar[bool] = False
    search_timeout: ClassVar[float] = 5.0   # 带问题读取时，全部命名空间一起检索最多等多久（秒）【初值】

    def __init__(self) -> None:
        self.options: BaseModel = self.config_model()

    # ---------------- 子类实现 ----------------
    @abstractmethod
    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        """把 added / rewritten 写进外部框架。返回 单元引用 → 这次产生或改动的外部记忆 ID。
        ledger.written(ref) 为真的单元已经写过（上一次在记账前中断），可以跳过。"""

    @abstractmethod
    def search(self, namespace: str, query: str, limit: int, *, time_range: tuple[datetime | None, datetime | None]
               = (None, None)) -> list[ExternalHit]:
        """在一个命名空间里检索。"""

    @abstractmethod
    def drop(self, namespace: str) -> None:
        """清空一个命名空间（注销、撤出时退回重建）。"""

    # ---------------- 钩子 ----------------
    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool:
        """按外部记忆 ID 删除；不支持时返回 False，基类退回重建命名空间。"""
        return False

    def to_messages(self, unit: ExternalUnit) -> list[dict[str, Any]]:
        """一个单元 → 外部框架的消息。默认：用户、助手按角色；写明是谁说的（用户本人知道名字时也写，多人转写的参会者始终保留称呼），
        都带上当地时间与星期（避免外部抽取心算星期偏差），标点按语种自适应。"""
        when = f"{timeutil.local(unit.at, unit.utc_offset):%Y-%m-%d %a %H:%M}"
        if unit.role == "assistant":
            return [{"role": "assistant", "content": unit.text}]
        hide = (unit.role == "user" and unit.speaker_name == USER_LABEL) or not unit.speaker_name
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in f"{unit.speaker_name}{unit.text}")
        sep = "：" if has_cjk else ": "
        who = "" if hide else f"{unit.speaker_name}{sep}"
        return [{"role": "user", "content": f"[{when}] {who}{unit.text}"}]

    def namespace_of(self, key: UserKey, label_id: str) -> str:
        h = hashlib.sha1(f"{key.account_domain}\n{key.user_id}\n{label_id}".encode()).hexdigest()
        return f"kristal_{h[:24]}"

    # ---------------- 配置 ----------------
    def configure(self, options: Mapping[str, Any]) -> None:
        try:
            self.options = self.config_model.model_validate(dict(options))
        except ValidationError as e:
            raise ValueError(f"记忆类型 {self.memory_type} 的 options 不对：{e}") from None

    # ---------------- T3 / T4 ----------------
    def affected_units(self, changes: Sequence[SegmentChange]) -> set[str]:
        return {UNIT_PREFIX + c.label_id for c in changes if c.label_id}

    def _project_live(self, key: UserKey, reader: MemoryReader, raw_segs: Sequence[Segment]) -> dict[str, Segment]:
        """对未作废段应用认知透镜：none 滤除；轮次类（conversation/*、media/audio）保留条目保障增量账本与说话人归属，静态类在 index 下只留 points。"""
        if not raw_segs:
            return {}
        proj_list = reader.project_segments(key, self, raw_segs)
        raw_by_id = {s.segment_id: s for s in raw_segs}
        return {
            ps.segment_id: (raw_by_id[ps.segment_id] if _is_turn_segment(ps.segment) else ps.segment)
            for ps in proj_list
            if ps.segment_id in raw_by_id and not raw_by_id[ps.segment_id].superseded
        }

    def gather(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        label_id = unit[len(UNIT_PREFIX):]
        namespace = self.namespace_of(key, label_id)
        [record] = reader.memories(key, self.memory_type, [unit]) or [None]
        ledger = Ledger.of(record, namespace)
        changes, last = [], ledger.revision
        while True:
            proj = reader.projected_changes(key, self, last, CHANGES_PAGE)
            if proj.cursor_to <= last:
                break
            last = proj.cursor_to
            changes += [c for c in proj.changes if c.label_id == label_id and (
                c.op == SegmentChange.REMOVE or self.consumes(c.kind, c.subtype, c.owner_app_id)
            )]
            if not proj.more:
                break
        ids = list(dict.fromkeys(c.segment_id for c in changes))
        raw_segs = reader.segments_by_ids(key, ids) if ids else []
        segs = self._project_live(key, reader, raw_segs)
        superseded_by_id = {s.segment_id: s for s in raw_segs if s.superseded or s.segment_id not in segs}
        touched_old = {ledger.units[r]["seg"] for s in raw_segs
                       for r in ([f"seg:{s.segment_id}", f"pts:{s.segment_id}"] + [unit_ref(e, i) for i, e in enumerate(s.entries)])
                       if r in ledger.units and ledger.units[r].get("seg") not in segs}
        old_segs = {s.segment_id: s for s in reader.segments_by_ids(key, list(touched_old))} if touched_old else {}
        persons = self._persons(key, reader, (*raw_segs, *old_segs.values()))
        units: dict[str, list[ExternalUnit]] = {sid: units_of(s, persons) for sid, s in segs.items()}
        for sid, s in superseded_by_id.items():
            ledger_refs = [r for r, v in ledger.units.items() if v.get("seg") == sid]
            if ledger_refs:
                units[sid] = [ExternalUnit(r, sid, s.start_at, s.utc_offset, None, "", None, "", (), "") for r in ledger_refs]
            else:
                units[sid] = units_of(s, persons)
        old_units = {u.ref: u for s in (*raw_segs, *old_segs.values()) for u in (
            units_of(segs[s.segment_id], persons) if s.segment_id in segs else units_of(s, persons)
        ) if ledger.units.get(u.ref, {}).get("seg") == s.segment_id}
        out, alive, recut = classify(ledger, changes, units, old_units)
        deleted = self._deleted_ids(out)
        changed = {c.ref for c in out}
        # 一次写入产生的外部记忆记在这一批的每个单元上：删掉其中一个单元的，同批其他单元的信息也没了，要补写
        siblings = sorted(r for r, v in ledger.units.items() if r not in changed and set(v.get("ids") or ()) & deleted)
        rebuild: list[ExternalUnit] = []
        sibling_units: list[ExternalUnit] = []
        gone = {c.ref for c in out if c.kind == WITHDRAWN}
        if siblings or gone or deleted:
            keep = [r for r in ledger.units if r not in gone] + [r for r in alive if r not in ledger.units]
            pool = self._units_for(key, reader, ledger, [r for r in {*keep, *siblings} if r not in alive], segs, persons)
            sibling_units = [u for r in siblings if (u := alive.get(r) or pool.get(r)) is not None]
            if gone or deleted:   # 删不掉时要重建命名空间：备好仍然有效的全部单元
                rebuild = [u for r in keep if (u := alive.get(r) or pool.get(r)) is not None]
        # 账本的配料表就是命名空间的配料表（不按段算：密级变严后，移走的段已经换成了新的配料表）
        label = reader.labels(key).get(label_id)
        return BuildInput(key, unit, extra_labels=(label,) if label is not None else (), extra={
            "namespace": namespace, "label_id": label_id, "ledger": ledger, "revision": last, "changes": out,
            "recut": {r: alive[r].segment_id for r in recut}, "rebuild": rebuild, "siblings": sibling_units,
            "record": record})

    def _deleted_ids(self, changes: Sequence[ExternalChange]) -> set[str]:
        """这批变化会按 ID 删掉的外部记忆：撤出的，以及（rewrite_replaces 时）改写的旧版。"""
        return {i for c in changes if c.kind == WITHDRAWN or (c.kind == REWRITTEN and self.rewrite_replaces)
                for i in c.old_ids}

    def _units_for(self, key: UserKey, reader: MemoryReader, ledger: Ledger, refs: Sequence[str],
                   loaded: Mapping[str, Segment], persons: Mapping[str, PersonCard]) -> dict[str, ExternalUnit]:
        """账本里这些单元现在的样子：从它们所在的段里取（已经读过的段不再读）。"""
        want = {ledger.units[r]["seg"] for r in refs if r in ledger.units}
        more_raw = reader.segments_by_ids(key, sorted(want - set(loaded))) if want - set(loaded) else []
        more = list(self._project_live(key, reader, more_raw).values()) if more_raw else []
        cards = {**persons, **self._persons(key, reader, more_raw)}
        segs = [*(loaded[s] for s in want if s in loaded), *more]
        return {u.ref: u for s in segs for u in units_of(s, cards) if u.ref in set(refs)}

    @staticmethod
    def _persons(key: UserKey, reader: MemoryReader, segments: Sequence[Segment]) -> dict[str, PersonCard]:
        codes = sorted({
            *{e.get("speaker") for s in segments for e in s.entries if e.get("speaker")},
            *{c for s in segments for c in s.person_codes(False)},
        })
        return reader.persons(key, codes) if codes else {}

    def generate(self, inp: BuildInput, gen: Generator, trace: str = "-") -> list[MemoryDraft]:
        ex = inp.extra
        ledger: Ledger = ex["ledger"]
        namespace, changes = ex["namespace"], ex["changes"]
        if ex["record"] is None and not changes:
            return []                                   # 还没写过、也没有要写的
        writes = [c for c in changes if c.kind in (ADDED, REWRITTEN)]
        withdrawn = [c for c in changes if c.kind == WITHDRAWN]
        for ref, seg in ex["recut"].items():
            ledger.units[ref]["seg"] = seg
        for c in withdrawn:
            ledger.units.pop(c.ref, None)
        deleted = sorted(self._deleted_ids(changes))
        replaced = [c for c in writes if c.kind == REWRITTEN and self.rewrite_replaces]
        # 权限底线：撤出的内容必须从这个命名空间里真正消失。都记着外部记忆 ID、框架也能按 ID 删时按 ID 删；
        # 否则（有单元没记到 ID，或者框架不支持）清空命名空间，用仍然有效的单元重写
        must = withdrawn + replaced
        if must and (not all(c.old_ids for c in withdrawn) or (deleted and not self.delete_ids(namespace, deleted))):
            self._rebuild(namespace, ex["rebuild"], ledger)
        else:
            if replaced:   # 旧版已删：改写当成新增交给 apply
                writes = [replace(c, kind=ADDED, old_ids=()) if c in replaced else c for c in writes]
            redo = [ExternalChange(ADDED, u.ref, new=u) for u in ex["siblings"]]
            batch = writes + [c for c in redo if c.ref not in {w.ref for w in writes}]
            ids = self.apply(namespace, batch, ledger) if batch else {}
            for c in batch:
                u_entry: dict[str, Any] = {
                    "rev": c.new.rev, "ids": list(ids.get(c.ref) or ()), "seg": c.new.segment_id,
                    "at": timeutil.iso(c.new.at),
                }
                if c.new.end > c.new.at:
                    u_entry["end_at"] = timeutil.iso(c.new.end)
                ledger.units[c.ref] = u_entry
        ledger.revision = max(ledger.revision, ex["revision"])
        starts = [timeutil.parse(v["at"]) for v in ledger.units.values() if v.get("at")]
        ends = [timeutil.parse(v.get("end_at") or v["at"]) for v in ledger.units.values() if v.get("at")]
        start = min(starts) if starts else timeutil.now()
        end = max(ends) if ends else start
        return [MemoryDraft("", ledger.to_dict(), start, end, (), level="namespace")]

    def _rebuild(self, namespace: str, units: Sequence[ExternalUnit], ledger: Ledger) -> None:
        """撤出退回重建：清空命名空间，把仍然有效的单元重新写一遍。"""
        self.drop(namespace)
        ledger.units = {}
        fresh = Ledger(namespace, ledger.revision)
        ids = self.apply(namespace, [ExternalChange(ADDED, u.ref, new=u) for u in units], fresh) if units else {}
        for u in units:
            u_entry: dict[str, Any] = {"rev": u.rev, "ids": list(ids.get(u.ref) or ()), "seg": u.segment_id,
                                       "at": timeutil.iso(u.at)}
            if u.end > u.at:
                u_entry["end_at"] = timeutil.iso(u.end)
            ledger.units[u.ref] = u_entry

    # ---------------- 读取 ----------------
    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        """只在带问题时检索：逐个查调用方能读的命名空间（账本记录就是命名空间），命中结果挂在候选上。"""
        if not q.query or not scope.label_ids:
            return []
        records = store.by_time(q.key, self.memory_type, scope.label_ids, None, None, [], SEARCH_SCAN,
                                scope.exclude)
        found = store.map_parallel(
            "外部记忆检索", lambda rec: self.search(rec.data.get("namespace") or "", q.query, q.limit,
                                                 time_range=(q.time_lo, q.time_hi)), records, self.search_timeout)
        scored = []
        for rec, hits in zip(records, found):
            units = rec.data.get("units") or {}
            if not hits:
                continue
            by_ext: dict[str, list[str]] = {}
            for info in units.values():
                seg = info.get("seg")
                if seg:
                    for eid in info.get("ids") or ():
                        by_ext.setdefault(eid, []).append(seg)
            payload = []
            for h in hits:
                segs = [units[r]["seg"] for r in h.refs if r in units]
                for eid in (h.id, *h.source_ids):
                    if eid and eid in by_ext:
                        segs.extend(by_ext[eid])
                payload.append({"text": h.text, "score": h.score, "id": h.id, "data": h.data,
                                "segments": list(dict.fromkeys(segs))})
            scored.append((max(h.score for h in hits), rec.memory_id, json.dumps(payload, ensure_ascii=False)))
        scored.sort(key=lambda x: -x[0])
        return [Candidate(mid, i + 1, score, hint) for i, (score, mid, hint) in enumerate(scored)]

    def units_of_labels(self, label_ids: Sequence[str]) -> list[str]:
        return [UNIT_PREFIX + lid for lid in label_ids]

    @staticmethod
    def _pack_hits(record: MemoryRecord, hits: Sequence[dict[str, Any]]) -> MemoryRecord:
        segs = list(dict.fromkeys(s for h in hits for s in h.get("segments") or []))
        return replace(record, content_template="\n".join(h["text"] for h in hits),
                       data={"namespace": record.data.get("namespace"), "hits": list(hits)},
                       sources=[(s, 1.0) for s in segs])

    @staticmethod
    def _flatten_hits(candidates: Sequence[Candidate], records: Mapping[str, MemoryRecord],
                      pool: int) -> list[tuple[str, dict[str, Any]]]:
        flat: list[tuple[str, dict[str, Any]]] = []
        for c in candidates:
            if c.memory_id not in records:
                continue
            for h in (json.loads(c.hint) if c.hint else []):
                flat.append((c.memory_id, h))
                if len(flat) >= pool:
                    return flat
        return flat

    def materialize(self, record: MemoryRecord, hint: str) -> MemoryRecord:
        return self._pack_hits(record, json.loads(hint) if hint else [])

    def rerank_text(self, record: MemoryRecord, render: Callable[[str], str], hint: str = "") -> str:
        return "\n".join(h["text"] for h in (json.loads(hint) if hint else []))[:800]

    def rerank_documents(self, candidates: Sequence[Candidate], records: Mapping[str, MemoryRecord],
                         renderer_of: Callable[[MemoryRecord], Callable[[str], str]], pool: int) -> list[str]:
        return [(str(h.get("text") or "") or " ")[:800] for _, h in self._flatten_hits(candidates, records, pool)]

    def select_candidates(self, candidates: Sequence[Candidate], records: Mapping[str, MemoryRecord],
                          rerank_scores: Sequence[float] | None, limit: int, *, has_query: bool,
                          pool: int, params: BaseModel | None = None) -> tuple[list[MemoryRecord], dict[str, float]]:
        """把各命名空间展开的单条命中按精排分（或外部框架原始分）统一排序、阈值过滤、去重、截断到 limit 条，再收敛回记录。"""
        if not has_query:
            return [], {}
        flat = self._flatten_hits(candidates, records, pool)
        if not flat:
            return [], {}
        floor = float(getattr(params, "min_score", 0.0) or 0.0) if rerank_scores is not None else 0.0
        if rerank_scores is not None:
            ranked = sorted(
                ((float(s), idx, mid, {**h, "score": round(float(s), 4),
                                       "data": {**(h.get("data") or {}), "retrieval_score": h.get("score")}})
                 for idx, ((mid, h), s) in enumerate(zip(flat, rerank_scores)) if float(s) >= floor),
                key=lambda x: (-x[0], x[1]))
        else:
            ranked = sorted(
                ((float(h.get("score") or 0.0), idx, mid, h) for idx, (mid, h) in enumerate(flat)),
                key=lambda x: (-x[0], x[1]))
        seen: set[str] = set()
        kept: dict[str, list[dict[str, Any]]] = {}
        best: dict[str, float] = {}
        count = 0
        for sc, _, mid, h in ranked:
            norm = " ".join(str(h.get("text") or "").split())
            if norm and norm in seen:
                continue
            if norm:
                seen.add(norm)
            kept.setdefault(mid, []).append(h)
            if mid not in best or sc > best[mid]:
                best[mid] = sc
            count += 1
            if count >= limit:
                break
        mids = sorted(kept, key=lambda mid: -best[mid])
        out = [self._pack_hits(records[mid], kept[mid]) for mid in mids]
        return out, ({mid: best[mid] for mid in mids} if rerank_scores is not None else {})

    def present(self, record: MemoryRecord, render: Callable[[str], str]) -> dict[str, Any]:
        return {"hits": record.data.get("hits", [])}

    def order(self, records: list[MemoryRecord]) -> list[MemoryRecord]:
        return records

    def chunks(self, record: MemoryRecord, render: Callable[[str], str]) -> list[str]:
        return []                                       # 检索走外部框架，账本不进 Kristal 自己的向量索引

    def change(self, record: MemoryRecord, typ: str) -> dict[str, Any] | None:
        return None                                     # 账本更新不是“记忆变了”，不发 memory.* 变更

    def on_user_deleted(self, key: UserKey, label_ids: Sequence[str]) -> None:
        for lid in label_ids:
            self.drop(self.namespace_of(key, lid))
