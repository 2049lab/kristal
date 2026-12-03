"""链路 ID `trace_id` 和这次处理的上下文（docs/internals/observability.md §1）。

放在上下文变量里：中间件在请求入口、分发器在执行任务前绑定，之后同一个请求 / 任务里的每条日志、每次模型调用都自动带上，
业务代码不用一层层传。标准库线程池不带上下文变量，提交时用 carry 包一层（只带这里的上下文，可以多个线程同时用）。
"""

from __future__ import annotations

import contextvars
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")

DEFAULT_HEADER = "X-Trace-Id"
DEFAULT_FIELD = "trace_id"
HEADER = DEFAULT_HEADER   # 请求头、响应头（可由 Settings 覆盖）
FIELD = DEFAULT_FIELD     # 响应体里的字段（可由 Settings 覆盖）
_ADOPTABLE = re.compile(r"[A-Za-z0-9_.:\-]{1,128}")


def configure(header: str = DEFAULT_HEADER, field: str = DEFAULT_FIELD) -> None:
    global HEADER, FIELD
    HEADER = header or DEFAULT_HEADER
    FIELD = field or DEFAULT_FIELD


@dataclass(frozen=True)
class TraceContext:
    trace_id: str = ""                  # trace_id；不属于任何请求、任务时为空
    flow: str = ""                      # 业务流程：接口是“接口名（方法 路径）”，任务是任务的中文名
    user: str = ""                      # 账号域:用户
    task: dict[str, Any] | None = None  # 正在执行的任务便签（大模型调用日志的元数据）
    group: Any = None                   # 这次请求 / 这个任务的模型调用在 langfuse 里归到哪一组（telemetry.langfuse.Group）


_CTX: contextvars.ContextVar[TraceContext] = contextvars.ContextVar("kristal_trace", default=TraceContext())


def new_id() -> str:
    """32 位小写十六进制：同时是合法的 langfuse trace ID，两边可以直接互查。"""
    return uuid.uuid4().hex


def adopt(value: str | None) -> str:
    """调用方传来的 ID 合规就沿用，否则生成一个（防止换行、超长的值写进日志）。"""
    value = (value or "").strip()
    return value if _ADOPTABLE.fullmatch(value) else new_id()


def current() -> TraceContext:
    return _CTX.get()


def trace_id() -> str:
    return _CTX.get().trace_id


@contextmanager
def bind(**changes: Any) -> Iterator[TraceContext]:
    """在这个范围内改上下文（trace_id、flow、user、task），退出时恢复。"""
    token = _CTX.set(replace(_CTX.get(), **changes))
    try:
        yield _CTX.get()
    finally:
        _CTX.reset(token)


def annotate(**changes: Any) -> None:
    """在当前上下文里补充字段、不恢复：认证之后补上用户（请求结束整个上下文就丢了，不会串到别的请求）。"""
    _CTX.set(replace(_CTX.get(), **changes))


def carry(fn: Callable[..., T]) -> Callable[..., T]:
    """把提交时的上下文带进线程池：返回的函数在哪个线程里执行，日志都带着提交方的 trace_id。"""
    captured = _CTX.get()

    def run(*args: Any, **kwargs: Any) -> T:
        token = _CTX.set(captured)
        try:
            return fn(*args, **kwargs)
        finally:
            _CTX.reset(token)

    return run
