"""权限设置的写入规则（concepts §5.5）：唯一性、新设置替换旧设置、谁能设置。"""

from __future__ import annotations

from dataclasses import dataclass

from ..errors import forbidden, invalid_request, out_of_read_scopes, too_large
from ..models import App, PermissionRecord
from ..scopes import scope_matches, scopes_overlap, valid_name

MAX_ITEM_IDS = 1000


@dataclass
class SettingChange:
    """写一条设置的结果：要删除的旧设置，要新增或修改的那条。"""

    delete_ids: list[str]
    upsert: PermissionRecord
    existing_id: str | None  # 命中唯一键时被修改的那条


def check_can_set(caller: App, owner_app_id: str) -> None:
    if owner_app_id != caller.app_id and not caller.first_party:
        raise forbidden("第三方 app 不能修改别的 app 写入的数据的权限设置")


def validate_target(scope: str | None, item_ids: list[str] | None) -> None:
    if bool(scope) == bool(item_ids):
        raise invalid_request("target 的 scope 和 item_ids 二选一")
    if item_ids is not None and len(item_ids) > MAX_ITEM_IDS:
        raise too_large(f"item_ids 最多 {MAX_ITEM_IDS} 条", limit=MAX_ITEM_IDS)
    if scope:
        if "/" not in scope:
            raise invalid_request("scope 要写成 kind/subtype")
        sub = scope.split("/", 1)[1]
        if sub not in ("*",) and not valid_name(sub.removesuffix(".*") or "x"):
            raise invalid_request("scope 的 subtype 写法不对")


def check_grantee_scope(grantee: App | None, grantee_app_id: str, scope: str | None,
                        item_kinds: list[tuple[str, str]], owner_app_id: str) -> None:
    """grantee 的 read_scopes 和这类数据没有交集时拒绝；有交集即可，读取时 read_scopes 仍是上限。grantee 为 * 时不校验。"""
    if grantee_app_id == "*" or grantee is None or grantee.app_id == owner_app_id:
        return
    if scope:
        if not any(scopes_overlap(p, scope) for p in grantee.read_scopes):
            raise out_of_read_scopes(f"{grantee.app_id} 的 read_scopes 不包含 {scope}")
        return
    for kind, subtype in item_kinds:
        if not any(scope_matches(p, kind, subtype) for p in grantee.read_scopes):
            raise out_of_read_scopes(f"{grantee.app_id} 的 read_scopes 不包含 {kind}/{subtype}")


def plan_setting(existing: list[PermissionRecord], new: PermissionRecord) -> SettingChange:
    """按“新设置怎么替换旧设置”的表计算增删，保证用户最新的选择生效。"""
    same_obj = [p for p in existing if p.owner_app_id == new.owner_app_id and p.same_target(new.scope, new.item_ids)]
    reader_rows = [p for p in same_obj if p.grantee_app_id == new.grantee_app_id]
    delete: list[str] = []
    hit: PermissionRecord | None = None
    if new.level == "session":
        hit = next((p for p in reader_rows if p.level == "session" and p.session_id == new.session_id), None)
    elif new.level == "domain":
        hit = next((p for p in same_obj if p.grantee_app_id == "*"), None)
    else:
        hit = next((p for p in reader_rows if p.level != "session"), None)
        delete += [p.permission_id for p in reader_rows if p.level == "session"]
    if new.item_ids is not None:
        # 同一条数据对同一读取方只保留最新的一条：从其他“指定数据”设置里移除这些数据
        for p in existing:
            if (p.item_ids is not None and p.owner_app_id == new.owner_app_id and p.grantee_app_id == new.grantee_app_id
                    and p is not hit and p.permission_id not in delete and set(p.item_ids) & set(new.item_ids)):
                remaining = [i for i in p.item_ids if i not in set(new.item_ids)]
                if remaining:
                    p.item_ids = remaining
                else:
                    delete.append(p.permission_id)
    if hit is not None:
        new.permission_id = hit.permission_id
    return SettingChange(delete_ids=delete, upsert=new, existing_id=hit.permission_id if hit else None)


def clear_reader_rows_for_domain(existing: list[PermissionRecord], owner_app_id: str, reader_app_id: str,
                                 scope: str | None, item_ids: list[str] | None) -> list[str]:
    """弹窗批准“账号域”时，删除读取方自己在同一对象上的全部设置（含 session）。"""
    return [p.permission_id for p in existing
            if p.owner_app_id == owner_app_id and p.grantee_app_id == reader_app_id and p.same_target(scope, item_ids)]
