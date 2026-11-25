"""mock_data/story.json → 写入请求里的 Item：带身份的转写（participants 的 person_id 由业务方对齐好）。

每句话的时长按字数估（每字 250 毫秒），只是为了让时间轴合理；单测、SIT 验收脚本、flow_check 共用。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MS_PER_CHAR = 250


def _participants(codes: list[str], ids: dict[str, str], names: dict[str, str]) -> list[dict[str, Any]]:
    out = []
    for c in dict.fromkeys(codes):
        if c == "me":
            out.append({"id": f"s_{c}", "role": "user"})
        else:
            out.append({"id": f"s_{c}", "person_id": ids.get(c, c), **({"name": names[c]} if c in names else {})})
    return out


def story_item(spec: dict[str, Any], blob_id: str, ids: dict[str, str] | None = None,
               names: dict[str, str] | None = None) -> dict[str, Any]:
    """ids：故事里的人物代号 → 实际的人物代号（在别的用户下现场建了人物时）；names：业务方给的显示名。"""
    lines = spec["lines"]
    segs = [{"time_ms": [start, start + max(1500, len(text) * MS_PER_CHAR)], "sender": {"id": f"s_{who}"},
             "text": text} for who, start, text in lines]
    item = {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": spec["subtype"],
            "external_id": spec["external_id"], "occurred_at": spec["occurred_at"],
            "payload": {"media_type": "audio", "ref": {"blob_id": blob_id},
                        "participants": _participants([w for w, _, _ in lines], ids or {}, names or {}),
                        "transcript": {"segments": segs}}}
    if spec.get("thread_id"):
        item["thread_id"] = spec["thread_id"]
    return item


def load_story(path: Path, blob_id: str | None = None, ids: dict[str, str] | None = None,
               names: dict[str, str] | None = None) -> dict[str, Any]:
    """返回 {meta..., "steps": [{"note", "items": [Item]}]}；blob_id 不传用故事里写的。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    blob = blob_id or raw["blob_id"]
    return {**raw, "steps": [{"note": s["note"], "items": [story_item(i, blob, ids, names) for i in s["items"]]}
                             for s in raw["steps"]]}
