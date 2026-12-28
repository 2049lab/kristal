"""记忆层的仓储接口（实现在 infrastructure）。所有记忆类型共用这几张表，类型专属内容在 data 里。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol, Sequence

from ..access.labels import Label
from .lens import SegmentAttention
from .model import MemoryRecord

TimeKey = tuple[int, str]  # 排序键：(开始时间毫秒, memory_id)


class LabelRepo(Protocol):
    def ensure(self, account_domain: str, user_id: str, labels: Sequence[Label]) -> dict[str, Label]:
        """登记配料表（ID 由内容确定，INSERT IGNORE），返回 label_id → Label。"""

    def all_of(self, account_domain: str, user_id: str) -> dict[str, Label]: ...


class CursorRepo(Protocol):
    def get(self, account_domain: str, user_id: str, consumer: str) -> int: ...

    def advance(self, account_domain: str, user_id: str, consumer: str, old: int, new: int) -> bool:
        """条件更新：只前进不后退，旧值不对返回 False（另一个实例已经推进过）。"""


class DirtyRepo(Protocol):
    def mark(self, account_domain: str, user_id: str, memory_type: str, units: dict[str, int]) -> None:
        """标脏：revision 取已有值和新值里较大的。"""

    def get(self, account_domain: str, user_id: str, memory_type: str, unit: str) -> int | None: ...

    def get_many(self, account_domain: str, user_id: str, memory_type: str, units: Sequence[str]) -> dict[str, int]:
        """有待重写登记的单元 → revision（没有登记的不在结果里）。"""

    def stamped(self, account_domain: str, user_id: str, memory_type: str, unit: str) -> tuple[int, int] | None:
        """(revision, 标脏戳)。标脏戳每次标脏都严格变大：下级重写时 revision 可能不变（素材没变），只有戳能看出又被标过。"""

    def clear(self, account_domain: str, user_id: str, memory_type: str, unit: str, revision: int,
              stamp: int | None = None) -> bool:
        """只删 revision 仍等于本次的那条（给了 stamp 时戳也要相等）：重建期间又被标脏的，留给下一次。"""

    def of_user(self, account_domain: str, user_id: str, memory_type: str | None = None) -> dict[str, int]:
        """返回该用户在指定 memory_type（为空则全部类型，键为 unit）下当前所有待重建的 unit -> revision。"""


@dataclass(frozen=True)
class SourceItem:
    """记忆来源的原文（经 Segment），给 withheld 统计用。"""

    memory_id: str
    item_id: str
    owner_app_id: str
    kind: str
    subtype: str
    visibility: str
    occurred_at: str


class MemoryRepo(Protocol):
    def get(self, account_domain: str, user_id: str, memory_type: str, unit: str) -> MemoryRecord | None: ...

    def get_many(self, account_domain: str, user_id: str, memory_ids: Sequence[str]) -> list[MemoryRecord]: ...

    def of_units(self, account_domain: str, user_id: str, memory_type: str,
                 units: Sequence[str]) -> list[MemoryRecord]: ...

    def save(self, record: MemoryRecord, reason: str | None = None) -> bool:
        """条件写入：已存的 built_revision 不大于本次时才写（旧结果不会覆盖新结果；同一 revision 可以重新生成覆盖），写了返回 True。
        reason 不为空表示内容变了（新的一版）：同一个事务里往版本历史追加一行，记下这一版的内容和为什么改。"""

    def delete(self, account_domain: str, user_id: str, memory_type: str, unit: str, built_revision: int) -> bool:
        """同样按 built_revision 条件删除；版本历史追加一行“素材全部作废，删除”。"""

    def history(self, account_domain: str, user_id: str, memory_id: str) -> list[dict]:
        """这条记忆的全部版本，按版本号从小到大：每项 version、reason、built_revision、content_template、data、created_at。"""

    def by_time(self, account_domain: str, user_id: str, memory_type: str, label_ids: Sequence[str],
                lo: datetime | None, hi: datetime | None, levels: Sequence[str], limit: int,
                exclude: Sequence[str], order: str = "desc", after: TimeKey | None = None) -> list[MemoryRecord]:
        """和 [lo, hi) 有交集的记忆，配料表必须在 label_ids 里（权限下推），按 (开始时间, memory_id) 排序取 limit 条：
        order 为 desc 时从近到远。after 是游标：只取排在它之后的（keyset 分页，翻页期间新写入的不会让已翻过的页错位）。"""

    def source_items(self, account_domain: str, user_id: str, memory_ids: Sequence[str]) -> list[SourceItem]: ...

    def using_segments(self, account_domain: str, user_id: str, segment_ids: Sequence[str]) -> list[MemoryRecord]: ...

    def relabel(self, account_domain: str, user_id: str, labels: dict[str, tuple[str, Label]]) -> None:
        """只改配料表：memory_id → (label_id, Label)。"""


class LifeEventRepo(Protocol):
    """人生事件的五张表（mysql/schema.sql「人生事件」；internals/life-events.md）。查询一律带 (账号域, 用户)。
    写入方只有归事件和整理，两者持同一把用户锁串行；事件行另有 version 做条件更新。"""

    def get_many(self, account_domain: str, user_id: str, event_ids: Sequence[str]) -> dict[str, Any]:
        """event_id → LifeEvent（含已删除、已合并的，调用方自己看 deleted / merged_into）。"""

    def candidates(self, account_domain: str, user_id: str, since_ms: int, limit: int) -> list[Any]:
        """没合并、最近一条记录不早于 since_ms 的事件（含刚删除的：调用方按 revivable 筛），按最近活跃从近到远。"""

    def list(self, account_domain: str, user_id: str, natures: Sequence[str], categories: Sequence[str],
             lo_ms: int | None, hi_ms: int | None, order: str, after: tuple[int, str] | None, limit: int) -> list[Any]:
        """events:list：没删除、没合并、活跃区间和 [lo, hi) 有交集的事件；order 为 last_desc（按 last_ms 从近到远）或
        first_asc（按 first_ms 从早到晚），after 是 (时间毫秒, event_id) 游标。"""

    def entries_of(self, account_domain: str, user_id: str, event_ids: Sequence[str]) -> list[Any]:
        """这些事件的全部记录，按段的开始时间排。"""

    def entries_of_segments(self, account_domain: str, user_id: str, segment_ids: Sequence[str]) -> list[Any]: ...

    def entries_on_day(self, account_domain: str, user_id: str, day: date) -> list[Any]:
        """挂在用户这一天的记录（按 local_day）。"""

    def processed(self, account_domain: str, user_id: str, segment_ids: Sequence[str]) -> set[str]:
        """已经归过事件的段（有记录或候补话题）：归事件重跑时跳过它们，不会重复建事件。"""

    def links_of(self, account_domain: str, user_id: str, event_ids: Sequence[str]) -> list[Any]:
        """一端在这些事件里的关系。"""

    def links_by_origin(self, account_domain: str, user_id: str, origins: Sequence[str]) -> list[Any]:
        """由这些来源发现的关系（origin = assign:{段}）：段作废时找要去掉证据的关系。"""

    def loose(self, account_domain: str, user_id: str, consumed: bool | None = None, limit: int = 200,
              reasons: Sequence[str] | None = None, newest: bool = False) -> list[Any]:
        """候补话题：按写入时间排（newest 时从近到远）；reasons 只要这几种理由的（如 opinion 看法，画像的解读用）。"""

    def apply(self, account_domain: str, user_id: str, removed_segments: Sequence[str], result: Any,
              events: Sequence[Any]) -> None:
        """一个事务：删掉作废段的记录、候补；删 result.links_delete 里的关系；整行写入新事件、记录、关系（证据、状态、历史
        已经合好）、候补；events 是要整体写回的事件行（状态、事件时间、关注度、删除标记已经在内存里算好）。"""

    def save_events(self, account_domain: str, user_id: str, events: Sequence[Any]) -> list[str]:
        """条件写回（version 没变才写，写成功 version + 1）；返回写成功的 event_id。整理用。"""

    def apply_tidy(self, account_domain: str, user_id: str, changes: Any) -> None:
        """一个事务写完一次整理（TidyChanges）：事件整行写回、记录 / 关系 / 候补的删和写、章节关系改到保留的事件上。"""

    def tidy_state(self, account_domain: str, user_id: str) -> tuple[int, str | None]:
        """(上次整理完成的时间毫秒, 批次 ID)；没整理过是 (0, None)。"""

    def set_tidy_state(self, account_domain: str, user_id: str, tidied_ms: int, batch: str) -> None: ...

    def count_since(self, account_domain: str, user_id: str, since_ms: int) -> tuple[int, int]:
        """since_ms 之后新建的事件数、新进候补池的话题数（判断要不要提前整理）。"""

    def chapters_of_events(self, account_domain: str, user_id: str, event_ids: Sequence[str]) -> list[Any]:
        """写到这些事件的叙事章节（LifeChapterLink），按章的开始时间排。"""

    def chapters_of_memories(self, account_domain: str, user_id: str, memory_ids: Sequence[str]) -> list[Any]: ...

    def replace_chapter(self, account_domain: str, user_id: str, memory_id: str, links: Sequence[Any]) -> None:
        """整体替换一章写到的事件（章节重写、删除时调；links 为空 = 删掉这一章的全部关系）。"""

    def delete_user(self, account_domain: str, user_id: str) -> None: ...


class SegmentAttentionRepo(Protocol):
    """认知透镜判别结果表（kristal_segment_attention）：按 (用户, 记忆类型, 段) 主键幂等读写，不存原文。"""

    def put_many(self, rows: Sequence[SegmentAttention]) -> None:
        """批量写入或覆盖评估结果（幂等 upsert）。"""

    def get_for_type(self, account_domain: str, user_id: str, memory_type: str,
                     segment_ids: Sequence[str]) -> dict[str, SegmentAttention]:
        """查询单个记忆切面对一批段的评估结果：segment_id -> SegmentAttention。"""

    def get_for_segments(self, account_domain: str, user_id: str,
                         segment_ids: Sequence[str]) -> dict[tuple[str, str], SegmentAttention]:
        """查询所有记忆切面对一批段的评估结果：(memory_type, segment_id) -> SegmentAttention。"""

    def delete_user(self, account_domain: str, user_id: str) -> None: ...
