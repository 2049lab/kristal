"""确定性的 mock 生成模型：用 PromptSpec 自带的 mock 产出结果，再走同一个 parse，单测和本地联调不依赖外部服务。"""

from __future__ import annotations

import threading
from typing import Any

from mem_server.domain.ports import Generator, PromptSpec
from mem_server.infrastructure.telemetry.logs import step


class MockGenerator(Generator):
    def __init__(self) -> None:
        self.calls: list[str] = []  # 调过哪些任务，测试用来断言“同一天只写一次”这类行为
        self.overrides: dict[str, dict[str, Any]] = {}  # 任务名 → 固定的模型输出（仍走 parse），测试里模拟模型的某种判断
        self._lock = threading.Lock()

    def run(self, spec: PromptSpec, payload: dict[str, Any], *, trace: str = "-") -> dict[str, Any]:
        with self._lock:
            self.calls.append(spec.name)
        raw = self.overrides.get(spec.name)
        out = spec.parse(raw if raw is not None else spec.mock(payload), payload)
        step("大模型调用", f"{spec.name} 用 mock 生成（阶段 {spec.stage}，不调外部模型）", task=spec.name, stage=spec.stage,
             payload=payload, result=out, override=raw is not None)
        return out
