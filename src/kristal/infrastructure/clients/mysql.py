"""MySQL（RedHub）连接层：SQLAlchemy Core 引擎 + PyMySQL，不用 ORM。

- 懒加载：构造不触网，第一次执行 SQL 才建连接池。
- 表名一律经 table() 拼前缀（kristal_），不在 SQL 里手写表名，避免和同库其他业务撞名。
- RedHub 代理的坑（来自 personos 的实测）：
  - 占位符用 %s（pymysql 客户端插值），SQL 文本里的字面 % 要写成 %%，如 LIKE '%%foo%%'；
  - 代理会静默挂断空闲连接：pool_pre_ping 借出前探活，pool_recycle 定期换新，read/write_timeout 防半死连接卡住线程；
  - 代理对二进制不安全：BLOB 走 hex 文本，写 UNHEX(%s) + blob_param()，读 HEX(col) + blob_of()。
"""

from __future__ import annotations

import os
import re
import threading
import weakref
from contextlib import contextmanager
from typing import Any, Iterator

from loguru import logger

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class MySQL:
    """薄 facade：fetch_one / fetch_all / execute 短借短还、自动提交；transaction() 做多语句原子块。"""

    def __init__(self, *, host: str, port: int, user: str, password: str, database: str,
                 table_prefix: str = "kristal_", pool_size: int = 10, max_overflow: int = 10,
                 connect_timeout: int = 10, read_timeout: int = 30, write_timeout: int = 30):
        self._conf = dict(host=host, port=port, user=user, password=password, database=database)
        self.database = database
        self.table_prefix = table_prefix
        self._pool = dict(pool_size=pool_size, max_overflow=max_overflow)
        self._timeouts = dict(connect_timeout=connect_timeout, read_timeout=read_timeout,
                              write_timeout=write_timeout)
        self._engine = None
        self._lock = threading.Lock()
        ref = weakref.ref(self)
        os.register_at_fork(after_in_child=lambda: (m := ref()) is not None and m._reset_after_fork())

    def _reset_after_fork(self) -> None:
        """fork 出的子进程（消息队列消费者）不能复用父进程连接池里的 socket：丢掉引用（close=False 不碰父进程的连接），
        子进程第一次访问时重新建池。"""
        if self._engine is not None:
            self._engine.dispose(close=False)
        self._engine = None
        self._lock = threading.Lock()

    def table(self, name: str) -> str:
        """业务表名 → 带前缀、反引号包裹的真实表名，如 table("items") == "`kristal_items`"。"""
        if not _NAME.match(name):
            raise ValueError(f"表名只能是小写字母、数字、下划线：{name!r}")
        return f"`{self.table_prefix}{name}`"

    @property
    def engine(self):
        if self._engine is None:
            with self._lock:
                if self._engine is None:
                    from sqlalchemy import create_engine
                    from sqlalchemy.engine import URL
                    url = URL.create("mysql+pymysql", username=self._conf["user"], password=self._conf["password"],
                                     host=self._conf["host"], port=self._conf["port"],
                                     database=self._conf["database"], query={"charset": "utf8mb4"})
                    self._engine = create_engine(url, pool_pre_ping=True, pool_recycle=3600, pool_timeout=10,
                                                 connect_args=self._timeouts, **self._pool)
                    logger.info("MySQL 连接池已创建 host={} db={} pool={}", self._conf["host"],
                                self._conf["database"], self._pool)
        return self._engine

    def fetch_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.exec_driver_sql(sql, tuple(params)).mappings().first()
            return dict(row) if row else None

    def fetch_all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.exec_driver_sql(sql, tuple(params)).mappings().all()]

    def execute(self, sql: str, params: tuple = ()) -> int:
        """单条写语句，成功即提交，返回影响行数。"""
        with self.engine.begin() as conn:
            return conn.exec_driver_sql(sql, tuple(params)).rowcount

    @contextmanager
    def transaction(self) -> Iterator["_Tx"]:
        """多语句原子块：块内正常结束提交，抛异常回滚。"""
        with self.engine.begin() as conn:
            yield _Tx(conn)

    def ping(self) -> None:
        self.fetch_one("SELECT 1 AS ok")

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None


class _Tx:
    """事务内执行器，和 MySQL 同名方法，绑定同一条连接。"""

    def __init__(self, conn):
        self._conn = conn

    def fetch_one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        row = self._conn.exec_driver_sql(sql, tuple(params)).mappings().first()
        return dict(row) if row else None

    def fetch_all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.exec_driver_sql(sql, tuple(params)).mappings().all()]

    def execute(self, sql: str, params: tuple = ()) -> int:
        return self._conn.exec_driver_sql(sql, tuple(params)).rowcount


def blob_param(b: bytes | None) -> str | None:
    """BLOB 写参：配合 SQL 里的 UNHEX(%s)。"""
    return b.hex() if b is not None else None


def blob_of(hexval: str | None) -> bytes | None:
    """BLOB 读值：配合 SQL 里的 HEX(col)。"""
    return bytes.fromhex(hexval) if hexval else None
