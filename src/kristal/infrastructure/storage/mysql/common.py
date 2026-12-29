"""MySQL 仓储的公共部分：JSON 列、毫秒时间、IN 分批、主键冲突识别。"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any, Iterator, Sequence

from kristal.domain.ports import FieldCipher

IN_BATCH = 500  # IN (...) 每批最多几个值【初值】


def key_hash(*parts: str) -> str:
    """多段业务键 → 40 位 SHA1：联合索引不超过 3 列，多段键用它做唯一键（mysql/schema.sql 约定）。"""
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()


def dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str)


def loads(s: str | None, default: Any = None) -> Any:
    return json.loads(s) if s else default


def enc_text(cipher: FieldCipher, domain: str, user: str, scope: str, v: str | None) -> str | None:
    return None if v is None else cipher.encrypt(domain, user, scope, v)


def dec_text(cipher: FieldCipher, domain: str, user: str, scope: str, s: str | None) -> str | None:
    return None if s is None else cipher.decrypt(domain, user, scope, s)


def enc_json(cipher: FieldCipher, domain: str, user: str, scope: str, v: Any) -> str | None:
    return None if v is None else cipher.encrypt(domain, user, scope, dumps(v))


def dec_json(cipher: FieldCipher, domain: str, user: str, scope: str, s: str | None, default: Any = None) -> Any:
    if not s:
        return default
    plain = cipher.decrypt(domain, user, scope, s)
    return json.loads(plain) if plain else default


def ms(dt: datetime | None) -> int | None:
    return None if dt is None else int(dt.timestamp() * 1000)


def from_ms(v: int | None) -> datetime | None:
    return None if v is None else datetime.fromtimestamp(v / 1000, timezone.utc)


def now_ms() -> int:
    return int(time.time() * 1000)


def chunks(values: Sequence[Any], size: int = IN_BATCH) -> Iterator[Sequence[Any]]:
    for i in range(0, len(values), size):
        yield values[i:i + size]


def placeholders(n: int) -> str:
    return ",".join(["%s"] * n)


def is_duplicate(e: Exception) -> bool:
    """主键 / 唯一键冲突（MySQL 1062；SQLite 的 UNIQUE / PRIMARY KEY constraint failed）。"""
    import sqlite3
    if isinstance(e, sqlite3.IntegrityError):
        return "UNIQUE" in str(e) or "PRIMARY KEY" in str(e)
    orig = getattr(e, "orig", e)
    return bool(getattr(orig, "args", None)) and orig.args[0] == 1062


def is_deadlock(e: Exception) -> bool:
    """InnoDB 死锁（1213）或等锁超时（1205）：整个事务已回滚，重来一次是安全的。"""
    orig = getattr(e, "orig", e)
    return bool(getattr(orig, "args", None)) and orig.args[0] in (1213, 1205)


def deadlock_retry(fn):
    """包一个“开一个事务做完一件事”的仓储方法：撞上死锁时稍等随机一小会儿重做，最多 4 次。
    并发写同一个用户时 InnoDB 的间隙锁会偶发死锁，数据库已经回滚了整个事务，重做不会写重。"""
    import functools
    import random
    import time

    @functools.wraps(fn)
    def run(*args, **kwargs):
        for attempt in range(4):
            try:
                return fn(*args, **kwargs)
            except Exception as e:  # noqa: BLE001
                if attempt == 3 or not is_deadlock(e):
                    raise
                time.sleep(random.uniform(0.01, 0.05) * (attempt + 1))
    return run
