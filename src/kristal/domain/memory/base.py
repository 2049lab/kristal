"""记忆基类和召回抽象（internals/pipeline.md §5.5）。

一种记忆类型 = 一个 MemoryModel 子类：既是 revision 日志的一个消费者（生产：受影响的单元 → 收集输入 → 生成 → 上卷），
也提供自己的召回路和对外字段（消费）。加锁、配料表、条件写入、防抖、融合、权限下推都由 application 的通用服务做，
子类只写这一类记忆特有的部分。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, ClassVar, Mapping, Protocol, Sequence

from pydantic import BaseModel

from .. import timeutil
from ..scopes import scope_matches
from ..graph.directory import PersonCard
from ..observation.model import Segment, SegmentChange
from ..ports import Generator, VectorHit
from .lens import FacetSpec, ObservationGroup, ProjectedChanges, ProjectedSegment
from .model import BuildInput, Candidate, MemoryDraft, MemoryRecord, UserKey


class MemoryReader(Protocol):
    """记忆模型收集输入时能读的东西（只读，带用户维度）。实现在 application，经仓储查询。"""

    def segments_on_day(self, key: UserKey, day: date) -> list[Segment]:
        """挂在用户这一天的段（按各段自己的时区算的本地日期，concepts · 时间和时区），按开始时间排。"""
    def segments_before(self, key: UserKey, before: datetime, limit: int) -> list[Segment]: ...
    def memories(self, key: UserKey, memory_type: str, units: Sequence[str]) -> list[MemoryRecord]: ...
    def material(self, segment: Segment) -> str: ...
    def lines(self, key: UserKey, segments: Sequence[Segment]) -> dict[str, str]:
        """这些段所在的素材线（observation_id）→ 来源说明：哪个 app、哪种设备（source.origin / device_id）。
        同一个 app 在手机和电脑上同时录音时是两条线，靠它分开。"""
    def persons(self, key: UserKey, codes: Sequence[str]) -> dict[str, PersonCard]: ...
    def profiles(self, key: UserKey, codes: Sequence[str], as_of: date,
                 dims: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """画像快照（as_of 当天或之前最新的一份）：不是所有记忆类型都要，需要的在自己的 gather 里调。"""
    def person_segments(self, key: UserKey, codes: Sequence[str], lo: datetime, hi: datetime) -> list[Segment]:
        """这些人物代号出现过的、还没被替代的段（按段的人物索引查，[lo, hi) 按段的开始时间）。"""
    def open_threads(self, key: UserKey, day: date, consumes: Callable[[str, str, str], bool] | None = None) -> int:
        """还有几条素材线没闭合、还会给用户这一天产出段；consumes 给了时只数这种记忆读的素材线。"""
    def segments_by_ids(self, key: UserKey, segment_ids: Sequence[str], light: bool = False) -> list[Segment]:
        """按 ID 取段（没作废的、作废的都给，调用方自己看 superseded）；light 同 SegmentRepo.get_many。"""
    def life_events(self) -> Any:
        """人生事件仓储（LifeEventRepo）；没装配时为 None。只有人生叙事用，别的记忆类型不碰。"""

    def social_graph(self) -> Any:
        """社交图谱记忆仓储（SocialGraphRepo）；没装配时为 None。"""

    def peer_relations(self, key: UserKey, person_id: str) -> list[dict[str, Any]]:
        """某个人物与其他非用户人物之间的有效关系边：[{person_id, type, description}]。"""
    def labels(self, key: UserKey) -> dict[str, Any]:
        """这个用户的全部配料表：label_id → Label。"""
        ...

    def segment_changes(self, key: UserKey, after_revision: int, limit: int) -> list[Any]:
        """revision 日志里 after_revision 之后的段变化（SegmentChange，含作废），按 revision 排序。"""
        ...

    def consumer_cursor(self, key: UserKey, consumer: str) -> int:
        """某个消费者（记忆类型或其后续任务，如 life_timeline.assign、social_graph.extract）已推进到的 revision。"""
        ...

    def active_consumers(self) -> frozenset[str]:
        """当前运行时已启用的记忆类型及其后续任务消费者名字集合；未启用的消费者在依赖等待时自动忽略。"""
        ...

    # ---- 认知透镜公共切面（所有记忆类型消费 Segment 的统一入口，decisions/0002） ----
    def projected_changes(self, key: UserKey, model: "MemoryModel", after_revision: int,
                          limit: int) -> ProjectedChanges:
        """读取对 model 有效的增量段变化：自动对齐 memory.assess 安全水线、无条件保留 REMOVE、滤除 attention=none 的 ADD。"""
        ...

    def project_segments(self, key: UserKey, model: "MemoryModel",
                         segments: Sequence[Segment]) -> list[ProjectedSegment]:
        """将候选段按 model 的认知透镜裁剪：剔除 none；index 清空 text 只留索引与 directive；full 保留完整 text。"""
        ...

    def projected_on_day(self, key: UserKey, model: "MemoryModel", day: date) -> list[ProjectedSegment]:
        """挂在用户这一天、经 model 认知透镜过滤与裁剪后的有效段列表。"""
        ...

    def group_observations(self, key: UserKey,
                           projected: Sequence[ProjectedSegment]) -> list[ObservationGroup]:
        """按 observation_id 分组依次排列，并为存在跳段前序的素材线组头自动补齐密级安全的同线前情。"""
        ...


@dataclass(frozen=True)
class RecallQuery:
    """context:query 给所有记忆类型的统一入参：类型自己决定怎么用。
    params 是组合规则里这一类的参数（已按 params_model 校验），作为默认值；以后由类型用模型把问题拆成参数时覆盖它。"""

    key: UserKey
    memory_type: str
    query: str | None
    time_lo: datetime | None
    time_hi: datetime | None
    limit: int
    params: Mapping[str, Any] = field(default_factory=dict)
    conversation: tuple[tuple[str, str], ...] = ()   # 最近几轮对话 (role, text)，只用来理解问题
    now: datetime | None = None
    trace: str = "-"
    utc_offset: str = timeutil.DEFAULT_OFFSET  # 用户现在的时区：理解问题里的“今天”“昨天”（concepts · 时间和时区）


@dataclass(frozen=True)
class RecallScope:
    """权限下推：只在 label_ids 里查，排除 exclude（被指定条目挡住的记忆）。读“需要确认”的记忆时，
    label_ids 换成需要确认的配料表、同样的召回再跑一遍，withheld 和召回的条件就一致。"""

    label_ids: tuple[str, ...]
    exclude: tuple[str, ...] = ()


class MemoryQuery(Protocol):
    """召回和规划能用的查询（实现在 application）。召回的结果都只是候选：最终按记录的配料表重新判定。
    调模型、向量化都带超时，失败返回 None / 空，由类型自己退回更简单的做法。"""

    def by_time(self, key: UserKey, memory_type: str, label_ids: Sequence[str], lo: datetime | None,
                hi: datetime | None, levels: Sequence[str], limit: int, exclude: Sequence[str]) -> list[MemoryRecord]: ...

    def of_units(self, key: UserKey, memory_type: str, units: Sequence[str]) -> list[MemoryRecord]:
        """按工作单元取，不过滤配料表（调用方按 scope 过滤）。"""

    def semantic(self, key: UserKey, memory_type: str, text: str, label_ids: Sequence[str],
                 levels: Sequence[str], limit: int, lo: datetime | None, hi: datetime | None) -> list[VectorHit]:
        """语义检索（问题向量化 → 向量索引），块级命中；不可用时返回空。"""

    def map_parallel(self, what: str, fn: Callable[[Any], Any], items: Sequence[Any], timeout: float) -> list[Any]:
        """对每一项并行调 fn（带链路 ID），整体最多等 timeout 秒；超时或出错的那一项是 None。"""
        ...

    def renderer(self, record: MemoryRecord) -> Callable[[str], str]:
        """把这条记忆模板里的人物代号换成当前名字（按记忆类型的称呼规则）。"""

    def persons(self, key: UserKey) -> list[PersonCard]:
        """用户的人物表（名字、关系、描述），给规划理解问题里的人。"""

    def person_edges(self, key: UserKey) -> list[tuple[str, str, str]]:
        """人物之间的有效关系边 (from_person_id, to_person_id, type)，供社交图谱 1-hop 邻居扩展。"""

    def plan(self, spec: Any, payload: dict[str, Any], trace: str) -> dict[str, Any] | None:
        """调规划模型（带超时）；失败、超时返回 None。"""


class RecallRoute(ABC):
    """一路召回：在可读的配料表范围内，返回按本路相关度排好的候选。"""

    name: ClassVar[str]

    @abstractmethod
    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]: ...


class Fusion(ABC):
    @abstractmethod
    def fuse(self, ranked: Mapping[str, list[Candidate]]) -> list[Candidate]: ...


class RRF(Fusion):
    """score(d) = Σ 1 / (k + rank_r(d))：不依赖各路分数的量纲，新增一路不用调权重。"""

    def __init__(self, k: int = 60):
        self.k = k

    def fuse(self, ranked: Mapping[str, list[Candidate]]) -> list[Candidate]:
        scores: dict[str, float] = {}
        hints: dict[str, str] = {}
        for cands in ranked.values():
            for c in cands:
                scores[c.memory_id] = scores.get(c.memory_id, 0.0) + 1.0 / (self.k + c.rank)
                if c.hint and not hints.get(c.memory_id):
                    hints[c.memory_id] = c.hint
        order = sorted(scores.items(), key=lambda kv: -kv[1])
        return [Candidate(mid, i + 1, s, hints.get(mid, "")) for i, (mid, s) in enumerate(order)]


# ---------------- 给人物画像供料（concepts §8.7、internals/profile.md） ----------------
# 画像自己定义“一个人是什么样的”（上层几项 + 信号），不知道有哪些记忆类型。一种记忆类型要不要给画像供料、供什么、
# 什么时候触发，都由它自己定：profile_requests（触发）、profile_material（材料包）、profile_guide（这种材料怎么读）。

@dataclass(frozen=True)
class ProfileRequest:
    """这个单元的记忆写成之后，要用它更新谁的画像。codes 里的 me 是用户本人。"""
    codes: tuple[str, ...]
    unit: str


@dataclass(frozen=True)
class ProfileSubject:
    """画像要写的那个人：他的全部代号（含合并进来的；本人另有 me）。记忆类型用它从自己的数据里找出和他有关的部分。"""
    person_id: str
    codes: frozenset[str]
    is_user: bool

    @property
    def tokens(self) -> frozenset[str]:
        return frozenset("{{" + c + "}}" for c in self.codes)


@dataclass(frozen=True)
class ProfileMaterial:
    """一种记忆类型的一个单元给某个人的画像贡献的一包材料。从它里面挑出的信号记在 (记忆类型, unit) 名下：
    这个单元重写后再来一包，这一组信号整体替换。"""
    day: str                                     # 这包材料算哪一天的（YYYY-MM-DD）：信号按它排序，快照按它存
    title: str                                   # 给模型看的名字，如“11 月 10 日 星期二”
    sections: tuple[tuple[str, str], ...]        # (小标题, 正文)，正文里人物用代号


@dataclass(frozen=True)
class ProfileSection:
    """一种记忆类型要人生快照里多出的一节（concepts §8.7）。只有声明它的记忆类型触发时才写它，别的记忆类型触发时照旧、只读。
    by = model：在那次画像调用里由模型写，guide 是写法（怎么写、什么时候不改）；
    by = code：不调模型，compute(key, unit, subject, reader, as_of) 从自己的数据里算出 JSON，只用 as_of 当天为止的数据。"""
    key: str
    label: str
    by: str = "model"
    guide: str = ""
    compute: Callable[..., Any] | None = None


# ---------------- 给画像的第二层（解读）供料（concepts §8.8、internals/profile.md §7） ----------------
# 解读只读第一层的画像和记忆层已经消化过的高层产物，不读段和原文。要哪一类材料由解读的各项自己说（kind 是下面的小词表），
# 记忆类型实现自己能供的那几类；解读服务不认识具体的记忆类型。
INTERPRETATION_KINDS = ("recent_days", "recent_people")
# recent_days 最近几天的真实生活切片与小确幸瞬间 / recent_people 近期互动的身边人与共同经历


@dataclass(frozen=True)
class InterpretationMaterial:
    """一种记忆类型给解读的一类材料：title 是小标题，text 是排好版的正文（人物用代号），guide 是这份材料怎么读。"""
    kind: str
    title: str
    text: str
    guide: str = ""


class ConsumptionPolicy(Protocol):
    """app 级路由（concepts · 记忆类型的路由）：写入方 app 允不允许某个记忆类型消费它的数据。实现在 application 层。"""

    def allows(self, memory_type: str, owner_app_id: str) -> bool: ...


class MemoryModel(ABC):
    memory_type: ClassVar[str]
    params_model: ClassVar[type[BaseModel]]
    default_limit: ClassVar[int] = 20
    debounce_seconds: ClassVar[float] = 1800
    # 正文里用户本人怎么称呼：first 显示成“我”；third 是旁观者叙述，显示成本人的名字或“用户”，每一处都写 {{me}}（concepts §6.6）
    narration: ClassVar[str] = "first"
    # 读哪些素材：`kind/subtype` 模式（同 read_scopes），如 ("event/health.*",)。T3 只为这些素材的段变化标脏，
    # gather 读段时也用它过滤。默认读全部
    sources: ClassVar[tuple[str, ...]] = ("*/*",)
    # T3 消费完 revision 日志后还要投的任务：任务名 → 延迟秒数（人生叙事的归事件、社交图谱的提取）。任务由 application 注册，
    # 这里只声明；默认没有
    followups: dict[str, float] = {}
    # 生成前需等待追平 revision 的上游消费者（仅对当前已启用的消费者生效，避免跨插件死锁）
    wait_for_consumers: ClassVar[tuple[str, ...]] = ()
    # 生产时调模型的阶段（PromptSpec.stage）：每种记忆自己定义有哪些步骤，模型配置按这些名字精确匹配选模型；
    # 启动时校验每个阶段都配了模型。约定以记忆类型开头，如 life_timeline.write
    stages: ClassVar[tuple[str, ...]] = ()

    def lagging_consumers(self, key: UserKey, target_revision: int, reader: MemoryReader) -> list[tuple[str, int]]:
        """返回 wait_for_consumers 中已启用但游标仍小于 target_revision 的 (consumer, cursor) 列表。"""
        if target_revision <= 0 or not self.wait_for_consumers:
            return []
        active = reader.active_consumers()
        out = []
        for c in self.wait_for_consumers:
            if c in active and (cur := reader.consumer_cursor(key, c)) < target_revision:
                out.append((c, cur))
        return out

    def debounce(self, unit: str) -> float:
        """这个单元的防抖秒数（标脏后多久再写）；默认类级别的 debounce_seconds，类型可以按单元给不同的值。"""
        return self.debounce_seconds

    def chapter_links(self, record: MemoryRecord) -> list | None:
        """这条记忆写到的人生事件（人生叙事的章节 ↔ 事件）；None 表示这种记忆不维护这层关系（默认）。"""
        return None

    def wait_reason(self, key: UserKey, unit: str, reader: MemoryReader) -> str:
        """ready 为 False 时在等什么（写进 T4 的“等素材”日志，排查用），如“还开着的素材线 1 条”。默认不说明。"""
        return ""

    def profile_sections(self, subject: "ProfileSubject") -> list[ProfileSection]:
        """人生快照里这种记忆类型负责的几节（画像更新的第 4 个钩子，前三个是 profile_requests / profile_material / profile_guide）。
        默认没有：只更新基础部分。"""
        return []

    default_enabled: ClassVar[bool] = True   # 没在 [memory_types.<名字>] 里写 enabled 时启不启用；外部记忆框架默认不启用
    # 认知透镜声明（decisions/0002）：说明这种记忆是什么、关注什么、忽略什么；None 表示不走 JEV 评估、按 sources 直通
    facet: FacetSpec | None = None
    lens_enabled: bool = True

    @property
    def uses_lens(self) -> bool:
        return self.lens_enabled and self.facet is not None

    def configure(self, options: Mapping[str, Any]) -> None:
        """部署级配置 [memory_types.<名字>.options]：类型自己的配置项（外部记忆框架的连接、模型等）。默认不接受任何配置。"""
        if options:
            raise ValueError(f"记忆类型 {self.memory_type} 没有 options 配置项：{sorted(options)}")

    def close(self) -> None:
        """进程退出前释放类型自己打开的资源（外部记忆框架的连接、本地文件锁）。默认没有。"""

    def on_user_deleted(self, key: UserKey, label_ids: Sequence[str]) -> None:
        """用户注销：Kristal 自己的数据由仓储删除；记忆类型在外部存了东西时在这里清理。label_ids 是这个用户全部的配料表。"""

    def units_of_labels(self, label_ids: Sequence[str]) -> list[str]:
        """按配料表划分工作单元的类型（外部记忆框架）：这些配料表对应的单元。密级变严时据此立即收紧它们的配料表。"""
        return []

    def materialize(self, record: MemoryRecord, hint: str) -> MemoryRecord:
        """带问题读取时，把召回的候选变成要展示的那条记忆。默认原样；外部记忆框架把命中结果放进正文和来源。"""
        return record

    def change(self, record: MemoryRecord, typ: str) -> dict[str, Any] | None:
        """写成、更新、删除一条记忆时发给订阅方的变更（data-model Change）。typ 是 memory.created / updated / deleted；
        类型可以把内部的单元换成自己的变更（人生叙事的事件发 life_event.*）；返回 None 表示不发。"""
        return {"type": typ, "memory_id": record.memory_id, "memory_type": record.memory_type}

    policy: ConsumptionPolicy | None = None   # 注册表绑定的 app 级路由；没绑定（单测）时不按 app 限制

    def consumes(self, kind: str, subtype: str, owner_app_id: str = "") -> bool:
        """这种记忆读不读这一段：素材类型在 sources 里（部署级可覆盖），并且写入方 app 允许这个类型。
        类型、写入方未知（旧数据）时当作读，宁可多重建一次也不漏。"""
        if kind and not any(scope_matches(p, kind, subtype) for p in self.sources):
            return False
        return not owner_app_id or self.policy is None or self.policy.allows(self.memory_type, owner_app_id)

    # ---- 生产 ----
    def aliases(self, record: MemoryRecord) -> dict[str, str]:
        """这条记忆给身份未确认的人起的称呼（代号 → 称呼），读取时代替“某人”；身份确认后自动换成名字。默认没有。"""
        return {}

    def ready(self, key: UserKey, unit: str, reader: MemoryReader) -> bool:
        """这个单元现在能不能生成：返回 False 时 T4 保留脏标记、过一个防抖周期再来（比如素材还没收完，
        生成了也只是半截，徒增版本和模型调用）。默认随时可以。"""
        return True

    @abstractmethod
    def affected_units(self, changes: Sequence[SegmentChange]) -> set[str]:
        """新增 / 作废的 Segment → 受影响的工作单元。纯计算，不调模型。"""

    @abstractmethod
    def gather(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        """读这个单元的全部输入。"""

    @abstractmethod
    def generate(self, inp: BuildInput, gen: Generator, trace: str = "-") -> list[MemoryDraft]:
        """生成记忆草稿（正文只用人物代号）；输入为空时返回 []，表示删除。"""

    def parents(self, unit: str) -> set[str]:
        """重建后要标脏的上一级单元；默认没有。"""
        return set()

    def reads_memories(self, unit: str) -> bool:
        """这个单元是不是由下一级记忆写成（如月、年）：是的话不能按素材 revision 判“已是最新”。默认不是。"""
        return False

    # 这种记忆的材料该怎么读（接在画像的基础提示词后面）：材料里有什么、哪部分可靠、容易在哪里看错。不供料的类型留空
    profile_guide: ClassVar[str] = ""

    def profile_requests(self, unit: str, record: MemoryRecord) -> list[ProfileRequest]:
        """触发：这个单元的记忆写成（新建或内容变了）之后要更新谁的画像。默认不触发（这种记忆不给画像供料）。
        画像变化不会反过来触发记忆重写（不循环）。"""
        return []

    def profile_input_version(self, key: UserKey, unit: str, reader: MemoryReader) -> str | None:
        """这个单元给画像的材料现在是哪一版（画像任务据此跳过重复投递）：材料变了它就必须变。
        默认 None = 不跳过（材料不一定都存成记忆，算不准就宁可多跑）；能准确说出材料版本的记忆类型自己实现。"""
        return None

    def profile_material(self, key: UserKey, unit: str, subject: ProfileSubject,
                         reader: MemoryReader) -> ProfileMaterial | None:
        """材料包：这个单元里和这个人有关的材料。没有、或太少不足以看出人，返回 None——画像服务会把这个单元
        以前记下的信号删掉（比如他的话被订正给了别人）。默认没有。"""
        return None

    def interpretation_material(self, key: UserKey, subject: ProfileSubject, kind: str, as_of: date,
                                reader: MemoryReader) -> InterpretationMaterial | None:
        """给画像第二层（解读）的一类材料（kind 见 INTERPRETATION_KINDS），只用 as_of 当天为止的数据。
        供不了这一类、或者没有内容，返回 None。默认不供。"""
        return None

    # ---- 消费 ----
    # 语义检索时问题这一侧的任务说明（Qwen3-Embedding 的 Instruct）：这种记忆存的是什么、要找什么，由类型自己写；
    # 空串用配置里的通用说明。文档这一侧不带说明
    retrieval_task: ClassVar[str] = ""

    def plan(self, q: RecallQuery, store: MemoryQuery) -> dict[str, Any]:
        """带问题时把问题拆成本类型的召回参数（可以调模型，经 store.plan，带超时）；返回的参数放进 q.params 给 recall。
        一次请求只规划一次：召回能读的和需要确认的用同一份参数。默认不拆，原样返回组合规则的参数。"""
        return dict(q.params)

    def chunks(self, record: MemoryRecord, render: Callable[[str], str]) -> list[str]:
        """写向量索引时这条记忆切成哪几块文本（第 i 块的向量就是第 i 个）。默认整篇正文一块。"""
        text = render(record.content_template).strip()
        return [text] if text else []

    def rerank_text(self, record: MemoryRecord, render: Callable[[str], str], hint: str = "") -> str:
        """给精排模型看的这条记忆的文本（hint 是召回时的线索，如命中了哪一块）。默认正文开头。"""
        return render(record.content_template)[:800]

    def rerank_documents(self, candidates: Sequence[Candidate], records: Mapping[str, MemoryRecord],
                         renderer_of: Callable[[MemoryRecord], Callable[[str], str]], pool: int) -> list[str]:
        """带问题读取时，这批候选交给精排模型的文本列表（默认每条候选记录一篇；外部记忆类型按单条命中展开）。"""
        out: list[str] = []
        for c in candidates[:pool]:
            if (m := records.get(c.memory_id)) is not None:
                out.append(self.rerank_text(m, renderer_of(m), c.hint))
        return out

    def select_candidates(self, candidates: Sequence[Candidate], records: Mapping[str, MemoryRecord],
                          rerank_scores: Sequence[float] | None, limit: int, *, has_query: bool,
                          pool: int, params: BaseModel | None = None) -> tuple[list[MemoryRecord], dict[str, float]]:
        """从候选里选出最终返回的记忆及各自的精排分（模板方法：原生类型按记录截断，外部类型按展开后的单条命中重排截断）。"""
        if not has_query:
            return self.order([records[c.memory_id] for c in candidates[:limit] if c.memory_id in records]), {}
        valid = [c for c in candidates[:pool] if c.memory_id in records]
        if rerank_scores is not None:
            scored = {c.memory_id: float(s) for c, s in zip(valid, rerank_scores)}
            picked = sorted((records[c.memory_id] for c in valid),
                            key=lambda m: -scored.get(m.memory_id, 0.0))[:limit]
            return picked, scored
        return [records[c.memory_id] for c in valid[:limit]], {}

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        """统一的召回入口：在 scope 里召回，按本类型的相关度排好。默认各路召回后 RRF 融合；
        要不要调模型把问题拆成参数、走几路、怎么融合都是类型自己的事，子类可以整体覆盖。"""
        if not scope.label_ids:
            return []
        return RRF().fuse({r.name: r.recall(q, scope, store) for r in self.routes()})

    def routes(self) -> list[RecallRoute]:
        """默认 recall 用到的召回路；默认没有。"""
        return []

    @abstractmethod
    def order(self, records: list[MemoryRecord]) -> list[MemoryRecord]:
        """组内顺序（人生叙事按时间从早到晚）。"""

    @abstractmethod
    def present(self, record: MemoryRecord, render: Callable[[str], str]) -> dict[str, Any]:
        """记忆 → 对外的 data 字段；render 把模板里的人物代号换成当前名字。"""

    def time_window(self, params: BaseModel, now: datetime) -> tuple[datetime | None, datetime | None]:
        """请求没给时间范围时这一类默认看多久。"""
        return None, None
