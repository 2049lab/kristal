"""画像第二层（解读）的抽象（concepts §8.8、internals/profile.md §7）。

两层分工：第一层（domain/graph/profile.py）刻画“他是个什么样的人”，要求真实、可信、推测有保留；第二层只读第一层的产物和
记忆层已经消化过的高层产物，站在更高处下判断、看走势、对他说话，要求大胆、动人，但忠于他本人。第一层永远看不到第二层。

一项解读 = 一个 InterpretationPiece：频控（hold）→ 取材并排版（brief）→ 判断要不要跑（due）→ 调一次模型（spec）→ 收尾（finish）。
取材经 Sources（懒加载、一次任务内共享），材料种类见 memory.base.INTERPRETATION_KINDS。编排（application/graph/interpretation）
只认这几个方法，不认识具体是哪一项、材料来自哪种记忆。加一项解读 = 写一个子类，登记进 registry.PIECES。
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, ClassVar, Mapping, Protocol, Sequence

from ... import timeutil
from ...memory.base import InterpretationMaterial
from ...ports import PromptSpec


def digest(obj: Any) -> str:
    """一份素材的指纹：内容一样指纹就一样（键排序，和字典的插入顺序无关）。"""
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Brief:
    """一次生成的输入：payload 是排好版的素材（人物用长代号，编排统一换成短代号）。
    fingerprint：这一项“有没有新东西可写”的依据，默认是对 payload 取哈希；一项可以只拿它在意的那部分算。
    marks：另记的几个分指纹，任何一个变了就不受最短间隔（every）的限制。"""
    payload: Mapping[str, Any]
    fingerprint: str
    marks: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, payload: Mapping[str, Any], basis: Any = None, marks: Mapping[str, Any] | None = None) -> "Brief":
        return cls(payload, digest(payload if basis is None else basis), {k: digest(v) for k, v in (marks or {}).items()})


@dataclass(frozen=True)
class PieceState:
    """一项上一次的情况（存在解读表里）：value 为空表示那次证据不足。"""
    value: str | None
    updated_at: str = ""        # value 最近一次变化
    run_at: str = ""            # 最近一次调模型
    fingerprint: str = ""
    based_on: str = ""          # 依据的画像快照日期
    note: str = ""              # 这一项自己记的一点东西（来信记下引用了哪句话，下次不重复）
    marks: Mapping[str, str] = field(default_factory=dict)
    outline: str = ""           # 模型输出的大纲（有 outline 的项）：之后再写时给它看，内容不重复

    @classmethod
    def load(cls, entry: Mapping[str, Any] | None) -> "PieceState | None":
        if not isinstance(entry, Mapping):
            return None
        return cls(entry.get("value") or None, str(entry.get("updated_at") or ""), str(entry.get("run_at") or ""),
                   str(entry.get("fingerprint") or ""), str(entry.get("based_on") or ""), str(entry.get("note") or ""),
                   dict(entry.get("marks") or {}), str(entry.get("outline") or ""))

    def dump(self) -> dict[str, Any]:
        out: dict[str, Any] = {"value": self.value, "updated_at": self.updated_at, "run_at": self.run_at,
                               "fingerprint": self.fingerprint, "based_on": self.based_on}
        if self.note:
            out["note"] = self.note
        if self.marks:
            out["marks"] = dict(self.marks)
        if self.outline:
            out["outline"] = self.outline
        return out


class Sources(Protocol):
    """一次解读任务的取材接口（application 实现，懒加载、缓存）：只给第一层的画像、它的历史版本、信号，
    记忆类型供的高层材料，以及第二层自己的往期结果。不给段、原文、日叙事全文。"""

    as_of: date            # 依据的画像快照日期：取材只到这一天为止
    is_user: bool

    def profile(self, keys: Sequence[str] | None = None) -> dict[str, Any]:
        """第一层当前这一版：项 → 内容（基础部分和记忆类型的节；不含信号）。keys 为空取全部。"""

    def versions(self, keys: Sequence[str], months: int) -> list[tuple[str, dict[str, Any]]]:
        """近 months 个月里每月抽一版，再加 7 天前和当前这一版：[(日期, {项: 内容})]，按时间从早到晚，同一版只出现一次。"""

    def recent(self, keys: Sequence[str], days: int) -> list[tuple[str, dict[str, Any]]]:
        """最近 days 天里每一版（有更新的日子才有）：[(日期, {项: 内容})]，从早到晚。"""

    def signs(self, kinds: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """第一层的信号（kinds 用存储的英文类别，如 choice），按日期从早到晚。"""

    def material(self, kind: str) -> list[InterpretationMaterial]:
        """记忆类型供的这一类材料（可能来自几种记忆）。"""

    def history(self, key: str, n: int) -> list[PieceState]:
        """这一项往期的结果（不含这一次），从近到远，最多 n 份；只算有内容的。"""


class InterpretationPiece(ABC):
    """一项解读。key 是存储和对外的键；stage 是模型阶段（模型配置的 [stages] 里配模型）；after 是这一轮要先等哪几项写完
    （它们这一轮的结果从 done 传进 brief）；every 是最短间隔（None = 有新东西就跑）。"""

    key: ClassVar[str]
    label: ClassVar[str]
    stage: ClassVar[str]
    after: ClassVar[tuple[str, ...]] = ()
    every: ClassVar[timedelta | None] = None
    users_only: ClassVar[bool] = True     # 第一期只给本人写

    @abstractmethod
    def brief(self, src: Sources, done: Mapping[str, str | None]) -> Brief | None:
        """取材并排版。返回 None 表示证据不足：不调模型，这一项留空。"""

    @abstractmethod
    def spec(self) -> PromptSpec:
        """这一项的提示词：方法论、写法、输出格式。"""

    def due(self, brief: Brief, last: PieceState | None, now: datetime) -> bool:
        """要不要跑：素材指纹变了，并且距上次超过最短间隔（或者某个分指纹变了）。上次没跑过就跑。"""
        if last is None or not last.run_at:
            return True
        if last.fingerprint == brief.fingerprint:
            return False
        if self.every is None or any(last.marks.get(k) != v for k, v in brief.marks.items()):
            return True
        return now - timeutil.parse(last.run_at) >= self.every

    def hold(self, last: PieceState | None, first_seen: str, as_of: str, now: datetime) -> str:
        """频控：这一次先不写的原因，空串 = 可以写。在取材之前判断，只用任务已经读到的数据（不查库、不调模型）。
        last 是最近一次写出的内容，first_seen 是用户第一次出现的时间，as_of 是这次依据的画像快照日期。默认不限制。"""
        return ""

    def finish(self, out: Mapping[str, Any], brief: Brief) -> tuple[str | None, str]:
        """模型输出（代号已还原）→ (内容, 记一笔)。默认取 text；空串表示证据不足。"""
        return (str(out.get("text") or "").strip() or None), ""


def levels(pieces: Sequence[InterpretationPiece]) -> list[list[InterpretationPiece]]:
    """按 after 排成几层：同一层的互不依赖（可以并行），后一层等前一层写完。依赖了不存在的项就当没有这个依赖。"""
    keys = {p.key for p in pieces}
    left, done, out = list(pieces), set(), []
    while left:
        ready = [p for p in left if all(a in done or a not in keys for a in p.after)]
        if not ready:
            raise ValueError(f"解读的依赖成环：{[p.key for p in left]}")
        out.append(ready)
        done |= {p.key for p in ready}
        left = [p for p in left if p.key not in done]
    return out
