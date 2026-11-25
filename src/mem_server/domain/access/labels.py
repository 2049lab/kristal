"""记忆和 Segment 的配料表（concepts §6.5、decisions/0002）。

一类数据 = 权限组 PermissionGroup（写入方, kind/subtype, 密级[, 会话]）；配料表 Label = 用到的权限组集合。
生成时算好存下（label_id 由内容确定，同一个用户同样的组合永远是同一个 ID）；读取时对这个用户的每个权限组现场判一次，
配料表里每一组都能读，才能读。读取规则只有这一份，Segment、记忆、以后的任何记忆类型共用。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Iterable

from ..models import VISIBILITY_STRICTNESS, ItemRecord, Kind, PermissionRecord, Visibility, stricter_visibility
from .reading import Decision, ReadContext, by_visibility, pick_best, qualified, setting_matches


@dataclass(frozen=True, order=True)
class PermissionGroup:
    owner_app_id: str
    kind: str
    subtype: str
    visibility: str
    session_id: str = ""  # 只有 session 密级才有：所属会话

    @property
    def key(self) -> str:
        base = f"{self.owner_app_id}|{self.kind}/{self.subtype}|{self.visibility}"
        return f"{base}|{self.session_id}" if self.session_id else base

    @property
    def category(self) -> tuple[str, str, str]:
        """“写入方 × kind/subtype”：withheld 和票据按它分组。"""
        return self.owner_app_id, self.kind, self.subtype

    @staticmethod
    def parse(key: str) -> "PermissionGroup":
        parts = key.split("|")
        kind, subtype = parts[1].split("/", 1)
        return PermissionGroup(parts[0], kind, subtype, parts[2], parts[3] if len(parts) > 3 else "")

    @staticmethod
    def of(item: ItemRecord, visibility: str | None = None) -> "PermissionGroup":
        vis = visibility or item.visibility
        session = item.external_id if vis == Visibility.SESSION and item.kind is Kind.CONVERSATION else ""
        return PermissionGroup(item.owner_app_id, item.kind, item.subtype, str(vis), session)


@dataclass(frozen=True)
class Label:
    groups: frozenset[PermissionGroup]

    @staticmethod
    def of(groups: Iterable[PermissionGroup]) -> "Label":
        return Label(frozenset(groups))

    def union(self, other: "Label") -> "Label":
        return Label(self.groups | other.groups)

    @property
    def keys(self) -> list[str]:
        return sorted(g.key for g in self.groups)

    @property
    def hash(self) -> str:
        return hashlib.sha1("\n".join(self.keys).encode()).hexdigest()

    def label_id(self, account_domain: str, user_id: str) -> str:
        h = hashlib.sha1(f"{account_domain}\n{user_id}\n{self.hash}".encode()).hexdigest()
        return f"lbl_{h[:24]}"

    @property
    def visibility(self) -> Visibility:
        """最严的密级，只用于展示和过滤，不用于判断能不能读。"""
        vis = Visibility.DOMAIN
        for g in self.groups:
            vis = stricter_visibility(vis, g.visibility)
        return vis


def strictness(visibility: str) -> int:
    return VISIBILITY_STRICTNESS[visibility]


def judge_group(group: PermissionGroup, settings: list[PermissionRecord], ctx: ReadContext,
                released: frozenset[tuple[str, str, str]] = frozenset()) -> Decision:
    """一类数据对读取方：资格 → 按类的权限设置 → 密级（concepts §5.6）。

    指定条目（item_ids）的设置不参与：放行级别的不放行记忆，deny / once 由 item_level_blocks 单独挡（§6.5）。
    released 是这次读取里已经整组批准的“写入方 × kind/subtype”（“仅一次”批准靠它放行）。
    """
    if not qualified(ctx.reader, group.owner_app_id, group.kind, group.subtype):
        return Decision.NOT_FOUND
    matched = [p for p in settings if p.item_ids is None and setting_matches(
        p, group.owner_app_id, group.kind, group.subtype, None, ctx)]
    setting = pick_best(matched)
    if setting is not None:
        if setting.level == "deny":
            return Decision.NOT_FOUND
        if setting.level == "once":
            return Decision.ALLOW if group.category in released else Decision.WITHHELD
        return Decision.ALLOW
    decision = by_visibility(group.visibility, group.owner_app_id, group.session_id or None, ctx)
    if decision is Decision.WITHHELD and group.category in released:
        return Decision.ALLOW
    return decision


def item_level_blocks(settings: list[PermissionRecord], ctx: ReadContext) -> tuple[set[str], set[str]]:
    """对读取方生效的指定条目设置：(deny 的 item_id, once 的 item_id)。用到这些原文的记忆被挡住。"""
    deny: set[str] = set()
    once: set[str] = set()
    for p in settings:
        if p.item_ids is None or p.grantee_app_id not in (ctx.reader.app_id, "*"):
            continue
        if p.level == "session" and p.session_id != ctx.session_id:
            continue
        if p.level == "deny":
            deny |= set(p.item_ids)
        elif p.level == "once":
            once |= set(p.item_ids)
    return deny, once


@dataclass
class VisibleLabels:
    """一次读取的权限结果：可读的配料表、需要确认的配料表（附需要确认的那几组），下推到每一路召回的查询里。"""

    readable: set[str] = field(default_factory=set)
    confirm: dict[str, list[PermissionGroup]] = field(default_factory=dict)
    blocked_memory_ids: set[str] = field(default_factory=set)   # 被指定条目 deny 挡住：当不存在
    confirm_memory_ids: set[str] = field(default_factory=set)   # 被指定条目 once 挡住：需要确认

    @staticmethod
    def compute(labels: dict[str, Label], settings: list[PermissionRecord], ctx: ReadContext,
                released: frozenset[tuple[str, str, str]] = frozenset()) -> "VisibleLabels":
        """同一个权限组只判一次：一个用户只有几十组，几百个配料表也很快。"""
        cache: dict[PermissionGroup, Decision] = {}
        out = VisibleLabels()
        for label_id, label in labels.items():
            withheld: list[PermissionGroup] = []
            gone = False
            for g in label.groups:
                d = cache.get(g)
                if d is None:
                    d = cache[g] = judge_group(g, settings, ctx, released)
                if d is Decision.NOT_FOUND:
                    gone = True
                    break
                if d is Decision.WITHHELD:
                    withheld.append(g)
            if gone:
                continue
            if withheld:
                out.confirm[label_id] = sorted(withheld)
            else:
                out.readable.add(label_id)
        return out
