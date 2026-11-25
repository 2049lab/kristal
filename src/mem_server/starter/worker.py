"""后台干活的部分：消费生产链路的任务（T1–T4、人物任务），并定期巡检兜底（internals/pipeline.md §2）。

一个服务就是一个进程：`mem-server` 启动时，PIPELINE=mq 且 MEM_SERVER_WORKER_ENABLED（默认开）就在进程里起 Worker，
和接口共用同一个运行时（连接池、模型客户端、分发器）。每台机器部署的都是同一个进程，扩容就是加实例。
- 消费哪些队列（rt、bulk、heavy-rt、heavy-bulk）由 MEM_SERVER_WORKER_LANES 决定（留空 = 已配置的全部），
  每个队列一个消费组，每个并发一个消费线程（clients/mq.py）；
- 一个巡检线程：每 60 秒按分片抢 Redis 租约，补投卡住的原文、落后的游标、超时的脏单元；
- `mem-worker` 命令只起这一部分、不对外提供接口：需要把干活的实例单独扩容时用，平时不需要。
"""

from __future__ import annotations

import signal
import threading

from loguru import logger

from mem_server.application.pipeline.sweeper import Sweeper
from mem_server.infrastructure.storage.mysql.sweep import MySQLSweepSource
from mem_server.infrastructure.storage.redis_kv import RedisLocker
from mem_server.infrastructure.telemetry import langfuse

from .config import Settings
from .infra import build_infra, export_platform_env
from .log_setup import setup_telemetry
from .runtime import ConfigError, Runtime, build_runtime

SWEEP_INTERVAL_SECONDS = 60  # 【初值】


def worker_lanes(s: Settings) -> dict[str, int]:
    """这个 worker 消费哪些队列、各开多少并发；留空 = 已配置 topic 的全部（只部署一组 worker 时不漏掉任何任务）。
    写错、点名了没配置 topic 的队列，启动就报错。"""
    concurrency = {"rt": s.worker_concurrency_rt, "bulk": s.worker_concurrency_bulk,
                   "heavy-rt": s.worker_concurrency_heavy_rt, "heavy-bulk": s.worker_concurrency_heavy_bulk}
    configured = {"rt": s.mq_topic_rt, "bulk": s.mq_topic_bulk, "heavy-rt": s.mq_topic_heavy_rt,
                  "heavy-bulk": s.mq_topic_heavy_bulk}
    lanes = [x.strip() for x in s.worker_lanes.split(",") if x.strip()]
    if not lanes:
        lanes = [q for q, topic in configured.items() if topic]
    unknown = [x for x in lanes if x not in concurrency]
    if not lanes or unknown:
        raise ConfigError(f"MEM_SERVER_WORKER_LANES 只能取 {', '.join(concurrency)}（逗号分隔）：{s.worker_lanes!r}")
    missing = [x for x in lanes if not configured[x]]
    if missing:
        raise ConfigError(f"要消费的队列没有配置 topic：{missing}")
    if any(concurrency[x] < 1 for x in lanes):
        raise ConfigError("消费的队列并发至少为 1")
    return {x: concurrency[x] for x in dict.fromkeys(lanes)}

class Worker:
    """在本进程里消费任务、巡检。start() 不阻塞；stop() 停消费（等手上的任务做完一小段时间）和巡检。"""

    def __init__(self, s: Settings, rt: Runtime, infra):
        if s.storage != "mysql" or s.pipeline != "mq":
            raise ConfigError("消费任务需要 MEM_SERVER_STORAGE=mysql、MEM_SERVER_PIPELINE=mq")
        self.s, self.rt, self.infra = s, rt, infra
        self.lanes = worker_lanes(s)
        self._stop = threading.Event()
        self._sweep: threading.Thread | None = None

    def start(self) -> None:
        pipeline, queue = self.rt.pipeline, self.rt.queue
        for lane, concurrency in self.lanes.items():
            queue.consume(lane, pipeline.dispatcher.handle, concurrency)
        sweeper = Sweeper(pipeline, MySQLSweepSource(self.infra.mysql), RedisLocker(self.infra.redis))

        def loop() -> None:
            while not self._stop.wait(SWEEP_INTERVAL_SECONDS):
                try:
                    sweeper.sweep_all()
                except Exception:  # noqa: BLE001  巡检失败不影响消费，下一轮再来
                    logger.exception("巡检失败")

        self._sweep = threading.Thread(target=loop, daemon=True, name="sweeper")
        self._sweep.start()
        logger.info("worker 已启动 lanes={} llm={}", self.lanes, self.s.llm_provider)

    def stop(self) -> None:
        self._stop.set()
        queue = self.rt.queue
        if queue is not None and hasattr(queue, "close"):
            queue.close()  # 停消费线程、确认已处理的消息、关 producer
        logger.info("worker 已停止")


def run() -> None:
    """`mem-worker`：只干活、不对外提供接口。"""
    export_platform_env()
    s = Settings()
    setup_telemetry(s)
    infra = build_infra(s)
    rt = build_runtime(s, infra, s.public_base_url.rstrip("/") + s.base_path)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):  # 先装：MQ 的关闭钩子会链式调用到这里
        signal.signal(sig, lambda *_: stop.set())
    w = Worker(s, rt, infra)
    w.start()
    stop.wait()
    w.stop()
    langfuse.shutdown()
    infra.close()


if __name__ == "__main__":
    run()
