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
from collections.abc import Mapping
from datetime import date, datetime, time as dtime, timedelta
from pathlib import PurePath
from typing import Any

from loguru import logger

from . import trace

MASK = "***"
LINE_MAX_CHARS = 16000  # 【初值】按全中文约 48 KB，低于日志中心的单行上限；KRISTAL_LOG_LINE_MAX_CHARS
_SECRET_KEYS = frozenset({
    "authorization", "proxy_authorization", "cookie", "set_cookie", "x_signature", "signature", "x_admin_token",
    "admin_token", "sk", "secret", "secret_key", "secretkey", "client_secret", "access_key_secret", "accesskeysecret",
    "secret_access_key", "secretaccesskey", "password", "passwd", "api_key", "apikey", "x_api_key", "x_goog_api_key",
    "token", "access_token", "refresh_token", "id_token", "session_token", "security_token", "private_key",
})
_SIGNED_PARAM = re.compile(
    r"(?i)([?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|x-oss-signature|x-oss-credential|"
    r"x-oss-security-token|signature|ossaccesskeyid|accesskeyid|security-token|sig)=)[^&#\s\"']*")
_MAX_DEPTH = 64


def configure(line_max_chars: int) -> None:
    global LINE_MAX_CHARS
    LINE_MAX_CHARS = max(1000, int(line_max_chars))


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


def clean(obj: Any, _depth: int = 0) -> Any:
    """任意对象 → 可以 JSON 序列化、已脱敏的结构。不丢字段、不截断。"""
    if _depth > _MAX_DEPTH:
        return repr(obj)
    if obj is None or isinstance(obj, (bool, int, float)) and not isinstance(obj, enum.Enum):
        return obj
    if isinstance(obj, enum.Enum):
        return clean(obj.value, _depth + 1)
    if isinstance(obj, str):
        return mask_url(obj)
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return binary(obj)
    if isinstance(obj, (datetime, date, dtime)):
        return obj.isoformat()
    if isinstance(obj, timedelta):
        return obj.total_seconds()
    if isinstance(obj, PurePath):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): (MASK if is_secret_key(k) and v not in (None, "") else clean(v, _depth + 1))
                for k, v in obj.items()}
    if isinstance(obj, (set, frozenset)):
        items = [clean(x, _depth + 1) for x in obj]
        try:
            return sorted(items)
        except TypeError:
            return items
    if isinstance(obj, (list, tuple)):
        return [clean(x, _depth + 1) for x in obj]
    if type(obj).__name__ in ("SecretStr", "SecretBytes"):
        return MASK
    if hasattr(obj, "model_dump"):
        try:
            return clean(obj.model_dump(by_alias=True), _depth + 1)  # 按协议里的字段名（from 而不是 from_）
        except Exception:  # noqa: BLE001
            return repr(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: (MASK if is_secret_key(f.name) else clean(getattr(obj, f.name, None), _depth + 1))
                for f in dataclasses.fields(obj)}
    if hasattr(obj, "__dict__") and not callable(obj):
        return clean({k: v for k, v in vars(obj).items() if not k.startswith("_")}, _depth + 1)
    return repr(obj)


def dumps(obj: Any) -> str:
    return json.dumps(clean(obj), ensure_ascii=False, separators=(",", ":"), default=repr)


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
