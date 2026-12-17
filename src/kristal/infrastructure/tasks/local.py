"""进程内任务队列和时钟。

- ManualClock + LocalTaskQueue(autostart=False)：单测手动驱动，延迟任务在时钟走到时才执行，结果可重复；
- SystemClock + LocalTaskQueue(autostart=True)：本地联调，后台线程按真实时间执行（只能单副本）。
语义和消息队列一致：至少一次、延迟投递、不保证顺序；去重、锁由 application 的分发层负责。

workers 传整数：所有池共用一组线程（不分池，和只部署一组 kristal-worker 一样）；
传 {"main": n, "heavy": m}：每个池各排各的队、各一组线程，模拟两组 kristal-worker（internals/pipeline.md §4.1）。
"""

from __future__ import annotations

import heapq
import itertools
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from loguru import logger

from kristal.domain.ports import Task, TaskQueue

Handler = Callable[[Task], None]
SHARED = "*"


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class ManualClock:
    def __init__(self, start: datetime | None = None):
        self._now = start or datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)

    def set(self, dt: datetime) -> None:
        self._now = dt


class LocalTaskQueue(TaskQueue):
    def __init__(self, clock, autostart: bool = False, poll_seconds: float = 0.2, workers: int | dict[str, int] = 1):
        self.clock = clock
        pools = dict(workers) if isinstance(workers, dict) else {SHARED: workers}
        self._heaps: dict[str, list[tuple[datetime, int, Task]]] = {p: [] for p in pools}
        self._seq = itertools.count()
        self._cv = threading.Condition()
        self._handler: Handler | None = None
        self._poll = poll_seconds
        self._stop = False
        self.sent: list[tuple[Task, float]] = []  # 投递记录：测试断言用
        self._inflight = 0
        self._running: list[Task] = []   # 执行中的任务（flush 按任务种类判断要不要等）
        # 多个 worker 线程模拟多个消费者并行：同一对象的互斥靠分发层的锁，不靠这里串行
        self._threads = [threading.Thread(target=self._loop, args=(p,), daemon=True, name=f"local-tasks-{p}-{i}")
                         for p, n in pools.items() for i in range(n)] if autostart else []
        for t in self._threads:
            t.start()

    def bind(self, handler: Handler) -> None:
        self._handler = handler

    def _heap_of(self, task: Task) -> list:
        for key in (str(task.pool), SHARED):
            if key in self._heaps:
                return self._heaps[key]
        return next(iter(self._heaps.values()))

    def send(self, task: Task, delay_seconds: float = 0) -> None:
        with self._cv:
            due = self.clock.now() + timedelta(seconds=max(0.0, delay_seconds))
            heapq.heappush(self._heap_of(task), (due, next(self._seq), task))
            self.sent.append((task, delay_seconds))
            self._cv.notify_all()

    def _pop_due(self, pool: str | None = None) -> Task | None:
        """pool 为空：取所有池里最早到期的（单测的 drain 用，结果和不分池时一样可重复）。"""
        with self._cv:
            heaps = [self._heaps[pool]] if pool is not None else [h for h in self._heaps.values() if h]
            heaps = [h for h in heaps if h and h[0][0] <= self.clock.now()]
            if not heaps:
                return None
            self._inflight += 1
            task = heapq.heappop(min(heaps, key=lambda h: h[0][:2]))[2]
            self._running.append(task)
            return task

    def _done(self, task: Task) -> None:
        with self._cv:
            self._inflight -= 1
            self._running.remove(task)

    def _run(self, task: Task) -> None:
        if self._handler is None:
            raise RuntimeError("LocalTaskQueue 没有绑定分发器")
        try:
            self._handler(task)
        except Exception:  # noqa: BLE001  和消息队列一样：失败后重投（分发器已计数，超过次数会自己确认掉）
            logger.exception("本地任务失败，稍后重投 task={}", task.describe())
            self.send(replace(task, attempt=task.attempt + 1), 1)
        finally:
            self._done(task)

    def drain(self, max_tasks: int = 10000) -> int:
        """执行所有已到期的任务（包括执行中新投递的），返回执行了几个。单测用。"""
        n = 0
        while n < max_tasks:
            task = self._pop_due()
            if task is None:
                return n
            self._run(task)
            n += 1
        raise RuntimeError(f"任务一直没有跑完（>{max_tasks}），可能有循环投递")

    def run_until_idle(self, step_seconds: float = 1, max_seconds: float = 7 * 24 * 3600) -> int:
        """单测：推进假时钟直到队列空，延迟任务按时到期。返回执行了几个。"""
        total, waited = 0, 0.0
        while True:
            total += self.drain()
            with self._cv:
                heads = [h[0][0] for h in self._heaps.values() if h]
                if not heads:
                    return total
                gap = (min(heads) - self.clock.now()).total_seconds()
            step = max(step_seconds, gap)
            waited += step
            if waited > max_seconds:
                raise RuntimeError("延迟任务一直没有排空")
            self.clock.advance(step)

    def pending(self) -> int:
        with self._cv:
            return sum(len(h) for h in self._heaps.values())

    def active_users(self, account_domain: str) -> set[str]:
        """当前正在执行或排队中的任务涉及到的该账号域下的 user_id 集合。"""
        with self._cv:
            tasks = (*self._running, *(t for h in self._heaps.values() for _, _, t in h))
            return {
                str(t.args["user_id"])
                for t in tasks
                if t.args.get("account_domain") == account_domain and t.args.get("user_id")
            }

    def promote_due(self, wanted=None) -> int:
        """将队列中符合条件的未到期延迟任务提前到当前时刻执行（供库形态显式 flush(full=True) 催熟后台长尾任务）。"""
        pick = wanted or (lambda t: True)
        promoted = 0
        with self._cv:
            now = self.clock.now()
            for h in self._heaps.values():
                changed = False
                for idx, (due, seq, t) in enumerate(h):
                    if due > now and pick(t):
                        h[idx] = (now, seq, t)
                        promoted += 1
                        changed = True
                if changed:
                    heapq.heapify(h)
            if promoted:
                self._cv.notify_all()
        return promoted

    def quiet(self, horizon_seconds: float, wanted=None) -> bool:
        """没有执行中的，也没有 horizon 秒内要到期的：再往后的延迟任务（如半小时后的画像解读）不算在等的活里。
        wanted(task) 给了的话只看它挑中的任务（其余的照常在后台跑，不等）。"""
        pick = wanted or (lambda t: True)
        with self._cv:
            if any(pick(t) for t in self._running):
                return False
            now = self.clock.now()
            return not any(pick(t) and (due - now).total_seconds() <= horizon_seconds
                           for h in self._heaps.values() for due, _, t in h)

    def idle(self) -> bool:
        """没有排队的（含还没到期的延迟任务）也没有执行中的。"""
        with self._cv:
            return not any(self._heaps.values()) and self._inflight == 0

    def _loop(self, pool: str) -> None:
        while not self._stop:
            task = self._pop_due(pool)
            if task is None:
                with self._cv:
                    self._cv.wait(self._poll)
                continue
            self._run(task)

    def close(self, timeout: float = 30) -> bool:
        """停线程，等手上的任务做完（最多 timeout 秒）。返回线程是不是都停了。"""
        self._stop = True
        with self._cv:
            self._cv.notify_all()
        import time
        end = time.time() + timeout
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(max(0.0, end - time.time()))
        return not any(t.is_alive() for t in self._threads)
