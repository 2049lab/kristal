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
TRANSCRIPT_ROLES = {"user", "participant"}
MAX_MEDIA_FILES = 20
MAX_IMAGE_BLOB_BYTES = 20 * 1024 * 1024      # 【初值】单张图片上限 20 MiB
MAX_AUDIO_BLOB_BYTES = 200 * 1024 * 1024     # 【初值】单个音频上限 200 MiB
MAX_VIDEO_BLOB_BYTES = 200 * 1024 * 1024     # 【初值】单个视频上限 200 MiB
MAX_FILE_BLOB_BYTES = 100 * 1024 * 1024      # 【初值】单个可解析文件上限 100 MiB
MAX_ATTRIBUTES_BYTES = 4 * 1024
MAX_CONTEXT_BYTES = 8 * 1024
MAX_ITEM_BYTES = 2 * 1024 * 1024

MEDIA_MAX_BYTES_BY_TYPE: dict[str, int] = {
    "image": MAX_IMAGE_BLOB_BYTES,
    "audio": MAX_AUDIO_BLOB_BYTES,
    "video": MAX_VIDEO_BLOB_BYTES,
    "file": MAX_FILE_BLOB_BYTES,
}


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


def _valid_span_ms(tms: Any, path: str) -> None:
    if not (isinstance(tms, list) and len(tms) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in tms)
            and 0 <= tms[0] <= tms[1]):
        raise schema_invalid("time_ms 必须是 [start_ms, end_ms] 非负整数区间", path)


def _valid_file_ref(ref: Any, path: str) -> None:
    if not isinstance(ref, dict) or not (
        (isinstance(ref.get("blob_id"), str) and ref["blob_id"].strip())
        or (isinstance(ref.get("url"), str) and ref["url"].strip())
    ):
        raise schema_invalid("ref 必须包含非空的 blob_id 或 url", path)


def _validate_transcript(tr: Any, participants: set[str], path: str) -> None:
    if not isinstance(tr, dict):
        raise schema_invalid("transcript 必须是对象", path)
    has_text = "text" in tr and tr["text"] is not None
    has_segs = "segments" in tr and tr["segments"] is not None
    if not has_text and not has_segs:
        raise schema_invalid("transcript 至少需要提供 text 或 segments", path)
    if has_text and not isinstance(tr["text"], str):
        raise schema_invalid("transcript.text 必须是字符串", f"{path}.text")
    if has_segs:
        segs = tr["segments"]
        if not isinstance(segs, list) or (not segs and not (has_text and tr["text"].strip())):
            raise schema_invalid("transcript.segments 必须是非空数组", f"{path}.segments")
        for i, seg in enumerate(segs):
            sp = f"{path}.segments[{i}]"
            if not isinstance(seg, dict):
                raise schema_invalid("transcript.segments 每项必须是对象", sp)
            if "text" in seg and seg["text"] is not None and not isinstance(seg["text"], str):
                raise schema_invalid("segments.text 必须是字符串", f"{sp}.text")
            if seg.get("time_ms") is not None:
                _valid_span_ms(seg["time_ms"], f"{sp}.time_ms")
            if seg.get("role") is not None and seg["role"] not in TRANSCRIPT_ROLES:
                raise schema_invalid("转写分段 role 仅支持 user 或 participant（未知可留空）", f"{sp}.role")
            sender = seg.get("sender")
            if sender is not None:
                if not isinstance(sender, dict) or not isinstance(sender.get("id"), str) or not sender["id"].strip():
                    raise schema_invalid("sender 必须包含非空 id（未知说话人可留空整个 sender）", f"{sp}.sender.id")
                _person_ref(sender, f"{sp}.sender.person_id")
                if participants and sender["id"] not in participants:
                    raise schema_invalid("segments 的 sender.id 必须是 participants 里的 id", f"{sp}.sender.id")


def _validate_script(sc: Any, path: str) -> None:
    if not isinstance(sc, dict):
        raise schema_invalid("script 必须是对象", path)
    has_text = "text" in sc and sc["text"] is not None
    has_segs = "segments" in sc and sc["segments"] is not None
    if not has_text and not has_segs:
        raise schema_invalid("script 至少需要提供 text 或 segments", path)
    if has_text and (not isinstance(sc["text"], str) or (not sc["text"].strip() and not has_segs)):
        raise schema_invalid("script.text 必须是非空字符串", f"{path}.text")
    if has_segs:
        segs = sc["segments"]
        if not isinstance(segs, list) or (not segs and not (has_text and sc["text"].strip())):
            raise schema_invalid("script.segments 必须是非空数组", f"{path}.segments")
        for i, seg in enumerate(segs):
            sp = f"{path}.segments[{i}]"
            if not isinstance(seg, dict) or not isinstance(seg.get("text"), str) or not seg["text"].strip():
                raise schema_invalid("script.segments 每项必须包含非空 text", f"{sp}.text")
            if seg.get("time_ms") is not None:
                _valid_span_ms(seg["time_ms"], f"{sp}.time_ms")


def validate_payload(kind: str, payload: dict[str, Any], occurred_at: str | None,
                     subtype: str | None = None) -> None:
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
        if not payload.get("content"):
            raise schema_invalid("document.content 必须是非空数组", "$.payload.content")
        if "attachments" in payload:
            _blocks(payload["attachments"], "$.payload.attachments")
    elif kind == Kind.MEDIA:
        mtype = payload.get("media_type")
        if mtype not in MEDIA_TYPES:
            raise schema_invalid("media_type 取值不对", "$.payload.media_type")
        if subtype in MEDIA_TYPES and mtype != subtype:
            raise schema_invalid(f"media/{subtype} 的 payload.media_type 必须为 {subtype}", "$.payload.media_type")
        if payload.get("description") is not None and not isinstance(payload["description"], str):
            raise schema_invalid("media.description 必须是字符串", "$.payload.description")
        has_ref = "ref" in payload and payload.get("ref") is not None
        has_files = "files" in payload and payload.get("files") is not None
        if has_ref and has_files:
            raise schema_invalid("media 的 ref 与 files 二选一", "$.payload.files")
        participants = _participants(payload.get("participants")) or set()
        if has_files:
            files = payload["files"]
            if not isinstance(files, list) or not files:
                raise schema_invalid("media.files 必须是非空数组", "$.payload.files")
            if len(files) > MAX_MEDIA_FILES:
                raise too_large(f"单条 media 最多包含 {MAX_MEDIA_FILES} 个文件", limit=MAX_MEDIA_FILES)
            for i, f in enumerate(files):
                fp = f"$.payload.files[{i}]"
                if not isinstance(f, dict):
                    raise schema_invalid("media.files 每项必须是对象", fp)
                _valid_file_ref(f.get("ref"), f"{fp}.ref")
                if f.get("description") is not None and not isinstance(f["description"], str):
                    raise schema_invalid("files.description 必须是字符串", f"{fp}.description")
                if f.get("transcript") is not None:
                    if mtype != "audio":
                        raise schema_invalid("transcript 仅支持 audio 媒体", f"{fp}.transcript")
                    _validate_transcript(f["transcript"], participants, f"{fp}.transcript")
                if f.get("script") is not None:
                    if mtype != "video":
                        raise schema_invalid("script 仅支持 video 媒体", f"{fp}.script")
                    _validate_script(f["script"], f"{fp}.script")
        else:
            _valid_file_ref(payload.get("ref"), "$.payload.ref")
        if payload.get("transcript") is not None:
            if mtype != "audio":
                raise schema_invalid("transcript 仅支持 audio 媒体", "$.payload.transcript")
            _validate_transcript(payload["transcript"], participants, "$.payload.transcript")
        if payload.get("script") is not None:
            if mtype != "video":
                raise schema_invalid("script 仅支持 video 媒体", "$.payload.script")
            _validate_script(payload["script"], "$.payload.script")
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

