"""消息队列上的任务队列：Events / Pulsar，池 × 车道最多四个队列（rt、bulk、heavy-rt、heavy-bulk），
延迟用 send_delayed（internals/pipeline.md §2）。

消息体只有任务名和对象 ID（Task.to_body），key 用账号域:用户，便于排查。投递失败抛 MQError，
调用方据此依赖巡检兜底（状态都在 MySQL 里，丢一次信号不影响正确性）。
没配置 heavy 队列时，heavy 池的任务退回同车道的 rt / bulk：行为和不分池一样，代码可以先于 topic 上线。
"""

from __future__ import annotations

from typing import Callable

from loguru import logger

from mem_server.domain.models import Pool
from mem_server.domain.ports import Task, TaskQueue
from mem_server.infrastructure.clients.mq import MQ


BATCH = 100  # 每批最多几条【初值】；单批还受 SDK 的 6 MiB 上限约束，任务体只有 ID，远小于它
HEAVY_PULL_BATCH = 1  # 耗时队列每个子进程一次只拉 1 条，做完再拉（见 MQ.consume）


def _key(task: Task) -> str:
    return f"{task.args.get('account_domain', '-')}:{task.args.get('user_id', '-')}"


class MQTaskQueue(TaskQueue):
    def __init__(self, mq: MQ):
        self.mq = mq

    def queue_of(self, task: Task) -> str:
        q = task.queue
        return q if self.mq.has(q) else str(task.lane)

    def send_many(self, tasks: list[Task]) -> None:
        by_queue: dict[str, list[Task]] = {}
        for t in tasks:
            by_queue.setdefault(self.queue_of(t), []).append(t)
        for queue, items in by_queue.items():
            for i in range(0, len(items), BATCH):
                chunk = items[i:i + BATCH]
                self.mq.send_batch(queue, [(t.to_body(), _key(t)) for t in chunk])
                logger.info("任务批量投递 queue={} n={} names={} trace={}", queue, len(chunk),
                            sorted({t.name for t in chunk}), chunk[0].trace)

    def send(self, task: Task, delay_seconds: float = 0) -> None:
        key, queue = _key(task), self.queue_of(task)
        if delay_seconds >= 1:
            msg_id = self.mq.send_delayed(queue, task.to_body(), int(delay_seconds), key=key)
        else:
            msg_id = self.mq.send(queue, task.to_body(), key=key)
        logger.info("任务投递 task={} queue={} delay={}s msg={} trace={}", task.name, queue, int(delay_seconds),
                    msg_id, task.trace)

    def consume(self, queue: str, handler: Callable[[Task], None], concurrency: int) -> None:
        """在本进程的消费线程里执行 handler；handler 抛异常 → 平台按订阅配置重试。"""
        def _on(body: dict) -> bool:
            handler(Task.from_body(body))
            return True

        batch = HEAVY_PULL_BATCH if queue.startswith(f"{Pool.HEAVY}-") else None
        self.mq.consume(queue, _on, concurrency=concurrency, max_batch_size=batch)
