"""建表：表结构只有一份（mysql/schema.sql，MySQL 方言），启动时按数据库建表（CREATE TABLE IF NOT EXISTS，已有的表不动）。

SQLite 的表结构由它翻译：去掉 COMMENT、引擎和字符集；AUTO_INCREMENT 列变成 INTEGER PRIMARY KEY AUTOINCREMENT；
普通索引（KEY）变成单独的 CREATE INDEX；唯一键（UNIQUE KEY）留在表里（ON CONFLICT 靠它）；索引列的前缀长度去掉。
"""

from __future__ import annotations

import re
from importlib import resources
from typing import Any

from loguru import logger

_PREFIX = "kristal_"
_COMMENT = re.compile(r"\s+COMMENT\s+'(?:[^'\\]|\\.|'')*'", re.I)
_TABLE = re.compile(r"CREATE TABLE `(\w+)` \((.*?)\n\)[^;]*;", re.S)
_KEY = re.compile(r"^(UNIQUE\s+)?KEY\s+`(\w+)`\s*\((.*)\)$", re.I)
_PK = re.compile(r"^PRIMARY KEY\s*\((.*)\)$", re.I)
_COL_LEN = re.compile(r"`(\w+)`\(\d+\)")


def _strip_len(cols: str) -> str:
    """索引列的前缀长度（`col`(191)）SQLite 不认，去掉。"""
    return _COL_LEN.sub(lambda m: f"`{m.group(1)}`", cols)


def mysql_schema() -> str:
    return resources.files("kristal.infrastructure.storage.mysql").joinpath("schema.sql").read_text(encoding="utf-8")


def _tables(prefix: str, sql: str | None = None) -> list[tuple[str, str]]:
    """(带前缀的表名, 括号里的定义)，按文件里的顺序。"""
    source = mysql_schema() if sql is None else sql
    return [(prefix + name[len(_PREFIX):] if name.startswith(_PREFIX) else name, body)
            for name, body in _TABLE.findall(source)]


def mysql_statements(prefix: str = _PREFIX) -> list[str]:
    out = []
    for m in _TABLE.finditer(mysql_schema()):
        name = m.group(1)
        real = prefix + name[len(_PREFIX):] if name.startswith(_PREFIX) else name
        out.append(m.group(0).replace(f"CREATE TABLE `{name}`", f"CREATE TABLE IF NOT EXISTS `{real}`", 1))
    return out


def sqlite_statements(prefix: str = _PREFIX, sql: str | None = None) -> list[str]:
    out: list[str] = []
    for table, body in _tables(prefix, sql):
        cols, constraints, indexes, autoinc = [], [], [], None
        for raw in body.split("\n"):
            line = _COMMENT.sub("", raw.strip().rstrip(","))
            if not line:
                continue
            if line.startswith("`"):
                line = re.sub(r"\s+(CHARACTER SET|COLLATE)\s+\w+", "", line, flags=re.I)
                line = re.sub(r"\s+ON UPDATE CURRENT_TIMESTAMP(\(\d\))?", "", line, flags=re.I)
                if re.search(r"\bAUTO_INCREMENT\b", line, re.I):
                    autoinc = line.split("`")[1]
                    line = f"`{autoinc}` INTEGER PRIMARY KEY AUTOINCREMENT"
                cols.append(line)
                continue
            pk, key = _PK.match(line), _KEY.match(line)
            if pk:
                if autoinc is None:
                    constraints.append(f"PRIMARY KEY ({_strip_len(pk.group(1))})")
            elif key:
                unique, name, keycols = key.group(1), key.group(2), _strip_len(key.group(3))
                if unique:
                    constraints.append(f"UNIQUE ({keycols})")
                else:
                    indexes.append(f"CREATE INDEX IF NOT EXISTS `{table}__{name}` ON `{table}` ({keycols})")
            else:
                raise ValueError(f"建表语句里有不认识的一行（{table}）：{raw.strip()}")
        out.append(f"CREATE TABLE IF NOT EXISTS `{table}` (\n  " + ",\n  ".join(cols + constraints) + "\n)")
        out += indexes
    return out


def ensure_schema(db: Any) -> int:
    """建好所有表和索引（幂等），返回执行的语句数。db 是 MySQL 或 SQLite 连接层。"""
    from kristal.infrastructure.clients.sqlite import SQLite
    if isinstance(db, SQLite):
        stmts = sqlite_statements(db.table_prefix)
        db.executescript(";\n".join(stmts) + ";")
    else:
        stmts = mysql_statements(db.table_prefix)
        for s in stmts:
            db.execute(s.replace("%", "%%"))
    logger.info("表结构已就绪 db={} statements={}", type(db).__name__, len(stmts))
    return len(stmts)
