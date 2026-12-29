"""业务日志：`[流程 · 环节] 在做什么 | 完整数据`（docs/internals/observability.md §2.2）。

为排查问题记完整内容：数据给原对象，这里负责
- 转成 JSON：dataclass、Pydantic 模型、枚举、时间、集合展开成普通 JSON；
- 脱敏：密钥、令牌、签名类的键写成 ***，URL 里的签名参数写成 ***，二进制只记字节数和 sha256；
- 不截断：超过单行上限拆成多行，每行带 `第 i/n 行` 和同一个 log 号，按顺序拼起来就是完整的 JSON。
"""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import json
import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time as dtime, timedelta
from pathlib import PurePath
from typing import Any

from loguru import logger

from . import trace

MASK = "***"
LINE_MAX_CHARS = 16000  # 【初值】按全中文约 48 KB，低于日志中心的单行上限；KRISTAL_LOG_LINE_MAX_CHARS
PRIVACY_MODE = "off"    # off（默认记完整数据）/ redact（用户正文脱敏，仅保留结构化元数据与长度）
ALLOWLIST_USERS: frozenset[str] = frozenset()
_SECRET_KEYS = frozenset({
    "authorization", "proxy_authorization", "cookie", "set_cookie", "x_signature", "signature", "x_admin_token",
    "admin_token", "sk", "secret", "secret_key", "secretkey", "client_secret", "access_key_secret", "accesskeysecret",
    "secret_access_key", "secretaccesskey", "password", "passwd", "api_key", "apikey", "x_api_key", "x_goog_api_key",
    "token", "access_token", "refresh_token", "id_token", "session_token", "security_token", "private_key",
    "encryption_key", "wrapped_dek", "signed_userinfo",
})
# 隐私脱敏模式下允许保留原值的纯机器标识、路由枚举与时间戳字段名（绝不包含自然语言、标题、姓名、提示词）
_SAFE_META_STR_KEYS = frozenset({
    "id", "item_id", "blob_id", "observation_id", "segment_id", "segment_key", "memory_id",
    "person_id", "from_person_id", "to_person_id", "merged_into",
    "event_id", "from_event_id", "to_event_id", "sample_id", "relation_id", "attribution_id",
    "permission_id", "ticket_id", "ticket", "read_id", "flush_id", "deletion_id", "identification_id",
    "trace_id", "merged_into_trace", "parent_span_id",
    "app_id", "owner_app_id", "grantee_app_id", "reader_app_id", "actor_app_id",
    "account_domain", "user_id", "user", "external_id", "thread_id", "session_id",
    "label_id", "unit_key", "link_key", "pair_key", "where_key", "binding_key",
    "me_key", "user_key", "chunk_id", "cluster_id", "cluster",
    "service", "method", "path", "client", "status", "code", "stage", "flow", "task", "consumer",
    "model", "entry", "provider", "protocol", "kind", "subtype", "schema_version", "kind_version", "type_version",
    "memory_type", "unit", "level", "period", "visibility", "visibility_source",
    "decision", "action", "op", "lane", "pool", "queue", "mode", "role",
    "person_type", "media_type", "media", "modality", "nature", "category", "outcome", "whose", "tie_strength",
    "mime_type", "sha256", "spec_hash", "fingerprint", "finish_reason", "order", "cursor", "next_cursor",
    "at", "created_at", "updated_at", "occurred_at", "utc_offset", "local_day", "as_of", "since_day", "until_day",
    "first_day", "last_day",
})
# 元素本身全部是机器 ID / 系统枚举的数组字段名
_SAFE_META_LIST_KEYS = frozenset({
    "item_ids", "blob_ids", "observation_ids", "segment_ids", "memory_ids", "person_ids", "event_ids",
    "sample_ids", "relation_ids", "attribution_ids", "permission_ids", "resources", "owners", "_owners",
    "supersedes", "evidence", "codes", "memory_types", "levels", "kinds", "aspects", "missing", "reused",
})
_SIGNED_PARAM = re.compile(
    r"(?i)([?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|x-oss-signature|x-oss-credential|"
    r"x-oss-security-token|signature|ossaccesskeyid|accesskeyid|security-token|sig)=)[^&#\s\"']*")
_MAX_DEPTH = 64


def configure(line_max_chars: int) -> None:
    global LINE_MAX_CHARS
    LINE_MAX_CHARS = max(1000, int(line_max_chars))


def configure_privacy(mode: str = "off", allowlist_users: Iterable[str] = ()) -> None:
    """配置日志与大模型追踪的隐私模式（off / redact）及内部调试白名单用户。"""
    global PRIVACY_MODE, ALLOWLIST_USERS
    m = (mode or "off").strip().lower()
    if m not in ("off", "redact"):
        raise ValueError(f"privacy_mode 只能是 off / redact：{mode!r}")
    PRIVACY_MODE = m
    ALLOWLIST_USERS = frozenset(str(u).strip() for u in allowlist_users if str(u).strip())


def is_user_allowlisted(user_tag: str | None = None) -> bool:
    if not ALLOWLIST_USERS:
        return False
    tag = (user_tag if user_tag is not None else trace.current().user) or ""
    if not tag:
        return False
    if tag in ALLOWLIST_USERS:
        return True
    if ":" in tag:
        _, uid = tag.split(":", 1)
        return uid in ALLOWLIST_USERS
    return False


def should_redact(user_tag: str | None = None) -> bool:
    return PRIVACY_MODE == "redact" and not is_user_allowlisted(user_tag)


def brief(text: Any) -> str:
    """动作说明里的短文本（标题、候选名等）：隐私模式下掩码为字符长度。"""
    s = "" if text is None else str(text)
    return f"[REDACTED len={len(s)}]" if s and should_redact() else s


def is_secret_key(key: Any) -> bool:
    return str(key).strip().lower().replace("-", "_") in _SECRET_KEYS


def mask_url(text: str) -> str:
    """URL 里的签名参数值换成 ***；内联大段 data:...;base64,... 摘要为媒体头与字符长度，避免撑爆日志行。"""
    if text.startswith("data:") and ";base64," in text and len(text) > 256:
        head_part, b64 = text.split(";base64,", 1)
        return f"{head_part};base64,<{len(b64)} chars>"
    return _SIGNED_PARAM.sub(lambda m: m.group(1) + MASK, text) if "=" in text and "://" in text else text


def binary(data: bytes | bytearray | memoryview) -> dict[str, Any]:
    raw = bytes(data)
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _norm_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_") if key is not None else ""


def clean(obj: Any, _depth: int = 0, *, redact: bool = False, _key: str | None = None) -> Any:
    """任意对象 → 可以 JSON 序列化、已脱敏的结构。redact=True 时仅保留机器元数据字符串，其余文本掩码为长度。"""
    if _depth > _MAX_DEPTH:
        return "[REDACTED]" if redact else repr(obj)
    if obj is None or isinstance(obj, (bool, int, float)) and not isinstance(obj, enum.Enum):
        return obj
    if isinstance(obj, enum.Enum):
        return clean(obj.value, _depth + 1, redact=redact, _key=_key)
    if isinstance(obj, str):
        s = mask_url(obj)
        if not redact or not s:
            return s
        nk = _norm_key(_key)
        if nk in _SAFE_META_STR_KEYS or nk == _norm_key(trace.FIELD):
            return s
        return f"[REDACTED len={len(obj)}]"
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return binary(obj)
    if isinstance(obj, (datetime, date, dtime)):
        return obj.isoformat()
    if isinstance(obj, timedelta):
        return obj.total_seconds()
    if isinstance(obj, PurePath):
        s = str(obj)
        return s if not redact or _norm_key(_key) in _SAFE_META_STR_KEYS else f"[REDACTED len={len(s)}]"
    if isinstance(obj, Mapping):
        return {
            str(k): (MASK if is_secret_key(k) and v not in (None, "")
                     else clean(v, _depth + 1, redact=redact, _key=str(k)))
            for k, v in obj.items()
        }
    elem_key = "id" if (redact and _norm_key(_key) in _SAFE_META_LIST_KEYS) else None
    if isinstance(obj, (set, frozenset)):
        items = [clean(x, _depth + 1, redact=redact, _key=elem_key) for x in obj]
        try:
            return sorted(items)
        except TypeError:
            return items
    if isinstance(obj, (list, tuple)):
        if redact and _norm_key(_key) == "query":
            out = []
            for x in obj:
                if isinstance(x, (list, tuple)) and len(x) == 2:
                    qk, qv = str(x[0]), x[1]
                    out.append([qk, MASK if is_secret_key(qk) and qv not in (None, "")
                                else clean(qv, _depth + 1, redact=True, _key=qk)])
                else:
                    out.append(clean(x, _depth + 1, redact=True))
            return out
        return [clean(x, _depth + 1, redact=redact, _key=elem_key) for x in obj]
    if type(obj).__name__ in ("SecretStr", "SecretBytes"):
        return MASK
    if hasattr(obj, "model_dump"):
        try:
            return clean(obj.model_dump(by_alias=True), _depth + 1, redact=redact, _key=_key)
        except Exception:  # noqa: BLE001
            return "[REDACTED]" if redact else repr(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: (MASK if is_secret_key(f.name)
                     else clean(getattr(obj, f.name, None), _depth + 1, redact=redact, _key=f.name))
            for f in dataclasses.fields(obj)
        }
    if hasattr(obj, "__dict__") and not callable(obj):
        return clean({k: v for k, v in vars(obj).items() if not k.startswith("_")}, _depth + 1,
                     redact=redact, _key=_key)
    return "[REDACTED]" if redact else repr(obj)


def telemetry_clean(obj: Any, user_tag: str | None = None, *, key: str | None = None) -> Any:
    """可观测输出（日志、Langfuse）专用清洗：自动按当前隐私模式决定是否脱敏正文。"""
    return clean(obj, redact=should_redact(user_tag), _key=key)


def dumps(obj: Any) -> str:
    return json.dumps(telemetry_clean(obj), ensure_ascii=False, separators=(",", ":"), default=repr)


def enabled(level: str = "INFO") -> bool:
    """这个级别的日志会不会写到任何地方。不会写的就不去整理数据（脱敏、序列化大对象很费 CPU）。"""
    try:
        return logger.level(level).no >= logger._core.min_level  # loguru 没有公开接口，读不到时当作要写
    except (AttributeError, ValueError):
        return True


def emit(head: str, action: str, data: dict[str, Any] | None, *, level: str = "INFO", exc: bool = False,
         depth: int = 1) -> None:
    """写一条（或拆成多行的一组）日志。depth 让日志里的文件和行号指向调用方。"""
    if not enabled(level):
        return
    body = dumps(data) if data else ""
    if len(body) <= LINE_MAX_CHARS:
        logger.opt(depth=depth, exception=exc).log(level, "{} {} | {}", head, action, body or "{}")
        return
    parts = [body[i:i + LINE_MAX_CHARS] for i in range(0, len(body), LINE_MAX_CHARS)]
    lid = uuid.uuid4().hex[:6]
    for i, part in enumerate(parts, 1):
        logger.opt(depth=depth, exception=exc and i == len(parts)).log(
            level, "{} {}（数据较长分 {} 行，第 {}/{} 行 log={}）| {}", head, action, len(parts), i, len(parts), lid, part)


def head(stage: str = "", flow: str | None = None) -> str:
    f = (flow if flow is not None else trace.current().flow) or "-"
    return f"[{f} · {stage}]" if stage else f"[{f}]"


def step(stage: str, action: str, /, *, _level: str = "INFO", _exc: bool = False, _flow: str | None = None,
         **data: Any) -> None:
    """业务日志：环节（如“6 理解”）、在做什么（一句白话，写清楚结论）、完整数据。流程名取上下文里绑定的，_flow 可以覆盖。
    _exc=True 时附上当前异常栈（在 except 里调用）。"""
    emit(head(stage, _flow), action, data, level=_level, exc=_exc, depth=2)
