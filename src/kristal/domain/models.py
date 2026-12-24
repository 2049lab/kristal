"""领域实体：字段与 docs/data-model.md 一一对应，to_dict() 输出对外结构。

取值固定的字段用 StrEnum：成员就是 str，和字符串比较、做字典键、JSON 序列化都和原来一样；
代码里写成员（Visibility.ONCE）而不是字面量，改名、查引用都靠 IDE。api 层的 Literal 是对外协议，
取值和这里由 tests/test_domain.py 保证一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, ClassVar


class Kind(StrEnum):
    CONVERSATION = "conversation"
    DOCUMENT = "document"
    MEDIA = "media"
    EVENT = "event"
    CUSTOM = "custom"


class Visibility(StrEnum):
    """密级（concepts §5.2）。按从严到宽的顺序声明，VISIBILITY_STRICTNESS 依赖这个顺序。"""

    ONCE = "once"
    SESSION = "session"
    APP = "app"
    DOMAIN = "domain"


class VisibilitySource(StrEnum):
    """密级从哪来（data-model Item.visibility_source）。"""

    DECLARED = "declared"  # 调用方声明，包括 Profile 的 default_visibility
    ADJUSTED = "adjusted"  # 非 conversation 声明了 session，收紧为 once
    DEFAULT = "default"    # 没有声明，按默认的 app（服务不扫描内容判定密级，concepts §5.3）


class Stage(StrEnum):
    """处理阶段（data-model Processing），按执行顺序声明（重做某阶段会连带重做之后的阶段）。"""

    SEGMENTING = "segmenting"


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class MemoryType(StrEnum):
    """记忆类型（concepts §6.3）。加一种记忆 = 加一个成员 + 注册一个 MemoryModel。"""

    LIFE_TIMELINE = "life_timeline"
    SOCIAL_GRAPH = "social_graph"


class TieStrength(StrEnum):
    """社交图谱记忆的关系亲疏层级（data-model SocialGraphData）。"""

    CORE = "core"
    CLOSE = "close"
    FAMILIAR = "familiar"
    DISTANT = "distant"


class ClueMode(StrEnum):
    """社交图谱线索的来源方式（internals/social-graph.md）。"""

    DIRECT = "direct"
    TOGETHER = "together"
    MENTIONED = "mentioned"


class LifeLevel(StrEnum):
    """人生叙事的层级，按从细到粗声明。"""

    DAY = "day"
    MONTH = "month"
    YEAR = "year"


class EventNature(StrEnum):
    """人生事件的性质（internals/life-events.md）。"""

    PURSUIT = "pursuit"      # 推进：他想做成的事
    HAPPENING = "happening"  # 遭遇：落在他或亲近的人身上的事
    ROUTINE = "routine"      # 习惯：反复在做的一类事


class EventCategory(StrEnum):
    WORK = "work"
    GROWTH = "growth"
    HEALTH = "health"
    FAMILY = "family"
    RELATIONSHIP = "relationship"
    AFFAIRS = "affairs"
    LEISURE = "leisure"
    INNER = "inner"
    OTHER = "other"


class EventStatus(StrEnum):
    BREWING = "brewing"
    ACTIVE = "active"
    PAUSED = "paused"
    ENDED = "ended"
    DORMANT = "dormant"  # 进行中、搁置满 30 天没有新记录：读取时按时间算，整理时落库


class EventOutcome(StrEnum):
    ACHIEVED = "achieved"
    ABANDONED = "abandoned"
    FAILED = "failed"
    SUBSIDED = "subsided"
    LAPSED = "lapsed"


class EventLinkKind(StrEnum):
    CAUSES = "causes"
    ENABLES = "enables"
    CONTINUES = "continues"
    PART_OF = "part_of"
    CONFLICTS = "conflicts"  # 无方向


class LinkStatus(StrEnum):
    """事件关系的状态（internals/life-events.md §3.1）：失效不是删除；只有误判才撤销，撤销的留着防止反复建删。"""

    ACTIVE = "active"
    ENDED = "ended"
    RETRACTED = "retracted"


class EntryMode(StrEnum):
    HAPPENED = "happened"
    MENTIONED = "mentioned"
    PLANNED = "planned"
    RECALLED = "recalled"
    REPORTED = "reported"


class LooseReason(StrEnum):
    DAILY = "daily"
    OPINION = "opinion"
    HEARD = "heard"
    OTHERS = "others"
    VAGUE = "vague"
    DEMOTED = "demoted"


class ChapterRole(StrEnum):
    MAIN = "main"
    SIDE = "side"
    MENTION = "mention"


class Lane(StrEnum):
    """任务车道（internals/pipeline.md §2）：实时和批量各自一个消费组。"""

    RT = "rt"
    BULK = "bulk"


class Pool(StrEnum):
    """任务池（internals/pipeline.md §2）：耗时的任务（调大模型、分钟级）单独一组 worker 消费，不挤占秒级任务。"""

    MAIN = "main"
    HEAVY = "heavy"


class Trust(StrEnum):
    FIRST_PARTY = "first_party"
    THIRD_PARTY = "third_party"


class AppStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


# Python 3.11 里 `"x" in SomeEnum` 会抛 TypeError，成员判断用这些元组
KINDS = tuple(Kind)
VISIBILITIES = tuple(Visibility)
STAGES = tuple(Stage)
MEMORY_TYPES = tuple(MemoryType)
LIFE_LEVELS = tuple(LifeLevel)
LEVELS = ("deny", "once", "session", "app", "domain")

# 越严数值越小，用于“取更严的”和“密级只能更严”
VISIBILITY_STRICTNESS = {v: i for i, v in enumerate(Visibility)}
LEVEL_STRICTNESS = {"deny": 0, "once": 1, "session": 2, "app": 3, "domain": 4}


def stricter_visibility(a: str, b: str) -> Visibility:
    return Visibility(a if VISIBILITY_STRICTNESS[a] <= VISIBILITY_STRICTNESS[b] else b)


class _EnumFields:
    """赋值时把 _enum_fields 里的字段转成对应枚举：构造、从 JSON 加载、之后改字段都会校验取值，
    写错的值当场报错，不会以普通字符串混进存储。"""

    _enum_fields: ClassVar[dict[str, type[StrEnum]]] = {}

    def __setattr__(self, name: str, value: Any) -> None:
        enum = self._enum_fields.get(name)
        super().__setattr__(name, enum(value) if enum is not None and value is not None else value)


def _processing(value: dict[str, str]) -> dict[Stage, StageStatus]:
    return {Stage(k): StageStatus(v) for k, v in value.items()}


@dataclass
class App(_EnumFields):
    _enum_fields: ClassVar[dict[str, type[StrEnum]]] = {"trust": Trust, "status": AppStatus}

    app_id: str
    name: str
    owner: str
    account_domain: str
    read_scopes: list[str] = field(default_factory=list)
    trust: Trust = Trust.THIRD_PARTY
    status: AppStatus = AppStatus.ACTIVE

    @property
    def first_party(self) -> bool:
        return self.trust is Trust.FIRST_PARTY

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id, "name": self.name, "owner": self.owner,
            "account_domain": self.account_domain, "read_scopes": list(self.read_scopes),
            "trust": self.trust, "status": self.status,
        }

    def summary(self) -> dict[str, Any]:
        """AppSummary：同域 app 可见的部分，不含负责人。"""
        return {"app_id": self.app_id, "name": self.name, "trust": self.trust,
                "read_scopes": list(self.read_scopes), "status": self.status}


@dataclass
class ItemRecord(_EnumFields):
    _enum_fields: ClassVar[dict[str, type[StrEnum]]] = {
        "kind": Kind, "visibility": Visibility, "visibility_source": VisibilitySource}

    item_id: str
    account_domain: str
    user_id: str
    owner_app_id: str
    kind: Kind
    subtype: str
    external_id: str
    schema_version: str
    kind_version: str
    payload: dict[str, Any]
    visibility: Visibility
    visibility_source: VisibilitySource
    created_at: str
    updated_at: str
    occurred_at: str
    version: int = 1
    type_version: str | None = None
    source: dict[str, Any] | None = None
    context: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    processing: dict[Stage, StageStatus] = field(default_factory=lambda: {s: StageStatus.PENDING for s in Stage})
    thread_id: str = ""                # 标的物归组（concepts §6.2）；写入时补上默认值，之后不变
    observation_id: str | None = None  # 进入观察层后归入的 Observation
    received_version: int = 0          # T2 已经收进素材线的版本（internals/pipeline.md §6.3）
    deleted_ms: int | None = None      # 删除墓碑：已入素材线的原文被删除、等 T2 作废重切后物理删除（concepts §6.7）

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, _processing(value) if name == "processing" else value)

    @property
    def scope(self) -> str:
        return f"{self.kind}/{self.subtype}"

    @property
    def in_observation(self) -> bool:
        """已经进入观察层：pending、skipped 之外的都算进入了。"""
        return self.processing.get(Stage.SEGMENTING, StageStatus.PENDING) not in (StageStatus.PENDING,
                                                                                    StageStatus.SKIPPED)

    @property
    def deleted(self) -> bool:
        return self.deleted_ms is not None

    def tombstone(self, at_ms: int, updated_at: str) -> ItemRecord:
        """删除 = 覆盖成空：版本加 1、重新等 T2 收进来（它参与的段作废重切），内容立即清掉（文件引用随之解除），
        external_id 改为按 item_id 唯一的内部占位符立即释放幂等键（删后马上重写同一 external_id 时直接按新数据插入）。"""
        return replace(self, external_id=f"~deleted:{self.item_id}", payload={}, version=self.version + 1,
                       updated_at=updated_at, deleted_ms=at_ms, processing={s: StageStatus.PENDING for s in Stage})

    def caller_fields(self) -> dict[str, Any]:
        """调用方字段（不含 visibility），用于判断内容是否变化。"""
        out: dict[str, Any] = {
            "schema_version": self.schema_version, "kind": self.kind, "kind_version": self.kind_version,
            "subtype": self.subtype, "external_id": self.external_id, "occurred_at": self.occurred_at,
            "payload": self.payload,
        }
        for k in ("type_version", "source", "context", "metadata"):
            v = getattr(self, k)
            if v is not None:
                out[k] = v
        return out

    def to_dict(self, owner_app_name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        out = {"item_id": self.item_id, "owner_app_id": self.owner_app_id, "owner_app_name": owner_app_name,
               "version": self.version}
        out.update(self.caller_fields())
        if payload is not None:
            out["payload"] = payload
        out.update({"visibility": self.visibility, "visibility_source": self.visibility_source,
                    "created_at": self.created_at, "updated_at": self.updated_at, "thread_id": self.thread_id})
        if self.observation_id:
            out["observation_id"] = self.observation_id
        out["processing"] = dict(self.processing)
        return out


@dataclass
class PermissionRecord:
    permission_id: str
    account_domain: str
    user_id: str
    owner_app_id: str
    grantee_app_id: str
    level: str
    set_by: str
    updated_at: str
    scope: str | None = None
    item_ids: list[str] | None = None
    session_id: str | None = None

    def target(self) -> dict[str, Any]:
        return {"scope": self.scope} if self.scope else {"item_ids": list(self.item_ids or [])}

    def same_target(self, scope: str | None, item_ids: list[str] | None) -> bool:
        if scope or self.scope:
            return self.scope == scope
        return set(self.item_ids or []) == set(item_ids or [])


@dataclass
class BlobRecord:
    blob_id: str
    account_domain: str
    user_id: str
    owner_app_id: str
    sha256: str
    size: int
    mime_type: str
    status: str = "pending"
    name: str | None = None
    created_at: str = ""
    external_key: str | None = None   # 登记的外部对象（:register）：读它、不删它；没有 sha256

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"blob_id": self.blob_id, "status": self.status, "size": self.size,
                               "mime_type": self.mime_type}
        if self.sha256:
            out["sha256"] = self.sha256
        if self.name:
            out["name"] = self.name
        return out


@dataclass
class Ticket:
    """一次读取中“一个写入方 × 一个 subtype”的一组被挡住的数据。"""

    ticket_id: str
    read_id: str
    account_domain: str
    user_id: str
    reader_app_id: str
    owner_app_id: str
    kind: str
    subtype: str
    item_ids: list[str]
    read_kind: str  # 发起读取的接口形状：item / items / memory（记忆类，extra 里有 source 和被挡住的记忆 ID）
    expires_at: float
    approved_level: str | None = None
    approved_item_ids: list[str] | None = None  # None 表示整组
    session_id: str | None = None
    used: bool = False
    extra: dict[str, Any] = field(default_factory=dict)  # 记忆类：发起的接口、被挡住的记忆 ID，取回时按 ID 读

    def released_item_ids(self) -> set[str]:
        if self.approved_level is None:
            return set()
        return set(self.approved_item_ids) if self.approved_item_ids is not None else set(self.item_ids)

    @property
    def released_whole_group(self) -> bool:
        """整组批准才放行记忆；只批准其中几条不放行（concepts §6.5）。"""
        return self.approved_level is not None and self.approved_item_ids is None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Ticket":
        return Ticket(**d)


@dataclass
class KeyRecord:
    ak: str
    sk: str
    app_id: str
    status: str
    created_at: str


@dataclass
class TokenRecord:
    token: str
    app_id: str
    account_domain: str
    user_id: str
    scopes: list[str]
    expires_at: float
    expires_at_iso: str
