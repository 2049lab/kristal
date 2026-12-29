"""大模型调用日志：langfuse 3.x 的薄封装（docs/internals/observability.md §3）。

- 没配凭证 → 不建客户端，observe 返回空操作，不上报、零开销；初始化、上报任何一步失败都只记 warning，不影响业务；
- 每次模型调用一条 observation，直接挂到由 trace_id 算出的 trace ID 上（不用 OTel 的“当前 span”）：
  不依赖线程上下文，线程池、消费线程里不会串到别的请求；一次请求和它引发的后台任务的调用都在同一个 trace 下；
- 按功能成组：一次请求、一个任务里的调用挂在同一个 span 下（Group，名字是“接口名（方法 路径）”或“T4 生成记忆 · day:…”），
  trace 里一眼看出是哪一步调了哪些模型；这一组第一次调模型时才建 span，没调模型的请求、任务不留空组；
- 输入输出在这里过一遍 logs.clean：签名、密钥不上报；
- 可选依赖（pip install "kristal[langfuse]"）：没装时只记一条 warning，不上报；
- 每个 trace 打上服务名标签（SERVICE），元数据里也带上：几个服务共用一个 langfuse 项目时按它筛。
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from loguru import logger

from . import trace
from .logs import telemetry_clean

SERVICE = "kristal"
_HEX32 = re.compile(r"[0-9a-f]{32}")
_lock = threading.Lock()
_client: Any = None
_warned = False


def environment_name(value: str) -> str:
    """langfuse 的 environment 只能是小写字母、数字、- 和 _，不能以 langfuse 开头。"""
    v = re.sub(r"[^a-z0-9_-]", "-", (value or "local").strip().lower())[:40] or "local"
    return f"env-{v}" if v.startswith("langfuse") else v


def configure(*, public_key: str, secret_key: str, host: str, environment: str, release: str = "",
              client: Any = None) -> bool:
    """启动时调用一次。client 只给单测注入假客户端用。返回是否启用。"""
    global _client
    with _lock:
        if client is not None:
            _client = client
            return True
        if not (public_key and secret_key):
            _client = None
            logger.info("langfuse 未配置（缺 public_key / secret_key），大模型调用不上报")
            return False
        try:
            from langfuse import Langfuse
        except ImportError:
            _client = None
            logger.warning("配置了 langfuse 凭证，但没装 langfuse：pip install \"kristal[langfuse]\"；大模型调用不上报")
            return False
        try:
            _client = Langfuse(public_key=public_key, secret_key=secret_key, host=host or None,
                               environment=environment_name(environment), release=release or None)
            logger.info("langfuse 已启用 host={} environment={} release={}", host or "默认", environment_name(environment),
                        release or "-")
        except Exception as e:  # noqa: BLE001  可观测失败绝不拖垮服务
            _client = None
            logger.warning("langfuse 初始化失败，大模型调用不上报 error={}: {}", type(e).__name__, e)
    return _client is not None


def enabled() -> bool:
    return _client is not None


def trace_id_of(trace_id_value: str) -> str:
    """langfuse 的 trace ID 要 32 位小写十六进制：服务生成的 trace_id 本来就是，调用方传来的别的写法按它固定地算一个。"""
    if _HEX32.fullmatch(trace_id_value):
        return trace_id_value
    from langfuse import Langfuse
    return Langfuse.create_trace_id(seed=trace_id_value)


def _trace_attrs(obs: Any, ctx: "trace.TraceContext") -> None:
    obs.update_trace(user_id=ctx.user or None, tags=[SERVICE], metadata={"service": SERVICE, "trace_id": ctx.trace_id})


def _warn(e: BaseException) -> None:
    global _warned
    if not _warned:
        _warned = True
        logger.warning("langfuse 上报失败（之后同类错误不再提示）error={}: {}", type(e).__name__, e)


class Group:
    """一次请求 / 一个任务里的模型调用归到一个 span 下。入口建好绑进上下文（trace.bind(group=...)），结束时 end()；
    第一次调模型时才真正建 span。同一个任务里并行的调用（线程池经 trace.carry 共用这一组）加锁建一次。"""

    def __init__(self, name: str, metadata: dict[str, Any] | None = None):
        self.name, self.metadata = name, metadata or {}
        self._span: Any = None
        self._lock = threading.Lock()

    def parent_id(self, c: Any, ctx: "trace.TraceContext") -> str | None:
        with self._lock:
            if self._span is None:
                self._span = c.start_observation(
                    trace_context={"trace_id": trace_id_of(ctx.trace_id)} if ctx.trace_id else None, name=self.name,
                    as_type="span", metadata=telemetry_clean({"service": SERVICE, "trace_id": ctx.trace_id,
                                                              "flow": ctx.flow, **self.metadata}, ctx.user))
                _trace_attrs(self._span, ctx)  # trace 的用户、标签取根节点上的：组是根，要在组上设
            return getattr(self._span, "id", None)

    def end(self) -> None:
        span, self._span = self._span, None
        if span is None:
            return
        try:
            span.end()
        except Exception as e:  # noqa: BLE001
            _warn(e)


class Observation:
    """一条 observation 的句柄；没启用时所有方法都是空操作。"""

    def __init__(self, obs: Any = None, user_tag: str = ""):
        self._obs = obs
        self._user_tag = user_tag

    def update(self, *, output: Any = None, usage: dict[str, Any] | None = None, level: str | None = None,
               status: str | None = None, metadata: dict[str, Any] | None = None) -> None:
        if self._obs is None:
            return
        kw: dict[str, Any] = {}
        if output is not None:
            kw["output"] = telemetry_clean(output, self._user_tag)
        if usage:
            kw["usage_details"] = {k: v for k, v in usage.items() if isinstance(v, int) and not isinstance(v, bool)}
        if level:
            kw["level"] = level
        if status:
            kw["status_message"] = status
        if metadata:
            kw["metadata"] = telemetry_clean(metadata, self._user_tag)
        try:
            if kw:
                self._obs.update(**kw)
        except Exception as e:  # noqa: BLE001
            _warn(e)

    def _end(self) -> None:
        if self._obs is None:
            return
        try:
            self._obs.end()
        except Exception as e:  # noqa: BLE001
            _warn(e)


@contextmanager
def observe(name: str, *, as_type: str = "generation", model: str | None = None, input: Any = None,
            model_parameters: dict[str, Any] | None = None, metadata: dict[str, Any] | None = None
            ) -> Iterator[Observation]:
    """一次模型调用。异常照常抛出，抛出前把这条标成 ERROR。"""
    c = _client
    if c is None:
        yield Observation()
        return
    ctx = trace.current()
    meta = {"service": SERVICE, "trace_id": ctx.trace_id, "flow": ctx.flow, "user": ctx.user, "task": ctx.task,
            **(metadata or {})}
    try:
        parent = ctx.group.parent_id(c, ctx) if isinstance(ctx.group, Group) else None
        tc = {"trace_id": trace_id_of(ctx.trace_id), **({"parent_span_id": parent} if parent else {})} \
            if ctx.trace_id else None
        obs = c.start_observation(
            trace_context=tc, name=name,
            as_type=as_type, model=model, input=telemetry_clean(input, ctx.user),
            model_parameters={k: v for k, v in (model_parameters or {}).items() if v is not None} or None,
            metadata=telemetry_clean(meta, ctx.user))
        _trace_attrs(obs, ctx)
    except Exception as e:  # noqa: BLE001
        _warn(e)
        yield Observation()
        return
    handle = Observation(obs, ctx.user)
    try:
        yield handle
    except BaseException as e:
        handle.update(level="ERROR", status=f"{type(e).__name__}: {e}")
        raise
    finally:
        handle._end()


def shutdown() -> None:
    """进程退出前冲出缓冲。"""
    c = _client
    if c is None:
        return
    try:
        c.flush()
    except Exception as e:  # noqa: BLE001
        _warn(e)
