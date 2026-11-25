"""读取判定（docs/concepts.md §5.6）：一条数据对一个读取方是 返回 / 需要确认 / 不存在。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable

from ..models import (LEVEL_STRICTNESS, VISIBILITY_STRICTNESS, App, ItemRecord, Kind, PermissionRecord, Visibility,
                      stricter_visibility)
from ..scopes import any_scope_matches, scope_matches, scope_specificity


class Decision(str, Enum):
    ALLOW = "allow"
    WITHHELD = "withheld"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class ReadContext:
    reader: App
    session_id: str | None = None
    # 本次读取中已经通过票据放行的 item_id（“仅一次”批准不生成权限设置，靠这里放行）
    released_item_ids: frozenset[str] = frozenset()


def qualified(reader: App, owner_app_id: str, kind: str, subtype: str) -> bool:
    """资格：自己写的，或在 read_scopes 里。"""
    return reader.app_id == owner_app_id or any_scope_matches(reader.read_scopes, kind, subtype)


def setting_matches(p: PermissionRecord, owner_app_id: str, kind: str, subtype: str, item_id: str | None,
                    ctx: ReadContext) -> bool:
    """这条设置管不管这份数据。item_id 为 None 表示判断的是一类数据（配料表里的一组），指定条目的设置不参与。"""
    if p.owner_app_id != owner_app_id:
        return False
    if p.grantee_app_id not in (ctx.reader.app_id, "*"):
        return False
    if p.level == "session" and p.session_id != ctx.session_id:
        return False  # 会话不对的 session 设置当不存在
    if p.item_ids is not None:
        return item_id is not None and item_id in p.item_ids
    return bool(p.scope) and scope_matches(p.scope, kind, subtype)


def _setting_matches(p: PermissionRecord, item: ItemRecord, ctx: ReadContext) -> bool:
    return setting_matches(p, item.owner_app_id, item.kind, item.subtype, item.item_id, ctx)


def _rank(p: PermissionRecord) -> tuple[int, int, int]:
    """排序键，越大越优先：具体程度 → 同级里 deny / 当前会话 / 指定读取方 / domain → 更严。"""
    specificity = 1000 if p.item_ids is not None else scope_specificity(p.scope or "*/*")
    if p.level == "deny":
        tier = 3
    elif p.level == "session":
        tier = 2
    elif p.grantee_app_id != "*":
        tier = 1
    else:
        tier = 0
    return specificity, tier, -LEVEL_STRICTNESS[p.level]


def pick_setting(item: ItemRecord, settings: Iterable[PermissionRecord], ctx: ReadContext) -> PermissionRecord | None:
    matched = [p for p in settings if _setting_matches(p, item, ctx)]
    return max(matched, key=_rank) if matched else None


def pick_best(matched: list[PermissionRecord]) -> PermissionRecord | None:
    return max(matched, key=_rank) if matched else None


def by_visibility(visibility: str, owner_app_id: str, session_of: str | None, ctx: ReadContext) -> Decision:
    """只按密级判断（没有权限设置时）。session_of 是 session 密级所属的会话（对话的 external_id）。"""
    is_owner = ctx.reader.app_id == owner_app_id
    if visibility == Visibility.ONCE:
        return Decision.WITHHELD
    if visibility == Visibility.SESSION:
        in_session = session_of is not None and ctx.session_id == session_of
        return Decision.ALLOW if is_owner and in_session else Decision.WITHHELD
    if visibility == Visibility.APP:
        return Decision.ALLOW if is_owner else Decision.WITHHELD
    return Decision.ALLOW


def _by_visibility(visibility: str, item: ItemRecord, ctx: ReadContext) -> Decision:
    return by_visibility(visibility, item.owner_app_id,
                         item.external_id if item.kind is Kind.CONVERSATION else None, ctx)


def judge_item(item: ItemRecord, settings: list[PermissionRecord], ctx: ReadContext,
               visibility: str | None = None) -> tuple[Decision, PermissionRecord | None]:
    """判断整条 Item（或按给定密级判断一条消息）。"""
    if not qualified(ctx.reader, item.owner_app_id, item.kind, item.subtype):
        return Decision.NOT_FOUND, None
    setting = pick_setting(item, settings, ctx)
    if setting is not None:
        if setting.level == "deny":
            return Decision.NOT_FOUND, setting
        if setting.level == "once":
            if item.item_id in ctx.released_item_ids:
                return Decision.ALLOW, setting
            return Decision.WITHHELD, setting
        return Decision.ALLOW, setting
    decision = _by_visibility(visibility or item.visibility, item, ctx)
    if decision is Decision.WITHHELD and item.item_id in ctx.released_item_ids:
        return Decision.ALLOW, None
    return decision, None


@dataclass
class ItemView:
    decision: Decision
    payload: dict[str, Any] | None  # 部分消息被挡住时是打了占位的 payload
    withheld_visibility: str | None  # 被挡住部分里最严的密级，用于 by_visibility
    setting: PermissionRecord | None


def view_item(item: ItemRecord, settings: list[PermissionRecord], ctx: ReadContext,
              ticket_for: Any = None) -> ItemView:
    """读一条 Item：对话按消息判断。ticket_for(item) 返回占位里要写的票据 ID。"""
    decision, setting = judge_item(item, settings, ctx)
    if decision is Decision.NOT_FOUND:
        return ItemView(decision, None, None, setting)
    if decision is Decision.WITHHELD:
        return ItemView(decision, None, item.visibility, setting)
    if item.kind is not Kind.CONVERSATION or setting is not None:
        # 有权限设置放行时，整段会话的消息都可读（concepts §5.5）
        return ItemView(Decision.ALLOW, item.payload, None, setting)
    messages = item.payload.get("messages", [])
    shown: list[dict[str, Any]] = []
    strictest: str | None = None
    for msg in messages:
        mv = stricter_visibility(msg.get("visibility", item.visibility), item.visibility)
        if VISIBILITY_STRICTNESS[mv] >= VISIBILITY_STRICTNESS[item.visibility]:
            shown.append(msg)
            continue
        md, _ = judge_item(item, settings, ctx, visibility=mv)
        if md is Decision.ALLOW:
            shown.append(msg)
        else:
            placeholder = {"id": msg.get("id"), "role": msg.get("role"), "content": [], "withheld": True}
            if msg.get("at"):
                placeholder["at"] = msg["at"]
            placeholder["ticket"] = ticket_for(item) if ticket_for else None
            shown.append(placeholder)
            strictest = mv if strictest is None else stricter_visibility(strictest, mv)
    payload = dict(item.payload, messages=shown)
    if strictest is None:
        return ItemView(Decision.ALLOW, payload, None, None)
    return ItemView(Decision.WITHHELD, payload, strictest, None)
