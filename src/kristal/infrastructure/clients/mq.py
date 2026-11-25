"""消息队列连接层：公司 Events 平台（Pulsar），Python SDK `events-python-sdk`。

- 一个队列 = 一个 topic + 一个 Shared 订阅，多实例并发消费、逐条确认。队列是池 × 车道：rt、bulk 必配；
  heavy-rt、heavy-bulk（耗时任务池）可选，没配时由上层退回 rt / bulk（internals/pipeline.md §2）。
- 懒加载：构造不触网；第一次发送才启动该车道的 producer（SDK 要求 start 前登记 topic）。
- 消息体是 JSON（只放任务 ID 和参数，不放用户内容），key 用 `account_domain:user_id`，便于排查。
- 发送只用同步单条接口：SDK 的异步、批量接口官方标注不稳定。
- **handler 跑在本进程的线程里**：SDK 的 ConsumerRunner 默认为每个并发 fork 一个子进程；这里换成线程版的
  消费者管理器（_thread_manager），每个并发一个线程，和 web 共用同一套连接池和运行时——一个服务就是一个进程。
  handler 是 I/O 密集的（读写库、等模型），线程足够；它必须线程安全，结果只写共享存储。
- 万一别的代码 fork 了进程，子进程里本对象和 SDK 的发送客户端缓存都重置（见 _reset_after_fork）。
- 投递语义是“至少一次”（进程在 ack 前退出会重投），处理函数必须幂等。
- 服务发现靠平台注入的 APPID / XHS_ENV / XHS_REGION / XHS_ZONE，本地开发写在 .env。
- 重试和死信由平台订阅配置负责：处理函数抛异常或返回失败即 FAILURE，交给平台重投。
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import weakref
from typing import Any, Callable

from loguru import logger

REQUIRED = ("rt", "bulk")
QUEUES = REQUIRED + ("heavy-rt", "heavy-bulk")
Handler = Callable[[dict[str, Any]], bool]


class MQError(RuntimeError):
    pass


STOP_GRACE_SECONDS = 30  # 停消费时等手上的任务做完多久；没做完的消息没确认，平台会重投（至少一次）【初值】


def _thread_manager(base):
    """SDK 消费者管理器的线程版：_start 起线程而不是 fork 子进程；节点变化、关闭时让消费者自己退出循环、确认已处理的消息。"""
    class ThreadConsumerManager(base):
        def _start(self, c):
            t = threading.Thread(target=c.run, daemon=True, name=f"mq-{c._config.topic}-{c._id}"[:60])
            t.start()
            return t

        def update_consumer_pool(self, nodes):
            nodes = sorted(nodes)
            if self._nodes == nodes:
                return
            old = [(c, t) for n in self._nodes
                   for c, t in zip(self._node_to_consumers.get(n, []), self._node_to_processes.get(n, []))]
            self._nodes = nodes
            for c, _ in old:
                try:
                    c.shutdown()
                except AttributeError:  # 线程还没进 run()，条件变量还没建：它的循环看到 _start=False 就不会开始
                    c._start = False
            end = time.time() + STOP_GRACE_SECONDS
            for _, t in old:
                t.join(max(0.0, end - time.time()))
            self._node_to_processes, self._node_to_consumers = {}, {}
            self._start_consume(nodes)

    return ThreadConsumerManager


class MQ:
    def __init__(self, *, topics: dict[str, str], groups: dict[str, str]):
        topics = {k: v for k, v in topics.items() if v}
        groups = {k: v for k, v in groups.items() if v}
        if set(topics) - set(QUEUES) or not set(REQUIRED) <= set(topics) or set(topics) != set(groups):
            raise ValueError(f"topics / groups 必须包含 {REQUIRED}、只能取 {QUEUES}，且两边一一对应")
        # 公司 Events SDK 只能从 git 装：镜像构建时没装，启动时就说清楚，不等第一次收发才报错
        import importlib.util
        if importlib.util.find_spec("events") is None:
            raise MQError("配置了消息队列，但环境里没有 Events SDK（events-python-sdk）：镜像构建时会从 vendor/ 安装，"
                          "本地 pip install vendor/events-1.0.9-py3-none-any.whl")
        self.topics = topics
        self.groups = groups
        self._producers: dict = {}
        self._lock = threading.Lock()
        self._runners: list = []
        self._hooks_installed = False
        ref = weakref.ref(self)
        os.register_at_fork(after_in_child=lambda: (m := ref()) is not None and m._reset_after_fork())

    def has(self, queue: str) -> bool:
        return queue in self.topics

    def _topic(self, lane: str) -> str:
        if lane not in self.topics:
            raise ValueError(f"未知或未配置的队列：{lane!r}")
        return self.topics[lane]

    def producer(self, lane: str):
        """每条车道一个 ProducerImpl（SDK 文档：1 个 topic 初始化 1 个 ProducerImpl）。
        用 ProducerImpl(False)：传 True 会起几个非 daemon 的批量发送线程，shutdown() 停不掉，进程退不出。"""
        topic = self._topic(lane)
        p = self._producers.get(lane)
        if p is None:
            with self._lock:
                p = self._producers.get(lane)
                if p is None:
                    from events.producerimpl import ProducerImpl
                    p = ProducerImpl(False)
                    p.add_topic(topic)  # 必须在 start 前登记，启动后加入不生效
                    p.start()
                    self._producers[lane] = p
                    logger.info("MQ producer 已启动 lane={} topic={} pid={}", lane, topic, os.getpid())
        return p

    def _message(self, lane: str, body: dict[str, Any], key: str | None):
        from events.api import Message
        return Message(self._topic(lane), json.dumps(body, ensure_ascii=False).encode("utf-8"), key=key)

    def send(self, lane: str, body: dict[str, Any], key: str | None = None) -> str:
        """同步发送一条，返回消息 ID；失败抛 MQError（调用方据此决定是否依赖补偿扫描）。"""
        return self._check(self.producer(lane).send(self._message(lane, body, key)), lane)

    def send_batch(self, lane: str, bodies: list[tuple[dict[str, Any], str | None]]) -> None:
        """一次 RPC 发送同一车道的多条（SDK send_batch）。SIT 实测：单条同步发送一个进程约 25 条/秒且加线程不提升，
        每批 100 条约 1500 条/秒。失败抛 MQError。"""
        if not bodies:
            return
        msgs = [self._message(lane, b, k) for b, k in bodies]
        r, err = self.producer(lane).send_batch(msgs)
        self._check((r, err), lane)

    def send_delayed(self, lane: str, body: dict[str, Any], delay_seconds: int, key: str | None = None) -> str:
        """延迟投递（用于“前置条件没满足、稍后再投”等）。"""
        msg = self._message(lane, body, key)
        return self._check(self.producer(lane).send_delayed(msg, int(time.time()) + max(1, delay_seconds)), lane)

    @staticmethod
    def _check(result, lane: str) -> str:
        from events.api import SendStatus
        r, err = result
        if err is not None or r is None or r.send_status != SendStatus.SUCCESS:
            raise MQError(f"MQ 发送失败 lane={lane} status={getattr(r, 'send_status', None)} err={err!r}")
        return r.msg_id

    def consume(self, lane: str, handler: Handler, concurrency: int = 4, max_batch_size: int | None = None):
        """在后台启动一个队列的消费者。handler 收到解析后的消息体，返回 True 表示成功；抛异常或返回 False 交给平台重投。
        handler 在本进程的消费线程里执行（见模块说明），必须线程安全，结果只写共享存储。

        max_batch_size：每个子进程一次拉几条（SDK 默认 32），拉到的串行处理、下次拉取时才确认。耗时的队列传 1：
        否则一个线程拉走一批分钟级的任务，排在后面的要等前面全部做完，旁边的线程却可能闲着。"""
        from events import ConsumeStatus, ConsumerConfig, consumer_manager
        from events.api import MessageProcessor

        class _Processor(MessageProcessor):
            def initialize(self):
                pass

            def process(self, msg, context):
                try:
                    body = json.loads(msg.body)
                    return ConsumeStatus.SUCCESS if handler(body) else ConsumeStatus.FAILURE
                except Exception:  # noqa: BLE001  处理失败交给平台重试 / 死信
                    logger.exception("MQ 消息处理失败 lane={} key={}", lane, getattr(msg, "key", "-"))
                    return ConsumeStatus.FAILURE

        extra = {"max_batch_size": max_batch_size} if max_batch_size else {}
        config = ConsumerConfig(group=self.groups[lane], topic=self._topic(lane), concurrency=concurrency, **extra)
        processor = _Processor()
        runner = consumer_manager.ConsumerRunner(config, processor)
        mgr = _thread_manager(type(runner._consumer_manager))(config, processor)  # 每个并发一个线程，不 fork
        runner._consumer_manager = mgr
        runner._discovery._consumer_manager = mgr
        runner.run()  # 非阻塞：按 proxy 节点起消费线程，并起服务发现线程
        self._runners.append(runner)
        self._install_shutdown_hooks()
        logger.info("MQ consumer 已启动 lane={} topic={} group={} concurrency={} batch={}", lane, self._topic(lane),
                    self.groups[lane], concurrency, max_batch_size or "默认")
        return runner

    def _reset_after_fork(self) -> None:
        """fork 出的子进程里调用：丢掉从父进程复制来的 producer / runner（其后台线程在子进程里不存在、
        socket 与父进程共用），清掉 SDK 按 client_id 缓存的发送客户端，并把信号处理还给默认行为，
        免得子进程收到 SIGTERM / SIGINT 时拿复制来的状态去关父进程的子进程。"""
        self._producers = {}
        self._lock = threading.Lock()
        self._runners = []
        sc = sys.modules.get("events.send_client")
        if sc is not None:
            sc.client_cache = {}
            sc.mutex = threading.RLock()
        if self._hooks_installed:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            signal.signal(signal.SIGINT, signal.default_int_handler)

    def _install_shutdown_hooks(self) -> None:
        """进程退出前不 shutdown，消费者来不及确认已处理的消息、也不会及时下线。
        所以收到 SIGTERM / SIGINT 和正常退出时都先 close()，再交还原处理器（如 uvicorn 的优雅退出）。"""
        if self._hooks_installed:
            return
        self._hooks_installed = True
        import atexit
        atexit.register(self.close)
        if threading.current_thread() is not threading.main_thread():
            return  # 只有主线程能设信号处理器；其余情况靠 atexit 和调用方显式 close()
        for sig in (signal.SIGTERM, signal.SIGINT):
            prev = signal.getsignal(sig)

            def _handler(signum, frame, _prev=prev):
                logger.info("MQ 收到信号 {}，关闭 consumer / producer", signum)
                self.close()
                if callable(_prev):
                    _prev(signum, frame)
                elif _prev == signal.SIG_DFL:
                    raise SystemExit(128 + signum)

            signal.signal(sig, _handler)

    def close(self) -> None:
        for r in self._runners:
            try:
                r.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self._runners.clear()
        for p in self._producers.values():
            try:
                if p.ticker is None:  # ProducerImpl(False) 不建 ticker，但 shutdown() 无条件调 ticker.stop()
                    from events.util import Ticker
                    p.ticker = Ticker(0, None)
                p.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self._producers.clear()
