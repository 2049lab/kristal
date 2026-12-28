"""任务分发（internals/pipeline.md §2–§3）：投递去重、对象锁、失败计数和毒数据、限速延迟重投。

四个任务的处理代码都注册成 TaskHandler；这里只做“怎么可靠地执行一个任务”，不含任何业务规则：
- 投递前 SET NX 去重键（TTL 10 分钟）；worker 开始执行先删去重键，执行期间新来的信号会再排一次，不丢更新；
- 拿不到对象锁 → 延迟 5 秒重投，不阻塞 worker；被模型限速 → 延迟重投，不计失败；
- 其他异常计数，超过 5 次标记失败（on_poison）并确认消息，不堵后面的数据；否则抛出交给队列重试。
执行前把便签里的 trace_id、任务的中文名（FLOWS）、用户绑进日志上下文（docs/internals/observability.md §1）：
任务里的每条日志、每次模型调用都带着发起它的请求的链路 ID。
"""

from __future__ import annotations

import random
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from kristal.domain.models import Pool
from kristal.domain.ports import Counter, Dedup, Locker, RateLimited, Task, TaskQueue
from kristal.infrastructure.telemetry import langfuse, trace
from kristal.infrastructure.telemetry.logs import step


class TaskName:
    ITEM = "item.process"            # T1：一条原文的一个版本
    SEGMENT = "observation.segment"  # T2：一条素材线
    ASSESS = "memory.assess"         # T2.5：用户（新闭合段经 JEV 并行判别各记忆切面的关注档位）
    CONSUME = "memory.consume"       # T3：用户 × 记忆类型
    BUILD = "memory.build"           # T4：用户 × 记忆类型 × 工作单元
    INDEX = "memory.index"           # 一条记忆写进向量索引（按最新状态替换或删除）
    IDENTIFY = "person.identify"     # 一张身份比对单（多模态模型，同一用户串行）
    DESCRIBE = "person.describe"     # 从样本写一个人的外貌、声音特点
    PROFILE = "person.profile"       # 叙事反哺一个人的画像（每日增量 / 校准）
    INTERPRET = "person.interpret"   # 画像的第二层：基于画像的解读（人生来信）
    SWEEP = "pipeline.sweep"         # 巡检一个分片
    ASSIGN = "life_timeline.assign"  # 归事件：用户（人生叙事的后续任务，MemoryModel.followups）
    TIDY = "life_timeline.tidy"      # 整理事件线：用户
    SOCIAL_EXTRACT = "social_graph.extract"  # 提取社交线索与角色消歧：用户
    SOCIAL_TIDY = "social_graph.tidy"        # 跨角色查重合并整理：用户
    FLUSH = "memory.flush"                   # 强制追平刷新指定类型的记忆生产：用户
    ERASE_RECHECK = "user.erase_recheck"     # 用户注销后延迟复查：清理在途任务写回的残留数据


# 任务的中文名：日志里的“流程”（observability.md §2.2）。新任务在这里登记
FLOWS = {
    TaskName.ITEM: "T1 原文处理", TaskName.SEGMENT: "T2 切段", TaskName.ASSESS: "T2.5 认知评估",
    TaskName.CONSUME: "T3 消费变化",
    TaskName.BUILD: "T4 生成记忆", TaskName.INDEX: "向量索引", TaskName.IDENTIFY: "身份比对",
    TaskName.DESCRIBE: "外貌声音描述", TaskName.PROFILE: "人物画像", TaskName.INTERPRET: "画像解读", TaskName.SWEEP: "巡检",
    TaskName.ASSIGN: "归事件", TaskName.TIDY: "整理事件线",
    TaskName.SOCIAL_EXTRACT: "提取社交图谱", TaskName.SOCIAL_TIDY: "整理社交图谱",
    TaskName.FLUSH: "强制刷新记忆",
    TaskName.ERASE_RECHECK: "注销复查",
}


@dataclass(frozen=True)
class TaskConfig:
    dedup_ttl: int = 600        # 【初值】
    # 对象锁的过期时间：持有者每 renew_every 续一次；进程被杀、没来得及放锁时，别的实例最多等这么久就能接手【初值】
    lock_ttl: int = 60
    lock_busy_delay: float = 5
    rate_limited_delay: float = 30
    max_failures: int = 5
    failure_ttl: int = 24 * 3600
    done_ttl: int = 7 * 24 * 3600   # 完成标记保留多久：这期间同一份输入的重复投递直接跳过【初值】
    renew_every: float = 20     # 执行期间多久续一次锁（< lock_ttl / 3）


class LockBusy(Exception):
    """这个对象正在被别的实例处理。"""


class TaskHandler(ABC):
    name: str
    pool: Pool = Pool.MAIN  # 耗时的任务（调大模型、分钟级）声明 HEAVY，由单独一组 worker 消费（pipeline.md §2）

    def lock_key(self, task: Task) -> str | None:
        """同一对象串行：返回锁键；None 表示不加锁（如 T1 按版本天然幂等）。"""
        return None

    def fingerprint(self, task: Task) -> str | None:
        """这次要处理的输入的指纹（内容变了它就变）。分发器在锁里先查：同一个任务、同一份输入已经成功处理过 → 直接结束
        （消息照常确认，不再重投）；成功后记下。None = 不查（任务自己能判断有没有新东西，或者每次都该跑）。
        只算任务的输入，不能算它自己会写的东西，否则重投来的那张算出来的指纹总是不一样。"""
        return None

    @abstractmethod
    def run(self, task: Task) -> None: ...

    def on_poison(self, task: Task, error: BaseException) -> None:
        """反复失败的对象：标记失败、告警。默认只打日志。"""


_OBJECT_KEYS = ("unit", "observation_id", "person_id", "identification_id", "memory_id", "item_id", "memory_type")
_CLAIM_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="task-claim")
PARALLEL_CLAIM_FROM = 4  # 一批超过几个就并发去重【初值】


class Dispatcher:
    def __init__(self, queue: TaskQueue, dedup: Dedup, locker: Locker, counter: Counter,
                 config: TaskConfig = TaskConfig()):
        self.queue, self.dedup, self.locker, self.counter, self.config = queue, dedup, locker, counter, config
        self.handlers: dict[str, TaskHandler] = {}

    def _claim_all(self, tasks: list[Task]) -> list[Task]:
        """逐个 SET NX 是 n 次往返；经 Redis 集群代理不能用 pipeline，所以一批较多时并发去重（每进程共用一个小线程池）。"""
        claim = lambda t: self.dedup.claim(t.dedup, self.config.dedup_ttl, t.trace)  # noqa: E731
        if len(tasks) < PARALLEL_CLAIM_FROM:
            return [t for t in tasks if claim(t)]
        return [t for t, ok in zip(tasks, _CLAIM_POOL.map(claim, tasks)) if ok]

    def _merged_into(self, tasks: list[Task]) -> list[dict]:
        """合并掉的便签 + 它合并进的在途便签的 trace_id（按这个 ID 去查后续处理）。只在合并时多读一次去重标记。"""
        if not tasks:
            return []
        holder = lambda t: self.dedup.holder(t.dedup)  # noqa: E731
        holders = map(holder, tasks) if len(tasks) < PARALLEL_CLAIM_FROM else _CLAIM_POOL.map(holder, tasks)
        return [{"task": t.to_body(), "merged_into_trace": h} for t, h in zip(tasks, holders)]

    def register(self, handler: TaskHandler) -> None:
        self.handlers[handler.name] = handler

    def _pooled(self, task: Task) -> Task:
        """按处理器声明的池盖章：业务代码投递时不用管池；重投（锁忙、限速、本地重试）也会重新盖上同一个。"""
        handler = self.handlers.get(task.name)
        if handler is None or handler.pool is task.pool:
            return task
        return replace(task, pool=handler.pool)

    def submit(self, task: Task, delay_seconds: float = 0) -> bool:
        """去重后投递；同一个去重键在途时直接跳过（处理时会一次追平，不丢更新）。"""
        task = self._pooled(task)
        # 去重键要活到消息送达之后：延迟消息（如 10 分钟后的尾部检查）在途期间，同一个键的再次投递都跳过
        ttl = self.config.dedup_ttl + int(delay_seconds)
        if not self.dedup.claim(task.dedup, ttl, task.trace):
            into = self.dedup.holder(task.dedup)
            step("投递任务", f"{FLOWS.get(task.name, task.name)} 已有一张在途，这次合并进去不再投递（执行时读最新状态一次追平）；"
                 f"后续处理请按 trace_id={into or '未知'} 查", task=task.to_body(), merged_into_trace=into,
                 delay_seconds=delay_seconds)
            return False
        try:
            self.queue.send(task, delay_seconds)
        except Exception:
            self.dedup.release(task.dedup)  # 没投出去：放掉去重键，下一次信号或巡检会再投
            step("投递任务", f"{FLOWS.get(task.name, task.name)} 投递失败，放掉去重键，等下一次信号或巡检兜底",
                 _level="ERROR", _exc=True, task=task.to_body(), delay_seconds=delay_seconds)
            return False
        step("投递任务", f"已投递 {FLOWS.get(task.name, task.name)}" + (f"，{delay_seconds:.0f} 秒后执行" if delay_seconds else ""),
             task=task.to_body(), queue=task.queue, delay_seconds=delay_seconds)
        return True

    def submit_many(self, tasks: list[Task]) -> int:
        """批量投递即时任务：逐个去重，没在途的一次批量发送；发送失败放掉这批的去重键，交给巡检兜底。返回投出几个。"""
        pooled = [self._pooled(t) for t in tasks]
        claimed = self._claim_all(pooled)
        merged = self._merged_into([t for t in pooled if t not in claimed])
        into = sorted({m["merged_into_trace"] or "未知" for m in merged})
        if not claimed:
            if merged:
                step("投递任务", f"{len(merged)} 张任务都已有在途的，合并进去不再投递；后续处理请按 trace_id={into} 查",
                     merged=merged)
            return 0
        try:
            self.queue.send_many(claimed)
        except Exception:
            for t in claimed:
                self.dedup.release(t.dedup)
            step("投递任务", f"批量投递 {len(claimed)} 张任务失败，放掉去重键，等巡检兜底", _level="ERROR", _exc=True,
                 tasks=[t.to_body() for t in claimed])
            return 0
        step("投递任务", f"批量投递 {len(claimed)} 张任务" +
             (f"，另 {len(merged)} 张已有在途的、合并进去（后续处理按 trace_id={into} 查）" if merged else ""),
             tasks=[t.to_body() for t in claimed], merged=merged)
        return len(claimed)

    def run_inline(self, task: Task) -> None:
        """在当前 worker 线程同步执行子任务（供 memory.flush 串行推进各阶段）：遵守同一把分布式对象锁，锁忙时抛 LockBusy 由调用方等待。"""
        handler = self.handlers.get(task.name)
        if handler is None:
            return
        lock = None
        stop_renew = threading.Event()
        key = handler.lock_key(task)
        try:
            if key is not None:
                lock = self.locker.acquire(key, self.config.lock_ttl)
                if lock is None:
                    raise LockBusy(key)
                self._keep_alive(lock, key, stop_renew)
            fp = handler.fingerprint(task)
            done_key = f"{task.name}:{task.dedup}:{fp}" if fp else None
            if done_key and self.dedup.done(done_key):
                return
            handler.run(task)
            if done_key:
                self.dedup.mark_done(done_key, self.config.done_ttl)
        finally:
            stop_renew.set()
            if lock is not None:
                lock.release()

    def handle(self, task: Task) -> None:
        """执行一张便签：先把链路 ID、流程名、用户绑进上下文（旧便签没有链路 ID 时新生成一个）。"""
        tid = task.trace if task.trace and task.trace != "-" else trace.new_id()
        a = task.args
        user = f"{a['account_domain']}:{a['user_id']}" if a.get("account_domain") and a.get("user_id") else ""
        flow = FLOWS.get(task.name, task.name)
        # langfuse 里这个任务的模型调用归到一组：名字带上处理的对象（哪一天、哪条素材线、哪个人），一个 trace 里能分清是哪一步
        obj = next((str(a[k]) for k in _OBJECT_KEYS if a.get(k)), "")
        group = langfuse.Group(f"{flow} · {obj}" if obj else flow, {"task": task.to_body()})
        try:
            with trace.bind(trace_id=tid, flow=flow, user=user, task=task.to_body(), group=group):
                self._handle(task)
        finally:
            group.end()

    def _handle(self, task: Task) -> None:
        handler = self.handlers.get(task.name)
        if handler is None:
            step("任务", "没有这个任务的处理器（可能是滚动发布时旧实例收到新任务），丢弃", _level="ERROR", task=task.to_body())
            return
        self.dedup.release(task.dedup)
        lock = None
        stop_renew = threading.Event()
        key = handler.lock_key(task)
        t0 = time.perf_counter()
        try:
            if key is not None:
                lock = self.locker.acquire(key, self.config.lock_ttl)
                if lock is None:
                    raise LockBusy(key)
                self._keep_alive(lock, key, stop_renew)
            fp = handler.fingerprint(task)
            done_key = f"{task.name}:{task.dedup}:{fp}" if fp else None
            if done_key and self.dedup.done(done_key):
                step("任务", "这份输入已经成功处理过，直接结束", task=task.to_body(), fingerprint=fp)
                return
            step("任务", "开始执行", task=task.to_body(), queue=task.queue, attempt=task.attempt, lock=key,
                 fingerprint=fp)
            handler.run(task)
            if done_key:
                self.dedup.mark_done(done_key, self.config.done_ttl)
            self.counter.reset(f"fail:{task.dedup}")
            step("任务", f"执行完成，耗时 {(time.perf_counter() - t0) * 1000:.0f}ms", task=task.to_body(),
                 cost_ms=round((time.perf_counter() - t0) * 1000))
        except LockBusy:
            # 退避：对象被长任务（如模型调用）占着时，不每 5 秒空转一次；每多忙一次等待翻倍，最长 60 秒
            busy = int(task.args.get("_busy", 0))
            # 加随机抖动：同时撞锁的一批任务不要同时醒来、再一起撞一次
            delay = min(60.0, self.config.lock_busy_delay * (2 ** busy)) * random.uniform(0.5, 1.0)
            step("任务", f"对象正被别的实例处理，{delay:.0f} 秒后重投（第 {busy + 1} 次忙）", task=task.to_body(), lock=key,
                 delay_seconds=delay)
            self.submit(replace(task, args={**task.args, "_busy": busy + 1}), delay)
        except RateLimited:
            step("任务", f"模型限速，{self.config.rate_limited_delay:.0f} 秒后重投，不计失败", _level="WARNING",
                 task=task.to_body())
            self.submit(task, self.config.rate_limited_delay)
        except Exception as e:
            n = self.counter.incr(f"fail:{task.dedup}", self.config.failure_ttl)
            if n >= self.config.max_failures:
                step("任务", f"第 {n} 次失败，标记失败并跳过（不再重试，不堵后面的数据）", _level="ERROR", _exc=True,
                     task=task.to_body(), failures=n, error=f"{type(e).__name__}: {e}")
                try:
                    handler.on_poison(task, e)
                finally:
                    self.counter.reset(f"fail:{task.dedup}")
                return
            step("任务", f"第 {n} 次失败，交给队列重试", _level="ERROR", _exc=True, task=task.to_body(), failures=n,
                 error=f"{type(e).__name__}: {e}")
            raise
        finally:
            stop_renew.set()
            if lock is not None:
                lock.release()

    def _keep_alive(self, lock, key: str, stop: threading.Event) -> None:
        """执行期间后台续锁：模型调用慢时任务可能超过锁的 TTL，锁过期后别的实例会并发处理同一个对象。"""
        def loop() -> None:
            while not stop.wait(self.config.renew_every):
                if not lock.renew():
                    step("任务", "续锁失败（锁已过期或被别人持有），别的实例可能在并发处理同一个对象", _level="ERROR", lock=key)
                    return

        threading.Thread(target=trace.carry(loop), daemon=True, name=f"renew-{key[:24]}").start()


def acquire_short(locker: Locker, key: str, ttl_seconds: int, wait_seconds: float = 5.0):
    """只保护一小段读写（几十毫秒）的锁：先在本地短暂等一会儿（带抖动的小间隔），等不到才交给任务退避重投。
    直接失败再按秒级退避，会让一批同时到达的任务在短锁上排出分钟级的长尾。"""
    end = time.monotonic() + wait_seconds
    while True:
        lock = locker.acquire(key, ttl_seconds)
        if lock is not None or time.monotonic() >= end:
            return lock
        time.sleep(random.uniform(0.01, 0.05))
