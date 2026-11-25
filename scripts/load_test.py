"""读写并发压测（docs/internals/testing.md §4）。

    python scripts/load_test.py delivery   # 真实消息队列 + Redis：任务投递策略（去重、锁、延迟重投、批量投递）
    python scripts/load_test.py pipeline   # 完整链路（内存仓储）：多 worker 线程 × 并发写入 × 并发读上下文包

delivery：P 个生产者线程对 K 个热点对象（二八分布）发 N 个信号，每批 B 个走 submit_many；消费者是消息队列 fork 的子进程，
处理器模拟耗时 W 毫秒。核对：每个对象最后处理到的版本 = 最后一个信号的版本（不丢更新）；同一对象从不并发执行（锁）；
去重把多少信号合并掉；投递和追平的延迟、吞吐。所有 Redis 键带随机前缀，结束时删除。

persons：人物表的并发和隔离（真实基建：MySQL + Redis + OSS + 消息队列 + 多个 kristal-worker 进程，mock 模型）。
U 个用户同时跑整条使用链路，每个用户内部同时进行：写三天的录音、两张身份比对单、反方向同时合并、
订正和覆盖写入同一条原文、读（人物列表、:resolve、上下文包）。跑完从 MySQL 核对账本：每个用户一个本人、
重定向只有一跳且没有环、归属 / 样本 / 段的人物索引 / 画像快照只指向自己的人物、用户订正的归属没被写入覆盖、
反方向合并每个用户恰好成功一个、比对单都完成、本人三天的画像信号都在；日志里没有死锁和反复失败。最后注销并核对零残留。

pipeline：U 个用户各写入 mock 故事（多文件、乱序、覆盖），外加一个热点素材线被 H 个线程同时写入不同文件；
R 个读线程在写入期间不停读上下文包。核对：每个用户的段数、revision 连续、游标追平、没有脏标记、日 / 月 / 年都在、
原文都 done，读请求零错误；统计读写延迟和叙事生成次数（防抖效果）。
--build-llm-ms 让叙事（T4）的模型调用变慢；--heavy-workers N 把 T4 分到单独的 N 个线程（模拟 heavy 组 kristal-worker，
pipeline.md §4.1），0 表示不分池、所有任务共用 --workers 个线程。统计每类任务从到期到开始执行的排队时间，
对比两种配置下 T1–T3 是否被 T4 挤占。
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import os
import random
import secrets
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BEIJING = timezone(timedelta(hours=8))  # 发生时间写成用户当地（北京）的偏移，不用 Z
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


class Report:
    def __init__(self):
        self.ok = True

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.ok &= bool(ok)
        print(f"{'✅' if ok else '❌'} {name}" + (f"  {detail}" if detail else ""), flush=True)

    @staticmethod
    def metric(name: str, value: str) -> None:
        print(f"📈 {name}：{value}", flush=True)


# ===================================================================== delivery
def delivery(args) -> int:
    from kristal.application.pipeline.tasks import Dispatcher, TaskHandler
    from kristal.domain.models import Lane
    from kristal.domain.ports import Task
    from kristal.infrastructure.storage.redis_kv import RedisCounter, RedisDedup, RedisLocker
    from kristal.infrastructure.tasks.redis import RedisTaskQueue
    from kristal.starter.config import Settings
    from kristal.starter.infra import build_infra

    infra = build_infra(Settings())
    r, rep = infra.redis, Report()
    tag = "load" + secrets.token_hex(3)
    name = "load.probe"
    K = args.objects
    objs = [f"o{i}" for i in range(K)]
    hot = objs[: max(1, K // 5)]  # 20% 的对象收到 80% 的信号
    k_ver = lambda o: r.key("count", tag, "ver", o)  # noqa: E731
    k_done = lambda o: r.key("count", tag, "done", o)  # noqa: E731
    k_run = lambda o: r.key("count", tag, "run", o)  # noqa: E731
    k_stat = lambda s: r.key("count", tag, "stat", s)  # noqa: E731
    send_lat: list[float] = []

    class TimedQueue(RedisTaskQueue):  # 单独量队列批量发送的耗时（不含去重）
        def send_many(self, tasks):
            t = time.perf_counter()
            super().send_many(tasks)
            send_lat.append((time.perf_counter() - t) * 1000)

    queue = TimedQueue(infra.redis)
    dispatcher = Dispatcher(queue, RedisDedup(r), RedisLocker(r), RedisCounter(r))
    work = args.work_ms / 1000

    class Probe(TaskHandler):
        name = "load.probe"

        def lock_key(self, task):
            return f"{tag}:lock:{task.args['o']}"

        def run(self, task):
            if task.args.get("tag") != tag:
                return
            o, c = task.args["o"], r.client
            c.rpush(k_stat("e2e"), int((time.time() - task.args["ts"]) * 1000))  # 投递 → 开始执行
            c.expire(k_stat("e2e"), 3600)
            if not c.set(k_run(o), "1", nx=True, ex=60):  # 拿到锁的人应该只有一个：再检查一次
                c.incr(k_stat("violation"))
            v = int(c.get(k_ver(o)) or 0)
            time.sleep(work)
            c.set(k_done(o), v, ex=3600)
            c.set(k_stat("done_at"), int(time.time() * 1000), ex=3600)
            c.incr(k_stat("handled"))
            c.delete(k_run(o))

    dispatcher.register(Probe())
    keys: list[str] = [k_stat(x) for x in ("violation", "handled", "e2e", "done_at")] + \
        [f(o) for o in objs for f in (k_ver, k_done, k_run)]
    try:
        for lane in ("rt",):
            queue.consume(lane, dispatcher.handle, args.concurrency)
        time.sleep(8)
        submit_lat, claimed, sent = [], [0], [0]
        lock = threading.Lock()
        per_thread = args.signals // args.producers

        def produce(_):
            rnd = random.Random()
            for _ in range(per_thread // args.batch):
                batch = []
                for _ in range(args.batch):
                    o = rnd.choice(hot) if rnd.random() < 0.8 else rnd.choice(objs)
                    r.client.incr(k_ver(o))
                    r.client.expire(k_ver(o), 3600)
                    # 消息 key 取 账号域:用户（和真实任务一样）；--same-key 时全部同一个 key，用来对照
                    who = {} if args.same_key else {"account_domain": tag, "user_id": o}
                    batch.append(Task(name, {"tag": tag, "o": o, "ts": time.time(), **who}, f"{tag}:obj:{o}",
                                      Lane.RT, "load"))
                t = time.perf_counter()
                n = dispatcher.submit_many(batch)
                with lock:
                    submit_lat.append((time.perf_counter() - t) * 1000)
                    claimed[0] += n
                    sent[0] += len(batch)

        t0 = time.time()
        with cf.ThreadPoolExecutor(args.producers) as ex:
            list(ex.map(produce, range(args.producers)))
        t_prod = time.time() - t0

        def lagging() -> list[str]:
            def behind(o: str) -> bool:
                ver, done = r.client.get(k_ver(o)), r.client.get(k_done(o))
                return ver is not None and int(done or 0) != int(ver)
            with cf.ThreadPoolExecutor(16) as ex:
                return [o for o, b in zip(objs, ex.map(behind, objs)) if b]

        deadline = time.time() + args.timeout
        lag = lagging()
        while lag and time.time() < deadline:
            time.sleep(1)
            lag = lagging()
        done_at = int(r.client.get(k_stat("done_at")) or 0) / 1000
        t_drain = max(0.0, done_at - (t0 + t_prod))
        e2e = [int(x) for x in r.client.lrange(k_stat("e2e"), 0, -1)]
        handled = int(r.client.get(k_stat("handled")) or 0)
        violations = int(r.client.get(k_stat("violation")) or 0)
        rep.metric("信号", f"{sent[0]} 个，{args.producers} 个生产者线程，每批 {args.batch} 个，用时 {t_prod:.1f}s "
                         f"（{sent[0] / t_prod:.0f} 信号/秒）")
        rep.metric("投递", f"去重后实际投出 {claimed[0]} 个（合并掉 {1 - claimed[0] / max(1, sent[0]):.0%}）；"
                         f"每批 submit_many（去重 + 发送）p50={pct(submit_lat, .5):.0f}ms p99={pct(submit_lat, .99):.0f}ms；"
                         f"其中队列批量发送 p50={pct(send_lat, .5):.0f}ms p99={pct(send_lat, .99):.0f}ms")
        rep.metric("执行", f"处理 {handled} 次（含锁忙延迟重投后的执行）；投递 → 开始执行 p50={pct(e2e, .5):.0f}ms "
                         f"p99={pct(e2e, .99):.0f}ms；最后一个信号之后 {t_drain:.1f}s 全部追平")
        rep.check("不丢更新：每个对象最后处理到的版本 = 最后一个信号的版本", not lag, f"落后 {len(lag)} 个：{lag[:5]}")
        rep.check("同一对象从不并发执行（Redis 锁）", violations == 0, f"违反 {violations} 次")
        rep.check("批量发送：每批队列发送耗时远小于逐条发送（单条约 37ms、进程内串行）",
                  pct(send_lat, .5) < args.batch * 37 / 3, f"p50={pct(send_lat, .5):.0f}ms / {args.batch} 条")
    finally:
        for k in keys:
            r.client.delete(k)
        queue.close()
        infra.close()
    print("\n全部通过" if rep.ok else "\n有失败项")
    return 0 if rep.ok else 1


# ===================================================================== pipeline
def pipeline(args) -> int:
    from kristal.api.capture.items import ItemsBatchRequest
    from kristal.api.common import Caller
    from kristal.api.memory.context import ContextQueryRequest
    from kristal.application.container import assemble, memory_context, memory_pipeline
    from kristal.domain.observation.kinds.common import GapDurationSegmentation
    from kristal.domain.models import BlobRecord
    from kristal.domain.observation.model import Observation
    from kristal.infrastructure.llm.mock import MockGenerator
    from kristal.infrastructure.mock.seed import load_seed
    from kristal.infrastructure.mock.story import load_story, story_item
    from kristal.infrastructure.tasks.local import LocalTaskQueue, SystemClock

    class SlowMock(MockGenerator):  # 模拟模型耗时：让并发、防抖在真实的时间尺度上发生
        def run(self, spec, payload, *, trace="-"):
            slow = spec.name.startswith("life_timeline") and args.build_llm_ms is not None
            time.sleep((args.build_llm_ms if slow else args.llm_ms) / 1000)
            return super().run(spec, payload, trace=trace)

    class TimedQueue(LocalTaskQueue):  # 记每个任务从到期到开始执行等了多久（排队时间），按任务名分
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.due: dict[int, float] = {}
            self.waits: dict[str, list[float]] = {}

        def send(self, task, delay_seconds=0):
            self.due[id(task)] = time.time() + max(0.0, delay_seconds)
            super().send(task, delay_seconds)

        def _run(self, task):
            wait = (time.time() - self.due.pop(id(task), time.time())) * 1000
            with self._cv:
                self.waits.setdefault(task.name, []).append(max(0.0, wait))
            super()._run(task)

    rep = Report()
    ctx = memory_context("http://load")
    load_seed(ctx, ROOT / "tests" / "fixtures" / "mock_data")
    clock = SystemClock()
    workers = {"main": args.workers, "heavy": args.heavy_workers} if args.heavy_workers else args.workers
    queue = TimedQueue(clock, autostart=True, workers=workers)
    gen = SlowMock()
    # 人生叙事的几个延迟默认按防抖推算（归事件 30 倍、事件叙事 180 倍），压测里收短到防抖的几倍，链路才能在时限内跑完
    rt = memory_pipeline(ctx, clock, queue, gen, GapDurationSegmentation(silence=args.silence),
                         debounce_seconds=args.debounce, assign_delay=args.debounce * 3,
                         event_debounce=args.debounce * 2, story_debounce=args.debounce * 5)
    svc = assemble(ctx, rt.models)
    users = [f"load-u{i}" for i in range(args.users)]
    rec = lambda u: Caller("recorder", "demo", u, None, "aksk")  # noqa: E731
    stories = {}
    for u in users:  # 每个用户一个自己的音频文件（不能引用别的用户的文件）
        blob = BlobRecord(f"blob_{u}", "demo", u, "recorder", "0" * 64, 1, "audio/mp4", "ready", None, "")
        ctx.blobs.save(blob)
        stories[u] = load_story(ROOT / "tests" / "fixtures" / "mock_data" / "story.json", blob.blob_id)
    write_lat, read_lat, errors = [], [], []
    lock = threading.Lock()
    stop = threading.Event()

    def timed(bucket, fn):
        t = time.perf_counter()
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            with lock:
                errors.append(repr(e))
        finally:
            with lock:
                bucket.append((time.perf_counter() - t) * 1000)

    def write_story(u: str) -> None:
        for step in stories[u]["steps"]:
            res = timed(write_lat, lambda: svc.items.write_batch(rec(u), ItemsBatchRequest(items=step["items"])))
            rejected = [x["error"]["msg"] for x in (res or {}).get("results", []) if x["status"] == "rejected"]
            if rejected:
                with lock:
                    errors.append(f"写入被拒 {u}：{rejected[0]}")
            time.sleep(random.random() * args.step_gap_ms / 1000)

    # 热点：同一条素材线，H 个线程同时各写一个文件。文件间隔 40 秒、间隙远小于 GAP，总长不超过一段的目标时长 15 分钟
    # （H ≤ 22）→ 不管到达顺序如何都必须合成一段；超过 15 分钟会按规则软切成多段
    hot_user = users[0]
    base = datetime(2026, 11, 11, 13, 0, tzinfo=timezone.utc)

    def hot_file(i: int) -> None:
        spec = {"external_id": f"hot-{i}", "thread_id": "hot-thread", "subtype": "recording.meeting",
                "occurred_at": (base + timedelta(seconds=40 * i)).astimezone(BEIJING).isoformat(),
                "lines": [["p_3", 0, f"第 {i} 段，接着上一段继续说。"], ["me", 20000, "嗯，我在听。"]]}
        timed(write_lat, lambda: svc.items.write_batch(rec(hot_user), ItemsBatchRequest(
            items=[story_item(spec, f"blob_{hot_user}")])))

    def reader() -> None:
        body = ContextQueryRequest.model_validate({"time_range": {"from": "2026-11-09T00:00:00+08:00",
                                                                  "to": "2026-11-12T00:00:00+08:00"}})
        while not stop.is_set():
            u = random.choice(users)
            timed(read_lat, lambda: svc.context.query(rec(u), body))
            # 客户端的思考间隔：同一进程里不停空转会抢占 GIL、饿住 worker 线程，测不出真实情况
            time.sleep(args.read_interval_ms / 1000)

    # --chaos：模拟“队列积压 + 消息重投”。巡检把每条没做完的原文、每个没追平的用户、每个脏单元都当成“信号丢了”
    # 反复补发（阈值为 0），同时对随机原文重复投递 T1 / T2 / T3。结果必须和没有这些干扰时完全一样
    from kristal.application.pipeline.sweeper import SweepConfig, Sweeper
    from kristal.domain.models import Lane
    from kristal.domain.sharding import shard_of
    from kristal.infrastructure.memory.pipeline import MemoryLocker

    class MemorySweepSource:
        def __init__(self):
            self.touched: dict[str, float] = {}
            self.resent = 0

        def stuck_items(self, shard, before_ms, limit):
            now, out = time.time(), []
            for u in users:
                if shard_of("demo", u) != shard:
                    continue
                out += [i for i in ctx.items.of_user("demo", u) if i.processing["segmenting"] in ("pending", "running")
                        and now - self.touched.get(i.item_id, 0) >= args.chaos_interval_ms / 1000]
            self.resent += len(out[:limit])
            return out[:limit]

        def touch_items(self, item_ids):
            now = time.time()
            self.touched.update({i: now for i in item_ids})

        def lagging_users(self, shard, consumer, limit, closed_before=None):
            return [("demo", u) for u in users if shard_of("demo", u) == shard
                    and rt.cursors.get("demo", u, consumer) < rt.segments.latest_revision("demo", u)][:limit]

        def stale_dirty(self, shard, before_ms, limit):
            return [x[:4] for x in list(rt.dirty._d) if x[0] == "demo" and shard_of(x[0], x[1]) == shard][:limit]

    source = MemorySweepSource()
    sweeper = Sweeper(rt, source, MemoryLocker(), SweepConfig(0, 0, 0))
    stop_chaos = threading.Event()
    redelivered = [0]

    def chaos() -> None:
        rnd = random.Random(7)
        while not stop_chaos.is_set():
            try:
                sweeper.sweep_all()
                for u in rnd.sample(users, min(5, len(users))):
                    its = ctx.items.of_user("demo", u)
                    for it in rnd.sample(its, min(3, len(its))):
                        rt.submit_item(it, "chaos", salt=f":chaos:{rnd.random()}")
                        if it.observation_id:
                            rt.submit_segment("demo", u, it.observation_id, Lane.RT, "chaos")
                        redelivered[0] += 1
                    rt.submit_consume("demo", u, Lane.RT, "chaos")
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(f"chaos: {e!r}")
            time.sleep(args.chaos_interval_ms / 1000)

    t0 = time.time()
    readers = [threading.Thread(target=reader, daemon=True) for _ in range(args.readers)]
    for t in readers:
        t.start()
    chaos_thread = threading.Thread(target=chaos, daemon=True)
    if args.chaos:
        chaos_thread.start()
    with cf.ThreadPoolExecutor(args.writers) as ex:
        futs = [ex.submit(write_story, u) for u in users] + [ex.submit(hot_file, i) for i in range(args.hot)]
        cf.wait(futs)
    t_write = time.time() - t0
    if args.chaos:
        time.sleep(args.chaos_seconds)  # 写完后继续干扰一阵：这时大部分原文已经 done，重复的 T1 正好落在它们上面
        stop_chaos.set()
        chaos_thread.join(30)
    deadline = time.time() + args.timeout
    last = 0.0
    while not queue.idle() and time.time() < deadline:
        time.sleep(0.2)
        if time.time() - last > 10:
            last = time.time()
            print(f"… 等待生产链路：排队 {queue.pending()} 个，已调用模型 {len(gen.calls)} 次", flush=True)
    t_drain = time.time() - t0 - t_write
    stop.set()
    for t in readers:
        t.join(5)
    queue.close()

    lo, hi = datetime(2026, 11, 8, tzinfo=timezone.utc), datetime(2026, 11, 13, tzinfo=timezone.utc)
    bad = []
    for u in users:
        segs = rt.segments.between("demo", u, lo, hi)
        expect = 5 + (1 if u == hot_user else 0)
        log = rt.segments.log_after("demo", u, 0, 100000)
        revs = [c.revision for c in log]
        units = sorted(m.unit for m in rt.memories.of_units("demo", u, "life_timeline", [
            "day:2026-11-09", "day:2026-11-10", "day:2026-11-11", "month:2026-11", "year:2026"]))
        dirty = [x for x in rt.dirty._d if x[:2] == ("demo", u)]
        undone = [i.item_id for i in ctx.items.of_user("demo", u) if i.processing["segmenting"] != "done"]
        problems = []
        if len(segs) != expect:
            problems.append(f"段 {len(segs)}≠{expect}")
        if revs != list(range(1, len(revs) + 1)):
            problems.append("revision 不连续")
        if rt.cursors.get("demo", u, "life_timeline") != rt.segments.latest_revision("demo", u):
            problems.append("游标没追平")
        if dirty:
            problems.append(f"脏标记 {len(dirty)}")
        if len(units) != 5:
            problems.append(f"叙事 {units}")
        if undone:
            problems.append(f"未完成原文 {len(undone)}")
            for it in [ctx.items.get("demo", u, x) for x in undone[:5]]:   # 排查用：卡住的原文停在哪个状态
                print(f"   卡住 {it.item_id} thread={it.thread_id} v={it.version} received={it.received_version} "
                      f"processing={dict(it.processing)} observation={it.observation_id}")
            now = clock.now()
            with queue._cv:   # 排查用：队列里还剩什么、多久后到期；锁和去重键现在被谁占着
                left = [(round((d - now).total_seconds(), 1), t.name, t.dedup, t.args.get("_busy"))
                        for h in queue._heaps.values() for d, _, t in h]
            print(f"   队列剩余 {sorted(left)[:10]} 执行中 {queue._inflight}")
            print(f"   锁 {[(k, round(v[1] - time.time())) for k, v in rt.dispatcher.locker._held.items() if v[1] > time.time()][:10]}")
            print(f"   去重键 {[k for k in rt.dispatcher.dedup._k if 'hot' in k or 'item' in k][:10]}")
        if problems:
            bad.append((u, problems))
    hot_oid = Observation.id_of("demo", hot_user, "recorder", "hot-thread")
    hot_seg = [s for s in rt.segments.between("demo", hot_user, lo, hi) if s.observation_id == hot_oid]
    days = gen.calls.count("life_timeline.day")
    rep.metric("写入", f"{len(write_lat)} 次请求，{args.writers} 个写线程，{t_write:.1f}s；"
                     f"p50={pct(write_lat, .5):.0f}ms p99={pct(write_lat, .99):.0f}ms")
    rep.metric("读取（写入期间并发）", f"{len(read_lat)} 次，{args.readers} 个读线程；p50={pct(read_lat, .5):.1f}ms "
                                f"p99={pct(read_lat, .99):.1f}ms，约 {len(read_lat) / max(0.1, t_write + t_drain):.0f} 次/秒")
    split = f"main {args.workers} + heavy {args.heavy_workers} 个线程" if args.heavy_workers else \
        f"不分池，共 {args.workers} 个线程"
    rep.metric("生产链路", f"{split}，写完后 {t_drain:.1f}s 跑完；模型调用 理解 "
                         f"{gen.calls.count('observation.understand')} 次、日叙事 {days} 次（{args.users} 个用户 × 3 天 = "
                         f"{args.users * 3} 天）、上卷 {gen.calls.count('life_timeline.rollup')} 次")
    rep.metric("排队时间（到期 → 开始执行）", f"{split}；叙事每次模型调用 {args.build_llm_ms or args.llm_ms}ms")
    for name in ("item.process", "observation.segment", "memory.consume", "memory.build"):
        w = queue.waits.get(name, [])
        print(f"    {name:<20} n={len(w):<5} p50={pct(w, .5):7.0f}ms p99={pct(w, .99):7.0f}ms "
              f"max={max(w, default=0):7.0f}ms", flush=True)
    if args.chaos:
        by_name: dict[str, int] = {}
        for t, _ in list(queue.sent):
            by_name[t.name] = by_name.get(t.name, 0) + 1
        n_items = sum(len(ctx.items.of_user("demo", u)) for u in users)
        rep.metric("干扰", f"巡检命中卡住的原文 {source.resent} 次，重复投递 T1 / T2 {redelivered[0]} 组；"
                         f"原文 {n_items} 条，实际投出的便签 {by_name}")
    rep.check("链路在时限内跑完", queue.idle(), f"{t_drain:.1f}s")
    rep.check("读写零错误", not errors, f"{errors[:3]}")
    rep.check("每个用户的账本一致（段数、revision 连续、游标追平、无脏标记、日 / 月 / 年、原文都 done）", not bad,
              f"{bad[:3]}")
    rep.check(f"热点素材线：{args.hot} 个线程同时写的文件合成一段", len(hot_seg) == 1
              and len(hot_seg[0].sources) == args.hot, f"{[len(x.sources) for x in hot_seg]}")
    print("\n全部通过" if rep.ok else "\n有失败项")
    return 0 if rep.ok else 1


def persons(args) -> int:
    import hashlib
    import io
    import json
    import re
    import subprocess
    import wave

    import httpx
    from fastapi.testclient import TestClient

    from kristal.api.objects import AppIn
    from kristal.api.platform.admin import UserDeleteRequest
    from kristal.starter.web.app import create_app
    from kristal.starter.config import Settings

    rep = Report()
    log_dir = ROOT / "logs" / "load_test" / "persons" / time.strftime("%Y%m%d-%H%M%S")  # 每次运行一个目录：worker 日志不被下一次覆盖
    log_dir.mkdir(parents=True, exist_ok=True)
    # 压测只量并发和隔离，请求不签名：起的实例用宽松认证
    os.environ.update({"KRISTAL_AUTH_MODE": "relaxed", "KRISTAL_STORAGE": "mysql", "KRISTAL_PIPELINE": "redis",
                       "KRISTAL_LLM_PROVIDER": "mock",
                       "KRISTAL_PIPELINE_SILENCE_SECONDS": "3", "KRISTAL_PIPELINE_DEBOUNCE_SECONDS": "3",
                       "KRISTAL_PIPELINE_CORRECTION_DEBOUNCE_SECONDS": "3",
                       "KRISTAL_PIPELINE_PROFILE_DELAY_SECONDS": "3", "KRISTAL_LOG_DIR": str(log_dir),
                       # 事件叙事默认等防抖的 180 倍：压测收短，链路才能在时限内跑完
                       "KRISTAL_PIPELINE_ASSIGN_DELAY_SECONDS": "6", "KRISTAL_PIPELINE_STORY_DEBOUNCE_SECONDS": "10"})
    s = Settings(mock_data_dir=None)
    app = create_app(s)
    c = TestClient(app, base_url="http://testserver" + s.base_path)
    svc, db = app.state.services, app.state.infra.mysql
    servers: list = []
    if args.embedded:
        # 线上的形态：N 个 kristal 进程，每个都对外提供接口、也在进程内消费任务；请求轮流打到各个实例
        for i in range(args.embedded):
            port = 8781 + i
            out = open(log_dir / f"worker-{i}.out", "w")
            servers.append(subprocess.Popen([sys.executable, "-m", "kristal.starter.main"], cwd=ROOT,
                                            env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "KRISTAL_PORT": str(port),
                                                 "KRISTAL_HOST": "127.0.0.1", "KRISTAL_WORKER_LANES": "",
                                                 "KRISTAL_PUBLIC_BASE_URL": f"http://127.0.0.1:{port}"},
                                            stdout=out, stderr=subprocess.STDOUT))
        bases = [f"http://127.0.0.1:{8781 + i}{s.base_path}" for i in range(args.embedded)]
        for b in bases:
            for _ in range(120):
                try:
                    if httpx.get(b + "/healthz", timeout=2).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(1)

        class RoundRobin:
            def __init__(self):
                self.clients = [httpx.Client(base_url=b, timeout=60) for b in bases]
                self.i = 0
                self.lock = threading.Lock()

            def _next(self):
                with self.lock:
                    self.i += 1
                    return self.clients[self.i % len(self.clients)]

            def request(self, method, path, **kw):
                return self._next().request(method, path, **kw)

            def put(self, url, **kw):
                return httpx.put(url, timeout=60, **kw)

        c = RoundRobin()
    T = db.table
    domain = "ldp" + secrets.token_hex(3)
    users = [f"{domain}-u{i}" for i in range(args.users)]
    rec = svc.admin.register_app(AppIn(app_id=f"{domain}-rec", name="压测录音", owner="load", account_domain=domain,
                                       trust="first_party"))
    h = lambda u: {"X-App-Key": rec["ak"], "X-User-Id": u}  # noqa: E731
    workers, errors, lat = [], [], {}
    lock = threading.Lock()
    t0 = time.time()

    def call(kind: str, method: str, path: str, u: str, body=None, ok=(200, 202)):
        t = time.perf_counter()
        try:
            r = c.request(method, path, headers=h(u), json=body)
        except Exception as e:  # noqa: BLE001
            with lock:
                errors.append(f"{kind} {u}: {e!r}")
            return None
        finally:
            with lock:
                lat.setdefault(kind, []).append((time.perf_counter() - t) * 1000)
        if r.status_code not in ok:
            with lock:
                errors.append(f"{kind} {u}: {r.status_code} {r.text[:160]}")
        return r

    def wav(seconds: int) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(bytes(random.getrandbits(8) for _ in range(32000 * seconds)))
        return buf.getvalue()

    try:
        for i in range(0 if args.embedded else args.workers):  # 一半 main 一半 heavy；--embedded 时不另起 worker
            group = {"KRISTAL_WORKER_LANES": "heavy-rt,heavy-bulk" if i % 2 else "rt,bulk"}
            out = open(log_dir / f"worker-{i}.out", "w")
            workers.append(subprocess.Popen([sys.executable, "-m", "kristal.starter.worker"], cwd=ROOT,
                                            env={**os.environ, "PYTHONPATH": str(ROOT / "src"), **group},
                                            stdout=out, stderr=subprocess.STDOUT))
        time.sleep(8)
        rep.check("kristal 实例启动（进程内消费）" if args.embedded else "kristal-worker 启动",
                  all(w.poll() is None for w in workers + servers), f"{len(workers) or len(servers)} 个")
        audio = wav(12)
        state: dict[str, dict] = {}

        def setup(u: str) -> None:
            ids = {}
            for name in ("张三", "李四", "王五", "赵六"):
                r = call("建人物", "POST", "/v1/person", u, {"person_type": "human", "name": name})
                ids[name] = r.json()["data"]["person"]["person_id"]
            r = call("传文件", "POST", "/v1/blobs", u, {"sha256": hashlib.sha256(audio).hexdigest(), "size": len(audio),
                                                    "mime_type": "audio/wav"}).json()["data"]
            up = r["upload"]
            if up["url"].startswith(s.public_base_url):
                c.put(up["url"].removeprefix(s.public_base_url.rstrip("/") + s.base_path), content=audio,
                      headers=up["headers"])
            else:
                httpx.put(up["url"], content=audio, headers=up["headers"], timeout=30).raise_for_status()
            call("传文件", "POST", f"/v1/blobs/{r['blob_id']}:complete", u)
            state[u] = {"ids": ids, "blob": r["blob_id"], "items": {}}

        def recording(u: str, ext: str, day: int, texts: list[str]) -> dict:
            st = state[u]
            at = datetime(2026, 11, 9 + day, 2, 0, tzinfo=timezone.utc).astimezone(BEIJING).isoformat()
            who = ["s1", "s2", "s3", "me"]
            return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
                    "external_id": ext, "thread_id": f"t-{ext}", "occurred_at": at, "payload": {
                        "media_type": "audio", "ref": {"blob_id": st["blob"]},
                        "participants": [{"id": "s1", "person_id": st["ids"]["张三"], "name": "张三"},
                                         {"id": "s2", "person_id": st["ids"]["李四"], "name": "李四"},
                                         {"id": "s3", "name": "路人甲"}, {"id": "me", "role": "user"}],
                        "transcript": {"segments": [{"time_ms": [i * 2500, i * 2500 + 2000], "sender": {"id": who[i % 4]},
                                                     "text": t} for i, t in enumerate(texts)]}}}

        def write_days(u: str) -> None:
            for day in range(3):
                texts = [f"第{day + 1}天 张三说方案{k}" if k % 4 == 0 else f"第{day + 1}天 第{k}句" for k in range(8)]
                r = call("写入", "POST", "/v1/items:batch", u, {"items": [recording(u, f"d{day}", day, texts)]})
                res = r.json()["data"]["results"][0] if r is not None else {}
                state[u]["items"][day] = res.get("item_id")

        def identify(u: str) -> None:
            body = {"modality": "voice", "subjects": [
                {"key": "spk1", "samples": [{"ref": {"blob_id": state[u]["blob"]}, "range_ms": [0, 2000]}],
                 "hint": {"name": "张三"}},
                {"key": "spk2", "samples": [{"ref": {"blob_id": state[u]["blob"]}, "range_ms": [2500, 4500]}]}]}
            r = call("比对", "POST", "/v1/person:identify", u, body)
            if r is not None and r.status_code == 202:
                state[u].setdefault("tickets", []).append(r.json()["data"]["identification_id"])

        def opposite_merges(u: str) -> None:
            a, b = state[u]["ids"]["王五"], state[u]["ids"]["赵六"]
            gate = threading.Barrier(2)

            def one(x, y):
                gate.wait(timeout=10)
                return call("合并", "POST", f"/v1/person/{x}:merge", u, {"into_person_id": y}, ok=(200, 404, 409))
            with cf.ThreadPoolExecutor(2) as ex:
                codes = [f.result().status_code for f in [ex.submit(one, a, b), ex.submit(one, b, a)]]
            state[u]["merge_codes"] = sorted(codes)

        def reads(u: str, n: int) -> None:
            for _ in range(n):
                call("读人物", "GET", "/v1/person/list", u)
                call(":resolve", "POST", "/v1/person:resolve", u, {"person_ids": list(state[u]["ids"].values())})
                call("上下文包", "POST", "/v1/context:query", u, {})
                time.sleep(random.random() * 0.2)

        with cf.ThreadPoolExecutor(min(32, len(users))) as ex:
            list(ex.map(setup, users))
        rep.metric("准备", f"{len(users)} 个用户，各 4 个人物 + 1 个音频文件")
        # ---- 第一轮：每个用户内部同时写入、比对两次、反方向合并、读 ----
        def round1(u: str) -> None:
            with cf.ThreadPoolExecutor(5) as ex:
                fs = [ex.submit(write_days, u), ex.submit(identify, u), ex.submit(identify, u),
                      ex.submit(opposite_merges, u), ex.submit(reads, u, args.reads)]
                for f in fs:
                    f.result()
        with cf.ThreadPoolExecutor(min(32, len(users))) as ex:
            list(ex.map(round1, users))

        def settled(u: str) -> bool:
            q = lambda sql: db.fetch_one(sql, (domain, u))["n"]  # noqa: E731
            dirty = q(f"SELECT COUNT(*) AS n FROM {T('memory_dirty')} WHERE account_domain=%s AND user_id=%s")
            open_items = q(f"SELECT COUNT(*) AS n FROM {T('items')} WHERE account_domain=%s AND user_id=%s AND "
                           f"segmenting_status IN ('pending','running')")
            mems = q(f"SELECT COUNT(*) AS n FROM {T('memories')} WHERE account_domain=%s AND user_id=%s")
            me = svc.ctx.people.repo.me(domain, u)
            # 画像：三天的信号都在（并发写入时画像任务会乱序，比最新快照早的日子不单独存快照，所以不数快照）
            days = {x["day"] for x in ((me.profile or {}).get("signs") or {}).get("value") or []}
            return dirty == 0 and open_items == 0 and mems >= 5 and len(days) >= 3

        def wait_all(label: str) -> None:
            end = time.time() + args.timeout
            while time.time() < end and not all(settled(u) for u in users):
                time.sleep(3)
            rep.check(f"{label}：生产链路在时限内跑完（叙事日 / 月 / 年、本人三天的画像）", all(settled(u) for u in users),
                      f"{time.time() - t0:.0f}s")
        wait_all("第一轮")

        # ---- 第二轮：订正和覆盖写入同时改同一条原文；把路人甲并进李四，和读同时 ----
        def round2(u: str) -> None:
            st = state[u]
            item = st["items"].get(0)
            rows = [a for a in svc.ctx.people.repo.attributions_of_items(domain, u, [item]) if a.role == "speaker"
                    and a.person_id == st["ids"]["张三"]] if item else []
            if not rows:
                with lock:
                    errors.append(f"{u}: 第一天的原文里没有张三的归属")
                return
            st["corrected"] = rows[0].where_key
            texts = [f"第1天 张三说方案{k}（改）" if k % 4 == 0 else f"第1天 第{k}句" for k in range(8)]
            stranger = next((a.person_id for a in svc.ctx.people.repo.attributions_of_items(domain, u, [item])
                             if a.role == "speaker" and a.person_id not in st["ids"].values()
                             and a.person_id != svc.ctx.people.repo.me(domain, u).person_id), None)
            with cf.ThreadPoolExecutor(4) as ex:
                fs = [ex.submit(call, "订正", "POST", "/v1/person/attributions:assign", u, {
                          "item_id": item, "locators": [rows[0].locator], "scope": "segment",
                          "person_id": st["ids"]["李四"]}),
                      ex.submit(call, "覆盖写入", "POST", "/v1/items:batch", u,
                                {"items": [recording(u, "d0", 0, texts)]}),
                      ex.submit(reads, u, 3)]
                if stranger:
                    fs.append(ex.submit(call, "合并", "POST", f"/v1/person/{stranger}:merge", u,
                                        {"into_person_id": st["ids"]["李四"]}))
                for f in fs:
                    f.result()
        with cf.ThreadPoolExecutor(min(32, len(users))) as ex:
            list(ex.map(round2, users))
        time.sleep(8)  # 订正防抖 + 投递
        wait_all("第二轮")

        # ---- 核对账本 ----
        rep.check("请求零异常（除预期的 404 / 409）", not errors, f"{errors[:3]}")
        rows = db.fetch_all(f"SELECT user_id, COUNT(*) AS n FROM {T('persons')} WHERE account_domain=%s AND "
                            f"person_type='user' GROUP BY user_id", (domain,))
        rep.check("每个用户恰好一个本人", len(rows) == len(users) and all(int(r["n"]) == 1 for r in rows))
        hops = db.fetch_one(f"SELECT COUNT(*) AS n FROM {T('persons')} a JOIN {T('persons')} b ON b.person_id=a.merged_into "
                            f"WHERE a.account_domain=%s AND b.merged_into IS NOT NULL", (domain,))["n"]
        rep.check("重定向只有一跳、没有环", hops == 0, f"{hops}")
        good = all(state[u].get("merge_codes") in ([200, 404], [200, 409]) for u in users)
        rep.check("反方向同时合并：每个用户恰好成功一个", good,
                  f"{sorted({tuple(state[u].get('merge_codes') or ()) for u in users})}")
        for tbl, col in (("attributions", "person_id"), ("person_samples", "person_id"),
                         ("segment_persons", "person_id"), ("person_profiles", "person_id")):
            bad = db.fetch_one(
                f"SELECT COUNT(*) AS n FROM {T(tbl)} x LEFT JOIN {T('persons')} p ON p.person_id=x.{col} "
                f"WHERE x.account_domain=%s AND (p.person_id IS NULL OR p.account_domain<>x.account_domain "
                f"OR p.user_id<>x.user_id)", (domain,))["n"]
            rep.check(f"{tbl} 只指向这个用户自己的、存在的人物", bad == 0, f"{bad}")
        kept = [u for u in users if state[u].get("corrected")]
        ok = 0
        for u in kept:
            r = db.fetch_one(f"SELECT person_id, source FROM {T('attributions')} WHERE where_key=%s",
                             (state[u]["corrected"],))
            ok += bool(r and r["source"] == "user" and r["person_id"] == state[u]["ids"]["李四"])
        rep.check("订正和覆盖写入同时：用户订正的那一句仍是李四、来源 user", ok == len(kept) and kept,
                  f"{ok}/{len(kept)}")
        pending = 0
        for u in users:
            for tid in state[u].get("tickets", []):
                r = call("取比对单", "GET", f"/v1/person/identifications/{tid}", u)
                pending += r is None or r.json()["data"]["status"] != "done"
        rep.check("比对单都完成", pending == 0 and all(len(state[u].get("tickets", [])) == 2 for u in users),
                  f"未完成 {pending}")
        other = users[1] if len(users) > 1 else None
        if other:
            r = call(":resolve 别人的代号", "POST", "/v1/person:resolve", other,
                     {"person_ids": [state[users[0]]["ids"]["张三"]]}).json()["data"]
            rep.check("别的用户拿我的代号是 unknown", r["persons"][state[users[0]]["ids"]["张三"]]["status"] == "unknown")
        logs = "\n".join(p.read_text(errors="ignore") for p in log_dir.glob("worker-*.out"))
        mine = [ln for ln in logs.splitlines() if domain in ln]
        dead = [ln for ln in mine if "Deadlock" in ln or "deadlock" in ln]
        poison = [ln for ln in mine if "任务反复失败" in ln]
        rep.check("worker 日志里没有死锁、没有反复失败的任务", not dead and not poison, f"死锁 {len(dead)} 反复失败 {len(poison)}")
        counts: dict[str, int] = {}
        for ln in mine:
            m = re.search(r"任务开始 task=([a-z.]+)", ln)
            if m:
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
        rep.metric("任务", json.dumps(counts, ensure_ascii=False))
        for k, v in sorted(lat.items()):
            rep.metric(f"延迟 {k}", f"n={len(v)} p50={pct(v, .5):.0f}ms p95={pct(v, .95):.0f}ms max={max(v):.0f}ms")
    finally:
        for w in workers + servers:
            w.send_signal(signal.SIGTERM)
        for w in workers + servers:
            try:
                w.wait(30)
            except subprocess.TimeoutExpired:
                w.kill()
        dids = [svc.admin.delete_user(UserDeleteRequest(account_domain=domain, user_id=u))["deletion_id"]
                for u in users]
        with db.transaction() as tx:
            for t in ("changes", "audits", "blobs"):
                tx.execute(f"DELETE FROM {T(t)} WHERE account_domain=%s", (domain,))
            for t, col in (("apps", "app_id"), ("app_keys", "app_id"), ("app_profiles", "app_id")):
                tx.execute(f"DELETE FROM {T(t)} WHERE {col}=%s", (rec["app_id"],))
            for did in dids:
                tx.execute(f"DELETE FROM {T('deletions')} WHERE deletion_id=%s", (did,))
        left = {t: db.fetch_one(f"SELECT COUNT(*) AS n FROM {T(t)} WHERE account_domain=%s", (domain,))["n"]
                for t in ("persons", "person_profiles", "person_samples", "person_relations", "attributions",
                          "segment_persons", "items", "segments", "memories")}
        rep.check("注销后零残留（人物七张表 + 原文、段、记忆）", not any(left.values()), f"{ {k: v for k, v in left.items() if v} }")
        app.state.infra.close()
    print(f"总耗时 {time.time() - t0:.0f}s")
    return 0 if rep.ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    d = sub.add_parser("delivery")
    d.add_argument("--objects", type=int, default=50)
    d.add_argument("--signals", type=int, default=3000)
    d.add_argument("--producers", type=int, default=16)
    d.add_argument("--batch", type=int, default=20)
    d.add_argument("--concurrency", type=int, default=8)
    d.add_argument("--work-ms", type=int, default=50)
    d.add_argument("--timeout", type=int, default=300)
    d.add_argument("--same-key", action="store_true", help="所有消息用同一个 key（对照：看 key 是否限制并行消费）")
    p = sub.add_parser("pipeline")
    p.add_argument("--users", type=int, default=30)
    p.add_argument("--writers", type=int, default=16)
    p.add_argument("--readers", type=int, default=8)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--hot", type=int, default=20, help="热点素材线的文件数，≤ 22（总长不超过 15 分钟）")
    p.add_argument("--llm-ms", type=int, default=20)
    p.add_argument("--build-llm-ms", type=int, default=None, help="叙事（T4）每次模型调用的耗时，默认同 --llm-ms")
    p.add_argument("--step-gap-ms", type=int, default=200,
                   help="同一用户相邻两次写入的最大间隔；调大让写入持续得久，和叙事生成在时间上重叠")
    p.add_argument("--heavy-workers", type=int, default=0, help="T4 单独的线程数（heavy 池）；0 = 不分池")
    p.add_argument("--read-interval-ms", type=int, default=20)
    p.add_argument("--silence", type=float, default=2)
    p.add_argument("--debounce", type=float, default=2)
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--chaos", action="store_true", help="模拟积压 + 重投：巡检阈值为 0 反复补发，随机重复投递 T1 / T2 / T3")
    p.add_argument("--chaos-interval-ms", type=int, default=100)
    p.add_argument("--chaos-seconds", type=float, default=5)
    q = sub.add_parser("persons")
    q.add_argument("--users", type=int, default=12)
    q.add_argument("--workers", type=int, default=4, help="kristal-worker 进程数，一半 main 一半 heavy")
    q.add_argument("--embedded", type=int, default=0,
                   help="线上的形态：起 N 个 kristal 进程（接口 + 进程内消费），请求轮流打到各实例，不另起 kristal-worker")
    q.add_argument("--reads", type=int, default=10, help="每个用户第一轮里读几轮")
    q.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    os.environ.setdefault("KRISTAL_LOG_DIR", str(ROOT / "logs" / "load_test"))
    from loguru import logger
    logger.remove()  # 压测时只看结果；业务日志太多会拖慢测量
    logger.add(sys.stderr, level="WARNING")
    if os.environ.get("LOAD_TEST_LOG_FILE"):   # 排查用：业务日志写到这个文件（会拖慢测量）
        logger.add(os.environ["LOAD_TEST_LOG_FILE"], level="INFO", enqueue=True)
    return {"delivery": delivery, "pipeline": pipeline, "persons": persons}[args.mode](args)


if __name__ == "__main__":
    sys.exit(main())
