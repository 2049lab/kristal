"""Redis 上的任务队列（Redis Streams）：多实例共享，语义和 LocalTaskQueue 一致——至少一次、延迟投递、不保证顺序；
去重、锁由 application 的分发层负责（internals/pipeline.md §2）。

- 池 × 车道四个队列（rt、bulk、heavy-rt、heavy-bulk），每个队列一个 stream + 一个消费组，多实例的消费线程共同消费。
  key 带 hash tag（`{rt}`），同一个队列的 stream 和延迟集合落在 Redis Cluster 的同一个槽。
- 消息体只有任务名和对象 ID（Task.to_body）；处理时读最新状态，重复投递结果不变。
- 延迟投递：先进有序集合（分数是到期毫秒），每个消费进程的搬运线程把到期的搬进 stream；ZREM 成功的那个实例才搬，
  多实例不会重复搬。万一搬到一半进程退出，这条信号丢了，由巡检从数据库补投（状态都在数据库里）。
- 处理失败：确认掉原消息、延迟重投一张 attempt + 1 的（分发层计失败次数，超过上限自己确认掉，不无限重试）。
- 进程在确认前退出：消息留在消费组的待确认列表里，超过 claim_idle_seconds 没确认的由搬运线程认领、重新入队。
  T4 这类分钟级的任务也在这个时间内做完，所以它要大于最长的任务时长。
- 确认后立即 XDEL：stream 里只留在途的消息，不按长度裁剪（裁剪会丢没消费的）。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from dataclasses import replace
from typing import Callable

from loguru import logger

from kristal.domain.models import Pool
from kristal.domain.ports import Task, TaskQueue
from kristal.infrastructure.clients.redis import Redis

QUEUES = ("rt", "bulk", "heavy-rt", "heavy-bulk")
GROUP = "workers"
FIELD = "b"
BATCH = 10             # 普通队列每个线程一次拉几条【初值】
HEAVY_BATCH = 1        # 耗时队列一次只拉 1 条，做完再拉：否则一个线程拉走一批分钟级任务，旁边的线程却闲着
MOVE_BATCH = 100       # 每次最多搬几条到期的延迟任务【初值】
RETRY_DELAY_SECONDS = 1
STOP_GRACE_SECONDS = 30

Handler = Callable[[Task], None]


class RedisTaskQueue(TaskQueue):
    def __init__(self, redis: Redis, *, claim_idle_seconds: float = 1800, block_ms: int = 2000,
                 move_interval_seconds: float = 1.0):
        self.redis = redis
        self.claim_idle_ms = int(claim_idle_seconds * 1000)
        self.block_ms = block_ms
        self.move_interval = move_interval_seconds
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._groups: set[str] = set()
        self._lock = threading.Lock()
        self._consumer = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"

    # ---------------- 键 ----------------

    def stream(self, queue: str) -> str:
        return self.redis.key("queue", "{" + queue + "}")

    def delayed(self, queue: str) -> str:
        return self.redis.key("queue", "{" + queue + "}", "delayed")

    @staticmethod
    def queue_of(task: Task) -> str:
        return task.queue

    # ---------------- 投递 ----------------

    def _ensure_group(self, queue: str) -> None:
        if queue in self._groups:
            return
        with self._lock:
            if queue in self._groups:
                return
            try:
                self.redis.client.xgroup_create(self.stream(queue), GROUP, id="0", mkstream=True)
            except Exception as e:  # noqa: BLE001  BUSYGROUP：组已存在
                if "BUSYGROUP" not in str(e):
                    raise
            self._groups.add(queue)

    def send(self, task: Task, delay_seconds: float = 0) -> None:
        queue = self.queue_of(task)
        self._ensure_group(queue)
        body = json.dumps(task.to_body(), ensure_ascii=False)
        if delay_seconds >= 0.001:
            due = int((time.time() + delay_seconds) * 1000)
            member = json.dumps({"n": uuid.uuid4().hex, "b": body}, ensure_ascii=False)
            self.redis.client.zadd(self.delayed(queue), {member: due})
        else:
            self.redis.client.xadd(self.stream(queue), {FIELD: body})
        logger.info("任务投递 task={} queue={} delay={}s trace={}", task.name, queue, round(delay_seconds, 3),
                    task.trace)

    def send_many(self, tasks: list[Task]) -> None:
        if not tasks:
            return
        by_queue: dict[str, list[Task]] = {}
        for t in tasks:
            by_queue.setdefault(self.queue_of(t), []).append(t)
        pipe = self.redis.client.pipeline(transaction=False)
        for queue, items in by_queue.items():
            self._ensure_group(queue)
            for t in items:
                pipe.xadd(self.stream(queue), {FIELD: json.dumps(t.to_body(), ensure_ascii=False)})
        pipe.execute()
        for queue, items in by_queue.items():
            logger.info("任务批量投递 queue={} n={} names={} trace={}", queue, len(items),
                        sorted({t.name for t in items}), items[0].trace)

    # ---------------- 消费 ----------------

    def consume(self, queue: str, handler: Handler, concurrency: int) -> None:
        """在本进程起 concurrency 个消费线程和一个搬运线程（延迟任务到期搬进 stream、认领超时没确认的）。不阻塞。"""
        if queue not in QUEUES:
            raise ValueError(f"未知的队列：{queue!r}，只能是 {QUEUES}")
        self._ensure_group(queue)
        batch = HEAVY_BATCH if queue.startswith(f"{Pool.HEAVY}-") else BATCH
        for i in range(concurrency):
            self._spawn(f"queue-{queue}-{i}", self._loop, queue, handler, batch)
        self._spawn(f"queue-{queue}-mover", self._mover, queue)
        logger.info("消费已启动 queue={} concurrency={} batch={} consumer={}", queue, concurrency, batch,
                    self._consumer)

    def _spawn(self, name: str, target, *args) -> None:
        t = threading.Thread(target=target, args=args, daemon=True, name=name[:60])
        t.start()
        self._threads.append(t)

    def _loop(self, queue: str, handler: Handler, batch: int) -> None:
        r, stream = self.redis.client, self.stream(queue)
        while not self._stop.is_set():
            try:
                got = r.xreadgroup(GROUP, self._consumer, {stream: ">"}, count=batch, block=self.block_ms)
            except Exception:  # noqa: BLE001  连接抖动：稍后再拉
                logger.exception("拉取任务失败 queue={}", queue)
                self._stop.wait(1)
                continue
            for _, messages in got or []:
                for msg_id, fields in messages:
                    self._handle(queue, msg_id, fields, handler)

    def _handle(self, queue: str, msg_id, fields: dict, handler: Handler) -> None:
        stream = self.stream(queue)
        raw = fields.get(FIELD.encode()) or fields.get(FIELD)
        try:
            task = Task.from_body(json.loads(raw))
        except Exception:  # noqa: BLE001  坏消息：确认掉，不反复投
            logger.exception("任务消息解析失败，丢弃 queue={} id={}", queue, msg_id)
            self._ack(stream, msg_id)
            return
        try:
            handler(task)
        except Exception:  # noqa: BLE001  和 LocalTaskQueue 一样：失败后延迟重投（分发器已计数，超过次数会自己确认掉）
            logger.exception("任务失败，稍后重投 task={}", task.describe())
            try:
                self.send(replace(task, attempt=task.attempt + 1), RETRY_DELAY_SECONDS)
            except Exception:  # noqa: BLE001  重投失败：不确认，等超时认领
                logger.exception("任务重投失败，等超时认领 task={}", task.describe())
                return
        self._ack(stream, msg_id)

    def _ack(self, stream: str, msg_id) -> None:
        pipe = self.redis.client.pipeline(transaction=False)
        pipe.xack(stream, GROUP, msg_id)
        pipe.xdel(stream, msg_id)
        pipe.execute()

    def _mover(self, queue: str) -> None:
        last_claim = 0.0
        while not self._stop.wait(self.move_interval):
            try:
                self.move_due(queue)
                if time.time() - last_claim >= min(60.0, max(1.0, self.claim_idle_ms / 2000)):
                    last_claim = time.time()
                    self.reclaim(queue)
            except Exception:  # noqa: BLE001
                logger.exception("搬运延迟任务 / 认领超时任务失败 queue={}", queue)

    def move_due(self, queue: str, now_ms: int | None = None) -> int:
        """到期的延迟任务搬进 stream；返回搬了几条。ZREM 成功的实例才搬，多实例不重复。"""
        r, key = self.redis.client, self.delayed(queue)
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        moved = 0
        for member in r.zrangebyscore(key, "-inf", now_ms, start=0, num=MOVE_BATCH):
            if r.zrem(key, member):
                body = json.loads(member)["b"]
                r.xadd(self.stream(queue), {FIELD: body})
                moved += 1
        return moved

    def reclaim(self, queue: str) -> int:
        """超过 claim_idle 没确认的消息（处理它的进程没了）：认领后重新入队一份、确认掉旧的。返回认领了几条。"""
        r, stream = self.redis.client, self.stream(queue)
        n, start = 0, "0-0"
        while True:
            res = r.xautoclaim(stream, GROUP, self._consumer, self.claim_idle_ms, start_id=start, count=100)
            start, claimed = res[0], res[1]
            for msg_id, fields in claimed:
                raw = fields.get(FIELD.encode()) or fields.get(FIELD)
                if raw is not None:
                    r.xadd(stream, {FIELD: raw})
                self._ack(stream, msg_id)
                n += 1
            if start in (b"0-0", "0-0") or not claimed:
                break
        if n:
            logger.warning("认领了超时没确认的任务 queue={} n={}", queue, n)
        return n

    def pending(self, queue: str) -> int:
        """排队中的条数（stream 里还没确认的 + 延迟集合里的），排查和测试用。"""
        r = self.redis.client
        return int(r.xlen(self.stream(queue))) + int(r.zcard(self.delayed(queue)))

    def close(self) -> None:
        self._stop.set()
        end = time.time() + STOP_GRACE_SECONDS
        for t in self._threads:
            t.join(max(0.0, end - time.time()))
        self._threads.clear()
