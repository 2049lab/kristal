"""观察层的仓储接口（实现在 infrastructure：MySQL 和内存）。每个方法都带 (account_domain, user_id)。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol, Sequence

from ..access.labels import Label
from ..models import ItemRecord, StageStatus
from .model import Observation, Segment, SegmentChange


@dataclass
class ItemProgress:
    """一次 T2 提交时顺带推进的原文状态：收进素材线的版本、进入观察层的进度。"""

    item_id: str
    received_version: int
    segmenting: StageStatus
    observation_id: str


@dataclass
class CommitBatch:
    """一次 T2 的全部结果，在一个事务里提交（internals/pipeline.md §3.2）：
    分配 revision → 写新段（INSERT IGNORE，键由内容确定）→ 被替代的段作废 → 写 revision 日志 → 更新 Observation 和原文进度
    → 物理删除收进来的删除墓碑（库里的版本仍是收进来的版本时；期间又被重新写入的保留）。
    原文进度只推进到收进来的版本：提交时库里已经是更新的版本（T2 期间又被覆盖、删除）的保持 pending，交给下一次 T2。
    事务里不调模型：模型都在开事务之前调完。"""

    observation: Observation
    new_segments: list[Segment] = field(default_factory=list)
    superseded: list[Segment] = field(default_factory=list)
    items: list[ItemProgress] = field(default_factory=list)
    tombstones: list[ItemRecord] = field(default_factory=list)


class ObservationRepo(Protocol):
    def upsert(self, obs: Observation) -> Observation:
        """按 observation_id 插入，已存在则原样返回已有的（多个实例并发 upsert 结果相同）。"""

    def get(self, account_domain: str, user_id: str, observation_id: str) -> Observation | None: ...

    def open_of_user(self, account_domain: str, user_id: str) -> list[Observation]:
        """这个用户尾部还没闭合（还有单元在缓冲里）的素材线；会给哪几天产出段看各自的 tail_days。"""

    def ids_of_threads(self, account_domain: str, user_id: str, thread_ids: Sequence[str],
                       owner_app_ids: Sequence[str] = ()) -> list[str]:
        """按 thread_id（可选限定 owner_app_ids）反查对应的 observation_id 列表。"""


class SegmentRepo(Protocol):
    def commit(self, batch: CommitBatch) -> list[SegmentChange]:
        """返回这次写进 revision 日志的变化；重复提交同样的段时不产生新的变化。"""

    def get_many(self, account_domain: str, user_id: str, segment_ids: Sequence[str], light: bool = False) -> list[Segment]:
        """light 时只保证标题、时间、来源、配料表这些轻字段（条目、正文、专属数据、附件可能为空），给记忆的 sources 用。"""

    def of_observation(self, account_domain: str, user_id: str, observation_id: str, lo: datetime,
                       hi: datetime) -> list[Segment]:
        """这条素材线上和 [lo, hi] 有交集、还没作废的段。"""

    def using_items(self, account_domain: str, user_id: str, item_ids: Sequence[str]) -> list[Segment]:
        """来源包含这些原文、还没作废的段。"""

    def between(self, account_domain: str, user_id: str, lo: datetime, hi: datetime) -> list[Segment]:
        """开始时间在 [lo, hi) 内、还没作废的段。"""

    def query_user(self, account_domain: str, user_id: str, *, label_ids: Sequence[str] = (),
                   kinds: Sequence[str] = (), owner_app_ids: Sequence[str] = (),
                   observation_ids: Sequence[str] = (), segment_ids: Sequence[str] = (),
                   lo: datetime | None = None, hi: datetime | None = None,
                   light: bool = True) -> list[Segment]:
        """按用户与可下推的配料表、类型、写入方、素材线、候选段 ID 及时间交集查询未作废的段。"""

    def on_day(self, account_domain: str, user_id: str, day: date) -> list[Segment]:
        """挂在用户这一天（Segment.local_day）、还没作废的段，按开始时间排（叙事按天收集素材）。"""

    def before(self, account_domain: str, user_id: str, before: datetime, limit: int) -> list[Segment]:
        """开始时间早于 before 的最近几段（按时间从早到晚返回）。"""

    def latest_offset(self, account_domain: str, user_id: str, before: datetime) -> str | None:
        """开始时间早于 before 的最近一段的时区（只取这一列）：用户现在在哪个时区；还没有段时为 None。"""

    def log_after(self, account_domain: str, user_id: str, revision: int, limit: int) -> list[SegmentChange]: ...

    def latest_revision(self, account_domain: str, user_id: str) -> int: ...

    def count_using_item(self, account_domain: str, user_id: str, item_id: str) -> int: ...

    def relabel(self, account_domain: str, user_id: str, labels: dict[str, tuple[str, Label]]) -> list[SegmentChange]:
        """改配料表（密级变严时立即并入新的组，concepts §6.7）。labels：segment_id → (label_id, Label)。
        有效的段换了配料表时在 revision 日志里记一对 remove（旧配料表）+ add（新配料表），返回这些变化。"""

    def set_understanding(self, account_domain: str, user_id: str, segment_id: str, understanding: dict[str, Any]) -> bool:
        """只补理解的附加产出（存量回填，internals/life-events.md）：段的身份、正文、标题、摘要、配料表都不变，不写 revision 日志。
        返回是否写进去了（段不存在、存储还没有这一列时 False）。"""
