"""文档里的示例（docs/examples）和协议对得上：JSON 合法；每个 Item 示例按协议校验通过（字段、发生时间、各 kind 的 payload）。
引用的文件、自定义类型的归属这类要看服务里已有数据的检查不在这里做。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kristal.api.objects import ItemIn
from kristal.domain.capture.validation import validate_payload

DOCS = Path(__file__).resolve().parents[1] / "docs" / "examples"


@pytest.mark.parametrize("path", sorted(DOCS.rglob("*.json")), ids=lambda p: p.name)
def test_examples_are_valid_json(path):
    json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", sorted((DOCS / "items").glob("*.json")), ids=lambda p: p.name)
def test_item_examples_follow_the_protocol(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    it = ItemIn.model_validate(raw)
    validate_payload(it.kind, raw["payload"], raw.get("occurred_at"))
