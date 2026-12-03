"""社交图谱的仓储接口（internals/storage.md §2）：实现在 infrastructure（内存 / MySQL）。

规则：每个方法都带 (account_domain, user_id)，只返回这个用户的数据（用户隔离，§4.8）；批量方法一次查询。
“某人的”查询都由调用方先展开“合并进他的代号”再传进来，仓储不做合并跟随。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .bindings import SpeakerBinding
from .persons import AttributionRecord, PersonRecord, RelationRecord, SampleRecord


@dataclass(frozen=True)
class SegmentPerson:
    segment_id: str
    person_id: str
    start_ms: int


@dataclass
class ProfileSnapshot:
    person_id: str
    as_of: str                          # YYYY-MM-DD（用户时区）
    account_domain: str
    user_id: str
    profile: dict[str, Any] = field(default_factory=dict)
    mode: str = "daily"                 # daily / calibrate
    note: str | None = None
    created_at: str = ""


@dataclass
class InterpretationRecord:
    """画像第二层（解读）的一份：和它依据的画像快照同一天（concepts §8.8）。interpretation 是 项 → {value, updated_at,
    run_at, fingerprint, based_on, note}；每一行都是完整的一份（这次没跑的项从上一份带过来）。"""
    person_id: str
    as_of: str                          # 依据的画像快照的日期（YYYY-MM-DD，用户时区）
    account_domain: str
    user_id: str
    interpretation: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


class PersonRepo(ABC):
    # ---------- 人物 ----------
    @abstractmethod
    def get_many(self, d: str, u: str, person_ids: Iterable[str]) -> dict[str, PersonRecord]:
        """原样取（不跟随合并），只返回这个用户的。"""

    @abstractmethod
    def me(self, d: str, u: str) -> PersonRecord | None: ...

    @abstractmethod
    def insert(self, p: PersonRecord) -> bool:
        """不存在才插入（主键或本人唯一键冲突时不插），返回是否插入了。"""

    @abstractmethod
    def save(self, p: PersonRecord) -> None:
        """改人物的身份字段（不含画像）：名字、别名、描述、关系、外貌、声音、类型、来源、置信度、删除。"""

    @abstractmethod
    def list(self, d: str, u: str, include_hidden: bool = False) -> list[PersonRecord]:
        """这个用户的人物；include_hidden 时含已删除、已合并的。"""

    @abstractmethod
    def merged_into(self, d: str, u: str, targets: Iterable[str]) -> dict[str, list[str]]:
        """每个目标人物 → 合并进他的代号。"""

    @abstractmethod
    def redirect(self, d: str, u: str, src: str, dst: str) -> bool:
        """src 变成指向 dst 的重定向；之前指向 src 的一并改成指向 dst（重定向永远只有一跳）。
        原子认领：src 已经被合并走、或 dst 正指向 src（两个方向同时合并）时返回 False，什么都不改。"""

    @abstractmethod
    def revive(self, d: str, u: str, person_id: str) -> None:
        """清掉重定向（合并错了，分离时把人“复活”）。"""

    @abstractmethod
    def update_profile(self, d: str, u: str, person_id: str, profile: dict[str, Any], expected_version: int,
                       since: str | None = None, clear_since: bool = False) -> bool:
        """条件更新画像：profile_version 仍是 expected 才写，并 +1；返回是否写成。"""

    @abstractmethod
    def mark_profile_since(self, d: str, u: str, person_ids: Iterable[str], day: str) -> None:
        """有 day 那天的证据还没被画像吸收（补写了旧日子、订正）：profile_since 取较早的那天，等校准。"""

    @abstractmethod
    def touch_seen(self, d: str, u: str, person_ids: Iterable[str], at_ms: int) -> None: ...

    # ---------- 样本 ----------
    @abstractmethod
    def add_samples(self, samples: Sequence[SampleRecord]) -> None: ...

    @abstractmethod
    def samples_of(self, d: str, u: str, person_ids: Iterable[str]) -> list[SampleRecord]: ...

    @abstractmethod
    def get_sample(self, d: str, u: str, sample_id: str) -> SampleRecord | None: ...

    @abstractmethod
    def update_samples(self, d: str, u: str, samples: Sequence[SampleRecord]) -> None:
        """改样本挂在谁身上、是锚点还是观察样本、截好的小文件（ref、媒体、时长）。"""

    @abstractmethod
    def delete_samples(self, d: str, u: str, sample_ids: Iterable[str]) -> None: ...

    # ---------- 关系 ----------
    @abstractmethod
    def relations_of(self, d: str, u: str, person_ids: Iterable[str] | None = None,
                     include_deleted: bool = False) -> list[RelationRecord]:
        """person_ids 为空时取这个用户的全部关系；否则取一端在其中的。"""

    @abstractmethod
    def get_relation(self, d: str, u: str, relation_id: str) -> RelationRecord | None: ...

    @abstractmethod
    def put_relation(self, r: RelationRecord) -> RelationRecord:
        """按 (用户, from, to, type) 写：已有就更新它（包括复活删掉的），返回存下的那条。"""

    @abstractmethod
    def save_relation(self, r: RelationRecord) -> None: ...

    @abstractmethod
    def delete_relations(self, d: str, u: str, relation_ids: Iterable[str]) -> None:
        """物理删除（合并去重用）；用户删关系是标删除（save_relation deleted=True），服务不再推断。"""

    # ---------- 说话人标签 → 人物（domain/graph/bindings.py） ----------
    @abstractmethod
    def bindings_of_thread(self, d: str, u: str, app: str, thread: str) -> dict[str, SpeakerBinding]:
        """这条素材线里每个说话人标签记下的最新身份：cluster → 映射。"""

    @abstractmethod
    def put_bindings(self, rows: Sequence[SpeakerBinding]) -> None:
        """按 binding_key 写入或覆盖（调用方在素材线锁里做比对，这里不再条件更新）。"""

    # ---------- 归属 ----------
    @abstractmethod
    def attributions_of_items(self, d: str, u: str, item_ids: Iterable[str]) -> list[AttributionRecord]: ...

    @abstractmethod
    def attributions_of_persons(self, d: str, u: str, person_ids: Iterable[str]) -> list[AttributionRecord]: ...

    @abstractmethod
    def attributions_of_clusters(self, d: str, u: str, cluster_ids: Iterable[str]) -> list[AttributionRecord]: ...

    @abstractmethod
    def upsert_attributions(self, rows: Sequence[AttributionRecord]) -> None:
        """按 where_key 写入：已有的行如果是用户订正过的（source = user），人物和来源都不改（写入永不覆盖订正）。"""

    @abstractmethod
    def assign_attributions(self, d: str, u: str, rows: Sequence[AttributionRecord], person_id: str) -> None:
        """订正：这些行（按 where_key，不存在就新建）改给 person_id，来源 user。"""

    @abstractmethod
    def delete_attributions(self, d: str, u: str, attribution_ids: Iterable[str]) -> None: ...

    @abstractmethod
    def delete_attributions_of_items(self, d: str, u: str, item_ids: Iterable[str]) -> None: ...

    @abstractmethod
    def appearance_counts(self, d: str, u: str, person_ids: Iterable[str]) -> dict[str, int]:
        """每个代号出现在多少条原文里（调用方自己合计合并进来的代号）。"""

    # ---------- 段的人物索引 ----------
    @abstractmethod
    def index_segments(self, d: str, u: str, rows: Sequence[SegmentPerson]) -> None: ...

    @abstractmethod
    def supersede_segments(self, d: str, u: str, segment_ids: Iterable[str]) -> None: ...

    @abstractmethod
    def segments_of_persons(self, d: str, u: str, person_ids: Iterable[str], lo_ms: int | None = None,
                            hi_ms: int | None = None) -> list[SegmentPerson]:
        """这些代号出现过的、还没被替代的段（[lo, hi) 按段的开始时间）。"""

    # ---------- 画像快照 ----------
    @abstractmethod
    def put_snapshot(self, s: ProfileSnapshot) -> None:
        """同一人同一天只有一份：已有就覆盖。"""

    @abstractmethod
    def snapshots_at(self, d: str, u: str, person_ids: Iterable[str], as_of: str) -> dict[str, ProfileSnapshot]:
        """每个人 as_of 当天或之前最新的一份。"""

    @abstractmethod
    def snapshots_of(self, d: str, u: str, person_id: str, lo: str | None = None,
                     hi: str | None = None) -> list[ProfileSnapshot]:
        """一个人 [lo, hi] 之间的快照，按日期升序。"""

    @abstractmethod
    def delete_snapshots(self, d: str, u: str, person_id: str, days: Iterable[str] | None = None) -> None: ...

    @abstractmethod
    def snapshots_page(self, d: str, u: str, person_ids: Iterable[str] | None, lo: str | None, hi: str | None,
                       after: tuple[str, str] | None, limit: int) -> list[ProfileSnapshot]:
        """这个用户的快照（可按人、按日期 [lo, hi] 筛），按 (person_id, as_of) 升序；after 是 (person_id, as_of) 游标。"""

    # ---------- 画像的第二层：解读（每人每天至多一份，不清理） ----------
    @abstractmethod
    def put_interpretation(self, r: InterpretationRecord) -> None:
        """同一人同一天只有一份：已有就覆盖（保留 created_at）。"""

    @abstractmethod
    def latest_interpretation(self, d: str, u: str, person_id: str, as_of: str | None = None) -> InterpretationRecord | None:
        """as_of 当天或之前最新的一份（as_of 为空 = 当前一份）。"""

    @abstractmethod
    def interpretations(self, d: str, u: str, person_ids: Iterable[str], lo: str | None = None,
                        hi: str | None = None) -> list[InterpretationRecord]:
        """这些人 [lo, hi] 之间的解读，按 (person_id, as_of) 升序。"""

    @abstractmethod
    def latest_interpretation_items(self, d: str, u: str, person_id: str,
                                    keys: Sequence[str]) -> dict[str, InterpretationRecord]:
        """每一项（growth / parallel / letter）最近一次写出内容的那一份：项 → 那一天的记录。从没写出过的项不在结果里。"""

    @abstractmethod
    def delete_interpretations(self, d: str, u: str, person_id: str) -> None: ...

    # ---------- 注销 ----------
    @abstractmethod
    def delete_user(self, d: str, u: str, remove_sample: Any = None) -> list[SampleRecord]:
        """删掉这个用户的全部图谱数据，返回删掉的样本（给定 remove_sample 时先删除外部样本对象再删库行）。"""


class BindingCache(ABC):
    """说话人映射的缓存（Redis）：按素材线存一份 cluster → 映射；每次读写都续期，长录音不会中途过期。
    只是缓存：没有、过期、Redis 不可用时从 mem_speaker_bindings 加载，结果一样。"""

    @abstractmethod
    def get(self, d: str, u: str, app: str, thread: str) -> dict[str, SpeakerBinding] | None: ...

    @abstractmethod
    def put(self, d: str, u: str, app: str, thread: str, bindings: dict[str, SpeakerBinding]) -> None: ...

