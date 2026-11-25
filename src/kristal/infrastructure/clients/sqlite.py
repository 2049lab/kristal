"""SQLite 连接层：单机持久化的默认数据库（一个文件，标准库 sqlite3，不用装别的）。

和 MySQL 是同一个薄 facade（table / fetch_one / fetch_all / execute / transaction），MySQL 仓储原样跑在它上面：
执行前把仓储里的 MySQL 方言翻译成 SQLite（to_sqlite）——占位符、INSERT IGNORE、ON DUPLICATE KEY UPDATE、
IF / GREATEST / LEAST / UNHEX、FOR UPDATE、SHOW COLUMNS / SHOW TABLES、JSON_TYPE。

- 每个线程一条连接（sqlite3 的连接不能跨线程用），WAL 模式：读不挡写，写之间串行；忙时等 busy_timeout。
- 单语句自动提交；transaction() 用 BEGIN IMMEDIATE 一开始就拿写锁：仓储在事务里先读后写（MySQL 的 SELECT … FOR UPDATE），
  拿写锁晚了会在升级时死锁。
- 只能一个进程写这个文件：多实例要换 MySQL（starter 用单实例租约保证这一点）。
"""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterator

from loguru import logger

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_UPSERT = re.compile(r"\bON DUPLICATE KEY UPDATE\b", re.I)
_VALUES_FN = re.compile(r"\bVALUES\(\s*`?(\w+)`?\s*\)", re.I)
_SHOW_COLUMNS = re.compile(r"^\s*SHOW COLUMNS FROM `?(\w+)`? LIKE '(\w+)'\s*$", re.I)
_SHOW_TABLES = re.compile(r"^\s*SHOW TABLES LIKE (\?)\s*$", re.I)
_JSON_TYPE = re.compile(r"JSON_TYPE\(JSON_EXTRACT\((\w+),\s*\?\)\)\s*=\s*'STRING'", re.I)
_CACHE: dict[str, str] = {}


def to_sqlite(sql: str) -> str:
    """MySQL 方言 → SQLite。只覆盖仓储里用到的写法；翻译结果按原文缓存。"""
    out = _CACHE.get(sql)
    if out is not None:
        return out
    s = sql.replace("%%", "\0").replace("%s", "?").replace("\0", "%")
    m = _SHOW_COLUMNS.match(s)
    if m:
        s = f"SELECT name FROM pragma_table_info('{m.group(1)}') WHERE name = '{m.group(2)}'"
    elif _SHOW_TABLES.match(s):
        s = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?"
    else:
        s = re.sub(r"\bINSERT IGNORE INTO\b", "INSERT OR IGNORE INTO", s, flags=re.I)
        parts = _UPSERT.split(s, maxsplit=1)
        if len(parts) == 2:
            s = parts[0] + "ON CONFLICT DO UPDATE SET" + _VALUES_FN.sub(r"excluded.\1", parts[1])
        s = re.sub(r"\s+FOR UPDATE\b", "", s, flags=re.I)
        s = re.sub(r"\bIF\(", "iif(", s)
        s = re.sub(r"\bGREATEST\(", "max(", s)
        s = re.sub(r"\bLEAST\(", "min(", s)
        s = _JSON_TYPE.sub(r"json_type(\1, ?) = 'text'", s)
    _CACHE[sql] = s
    return s


def _unhex(v: str | None) -> bytes | None:
    return bytes.fromhex(v) if v else None


def _right(v: str | None, n: int | None) -> str | None:
    """MySQL 的 RIGHT(str, n)。"""
    return None if v is None or n is None else (v[-int(n):] if int(n) > 0 else "")


# DATE 列读出来是 datetime.date（和 MySQL 驱动一致）：按列声明的类型转换（detect_types=PARSE_DECLTYPES）
sqlite3.register_converter("date", lambda b: date.fromisoformat(b.decode()))


class SQLite:
    def __init__(self, *, path: str | Path, table_prefix: str = "kristal_", busy_timeout_ms: int = 30000):
        self.path = Path(path).expanduser()
        self.table_prefix = table_prefix
        self.busy_timeout_ms = busy_timeout_ms
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._lock = threading.Lock()

    def table(self, name: str) -> str:
        if not _NAME.match(name):
            raise ValueError(f"表名只能是小写字母、数字、下划线：{name!r}")
        return f"`{self.table_prefix}{name}`"

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(self.path, timeout=self.busy_timeout_ms / 1000, isolation_level=None,
                                check_same_thread=False, detect_types=sqlite3.PARSE_DECLTYPES)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            c.create_function("UNHEX", 1, _unhex, deterministic=True)
            c.create_function("RIGHT", 2, _right, deterministic=True)
            self._local.conn = c
            with self._lock:
                first = not self._all
                self._all.append(c)
            if first:
                logger.info("SQLite 已打开 path={}", self.path)
        return c

    def fetch_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        row = self.conn.execute(to_sqlite(sql), tuple(params)).fetchone()
        return dict(row) if row else None

    def fetch_all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(to_sqlite(sql), tuple(params)).fetchall()]

    def execute(self, sql: str, params: tuple = ()) -> int:
        """单条写语句，自动提交，返回影响行数。"""
        return self.conn.execute(to_sqlite(sql), tuple(params)).rowcount

    def executescript(self, script: str) -> None:
        self.conn.executescript(script)

    @contextmanager
    def transaction(self) -> Iterator["_Tx"]:
        """多语句原子块：BEGIN IMMEDIATE 一开始就拿写锁；块内正常结束提交，抛异常回滚。"""
        c = self.conn
        if c.in_transaction:  # 嵌套：并进外层
            yield _Tx(c)
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield _Tx(c)
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    def ping(self) -> None:
        self.fetch_one("SELECT 1 AS ok")

    def close(self) -> None:
        with self._lock:
            for c in self._all:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._all.clear()
        self._local = threading.local()


class _Tx:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def fetch_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        row = self._conn.execute(to_sqlite(sql), tuple(params)).fetchone()
        return dict(row) if row else None

    def fetch_all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(to_sqlite(sql), tuple(params)).fetchall()]

    def execute(self, sql: str, params: tuple = ()) -> int:
        return self._conn.execute(to_sqlite(sql), tuple(params)).rowcount
