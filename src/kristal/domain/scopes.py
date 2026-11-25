"""`kind/subtype` 范围匹配，用于 read_scopes、权限设置、筛选条件。"""

from __future__ import annotations


def subtype_matches(pattern: str, subtype: str) -> bool:
    """`health.*` 匹配 `health.heart_rate`；`*` 匹配全部；否则精确匹配。"""
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return subtype.startswith(pattern[:-1])
    return pattern == subtype


def scope_matches(pattern: str, kind: str, subtype: str) -> bool:
    """`event/health.*` 形式；kind 部分支持 `*`。"""
    if "/" not in pattern:
        return False
    p_kind, p_sub = pattern.split("/", 1)
    return (p_kind in ("*", kind)) and subtype_matches(p_sub, subtype)


def any_scope_matches(patterns: list[str], kind: str, subtype: str) -> bool:
    return any(scope_matches(p, kind, subtype) for p in patterns)


def scope_specificity(pattern: str) -> int:
    """越具体分越高：完整 subtype > 长前缀 > 短前缀 > `*`。"""
    _, sub = pattern.split("/", 1) if "/" in pattern else ("*", pattern)
    if sub == "*":
        return 0
    if sub.endswith(".*"):
        return 10 + sub.count(".")
    return 100


def scope_within(pattern: str, query: str) -> bool:
    """设置的 scope 是否落在查询范围内，如 `event/health.heart_rate`、`event/health.*` 都在 `event/health.*` 内。"""
    if "/" not in pattern or "/" not in query:
        return False
    k, s = pattern.split("/", 1)
    qk, qs = query.split("/", 1)
    if qk != "*" and qk != k:
        return False
    if qs == "*":
        return True
    base = s.removesuffix(".*")
    if qs.endswith(".*"):
        qbase = qs[:-2]
        return base == qbase or base.startswith(qbase + ".")
    return s == qs


def scopes_overlap(a: str, b: str) -> bool:
    """两个 `kind/subtype` 范围是否有交集：kind 相容，且一个 subtype 是另一个的前缀。"""
    if "/" not in a or "/" not in b:
        return False
    ak, asub = a.split("/", 1)
    bk, bsub = b.split("/", 1)
    if "*" not in (ak, bk) and ak != bk:
        return False
    if "*" in (asub, bsub):
        return True
    ab, bb = asub.removesuffix(".*"), bsub.removesuffix(".*")
    if asub.endswith(".*") and (bb == ab or bb.startswith(ab + ".")):
        return True
    if bsub.endswith(".*") and (ab == bb or ab.startswith(bb + ".")):
        return True
    return ab == bb


def valid_name(name: str) -> bool:
    """subtype / origin 的合法写法：小写字母、数字、下划线、连字符，点号分层。连字符是为了自定义类型里的 app_id（如 x.macos-assistant.note）。"""
    if not name or name.startswith(".") or name.endswith(".") or ".." in name:
        return False
    return all(c.islower() or c.isdigit() or c in "._-" for c in name)


def custom_prefix_owner(name: str) -> str | None:
    """`x.<app_id>.<名字>` 返回 app_id，否则 None。"""
    if not name.startswith("x."):
        return None
    parts = name.split(".")
    return parts[1] if len(parts) >= 3 else ""
