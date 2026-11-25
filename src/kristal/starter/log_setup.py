"""日志（docs/internals/observability.md §2.1）：loguru 写 stderr 和 logs/kristal.log（按大小轮转）。
KRISTAL_LOG_JSON=true 时 stderr 每行一条 JSON，交给容器的日志采集。每条日志带链路 ID `xrayTraceId`。

patcher 在写日志的线程里执行，enqueue 的 sink 也能拿到这个线程的上下文变量。
"""

from __future__ import annotations

import sys
from pathlib import Path

from loguru import logger

from kristal.infrastructure.telemetry import langfuse, logs, trace

from .config import Settings

FORMAT = ("{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<7} | xrayTraceId={extra[xrayTraceId]} | "
          "{name}:{function}:{line} - {message}")


def _patch(record: dict) -> None:
    """绝不抛：日志本身出错不能影响业务。"""
    extra = record["extra"]
    extra.setdefault("xrayTraceId", "")
    ctx = trace.current()
    if ctx.trace_id:
        extra["xrayTraceId"] = ctx.trace_id
    if ctx.user and not extra.get("userId"):
        extra["userId"] = ctx.user


def _add_file_sink(log_dir: Path, level: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger.add(log_dir / "kristal.log", level=level, format=FORMAT, rotation="10 MB", retention="14 days",
               enqueue=True, encoding="utf-8")


def setup_logging(log_dir: Path, level: str, line_max_chars: int = logs.LINE_MAX_CHARS, json: bool = False) -> None:
    logs.configure(line_max_chars)
    logger.remove()
    logger.configure(extra={"xrayTraceId": ""}, patcher=_patch)
    if json:
        logger.add(sys.stderr, level=level, serialize=True, enqueue=True)
    else:
        logger.add(sys.stderr, level=level, format=FORMAT)
    _add_file_sink(log_dir, level)


def setup_telemetry(s: Settings) -> None:
    """日志 + langfuse：web 和 kristal-worker 启动时各调一次。"""
    setup_logging(s.log_dir, s.log_level, s.log_line_max_chars, s.log_json)
    langfuse.configure(public_key=s.langfuse_public_key, secret_key=s.langfuse_secret_key.get_secret_value(),
                       host=s.langfuse_host, environment=s.langfuse_environment or "local",
                       release=s.langfuse_release)
