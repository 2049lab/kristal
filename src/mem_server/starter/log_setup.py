"""日志落盘和进日志中心（docs/internals/observability.md §2.1）：loguru 写 logs/mem-server.log，按大小轮转；
容器里经 redinfra 的 stdout sink 进公司日志中心（xray）。每条日志带链路 ID `xrayTraceId`。

和公司 redinfra 共存：redinfra 第一次 import 时会 logger.remove() 掉进程里全部 sink，换上它自己的 stdout sink
（容器里平台从 stdout 采集进日志中心），并把全局 patcher 换成它的 inject_context（只认 thrift 上下文，本服务的 xrayTraceId 恒为空）。所以：
- 全局 patcher 用 _patch：先跑 redinfra 的 inject_context（cat、userId 等键），再用上下文变量里的链路 ID 覆盖 xrayTraceId；
- setup_logging 发现 redinfra 已初始化时不再 remove，只补文件 sink 和 patcher，免得把它的 stdout sink 删掉；
- Redis 建池（触发 redinfra import）后调用 restore_after_redinfra 把文件 sink 和 patcher 补回来；
- 容器里（XHS_K8S）启动时就初始化 redinfra 的日志：Redis 客户端是懒加载的，第一次用 Redis 往往在某个请求中间
  （strict 模式下认证时占 nonce），不提前初始化的话，那之前的日志（启动日志、这个请求的“收到请求”）都只进了 stderr，
  日志中心只采 stdout 的 JSON，就丢了（SIT 实测：部署后第一个请求在 xray 里只有出参、没有入参）。
patcher 在写日志的线程里执行，enqueue 的 sink 也能拿到这个线程的上下文变量。

redinfra 还会把标准库 root logger 设成 level=0、handler 换成不吞异常的 InterceptHandler。Events SDK 里有
`logging.debug(type(x), x)` 这种参数写错的调用，平时 DEBUG 不输出没事，redinfra 初始化后格式化异常会一路冒到
SDK 的发送链路，producer 启动失败（SIT 实测：先连 Redis 再用 MQ 必现）。harden_stdlib_logging 兜住这两点。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from loguru import logger

from mem_server.infrastructure.telemetry import langfuse, logs, trace

from .config import Settings
from .secrets import secret

FORMAT = ("{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<7} | xrayTraceId={extra[xrayTraceId]} | "
          "{name}:{function}:{line} - {message}")
_REDINFRA_KEYS = ("xrayTraceId", "catRootId", "catParentId", "catMsgId", "userId")

_restored = False


def _patch(record: dict) -> None:
    """绝不抛：日志本身出错不能影响业务。"""
    mod = sys.modules.get("redinfra.log.context_injector")
    try:
        if mod is not None:
            mod.inject_context(record)
    except Exception:  # noqa: BLE001
        pass
    extra = record["extra"]
    for k in _REDINFRA_KEYS:
        extra.setdefault(k, "")
    ctx = trace.current()
    if ctx.trace_id:
        extra["xrayTraceId"] = ctx.trace_id
    if ctx.user and not extra.get("userId"):
        extra["userId"] = ctx.user


def _add_file_sink(log_dir: Path, level: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger.add(log_dir / "mem-server.log", level=level, format=FORMAT, rotation="10 MB", retention="14 days",
               enqueue=True, encoding="utf-8")


def _redinfra_initialized() -> bool:
    mod = sys.modules.get("redinfra.log.logger")
    return bool(getattr(mod, "_initialized", False))


class _SafeFormat(logging.Filter):
    """消息格式化失败时降级成 repr，不让第三方库写错的日志调用抛到业务链路。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.getMessage()
        except Exception:  # noqa: BLE001
            record.msg, record.args = f"{record.msg!r} {record.args!r}", None
        return True


def harden_stdlib_logging(level: str) -> None:
    """root 的 filter 不会被 basicConfig(force=True) 清掉，所以 redinfra 后初始化也有效；level 每次按配置重设。"""
    root = logging.getLogger()
    lv = logging.getLevelName(level.upper())
    root.setLevel(lv if isinstance(lv, int) else logging.DEBUG)
    if not any(isinstance(f, _SafeFormat) for f in root.filters):
        root.addFilter(_SafeFormat())


def _init_redinfra_early(level: str) -> None:
    """容器里先装上 redinfra 的 stdout JSON sink（日志中心只采集它），之后 Redis 建池时它的 init 是空操作，不再掀 sink。"""
    if not os.environ.get("XHS_K8S"):
        return
    try:
        from redinfra.log import init_logger
    except Exception:  # noqa: BLE001  没装 redinfra：照常用自己的 sink
        return
    init_logger(level)


def xray_safe(fmt):
    """包一层 redinfra 的 xray JSON 格式（字段不变），把 “<” 转义：它把整行 JSON 当成 loguru 的格式模板返回，只转义了花括号；
    正文里像标签的内容（提示词里的 “<要素名>”、用户内容里的 HTML）会被当成颜色标签解析而抛错，整条日志丢掉、进不了日志中心。"""
    return lambda record: fmt(record).replace("<", r"\<")


def _replace_redinfra_stdout(level: str) -> None:
    """换掉 redinfra 装的 stdout sink：同样的 JSON 格式和参数，加上转义、关掉颜色（日志中心采的是 JSON，用不到颜色）。
    找不到 redinfra 的格式函数（版本变了）就保留它原来的 sink。"""
    try:
        from redinfra.log.formatter import xray_log_format
    except Exception:  # noqa: BLE001
        return
    logger.remove()
    logger.add(sys.stdout, level=level, format=xray_safe(xray_log_format), serialize=False, colorize=False,
               backtrace=True, diagnose=False, enqueue=True)


def setup_logging(log_dir: Path, level: str, line_max_chars: int = logs.LINE_MAX_CHARS) -> None:
    global _restored
    _init_redinfra_early(level)
    harden_stdlib_logging(level)
    logs.configure(line_max_chars)
    if _redinfra_initialized():
        _replace_redinfra_stdout(level)
        logger.configure(extra={"xrayTraceId": ""}, patcher=_patch)
        _add_file_sink(log_dir, level)
        _restored = True  # redinfra 已经装好、不会再掀：建池后不用再补一个文件 sink（否则文件里每行写两遍）
        return
    logger.remove()
    logger.configure(extra={"xrayTraceId": ""}, patcher=_patch)
    logger.add(sys.stderr, level=level, format=FORMAT)
    _add_file_sink(log_dir, level)


def restore_after_redinfra(log_dir: Path, level: str) -> None:
    """redinfra 掀掉 sink、换掉 patcher 是 import 期的一次性动作，这里也只补一次。"""
    global _restored
    harden_stdlib_logging(level)
    if _restored:
        return
    _restored = True
    logger.configure(extra={"xrayTraceId": ""}, patcher=_patch)
    _add_file_sink(log_dir, level)


def setup_telemetry(s: Settings) -> None:
    """日志 + langfuse：web 和 mem-worker 启动时各调一次。"""
    setup_logging(s.log_dir, s.log_level, s.log_line_max_chars)
    sk = secret("LANGFUSE_SECRET_KEY", s.langfuse_secret_key.get_secret_value(), s.langfuse_secret_key_kms_key_id) \
        if s.langfuse_public_key else ""
    langfuse.configure(public_key=s.langfuse_public_key, secret_key=sk, host=s.langfuse_host,
                       environment=s.langfuse_environment or os.environ.get("XHS_ENV", "") or "local",
                       release=s.langfuse_release)
