"""日志（docs/internals/observability.md §2.1）：loguru 写 stderr 和 logs/kristal.log（按大小轮转）。
KRISTAL_LOG_JSON=true 时 stderr 每行一条 JSON，交给容器的日志采集。每条日志带链路 ID `trace_id`。

patcher 在写日志的线程里执行，enqueue 的 sink 也能拿到这个线程的上下文变量。
"""

from __future__ import annotations

import sys
from pathlib import Path

from loguru import logger

from kristal.infrastructure.telemetry import langfuse, logs, trace

from .config import Settings

FORMAT = ("{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<7} | trace_id={extra[trace_id]} | "
          "{name}:{function}:{line} - {message}")


def _patch(record: dict) -> None:
    """绝不抛：日志本身出错不能影响业务。"""
    extra = record["extra"]
    extra.setdefault("trace_id", "")
    ctx = trace.current()
    if ctx.trace_id:
        extra["trace_id"] = ctx.trace_id
    if ctx.user and not extra.get("userId"):
        extra["userId"] = ctx.user


def _add_file_sink(log_dir: Path, level: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger.add(log_dir / "kristal.log", level=level, format=FORMAT, rotation="10 MB", retention="14 days",
               enqueue=True, encoding="utf-8")


def setup_logging(log_dir: Path, level: str, line_max_chars: int = logs.LINE_MAX_CHARS, json: bool = False) -> None:
    logs.configure(line_max_chars)
    logger.remove()
    logger.configure(extra={"trace_id": ""}, patcher=_patch)
    if json:
        logger.add(sys.stderr, level=level, serialize=True, enqueue=True)
    else:
        logger.add(sys.stderr, level=level, format=FORMAT)
    _add_file_sink(log_dir, level)


def _library_format(record: dict) -> str:
    """库模式的文件格式：不依赖全局 patcher（库不改调用方的 loguru 配置），链路 ID 直接从上下文取。"""
    tid = record["extra"].get("trace_id") or trace.current().trace_id
    return ("{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<7} | trace_id=" + tid.replace("{", "{{").replace("}", "}}")
            + " | {name}:{function}:{line} - {message}\n{exception}")


def setup_library_logging(log_dir: Path, level: str, console_level: str = "WARNING",
                          line_max_chars: int = logs.LINE_MAX_CHARS, privacy_mode: str = "off",
                          allowlist_users: list[str] | tuple[str, ...] = ()) -> None:
    """库模式：Kristal 自己的日志写进 {log_dir}/kristal.log；调用方的 loguru 配置基本不动——只把 loguru 自带的
    默认 stderr 输出（DEBUG 级、把每次模型调用的全文都打到终端）换成 console_level，调用方自己加过的 sink 不碰。"""
    logs.configure(line_max_chars)
    logs.configure_privacy(privacy_mode, allowlist_users)
    try:
        logger.remove(0)
        logger.add(sys.stderr, level=console_level)
    except ValueError:   # 调用方已经配过 loguru：尊重它
        pass
    log_dir.mkdir(parents=True, exist_ok=True)
    logger.add(log_dir / "kristal.log", level=level, format=_library_format, filter="kristal", rotation="10 MB",
               retention="14 days", enqueue=True, encoding="utf-8")


def setup_telemetry(s: Settings) -> None:
    """日志 + 链路字段配置 + 隐私模式 + langfuse：web 和 kristal-worker 启动时各调一次。"""
    trace.configure(s.trace_header, s.trace_field)
    logs.configure_privacy(s.privacy_mode, s.debug_allowlist_users)
    setup_logging(s.log_dir, s.log_level, s.log_line_max_chars, s.log_json)
    langfuse.configure(public_key=s.langfuse_public_key, secret_key=s.langfuse_secret_key.get_secret_value(),
                       host=s.langfuse_host, environment=s.langfuse_environment or "local",
                       release=s.langfuse_release)
