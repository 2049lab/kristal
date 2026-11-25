"""用户分片：巡检按分片租约分摊（internals/pipeline.md §3.4），没有任何一个实例要扫全量。"""

from __future__ import annotations

import zlib

SHARDS = 256  # 【初值】改了要重算存量行的 shard 列


def shard_of(account_domain: str, user_id: str) -> int:
    return zlib.crc32(f"{account_domain}\n{user_id}".encode()) % SHARDS
