"""写入校验：payload 按 kind 的公共结构，再按注册类型的 schema（JSON Schema 子集）。"""

from __future__ import annotations

import json
from typing import Any

from .. import timeutil
from ..errors import DomainError, schema_invalid, too_large
from ..models import Kind

ROLES = {"user", "participant", "assistant", "system", "tool"}
BLOCK_TYPES = {"text", "image", "audio", "video", "file", "json"}
MEDIA_TYPES = ("audio", "video", "image", "file")
MAX_MEDIA_FILES = 20
MAX_ATTRIBUTES_BYTES = 4 * 1024
MAX_CONTEXT_BYTES = 8 * 1024
MAX_ITEM_BYTES = 2 * 1024 * 1024


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode())


TEXT_FORMATS = {"plain", "markdown"}


def _blocks(blocks: Any, path: str) -> None:
    if not isinstance(blocks, list):
        raise schema_invalid("内容块必须是数组", path)
    for i, b in enumerate(blocks):
        p = f"{path}[{i}]"
        if not isinstance(b, dict) or b.get("type") not in BLOCK_TYPES:
            raise schema_invalid("内容块的 type 不对", f"{p}.type")
        btype = b["type"]
        if btype == "text":
            if not isinstance(b.get("text"), str):
                raise schema_invalid("文字块必须有 text", f"{p}.text")
            if b.get("format") is not None and b["format"] not in TEXT_FORMATS:
                raise schema_invalid("文字块的 format 取值不对", f"{p}.format")
        elif btype == "json":
            if "data" not in b:
                raise schema_invalid("结构化数据块必须有 data", f"{p}.data")
        else:
            if b.get("description") is not None and not isinstance(b["description"], str):
                raise schema_invalid("媒体块的 description 必须是字符串", f"{p}.description")
            if b.get("time_ms") is not None:
                if btype not in ("audio", "video"):
                    raise schema_invalid("time_ms 仅支持 audio 与 video 内容块", f"{p}.time_ms")
                tms = b["time_ms"]
                if not (isinstance(tms, list) and len(tms) == 2
                        and all(isinstance(x, int) and not isinstance(x, bool) for x in tms)
                        and 0 <= tms[0] <= tms[1]):
                    raise schema_invalid("time_ms 必须是 [start_ms, end_ms] 非负整数区间", f"{p}.time_ms")


def _local_time(value: Any, path: str, required: bool = False) -> None:
    """发生时间（concepts · 时间和时区）：必须带用户当地的数字偏移，`Z`、不带偏移的拒收。"""
    if value is None and not required:
        return
    if value is None or value == "":
        raise schema_invalid(f"{path.rsplit('.', 1)[-1]} 必填", path)
    if not timeutil.is_local_time(value):
        raise schema_invalid(timeutil.LOCAL_TIME_HINT, path)


def validate_payload(kind: str, payload: dict[str, Any], occurred_at: str | None) -> None:
    _local_time(occurred_at, "$.occurred_at", required=True)
    if kind == Kind.CONVERSATION:
        msgs = payload.get("messages")
        if not isinstance(msgs, list):
            raise schema_invalid("conversation 必须有 messages", "$.payload.messages")
        parts = _participants(payload.get("participants"))
        seen: set[str] = set()
        for i, m in enumerate(msgs):
            p = f"$.payload.messages[{i}]"
            if not isinstance(m, dict) or not isinstance(m.get("id"), str):
                raise schema_invalid("消息必须有 id", f"{p}.id")
            if m["id"] in seen:
                raise schema_invalid("消息 id 重复", f"{p}.id")
            seen.add(m["id"])
            if m.get("role") not in ROLES:
                raise schema_invalid("消息 role 取值不对", f"{p}.role")
            if not isinstance(m.get("at"), str) or not m["at"]:
                # 叙事按发生时间组织，消息时间不能缺（concepts §6.2“发生时间和到达顺序”）
                raise schema_invalid("消息必须有 at", f"{p}.at")
            _local_time(m["at"], f"{p}.at")
            for j, tc in enumerate(m.get("tool_calls") or []):
                if isinstance(tc, dict) and isinstance(tc.get("async_output"), dict):
                    _local_time(tc["async_output"].get("at"), f"{p}.tool_calls[{j}].async_output.at")
            _blocks(m.get("content"), f"{p}.content")
            if m.get("sender") is not None and not isinstance(m["sender"].get("id"), str):
                raise schema_invalid("sender 必须有 id", f"{p}.sender.id")
            _person_ref(m.get("sender"), f"{p}.sender.person_id")
            if parts is not None and m.get("sender") is not None and m["sender"]["id"] not in parts:
                raise schema_invalid("sender.id 必须是 participants 里的 id", f"{p}.sender.id")
    elif kind == Kind.DOCUMENT:
        _local_time(payload.get("published_at"), "$.payload.published_at")
        _blocks(payload.get("content"), "$.payload.content")
        if "attachments" in payload:
            _blocks(payload["attachments"], "$.payload.attachments")
    elif kind == Kind.MEDIA:
        if payload.get("media_type") not in MEDIA_TYPES:
            raise schema_invalid("media_type 取值不对", "$.payload.media_type")
        has_ref = "ref" in payload and payload.get("ref") is not None
        has_files = "files" in payload and payload.get("files") is not None
        if has_ref and has_files:
            raise schema_invalid("media 的 ref 与 files 二选一", "$.payload.files")
        if has_files:
            files = payload["files"]
            if not isinstance(files, list) or not files:
                raise schema_invalid("media.files 必须是非空数组", "$.payload.files")
            if len(files) > MAX_MEDIA_FILES:
                raise too_large(f"单条 media 最多包含 {MAX_MEDIA_FILES} 个文件", limit=MAX_MEDIA_FILES)
            for i, f in enumerate(files):
                if not isinstance(f, dict) or not isinstance(f.get("ref"), dict) or not (
                    isinstance(f["ref"].get("blob_id"), str) or isinstance(f["ref"].get("url"), str)
                ):
                    raise schema_invalid("media.files 每项必须有含 blob_id 或 url 的 ref", f"$.payload.files[{i}].ref")
        elif not isinstance(payload.get("ref"), dict):
            raise schema_invalid("media 必须有 ref", "$.payload.ref")
        participants = {p.get("id") for p in payload.get("participants", []) if isinstance(p, dict)}
        for i, pt in enumerate(payload.get("participants", []) or []):
            _person_ref(pt, f"$.payload.participants[{i}].person_id")
        for i, seg in enumerate((payload.get("transcript") or {}).get("segments", [])):
            _person_ref(seg.get("sender"), f"$.payload.transcript.segments[{i}].sender.person_id")
            sid = (seg.get("sender") or {}).get("id")
            if participants and sid and sid not in participants:
                raise schema_invalid("segments 的 sender.id 必须是 participants 里的 id",
                                     f"$.payload.transcript.segments[{i}].sender.id")
    elif kind == Kind.EVENT:
        _local_time(payload.get("ended_at"), "$.payload.ended_at")
        if "value" in payload and "unit" not in payload:
            raise schema_invalid("填了 value 就必须填 unit", "$.payload.unit")
        attrs = payload.get("attributes")
        if attrs is not None:
            if not isinstance(attrs, dict):
                raise schema_invalid("attributes 必须是对象", "$.payload.attributes")
            for k, v in attrs.items():
                flat = isinstance(v, (str, int, float, bool)) or (
                    isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v))
                if not flat:
                    raise schema_invalid("attributes 只能平铺，值是 string / number / boolean 或它们的数组",
                                         f"$.payload.attributes.{k}")
            if _size(attrs) > MAX_ATTRIBUTES_BYTES:
                raise too_large("attributes 超过 4 KiB")


_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}


def validate_schema(value: Any, schema: dict[str, Any], path: str = "$.payload") -> None:
    """支持 type / required / properties / items / enum / minimum / maximum，够 mock 用。"""
    t = schema.get("type")
    if t and t in _TYPES:
        ok = isinstance(value, _TYPES[t]) and not (t in ("integer", "number") and isinstance(value, bool))
        if not ok:
            raise schema_invalid(f"类型应为 {t}", path)
    if "enum" in schema and value not in schema["enum"]:
        raise schema_invalid(f"取值应为 {schema['enum']} 之一", path)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise schema_invalid(f"不能小于 {schema['minimum']}", path)
        if "maximum" in schema and value > schema["maximum"]:
            raise schema_invalid(f"不能大于 {schema['maximum']}", path)
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                raise schema_invalid(f"缺少必填字段 {k}", f"{path}.{k}")
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                validate_schema(value[k], sub, f"{path}.{k}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value):
            validate_schema(v, schema["items"], f"{path}[{i}]")


def check_sizes(item: dict[str, Any]) -> None:
    if _size(item) > MAX_ITEM_BYTES:
        raise too_large("单条 Item 超过 2 MiB，大内容请走 Blob")
    if item.get("context") is not None and _size(item["context"]) > MAX_CONTEXT_BYTES:
        raise too_large("context 超过 8 KiB")


__all__ = ["DomainError", "check_sizes", "validate_payload", "validate_schema"]


def _person_ref(sender: Any, path: str) -> None:
    """person_id：字符串是声明的身份；显式 null 表示“认不出”（concepts §8.3 说话人映射）；不带表示这次没有新判断。"""
    if isinstance(sender, dict) and "person_id" in sender and sender["person_id"] is not None \
            and not isinstance(sender["person_id"], str):
        raise schema_invalid("person_id 必须是字符串或 null", path)


def _participants(value: Any) -> set[str] | None:
    """对话的 participants（可选）：说话人标签 → 身份的表，每个文件声明一次；消息的 sender.id 引用它（concepts §8.3）。"""
    if value is None:
        return None
    if not isinstance(value, list):
        raise schema_invalid("participants 必须是数组", "$.payload.participants")
    ids: set[str] = set()
    for i, pt in enumerate(value):
        path = f"$.payload.participants[{i}]"
        if not isinstance(pt, dict) or not isinstance(pt.get("id"), str) or not pt["id"]:
            raise schema_invalid("participants 每项必须有 id", f"{path}.id")
        if pt["id"] in ids:
            raise schema_invalid("participants 的 id 重复", f"{path}.id")
        ids.add(pt["id"])
        _person_ref(pt, f"{path}.person_id")
    return ids

