"""巡检用的跨用户查询（SweepSource 的 MySQL 实现）：都按 shard 列走索引，每次有上限。"""

from __future__ import annotations

from mem_server.domain.models import ItemRecord
from mem_server.infrastructure.clients.mysql import MySQL

from .capture import MySQLItemRepo
from .pipeline import MySQLDirtyRepo, MySQLSegmentRepo


class MySQLSweepSource:
    def __init__(self, db: MySQL):
        self.items, self.segments, self.dirty = MySQLItemRepo(db), MySQLSegmentRepo(db), MySQLDirtyRepo(db)
        self.cursors_table = db.table("consumer_cursors")

    def stuck_items(self, shard: int, before_ms: int, limit: int) -> list[ItemRecord]:
        return self.items.stuck(shard, before_ms, limit)

    def touch_items(self, item_ids: list[str]) -> None:
        self.items.touch(item_ids)

    def lagging_users(self, shard: int, consumer: str, limit: int, closed_before: str | None = None) -> list[tuple[str, str]]:
        return self.segments.lagging_users(shard, consumer, self.cursors_table, limit, closed_before)

    def stale_dirty(self, shard: int, before_ms: int, limit: int) -> list[tuple[str, str, str, str]]:
        return self.dirty.stale(shard, before_ms, limit)
