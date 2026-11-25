"""ID 生成：内存模式用递增序号（itm_1001，便于肉眼对照）；共享存储模式用时间有序的随机 ID，多副本不撞。"""

from __future__ import annotations

import itertools
import os
import secrets
import threading
import time

_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n: int, width: int) -> str:
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(_ALPHABET[r])
    return "".join(reversed(out)).rjust(width, "0")


class SequentialIds:
    def __init__(self, start: int = 1001):
        self._counters: dict[str, itertools.count] = {}
        self._start = start
        self._lock = threading.Lock()

    def next(self, prefix: str) -> str:
        with self._lock:
            c = self._counters.setdefault(prefix, itertools.count(self._start))
            return f"{prefix}_{next(c)}"

    @staticmethod
    def secret(prefix: str) -> str:
        return f"{prefix}_{secrets.token_hex(12)}"


class RandomIds:
    """毫秒时间戳（9 位 base36）+ 10 位随机：按时间大致有序，便于按 ID 排查；随机部分 50 bit，副本间不会撞。"""

    def next(self, prefix: str) -> str:
        return f"{prefix}_{_b36(int(time.time() * 1000), 9)}{_b36(int.from_bytes(os.urandom(7), 'big'), 10)[-10:]}"

    @staticmethod
    def secret(prefix: str) -> str:
        return f"{prefix}_{secrets.token_hex(12)}"
