"""观察层的聚合和值对象（internals/pipeline.md §5.2）。结构和 kind 无关：所有素材都清洗成同一种 Segment。

- Unit：清洗前时间轴上的最小单元（一句话、一条消息、一条读数……），各 kind 只决定怎么填；
- SegmentDraft → RenderedSegment → Segment：切段草稿 → 确定性的清洗结果 → 加上理解、配料表、revision 后提交；
- Observation：一个标的物（一条素材线），只存尾部缓冲的 Unit 引用和处理状态，不存正文。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from .. import timeutil
from ..access.labels import Label, PermissionGroup
from ..graph.persons import TOKEN


def _locator_key(locator: Mapping[str, Any]) -> str:
    return json.dumps(dict(locator), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class UnitRef:
    """尾部缓冲、unit_refs 里存的 Unit 引用：原文、版本、原文里的位置（及无细粒度唯一坐标时的内部序号 seq）。"""

    item_id: str
    item_version: int
    locator: str  # 规整后的 JSON
    seq: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"item_id": self.item_id, "item_version": self.item_version,
                               "locator": json.loads(self.locator)}
        if self.seq is not None:
            out["seq"] = self.seq
        return out

    @staticmethod
    def from_dict(d: Mapping[str, Any]) -> "UnitRef":
        seq = int(d["seq"]) if d.get("seq") is not None else None
        return UnitRef(d["item_id"], int(d["item_version"]), _locator_key(d.get("locator") or {}), seq)


FILE_BLOCKS = {"image": "图片", "audio": "音频", "video": "视频", "file": "文件"}


def _fmt_clock_ms(ms_val: int) -> str:
    sec = max(0, int(ms_val) // 1000)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def format_ms_span(time_ms: Sequence[int]) -> str:
    return f"{_fmt_clock_ms(time_ms[0])}-{_fmt_clock_ms(time_ms[1])}"


def render_block_text(block: Mapping[str, Any], *, spoken: bool = False) -> str:
    """将单个 ContentBlock 投影为纯文本语义：文字块取 text；媒体块取 description（带语音说话人时音频描述直接作台词）。"""
    btype = block.get("type")
    if btype == "text":
        return str(block.get("text") or "")
    if btype not in FILE_BLOCKS:
        return ""
    desc = str(block.get("description") or "").strip()
    tms = block.get("time_ms")
    if spoken and btype == "audio" and desc:
        return desc
    label = FILE_BLOCKS[btype]
    if isinstance(tms, (list, tuple)) and len(tms) == 2:
        label = f"{label} {format_ms_span(tms)}"
    elif not desc and (name := str(block.get("name") or "").strip()):
        return f"[{label}：{name}]"
    return f"[{label}：{desc}]" if desc else f"[{label}]"


def render_content_text(content: Sequence[Mapping[str, Any]], *, spoken: bool = False) -> str:
    return " ".join(p for b in content if (p := render_block_text(b, spoken=spoken))).strip()


@dataclass(frozen=True)
class Unit:
    item_id: str
    item_version: int
    locator: dict[str, Any]
    at: datetime
    end_at: datetime | None
    content: tuple[dict[str, Any], ...]
    group: PermissionGroup
    utc_offset: str
    arrived_at: datetime                 # 这条原文最后一次写入的时间：判断素材线是否静默
    speaker: str | None = None           # 人物代号（p_3 / me）；没有身份的说话人是“其他人”（directory.OTHERS）
    speaker_name: str | None = None      # 原文里的显示名，给模型当线索
    role: str | None = None
    # 这个单元内容的版本：段的身份按它算。默认就是原文版本（覆盖即全部重来）；对话按消息合并，
    # 没变的消息在新版本里内容相同，给内容摘要，续写时已经闭合的段身份不变
    content_rev: str | None = None
    # 用户订正过的说话人（归属表里 source = user 的那一行）：段的身份要带上它，改了谁说的，这一段就是新段；
    # 没订正过的为空，段的身份和以前一样（上线不会让已有的段变身份）
    corrected_speaker: str | None = None
    seq: int = 0                         # 同一条原文内提取出的单调递增序号（保序与粗粒度坐标下防撞键）
    context_header: str = ""             # 文档/章节级纯文本标题上下文（仅投影至 Segment.text 与多模态理解，不污染 entries 块）
    speaker_tag: str | None = None       # 未知说话人的原文内轮次区分标签（如 "spk_1"/"spk_2"），对外仍为“其他人”，但防跨人误合并

    @property
    def ref(self) -> UnitRef:
        unique_loc = "message_id" in self.locator or "time_ms" in self.locator
        return UnitRef(self.item_id, self.item_version, _locator_key(self.locator), None if unique_loc else self.seq)

    @property
    def rev(self) -> str:
        base = self.content_rev or str(self.item_version)
        return f"{base}@{self.corrected_speaker}" if self.corrected_speaker else base

    @property
    def end(self) -> datetime:
        return self.end_at or self.at

    @property
    def text(self) -> str:
        """给理解与记忆层看的纯文本投影：文字块与媒体块的 description 一并展开。"""
        return render_content_text(self.content, spoken=bool(self.speaker))


def _unit_key_token(u: Unit) -> str:
    r = u.ref
    loc = f"{r.locator}#{r.seq}" if r.seq is not None else r.locator
    return f"{u.item_id}@{u.rev}#{loc}"


@dataclass(frozen=True)
class SegmentDraft:
    """切段的结果：一组按时间与序号排好的 Unit。"""

    units: tuple[Unit, ...]

    @property
    def start(self) -> datetime:
        return self.units[0].at

    @property
    def end(self) -> datetime:
        return max(u.end for u in self.units)

    @property
    def refs(self) -> list[UnitRef]:
        return [u.ref for u in self.units]

    @property
    def label(self) -> Label:
        return Label.of(u.group for u in self.units)

    def key(self, observation_id: str) -> str:
        """段的身份由“来自哪条素材线的哪些单元、配料表是什么”确定：重复执行生成同一个段，INSERT IGNORE 天然幂等；
        同样的单元密级变了（配料表不同）就是另一个段，旧段作废，配料表随之放宽或收紧。"""
        ordered = sorted(self.units, key=lambda u: (u.item_id, u.ref.locator, u.ref.seq if u.ref.seq is not None else -1))
        raw = observation_id + "\n" + self.label.hash + "\n" + "\n".join(_unit_key_token(u) for u in ordered)
        return hashlib.sha1(raw.encode()).hexdigest()


@dataclass(frozen=True)
class SegmentPlan:
    closed: tuple[SegmentDraft, ...]
    tail: tuple[Unit, ...]


@dataclass(frozen=True)
class TailState:
    last_arrival_at: datetime | None


@dataclass
class RenderedSegment:
    """确定性的清洗结果（不调模型）。人物在 entries、text 里都是代号。"""

    entries: list[dict[str, Any]]
    text: str
    sources: list[dict[str, Any]]
    persons: list[str]
    person_hints: dict[str, str]
    start: datetime
    end: datetime
    utc_offset: str
    label: Label


@dataclass(frozen=True)
class Understanding:
    """模型读完一段写出的索引（understanding.py）：人物用代号。"""

    title: str
    summary: str
    points: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


@dataclass
class Segment:
    """聚合根：自包含多模态切片；生成后不可变，重新生成是新的 Segment，旧的标记作废（concepts §6.2）。"""

    segment_id: str
    segment_key: str
    account_domain: str
    user_id: str
    observation_id: str
    owner_app_id: str
    kind: str
    subtype: str
    start_at: datetime
    end_at: datetime
    utc_offset: str
    entries: list[dict[str, Any]]
    text: str
    title: str
    summary: str
    tags: list[str]
    sources: list[dict[str, Any]]
    persons: list[str]
    label_id: str
    label: Label
    unit_refs: list[UnitRef]
    person_hints: dict[str, str] = field(default_factory=dict)  # 代号 → 原文里的显示名，给后续模型阶段当线索
    revision: int = 0
    supersedes: list[str] = field(default_factory=list)
    superseded: bool = False
    created_at: str = ""
    points: list[str] = field(default_factory=list)   # 这一段里的每件事各一条，单独看也能懂；人物用代号
    source_context: dict[str, Any] = field(default_factory=dict)   # 素材从哪来（background.source_context_of）
    seq: int = 0  # 该切片在所属 Observation 内的顺序号（从 0 起步）

    @staticmethod
    def segment_id_of(key: str) -> str:
        return f"seg_{key[:24]}"

    @property
    def visibility(self) -> str:
        return self.label.visibility

    @property
    def local_day(self) -> date:
        """这一段算用户的哪一天：开始时间按这一段的时区落到的日期（concepts · 时间和时区）。落库时存成一列，按它取段。"""
        return timeutil.local_day(self.start_at, self.utc_offset)

    @property
    def item_ids(self) -> list[str]:
        return list(dict.fromkeys(s["item_id"] for s in self.sources))

    @property
    def source_brief(self) -> str:
        """来源的一行说明，给记忆层和工作台认出“这是哪个项目、哪份文件”：标题、作者、文件名、环境；没有时为空串。"""
        ctx = self.source_context
        if not ctx:
            return ""
        bits = [
            ctx.get("title"),
            f"作者 {ctx['author']}" if ctx.get("author") else "",
            "、".join(ctx.get("file_names") or ()),
            "，".join(f"{k}={v}" for k, v in (ctx.get("env") or {}).items()),
        ]
        return "；".join(b for b in bits if b)

    def person_codes(self, include_text: bool = True) -> list[str]:
        """这一段涉及的全部合法人物代号（保序去重，兼容旧段仅出现在理解要点里的代号）。"""
        fields = (self.title, self.summary, *self.points, *((self.text,) if include_text else ()))
        return list(dict.fromkeys([*self.persons, *(c for t in fields for c in TOKEN.findall(t or ""))]))


@dataclass(frozen=True)
class SegmentChange:
    """revision 日志的一条：领域事件 SegmentCommitted / SegmentSuperseded 的持久化形式。"""

    revision: int
    segment_id: str
    op: str  # add / remove
    start_at: datetime
    utc_offset: str
    kind: str = ""     # 这一段的素材类型：记忆类型据此只看自己读的素材（旧数据为空：当作都读）
    subtype: str = ""
    owner_app_id: str = ""   # 这一段的写入方：app 级路由据此判断交不交给某个记忆类型（为空：当作允许）
    label_id: str = ""       # 这一段的配料表：按配料表划分工作单元的记忆类型（外部记忆框架）不读段就能定单元（为空：未知）

    ADD = "add"
    REMOVE = "remove"


@dataclass
class ObservationState:
    """素材线的处理状态。media_cache 按 (item_id, version) 缓存独立媒体经 MediaAnalyzer 解析出的 MediaClip[]（免 DDL 幂等复用）。"""

    media_cache: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"media_cache": self.media_cache} if self.media_cache else {}

    @staticmethod
    def from_dict(d: dict[str, Any] | None) -> "ObservationState":
        raw = d.get("media_cache") if isinstance(d, Mapping) else None
        cache = raw if isinstance(raw, Mapping) else {}
        return ObservationState({str(k): dict(v) for k, v in cache.items() if isinstance(v, Mapping)})


@dataclass
class Observation:
    """聚合根：一个写入方、一个 kind/subtype、一个 thread_id，写入后不变。"""

    observation_id: str
    account_domain: str
    user_id: str
    owner_app_id: str
    kind: str
    subtype: str
    thread_id: str
    profile: str
    start_at: datetime | None = None
    end_at: datetime | None = None
    state: ObservationState = field(default_factory=ObservationState)
    pending: list[UnitRef] = field(default_factory=list)
    last_arrival_at: datetime | None = None
    version: int = 0
    # 尾部缓冲里的单元落在用户的哪几天（YYYY-MM-DD，按各自的时区）：尾部闭合后切出的段只会挂在这几天，
    # 记忆据此判断“这一天还有素材线没收完”。None 表示不知道（加这个字段之前写的行），当作哪天都可能
    tail_days: list[str] | None = field(default_factory=list)

    def is_open_on(self, day: date) -> bool:
        """这条素材线还会不会给这一天产出新段：尾部非空，且尾部的单元落在这一天（不知道时当作会）。"""
        return bool(self.pending) and (self.tail_days is None or day.isoformat() in self.tail_days)

    @staticmethod
    def id_of(account_domain: str, user_id: str, owner_app_id: str, thread_id: str) -> str:
        """按（账号域, 用户, 写入方, thread_id）确定：多个实例同时 upsert 拿到同一个 ID。"""
        h = hashlib.sha1(f"{account_domain}\n{user_id}\n{owner_app_id}\n{thread_id}".encode()).hexdigest()
        return f"obs_{h[:24]}"

    def stretch(self, start: datetime, end: datetime) -> None:
        self.start_at = min(self.start_at, start) if self.start_at else start
        self.end_at = max(self.end_at, end) if self.end_at else end


def iso(dt: datetime | None) -> str | None:
    return timeutil.iso(dt) if dt else None
