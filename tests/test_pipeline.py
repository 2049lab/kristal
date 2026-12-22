"""生产链路（内存实现 + 假时钟手动驱动）：写入 → T1 → T2 → T3 → T4 → 日 / 月 / 年叙事。

覆盖：多文件同一 thread、尾部静默闭合、重复投递结果不变、覆盖后作废重切、密级变严立即收紧、注销清理。
"""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from kristal.api.capture.items import ItemsBatchRequest
from kristal.api.common import Caller
from kristal.application.container import build_services
from kristal.domain import timeutil
from kristal.domain.errors import DomainError
from kristal.domain.models import Lane
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

BEIJING = timezone(timedelta(hours=8))  # 发生时间写成用户当地（北京）的偏移，不用 Z
ROOT = Path(__file__).resolve().parents[1]
REC = Caller("recorder", "demo", "u_alice", None, "aksk")
START = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)


@pytest.fixture()
def env():
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    return svc, clock, queue, gen


def recording(ext, offset_min, thread="meeting-1", texts=("这周把检索方案定下来。", "我倾向混合检索。")):
    at = (START + timedelta(minutes=offset_min)).astimezone(BEIJING).isoformat()
    segs = [{"time_ms": [i * 5000, i * 5000 + 4000], "sender": {"id": "s1" if i % 2 == 0 else "s2"}, "text": t}
            for i, t in enumerate(texts)]
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": ext, "thread_id": thread, "occurred_at": at, "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101"},
                "participants": [{"id": "s1", "person_id": "p_3", "name": "张总"}, {"id": "s2", "role": "user"}],
                "transcript": {"segments": segs}}}


def write(svc, *items):
    return svc.items.write_batch(REC, ItemsBatchRequest(items=list(items)))["results"]


def rt(svc):
    return svc.ctx.pipeline


def test_recordings_to_life_timeline(env):
    svc, clock, queue, gen = env
    res = write(svc, *[recording(f"rec-{i}", i) for i in range(3)])  # 一段录音拆成 3 个文件
    queue.run_until_idle()
    p = rt(svc)
    segs = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    assert len(segs) == 1 and len(segs[0].sources) == 3  # 和文件边界无关：3 个文件合成一段
    assert "{{p_3}}" in segs[0].text and "{{me}}" in segs[0].text
    items = [svc.ctx.items.get("demo", "u_alice", r["item_id"]) for r in res]
    assert all(i.processing["segmenting"] == "done" and i.observation_id == segs[0].observation_id for i in items)
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    month = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    year = p.memories.get("demo", "u_alice", "life_timeline", "year:2026")
    assert day and month and year and [c["memory_id"] for c in month.data["children"]] == [day.memory_id]
    assert gen.calls.count("life_timeline.day") == 1  # 防抖：同一天只写一次
    changes = svc.observe.changes(REC, None, 200, "c_10001")["changes"]
    assert {"processing.completed", "memory.created"} <= {c["type"] for c in changes}


def test_redelivery_and_overwrite(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rec-a", 0))
    queue.run_until_idle()
    p = rt(svc)
    first = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    rev = p.segments.latest_revision("demo", "u_alice")
    # 重复投递 T1 / T2：结果不变
    p.submit_item(svc.ctx.items.get("demo", "u_alice", r["item_id"]), "redo", salt=":x")
    p.submit_segment("demo", "u_alice", first[0].observation_id, "rt", "redo")
    queue.run_until_idle()
    assert p.segments.latest_revision("demo", "u_alice") == rev
    # 覆盖：旧段作废、新段生成，叙事随之更新
    write(svc, recording("rec-a", 0, texts=("改了内容。",)))
    queue.run_until_idle()
    now = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    assert len(now) == 1 and now[0].segment_id != first[0].segment_id and "改了内容" in now[0].text
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert day.version == 2 and day.sources[0][0] == now[0].segment_id


def test_tail_waits_for_silence(env):
    svc, clock, queue, gen = env
    clock.set(START + timedelta(minutes=1))
    write(svc, recording("rec-live", 0))
    queue.drain()
    p = rt(svc)
    assert p.segments.latest_revision("demo", "u_alice") == 0  # 还没静默满：留在尾部
    queue.run_until_idle()  # 时钟走到静默期满，延迟的 T2 闭合尾部
    assert p.segments.latest_revision("demo", "u_alice") >= 1


def test_visibility_tightened_immediately(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rec-b", 0))
    queue.run_until_idle()
    p = rt(svc)
    from kristal.api.capture.items import SetVisibilityRequest
    svc.items.set_visibility(REC, r["item_id"], SetVisibilityRequest(visibility="once"))
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert day.label.visibility == "once"  # 不等重新生成：立即收紧
    queue.run_until_idle()
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert day.label.visibility == "once" and len(day.label.groups) == 1


def test_delete_user_clears_pipeline(env):
    svc, clock, queue, gen = env
    write(svc, recording("rec-c", 0))
    queue.run_until_idle()
    from kristal.api.platform.admin import UserDeleteRequest
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    p = rt(svc)
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10") is None
    assert p.segments.latest_revision("demo", "u_alice") == 0


def transcript(ext, lines, subtype="transcript.ambient", thread=None):
    """只有转写、没有音频：每句话一条消息（conversation/transcript.*）。lines：(第几分钟, 是不是本人, 文字)。"""
    msgs = [{"id": f"m{i}", "role": "user" if me else "participant",
             "sender": {"id": "s_user"} if me else {"id": "s1", "name": "张总", "person_id": "p_3"},
             "at": (START + timedelta(minutes=minute)).isoformat(), "content": [{"type": "text", "text": text}]}
            for i, (minute, me, text) in enumerate(lines)]
    return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": subtype,
            "external_id": ext, **({"thread_id": thread} if thread else {}),
            "occurred_at": (START + timedelta(minutes=lines[0][0])).isoformat(), "payload": {"messages": msgs}}


def test_transcript_without_audio_goes_through_the_same_pipeline(env):
    svc, clock, queue, gen = env
    [r] = write(svc, transcript("tr-1", [(0, False, "这周把检索方案定下来。"), (1, True, "我倾向混合检索。")]))
    queue.run_until_idle()
    p = rt(svc)
    [seg] = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    assert (seg.kind, seg.subtype) == ("conversation", "transcript.ambient") and seg.attachments == []
    assert "{{p_3}}：这周把检索方案定下来。" in seg.text and "{{me}}：我倾向混合检索。" in seg.text
    assert seg.sources[0]["locator"] == {"message_id": "m0"}
    assert svc.ctx.items.get("demo", "u_alice", r["item_id"]).processing["segmenting"] == "done"
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")  # 和音频一样进人生叙事


def test_transcript_continued_keeps_closed_segments(env):
    """同一个 external_id 续写：原文版本 + 1，但已经闭合的段身份不变、不重新理解，只处理新来的消息。"""
    svc, clock, queue, gen = env
    first = [(0, False, "这周把检索方案定下来。"), (1, True, "我倾向混合检索。")]
    write(svc, transcript("tr-2", first))
    queue.run_until_idle()
    p = rt(svc)
    [old] = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    understood = gen.calls.count("observation.understand")
    clock.set(START + timedelta(hours=2))
    write(svc, transcript("tr-2", first + [(60, True, "下午把对比数据发出来。")]))  # 隔了一小时：另起一段
    queue.run_until_idle()
    segs = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    assert [s.segment_id for s in segs][0] == old.segment_id and len(segs) == 2
    assert gen.calls.count("observation.understand") == understood + 1


# ---------------- 上下文包 ----------------

AS = Caller("assistant", "demo", "u_alice", None, "aksk")


def ctx_query(svc, caller, **body):
    from kristal.api.memory.context import ContextQueryRequest
    return svc.context.query(caller, ContextQueryRequest.model_validate(body))


WEEK = {"from": "2026-11-04T00:00:00+08:00", "to": "2026-11-12T00:00:00+08:00"}


def test_context_query_owner_and_rendering(env):
    svc, clock, queue, gen = env
    write(svc, recording("rec-q", 0))
    queue.run_until_idle()
    pkg = ctx_query(svc, REC, time_range=WEEK)
    assert pkg["complete"] and pkg["recipe"] == "default" and pkg["withheld"] == []
    assert [s["memory_type"] for s in pkg["sections"]] == ["life_timeline", "social_graph"]
    sec, sg_sec = pkg["sections"]
    [m] = sec["memories"]
    [sg_m] = sg_sec["memories"]
    assert sec["memory_type"] == "life_timeline" and sec["complete"] and sg_sec["complete"]
    assert m["data"]["level"] == "day" and m["data"]["period"] == "2026-11-10" and "children" not in m["data"]
    assert m["sources"][0]["items"][0]["owner_app_name"] and m["sources_total"] == 1
    assert m["visibility"] == "app" and m["time_range"][0] == "2026-11-10T02:00:00+00:00"   # 服务写出的时间是 UTC
    audits = svc.ctx.audits.list("demo", "u_alice", None, 5)
    assert audits[0]["action"] == "context.query" and audits[0]["resources"] == [m["memory_id"], sg_m["memory_id"]]


def test_context_withheld_ticket_flow(env):
    svc, clock, queue, gen = env
    write(svc, recording("rec-w", 0))
    queue.run_until_idle()
    [p] = svc.ctx.permissions.of_user("demo", "u_alice")  # mock 数据：录音机把会议录音共享给助理
    p.level = "once"
    svc.ctx.permissions.save(p)
    pkg = ctx_query(svc, AS, time_range=WEEK, access={"session_id": "s1"})
    assert not pkg["complete"] and pkg["sections"][0]["memories"] == [] and not pkg["sections"][0]["complete"]
    [w] = pkg["withheld"]
    assert (w["owner_app_id"], w["kind"], w["subtype"], w["count"]) == ("recorder", "media", "recording.meeting", 1)
    from kristal.api.access.authorization import ApproveRequest, TicketReadRequest
    svc.authorization.approve(AS, ApproveRequest.model_validate({"level": "once",
                                                                 "grants": [{"ticket": w["ticket"], "all": True}]}))
    again = svc.authorization.ticket_read(AS, w["ticket"], TicketReadRequest())
    assert again["complete"] and len(again["sections"][0]["memories"]) == 1
    from kristal.domain.errors import DomainError
    with pytest.raises(DomainError) as e:  # “仅一次”用完
        svc.authorization.ticket_read(AS, w["ticket"], TicketReadRequest())
    assert e.value.code == "ticket_expired"


def test_context_recipe_levels_and_segments(env):
    svc, clock, queue, gen = env
    write(svc, recording("rec-r", 0))
    queue.run_until_idle()
    from kristal.api.objects import AppProfile
    svc.config.put_profile(REC, AppProfile.model_validate({"context_recipes": {"letter": {
        "include_segments": True, "types": {"life_timeline": {"limit": 5, "params": {"levels": ["month", "year"]}}}}}}))
    pkg = ctx_query(svc, REC, recipe="letter", time_range=WEEK)
    levels = [m["data"]["level"] for m in pkg["sections"][0]["memories"]]
    assert sorted(levels) == ["month", "year"]
    assert pkg["segments"] and "{{" not in pkg["segments"][0]["text"]
    from pydantic import ValidationError

    from kristal.domain.errors import DomainError
    with pytest.raises(DomainError) as e:
        ctx_query(svc, REC, recipe="nope")
    assert e.value.http_status == 400
    for bad in ({"from": "2026-11-12T00:00:00Z", "to": "2026-11-01T00:00:00Z"},   # 倒置
                {"from": "2026-11-01T00:00:00+08:00", "to": "2026-10-31T16:00:00Z"},  # 同一刻（偏移不同）
                {"from": "2026-11-01T00:00:00"}):  # 不带时区（HTTP 层是 400 invalid_request，见 test_api_e2e）
        with pytest.raises(ValidationError):
            ctx_query(svc, REC, time_range=bad)


def test_context_without_pipeline_returns_empty_sections():
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test")
    pkg = ctx_query(svc, REC)
    assert pkg["complete"] and pkg["sections"] == [
        {"memory_type": "life_timeline", "complete": True, "memories": []},
        {"memory_type": "social_graph", "complete": True, "memories": []},
    ]


def test_sweeper_resubmits_lost_signals(env):
    """巡检：卡住的原文重投 T1、落后的游标重投 T3、超时的脏单元重投 T4；同一分片的租约同时只有一个实例拿到。"""
    svc, clock, queue, gen = env
    from kristal.application.pipeline.sweeper import Sweeper
    from kristal.infrastructure.memory.pipeline import MemoryLocker
    p = rt(svc)
    [r] = write(svc, recording("rec-s", 0))
    queue.sent.clear()
    item = svc.ctx.items.get("demo", "u_alice", r["item_id"])
    p.dispatcher.dedup.release(f"item:{item.item_id}:{item.version}")  # 信号丢了：便签不在队列里，去重键也过期了

    class Source:
        def stuck_items(self, shard, before_ms, limit):
            return [item] if shard == 0 else []

        def touch_items(self, item_ids):
            pass

        seen: dict = {}

        def lagging_users(self, shard, consumer, limit, closed_before=None):
            if shard == 0:
                Source.seen[consumer] = closed_before
            return [("demo", "u_alice")] if shard == 0 else []

        def stale_dirty(self, shard, before_ms, limit):
            return [("demo", "u_alice", "life_timeline", "day:2026-11-10")] if shard == 0 else []

    locker = MemoryLocker()
    sw = Sweeper(p, Source(), locker)
    held = locker.acquire("sweep:0", 60)
    assert sw.sweep_shard(0) == {}  # 别的实例持有租约
    held.release()
    # 落后的：两种内置记忆类型的 T3 游标 + 各自的后续任务游标（life_timeline.assign、social_graph.extract），共 4 个
    assert sw.sweep_shard(0) == {"stuck": 1, "lagging": 4, "dirty": 1}
    assert {t.name for t, _ in queue.sent} == {"item.process", "memory.consume", "memory.build",
                                               "life_timeline.assign", "social_graph.extract"}
    # 补发固定走批量车道；T4 和后续任务在耗时池里，所以是 heavy-bulk
    assert {t.name: t.queue for t, _ in queue.sent} == {"item.process": "bulk", "memory.consume": "bulk",
                                                        "memory.build": "heavy-bulk",
                                                        "life_timeline.assign": "heavy-bulk",
                                                        "social_graph.extract": "heavy-bulk"}
    assert Sweeper(p, Source(), MemoryLocker()).sweep_all()["stuck"] == 1
    # 归事件和社交图谱提取本来就延迟投递：只有落后的段闭合超过“延迟 + 宽限”才补投；T3 的游标不设门槛
    import time as _t
    from kristal.domain import timeutil as _tu
    assert Source.seen["life_timeline"] is None and Source.seen["social_graph"] is None
    cut = _tu.parse(Source.seen["life_timeline.assign"]).timestamp()
    delay = p.models.get("life_timeline").followups["life_timeline.assign"]
    assert abs((_t.time() - cut) - (delay + 600)) < 30


def _status(svc, item_id):
    return svc.ctx.items.get("demo", "u_alice", item_id).processing["segmenting"]


def _completed(svc, item_id):
    return [c for c in svc.observe.changes(REC, None, 200, "c_10001")["changes"]
            if c["type"] == "processing.completed" and c.get("item_id") == item_id]


def test_duplicate_t1_after_done_changes_nothing(env):
    """同版本的重复 T1（巡检补发、消息重投）落在已完成的原文上：状态不变、不再唤醒 T2、不重复通知。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rec-dup", 0))
    queue.run_until_idle()
    p = rt(svc)
    assert _status(svc, r["item_id"]) == "done"
    notices, sent = len(_completed(svc, r["item_id"])), len(queue.sent)
    for n in range(3):
        p.submit_item(svc.ctx.items.get("demo", "u_alice", r["item_id"]), "dup", salt=f":dup{n}")
        queue.run_until_idle()
        assert _status(svc, r["item_id"]) == "done"
    assert [t.name for t, _ in queue.sent[sent:]] == ["item.process"] * 3
    assert len(_completed(svc, r["item_id"])) == notices


def test_duplicate_t1_while_running_only_wakes_t2(env):
    """原文还在尾部缓冲（处理中）时来了重复 T1：不动原文，只补一张 T2（T2 的便签可能丢了）。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(minutes=1))
    [r] = write(svc, recording("rec-run", 0))
    queue.drain()
    p = rt(svc)
    before = svc.ctx.items.get("demo", "u_alice", r["item_id"])
    assert before.processing["segmenting"] == "running" and before.received_version == 1
    sent = len(queue.sent)
    p.submit_item(before, "dup", salt=":dup")
    queue.drain()
    assert svc.ctx.items.get("demo", "u_alice", r["item_id"]) == before
    assert [(t.name, d) for t, d in queue.sent[sent:]][:2] == [("item.process", 0), ("observation.segment", 0)]
    queue.run_until_idle()
    assert _status(svc, r["item_id"]) == "done" and len(_completed(svc, r["item_id"])) == 1


def test_t2_settles_items_left_running(env):
    """已经收进闭合段、却停在 running 的原文（旧版本的重复 T1 留下的）：下一次 T2 把它改回 done。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rec-left", 0))
    queue.run_until_idle()
    p = rt(svc)
    it = svc.ctx.items.get("demo", "u_alice", r["item_id"])
    it.processing["segmenting"] = "running"
    svc.ctx.items.put(it)
    rev = p.segments.latest_revision("demo", "u_alice")
    p.submit_segment("demo", "u_alice", it.observation_id, Lane.RT, "heal")
    queue.run_until_idle()
    assert _status(svc, r["item_id"]) == "done" and p.segments.latest_revision("demo", "u_alice") == rev


def test_t1_only_writes_its_own_fields(env):
    """T1 读出原文到写回之间别处改了这条原文（如改密级，版本不变）：T1 只推进分段状态，不拿旧的整行盖回去。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rec-race", 0))
    p = rt(svc)
    select, hit = p.profiles.select, []

    def racing(item):
        if not hit:
            hit.append(1)
            cur = svc.ctx.items.get("demo", "u_alice", item.item_id)
            cur.visibility = "once"
            assert svc.ctx.items.update(cur, cur.version)
        return select(item)

    p.profiles.select = racing
    queue.run_until_idle()
    it = svc.ctx.items.get("demo", "u_alice", r["item_id"])
    assert hit and it.visibility == "once" and it.processing["segmenting"] == "done"


def test_sweeper_does_not_amplify_a_backlog(env):
    """积压时巡检分不清“便签丢了”和“便签在排队”：在排队的不再补；补过的刷新时间、过一个周期才会再命中；
    补的便签走批量车道；分片租约到期才让出（每个分片全集群一个周期只查一次）。"""
    svc, clock, queue, gen = env
    from kristal.application.pipeline.sweeper import Sweeper
    from kristal.infrastructure.memory.pipeline import MemoryLocker
    p = rt(svc)
    [r] = write(svc, recording("rec-backlog", 0))  # T1 的便签还在队列里排队
    item = svc.ctx.items.get("demo", "u_alice", r["item_id"])
    queue.sent.clear()
    touched = []

    class Source:
        fail = False

        def stuck_items(self, shard, before_ms, limit):
            if self.fail:
                raise RuntimeError("db down")
            return [item] if shard in (0, 1) else []

        def touch_items(self, item_ids):
            touched.append(list(item_ids))

        def lagging_users(self, shard, consumer, limit, closed_before=None):
            return []

        def stale_dirty(self, shard, before_ms, limit):
            return []

    src = Source()
    sw = Sweeper(p, src, MemoryLocker())
    assert sw.sweep_shard(0)["stuck"] == 1
    assert queue.sent == [] and touched == [[item.item_id]]  # 原来那张还在排队：不再补一张；时间照样刷新
    assert sw.sweep_shard(0) == {}  # 租约没到期：这个分片本周期不再查
    p.dispatcher.dedup.release(f"item:{item.item_id}:{item.version}")  # 便签真丢了（去重键过期）
    assert sw.sweep_shard(1)["stuck"] == 1
    [(task, delay)] = queue.sent
    assert task.name == "item.process" and task.lane is Lane.BULK and task.dedup == f"item:{item.item_id}:1"
    src.fail = True
    with pytest.raises(RuntimeError):
        sw.sweep_shard(2)
    src.fail = False
    assert sw.sweep_shard(2) == {"stuck": 0, "lagging": 0, "dirty": 0}  # 查失败的分片立即让出租约


def test_write_backpressure_per_user(env):
    """按用户每分钟计数：超过软上限照常保存、T1 走批量车道；超过硬上限整批 429 不保存；别的用户、下一分钟不受影响。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    p.config = replace(p.config, write_soft_per_minute=3, write_hard_per_minute=5)
    clock.set(START + timedelta(minutes=30, seconds=15))
    queue.sent.clear()
    write(svc, recording("bp-1", 0, thread="t1"), recording("bp-2", 1, thread="t2"))  # 累计 2：实时车道
    assert [t.lane for t, _ in queue.sent if t.name == "item.process"] == [Lane.RT, Lane.RT]
    queue.sent.clear()
    write(svc, recording("bp-3", 2, thread="t3"), recording("bp-4", 3, thread="t4"))  # 累计 4 > 3：照常保存、批量车道
    assert [t.lane for t, _ in queue.sent if t.name == "item.process"] == [Lane.BULK, Lane.BULK]
    assert svc.ctx.items.find("demo", "u_alice", "recorder", "media", "bp-4") is not None
    with pytest.raises(DomainError) as e:
        write(svc, recording("bp-5", 4, thread="t5"), recording("bp-6", 5, thread="t6"))  # 累计 6 > 5：整批拒绝
    assert e.value.http_status == 429 and e.value.code == "rate_limited" and e.value.details["retry_after"] == 45
    assert svc.ctx.items.find("demo", "u_alice", "recorder", "media", "bp-5") is None
    bob = Caller("recorder", "demo", "u_bob", None, "aksk")
    svc.items.write_batch(bob, ItemsBatchRequest(items=[transcript("bob-1", [(0, True, "你好")])]))  # 别的用户照常
    clock.advance(60)  # 下一分钟：重新计数
    queue.sent.clear()
    write(svc, recording("bp-5", 4, thread="t5"))
    assert [t.lane for t, _ in queue.sent if t.name == "item.process"] == [Lane.RT]


def test_rate_limited_response_carries_retry_after():
    from fastapi.testclient import TestClient
    from kristal.domain.errors import rate_limited
    from kristal.starter.config import Settings
    from kristal.starter.web.app import create_app
    app = create_app(Settings(_env_file=None, mock_data_dir=None))  # 不读本机 .env（里面有真实基建和 KMS 引用）

    @app.get("/_probe_429")
    def probe():
        raise rate_limited("写入太多", retry_after=37)

    r = TestClient(app).get("/_probe_429")
    body = r.json()
    assert r.status_code == 429 and r.headers["Retry-After"] == "37"
    assert body["code"] == 42901 and body["data"]["error"] == "rate_limited" and body["data"]["details"]["retry_after"] == 37


def test_dispatcher_branches():
    from kristal.application.pipeline.tasks import Dispatcher, TaskConfig, TaskHandler
    from kristal.domain.ports import RateLimited, Task
    from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
    clock = ManualClock(START)
    queue = LocalTaskQueue(clock)
    locker = MemoryLocker()
    d = Dispatcher(queue, MemoryDedup(), locker, MemoryCounter(), TaskConfig(max_failures=3))
    queue.bind(d.handle)
    calls, poisoned = [], []

    class H(TaskHandler):
        name = "t"

        def lock_key(self, task):
            return "k"

        def run(self, task):
            calls.append(task.args["mode"])
            if task.args["mode"] == "limited" and len(calls) == 1:
                raise RateLimited("x")
            if task.args["mode"] == "boom":
                raise RuntimeError("x")

        def on_poison(self, task, error):
            poisoned.append(task.dedup)

    d.register(H())
    assert d.submit(Task("t", {"mode": "ok"}, "a")) and not d.submit(Task("t", {"mode": "ok"}, "a"))  # 去重
    held = locker.acquire("k", 60)
    queue.drain()
    assert calls == [] and 2.5 <= queue.sent[-1][1] <= 5  # 锁忙：延迟约 5 秒重投（带抖动）
    held.release()
    queue.run_until_idle()
    assert calls == ["ok"]
    calls.clear()
    d.submit(Task("t", {"mode": "limited"}, "b"))
    queue.run_until_idle()
    assert calls == ["limited", "limited"]  # 限速：延迟重投后成功，不计失败
    d.submit(Task("t", {"mode": "boom"}, "c"))
    queue.run_until_idle()
    assert poisoned == ["c"] and calls.count("boom") == 3  # 失败 3 次标记失败，不再重投
    d.handle(Task("unknown", {}, "z"))  # 未知任务：丢弃不抛

    class Broken(LocalTaskQueue):
        def send(self, task, delay_seconds=0):
            raise RuntimeError("mq down")

    d2 = Dispatcher(Broken(clock), d.dedup, locker, MemoryCounter())
    assert not d2.submit(Task("t", {"mode": "ok"}, "e")) and d.dedup.claim("e", 10)  # 没投出去：去重键已放掉


def test_mock_story_end_to_end(env):
    """mock_data/story.json：多文件合段、乱序到达、闲聊、覆盖 → 3 天 + 1 月 + 1 年的叙事，上下文包按时间排列。"""
    svc, clock, queue, gen = env
    from kristal.infrastructure.mock.story import load_story
    story = load_story(ROOT / "tests" / "fixtures" / "mock_data" / "story.json")
    clock.set(datetime(2026, 11, 12, 1, 0, tzinfo=timezone.utc))
    p = rt(svc)
    *steps, overwrite = story["steps"]
    for step in steps:
        res = write(svc, *step["items"])
        assert all(r["status"] in ("accepted", "updated") for r in res), res
        queue.run_until_idle()
    [old_review] = [s for s in p.segments.on_day("demo", "u_alice", date(2026, 11, 11)) if "九个点" in s.text]
    day_v = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-11").version
    # 覆盖写入：旧段立即作废，新内容进尾部缓冲；静默期内这一天还有素材线没收完，当天叙事不写半截
    res = write(svc, *overwrite["items"])
    assert [r["status"] for r in res] == ["updated"]
    for _ in range(5):  # 走过写入防抖、T2，但还在尾部静默期（10 分钟）内
        clock.advance(60)
        queue.drain()
    assert p.segments.get_many("demo", "u_alice", [old_review.segment_id])[0].superseded
    assert not any("二十毫秒" in s.text for s in p.segments.on_day("demo", "u_alice", date(2026, 11, 11)))
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-11").version == day_v
    queue.run_until_idle()
    segs = p.segments.between("demo", "u_alice", datetime(2026, 11, 8, tzinfo=timezone.utc),
                              datetime(2026, 11, 13, tzinfo=timezone.utc))
    assert len(segs) == 5  # 周会 3 个文件合成 1 段、电话乱序 2 个文件合成 1 段、午饭、评审（覆盖后）、散步
    meeting = next(s for s in segs if len(s.sources) == 3)
    call = next(s for s in segs if s.subtype == "recording.call")
    assert len(call.sources) == 2 and call.text.index("降温") < call.text.index("粤菜馆")  # 按发生时间，不按到达顺序
    review = next(s for s in segs if "二十毫秒" in s.text)
    assert review.segment_id != old_review.segment_id  # 覆盖后的新段替代了旧段
    assert p.segments.get_many("demo", "u_alice", [old_review.segment_id])[0].superseded
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-11").version == day_v + 1  # 收完后只重写一次
    assert "{{p_3}}" in meeting.text and "{{p_6}}" in call.text
    for day in story["expect"]["days"]:
        assert p.memories.get("demo", "u_alice", "life_timeline", f"day:{day}") is not None
    month = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    assert len(month.data["children"]) == 3
    pkg = ctx_query(svc, REC, time_range={"from": "2026-11-09T00:00:00+08:00", "to": "2026-11-12T00:00:00+08:00"})
    periods = [m["data"]["period"] for m in pkg["sections"][0]["memories"]]
    assert periods == story["expect"]["days"]
    mems = pkg["sections"][0]["memories"]
    assert all("{{" not in m["content"] for m in mems)
    first = mems[0]
    assert "张三" in first["content"] and "{{p_3}}" in first["content_template"]  # 读取时按人物当前的名字渲染
    assert {"person_id": "p_3", "name": "张三", "confirmed": True} in first["mentions"]


# ---------------- 各时区的用户体验一致（concepts · 时间和时区） ----------------

def local_rec(ext, at: datetime, texts, thread=None):
    """一段录音：at 是用户当地的时间（带用户所在地的偏移），句子每隔 20 秒一句。"""
    segs = [{"time_ms": [i * 20000, i * 20000 + 15000], "sender": {"id": "s1" if i % 2 == 0 else "s2"}, "text": t}
            for i, t in enumerate(texts)]
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": ext, "thread_id": thread or ext, "occurred_at": at.isoformat(), "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101"},
                "participants": [{"id": "s1", "person_id": "p_3", "name": "张总"}, {"id": "s2", "role": "user"}],
                "transcript": {"segments": segs}}}


def _local_story(svc, clock, queue, offset):
    """同一套当地作息：11-10 早上 8 点开会、晚上 23:40 打电话（跨零点）、11-11 早上 7:30 开始录（还在录）。
    返回各个时刻能观察到的结果，用来和别的时区比。"""
    tz = timeutil.tz(offset)
    at = lambda d, h, m=0: datetime(2026, 11, d, h, m, tzinfo=tz)  # noqa: E731
    p, out = rt(svc), {}
    clock.set(at(10, 9))
    write(svc, local_rec("morning", at(10, 8), ["早上先过一下检索方案。", "我倾向混合检索。"]))
    queue.run_until_idle()
    clock.set(at(11, 0, 30))
    write(svc, local_rec("late-call", at(10, 23, 40), ["这么晚还在加班？", "快好了，马上睡。"] * 3))
    queue.run_until_idle()
    clock.set(at(11, 7, 31))
    write(svc, local_rec("next-morning", at(11, 7, 30), ["早，今天先把排期定了。", "好。"]))
    for _ in range(4):  # 走过写入防抖和 T2，但还没静默满：11-11 的素材线还开着
        clock.advance(60)
        queue.drain()
    st = {u["period"]: u for u in lt_status(svc, REC, periods=["2026-11-10", "2026-11-11"])["units"]}
    out["while_recording"] = {d: (u["state"], u["waiting_material"]) for d, u in st.items()}
    out["user_offset"] = p.user_offset("demo", "u_alice")
    queue.run_until_idle()
    out["days"] = {d: [s.title for s in p.segments.on_day("demo", "u_alice", date(2026, 11, d))] for d in (9, 10, 11, 12)}
    out["day_versions"] = {d: (m.version if (m := p.memories.get("demo", "u_alice", "life_timeline", f"day:2026-11-{d}"))
                               else None) for d in (9, 10, 11, 12)}
    out["late_call_day"] = next(s.local_day for s in p.segments.on_day("demo", "u_alice", date(2026, 11, 10))
                                if "加班" in s.text).isoformat()
    me = svc.ctx.people.repo.me("demo", "u_alice").person_id
    out["profile_snapshots"] = [s.as_of for s in svc.ctx.people.repo.snapshots_of("demo", "u_alice", me)]
    # 用户当地的这一天（读取方按用户的时区给 time_range）：取到的就是这一天的叙事
    day10 = {"from": at(10, 0).isoformat(), "to": at(11, 0).isoformat()}
    out["list_day10"] = [m["data"]["period"] for m in lt_list(svc, REC, time_range=day10)["memories"]]
    return out


EXPECTED_LOCAL_STORY = {
    # 还在录的那一天：还没有段（尾部没闭合），但标着在等素材；前一天不受影响
    "while_recording": {"2026-11-10": ("ready", False), "2026-11-11": ("none", True)},
    # mock 标题里是这一段的当地时间：各时区都是用户自己的 08:00、23:40、07:30
    "days": {9: [], 10: ["media/recording.meeting 08:00–08:00", "media/recording.meeting 23:40–23:41"],
             11: ["media/recording.meeting 07:30–07:30"], 12: []},
    "day_versions": {9: None, 10: 2, 11: 1, 12: None},
    "late_call_day": "2026-11-10",
    "profile_snapshots": ["2026-11-10", "2026-11-11"],
    "list_day10": ["2026-11-10"],
}


@pytest.mark.parametrize("offset", ["+08:00", "+09:00", "+05:45", "+00:00", "-05:00", "-08:00", "+14:00", "-12:00"])
def test_every_time_zone_gets_the_same_days(env, offset):
    """同样的当地作息，北京、东京、加德满都、伦敦、纽约、洛杉矶、最东、最西的用户：
    段挂到的日子、叙事写了几版、素材线还开着时挡住哪一天、画像快照的日子、按当地日期读到的叙事都一样。
    修复前：洛杉矶 23:40 的电话会被挂到北京时间的第二天；北京用户第二天早上的录音会挡住前一天的叙事。"""
    svc, clock, queue, gen = env
    got = _local_story(svc, clock, queue, offset)
    assert got.pop("user_offset") == offset  # 用户现在的时区 = 最近一段素材的时区
    assert got == EXPECTED_LOCAL_STORY


def test_traveller_days_follow_where_they_are(env):
    """出差：11-10 晚上在北京聊天，飞到洛杉矶后（当地还是 11-10）又录了一段，11-11 早上在洛杉矶再录。
    在哪就按哪的时区算：前两段都是 11-10，“今天”跟着换成洛杉矶的日期。"""
    svc, clock, queue, gen = env
    bj, la = timeutil.tz("+08:00"), timeutil.tz("-08:00")
    p = rt(svc)
    clock.set(datetime(2026, 11, 10, 21, 30, tzinfo=bj))
    chat = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": "trip-chat", "occurred_at": "2026-11-10T21:00:00+08:00", "payload": {"messages": [
                {"id": "m1", "role": "user", "at": "2026-11-10T21:00:00+08:00", "content": [{"type": "text", "text": "要登机了"}]},
                {"id": "m2", "role": "participant", "at": "2026-11-10T21:00:05+08:00", "content": [{"type": "text", "text": "一路平安"}]}]}}
    assert write(svc, chat)[0]["status"] == "accepted"
    queue.run_until_idle()
    assert p.user_offset("demo", "u_alice") == "+08:00"
    clock.set(datetime(2026, 11, 10, 19, 0, tzinfo=la))  # 北京 11-11 11:00
    write(svc, local_rec("la-dinner", datetime(2026, 11, 10, 18, 0, tzinfo=la), ["落地了，先吃饭。", "好。"]))
    queue.run_until_idle()
    assert p.user_offset("demo", "u_alice") == "-08:00"
    clock.set(datetime(2026, 11, 11, 9, 0, tzinfo=la))
    write(svc, local_rec("la-morning", datetime(2026, 11, 11, 8, 0, tzinfo=la), ["早上开会。", "好。"]))
    queue.run_until_idle()
    days = {d: sorted(s.kind for s in p.segments.on_day("demo", "u_alice", date(2026, 11, d))) for d in (10, 11)}
    assert days == {10: ["conversation", "media"], 11: ["media"]}
    day10 = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert len(day10.sources) == 2 and p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-11")


def test_z_times_count_as_utc(env):
    """发生时间写成 Z（不说明用户在哪个时区）：按 UTC 算日期。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("legacy", 0))
    rec = svc.ctx.items.get("demo", "u_alice", r["item_id"])  # 写入后、T1 之前把存储里的时间改成 Z 写法
    svc.ctx.items.update(replace(rec, occurred_at="2026-11-10T01:30:00Z"), rec.version)
    queue.run_until_idle()
    [seg] = rt(svc).segments.on_day("demo", "u_alice", date(2026, 11, 10))
    assert seg.utc_offset == "+00:00" and seg.start_at == datetime(2026, 11, 10, 1, 30, tzinfo=timezone.utc)
    assert rt(svc).memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")


def test_extension_without_touching_orchestration(env):
    """扩展不改编排：只注册一个新的清洗规则包（对话）和一个新的记忆类型（每日话题），T1–T4、上下文包都不改。"""
    svc, clock, queue, gen = env
    from dataclasses import replace

    from pydantic import BaseModel

    from kristal.domain import timeutil
    from kristal.domain.access.labels import PermissionGroup
    from kristal.domain.memory.base import MemoryModel
    from kristal.domain.memory.model import BuildInput, InputSegment, MemoryDraft
    from kristal.domain.models import Kind
    from kristal.domain.observation.kinds.audio import audio_profile
    from kristal.domain.observation.kinds.common import TimelineRenderer
    from kristal.domain.observation.model import Unit
    from kristal.domain.observation.strategies import UnitExtractor

    class MessageUnits(UnitExtractor):  # 新 kind 只写自己的展开
        def extract(self, item):
            out = []
            for m in item.payload.get("messages", []):
                at = timeutil.parse(m["at"])
                out.append(Unit(item.item_id, item.version, {"message_id": m["id"]}, at, None,
                                tuple(m.get("content") or []), PermissionGroup.of(item), "+08:00",
                                timeutil.parse(item.updated_at), speaker="me" if m["role"] == "user" else "p_2",
                                role=m["role"]))
            return out

    p = rt(svc)
    p.models.get("life_timeline").sources = ("*/*",)   # 这里测的是扩展点；线上人生叙事目前只读录音场景
    p.profiles.register(replace(audio_profile(gen), name="ticket", selector="conversation/support.ticket",
                                units=MessageUnits(), renderer=TimelineRenderer(merge_speaker=False),
                                accepts=lambda item: item.kind is Kind.CONVERSATION))

    class TopicParams(BaseModel):
        pass

    class DailyTopics(MemoryModel):  # 新记忆类型：每天聊过的话题数，只写自己特有的部分
        memory_type = "x_daily_topics"
        params_model = TopicParams
        debounce_seconds = 5

        def affected_units(self, changes):
            return {f"day:{timeutil.local_day(c.start_at, c.utc_offset)}" for c in changes}

        def gather(self, key, unit, reader):
            day = datetime.fromisoformat(unit[4:]).date()
            return BuildInput(key, unit, primary=tuple(InputSegment.of(f"c{i}", s, "", "")
                                                       for i, s in enumerate(reader.segments_on_day(key, day))))

        def generate(self, inp, gen, trace="-"):
            if inp.empty:
                return []
            segs = inp.primary
            return [MemoryDraft(f"聊了 {len(segs)} 个话题", {"count": len(segs)}, segs[0].start_at, segs[-1].end_at,
                                tuple((s.segment_id, 1.0) for s in segs), level="day")]

        def routes(self):
            return []

        def order(self, records):
            return records

        def present(self, record, render):
            return dict(record.data)

    p.models.register(DailyTopics())
    conv = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "support.ticket",
            "external_id": "ext-chat", "occurred_at": "2026-11-10T11:00:00+08:00", "payload": {"messages": [
                {"id": "m1", "role": "user", "at": "2026-11-10T11:00:00+08:00", "content": [{"type": "text", "text": "在吗"}]},
                {"id": "m2", "role": "assistant", "at": "2026-11-10T11:00:05+08:00",
                 "content": [{"type": "text", "text": "在"}]}]}}
    svc.items.write_batch(AS, ItemsBatchRequest(items=[conv]))
    queue.run_until_idle()
    seg = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    assert len(seg) == 1 and seg[0].kind == "conversation" and len(seg[0].entries) == 2
    topics = p.memories.get("demo", "u_alice", "x_daily_topics", "day:2026-11-10")
    life = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert topics.data == {"count": 1} and life is not None  # 同一份段，两种记忆各自生成


def test_lock_renewed_while_task_runs():
    """模型调用慢、任务超过锁 TTL 时后台续锁：执行期间别的实例拿不到同一个对象的锁。"""
    import threading
    import time as _time

    from kristal.application.pipeline.tasks import Dispatcher, TaskConfig, TaskHandler
    from kristal.domain.ports import Task
    from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
    locker = MemoryLocker()
    d = Dispatcher(LocalTaskQueue(ManualClock(START)), MemoryDedup(), locker, MemoryCounter(),
                   TaskConfig(lock_ttl=1, renew_every=0.1))  # 续锁间隔远小于 TTL：机器繁忙时也留出余量
    seen = []

    class Slow(TaskHandler):
        name = "slow"

        def lock_key(self, task):
            return "obj"

        def run(self, task):
            _time.sleep(1.5)

    d.register(Slow())
    t = threading.Thread(target=d.handle, args=(Task("slow", {}, "s"),))
    t.start()
    _time.sleep(1.2)  # 已经超过锁的 TTL
    seen.append(locker.acquire("obj", 1))
    t.join()
    assert seen == [None]
    assert locker.acquire("obj", 1) is not None  # 任务结束后释放


def test_bulk_import_generates_in_bounded_runs(env):
    """存量导入：一条素材线一次到了 30 段的素材，每次 T2 最多生成 20 段，其余放回尾部立即再排，最终全部生成。"""
    svc, clock, queue, gen = env
    from kristal.application.pipeline import segmentation
    files = [recording(f"bulk-{i}", i * 10, thread="bulk") for i in range(30)]  # 间隔 10 分钟 > GAP：各自一段
    p = rt(svc)
    sizes, commit = [], p.segments.commit
    p.segments.commit = lambda batch: (sizes.append(len(batch.new_segments)), commit(batch))[1]
    res = write(svc, *files)
    queue.run_until_idle()
    segs = p.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=5))
    assert len(segs) == 30 and max(sizes) == segmentation.MAX_DRAFTS_PER_RUN and sizes[:2] == [20, 9]
    assert all(svc.ctx.items.get("demo", "u_alice", r["item_id"]).processing["segmenting"] == "done" for r in res)


def test_submit_many_batches_and_releases_on_failure():
    from kristal.application.pipeline.tasks import Dispatcher
    from kristal.domain.ports import Task
    from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
    clock = ManualClock(START)

    class Recording(LocalTaskQueue):
        batches = []

        def send_many(self, tasks):
            self.batches.append([t.dedup for t in tasks])

    q = Recording(clock)
    dedup = MemoryDedup()
    d = Dispatcher(q, dedup, MemoryLocker(), MemoryCounter())
    dedup.claim("k3", 60)  # 已在途
    n = d.submit_many([Task("t", {}, f"k{i}") for i in range(8)])
    assert n == 7 and q.batches == [[f"k{i}" for i in range(8) if i != 3]]  # 一次批量发送，并发去重后保持顺序
    assert d.submit_many([Task("t", {}, "k0")]) == 0  # 都在途：不发送

    class Broken(LocalTaskQueue):
        def send_many(self, tasks):
            raise RuntimeError("mq down")

    d2 = Dispatcher(Broken(clock), dedup, MemoryLocker(), MemoryCounter())
    assert d2.submit_many([Task("t", {}, f"x{i}") for i in range(5)]) == 0
    assert all(dedup.claim(f"x{i}", 60) for i in range(5))  # 失败时这批的去重键都放掉了，巡检或下次信号能再投


def test_drill_down_year_month_day_segments(env):
    """逐级下钻：年 → 月 → 日 → Segment，每一级按上一级 beats 里的 ID 取；每一级都有人物速写和关键节点。"""
    svc, clock, queue, gen = env
    from kristal.infrastructure.mock.story import load_story
    story = load_story(ROOT / "tests" / "fixtures" / "mock_data" / "story.json")
    clock.set(datetime(2026, 11, 12, 1, 0, tzinfo=timezone.utc))
    for step in story["steps"]:
        write(svc, *step["items"])
        queue.run_until_idle()
    year_range = {"from": "2026-01-01T00:00:00+08:00", "to": "2027-01-01T00:00:00+08:00"}
    year = lt_list(svc, REC, time_range=year_range, levels=["year"])["memories"]
    assert [m["data"]["level"] for m in year] == ["year"]
    beat = year[0]["data"]["beats"][0]
    assert beat["periods"] == ["2026-11"] and "portrait" in year[0]["data"]
    month = lt_get(svc, REC, memory_ids=beat["memory_ids"])["memories"]
    assert [m["data"]["period"] for m in month] == ["2026-11"]
    toc = month[0]["data"]["children"]  # 月的目录：每一天一行
    assert [c["period"] for c in toc] == story["expect"]["days"] and all(c["logline"] for c in toc)
    day_ids = [c["memory_id"] for c in toc]
    days = lt_get(svc, REC, memory_ids=day_ids)["memories"]
    assert [m["data"]["period"] for m in days] == story["expect"]["days"]  # 按请求的顺序
    assert [m["memory_id"] for m in lt_get(svc, REC, memory_ids=day_ids[::-1])["memories"]] == day_ids[::-1]
    by_period = lt_get(svc, REC, periods=[story["expect"]["days"][0], "2026-11", "2026", "2026-12-01"])["memories"]
    assert [m["memory_id"] for m in by_period] == [day_ids[0], month[0]["memory_id"], year[0]["memory_id"]]
    pkg = lt_get(svc, REC, memory_ids=[days[0]["memory_id"]], include_segments=True)
    seg_ids = {s["segment_id"] for s in pkg["segments"]}
    assert seg_ids and all(set(b["segment_ids"]) <= seg_ids for b in pkg["memories"][0]["data"]["beats"])
    # 不是人生叙事的 ID、不存在的 ID 都当作不存在
    assert lt_get(svc, REC, memory_ids=["mem_nope"])["memories"] == []
    # context:query 不再承载人生叙事的参数化查询
    from pydantic import ValidationError
    for gone in ({"types": {"life_timeline": {"params": {"levels": ["year"]}}}}, {"memory_ids": day_ids}):
        with pytest.raises(ValidationError):
            ctx_query(svc, REC, **gone)


# ---------------- 人生叙事的专属接口 ----------------

def lt_list(svc, caller, **body):
    from kristal.api.memory.types.life_timeline import LifeTimelineListRequest
    return svc.life_timeline.list(caller, LifeTimelineListRequest.model_validate(body))


def lt_get(svc, caller, **body):
    from kristal.api.memory.types.life_timeline import LifeTimelineGetRequest
    return svc.life_timeline.get(caller, LifeTimelineGetRequest.model_validate(body))


def lt_status(svc, caller, **body):
    from kristal.api.memory.types.life_timeline import LifeTimelineStatusRequest
    return svc.life_timeline.status(caller, LifeTimelineStatusRequest.model_validate(body))


def _days(svc, queue, days, ext="lt"):
    """每天写一段录音：START 那天起往后 days 天，各自成一天的叙事。"""
    for i in range(days):
        write(svc, recording(f"{ext}-{i}", i * 24 * 60, thread=f"{ext}-t{i}"))
    queue.run_until_idle()


def test_life_timeline_list_pages_and_orders(env):
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=10))
    _days(svc, queue, 5)
    periods = [f"2026-11-{10 + i}" for i in range(5)]
    seen, cursor = [], None
    while True:
        page = lt_list(svc, REC, limit=2, **({"cursor": cursor} if cursor else {}))
        assert page["complete"] and len(page["memories"]) <= 2
        seen += [m["data"]["period"] for m in page["memories"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == periods[::-1]  # 默认从近到远、只要日，翻页不重不漏
    asc = lt_list(svc, REC, order="asc", levels=["day", "month"], limit=100)["memories"]
    assert sorted(m["data"]["period"] for m in asc) == sorted(periods + ["2026-11"])
    starts = [m["time_range"][0] for m in asc]
    assert starts == sorted(starts)  # 从早到晚（月和它的第一天开始时间相同，按 memory_id 定先后）
    rng = {"from": "2026-11-11T00:00:00+08:00", "to": "2026-11-13T00:00:00+08:00"}
    assert [m["data"]["period"] for m in lt_list(svc, REC, time_range=rng, order="asc")["memories"]] == periods[1:3]
    # 翻页时换了条件：游标不匹配，400；坏游标 400
    first = lt_list(svc, REC, limit=2)
    for bad in ({"cursor": first["next_cursor"], "order": "asc"}, {"cursor": "lt_xxx"}, {"cursor": "garbage"}):
        with pytest.raises(DomainError) as e:
            lt_list(svc, REC, limit=2, **bad)
        assert e.value.http_status == 400
    from pydantic import ValidationError
    for bad in ({"levels": ["week"]}, {"limit": 0}, {"limit": 101}, {"levels": []},
                {"time_range": {"from": rng["to"], "to": rng["from"]}}, {"time_range": {"to": "2026-11-12T00:00:00"}}):
        with pytest.raises(ValidationError):
            lt_list(svc, REC, **bad)
    assert svc.ctx.audits.list("demo", "u_alice", None, 1)[0]["action"] == "memories.life_timeline.list"


def test_life_timeline_withheld_per_page_and_ticket(env):
    """列表的 withheld 按页统计：每页只报这一页时间段内被挡住的；票据取回按 ID 读，形状同 :list。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=10))
    _days(svc, queue, 2, ext="a")  # 11-10、11-11：录音机的会议录音，mock 数据里共享给了助理
    # 11-12、11-13：通话录音，密级 once，助理需要确认（叙事的配料表带上了它）
    for i in (2, 3):
        it = recording(f"b-{i}", i * 24 * 60, thread=f"b-t{i}")
        it["subtype"], it["visibility"] = "recording.call", "once"
        write(svc, it)
    queue.run_until_idle()
    page1 = lt_list(svc, AS, limit=1, order="asc")
    page2 = lt_list(svc, AS, limit=1, order="asc", cursor=page1["next_cursor"])
    assert [m["data"]["period"] for m in page1["memories"] + page2["memories"]] == ["2026-11-10", "2026-11-11"]
    # 正序：第一页的时间段到 11-10 为止，没有被挡住的；第二页是最后一页，时间段到范围尽头，报 11-12、11-13
    assert page1["complete"] and page1["withheld"] == [] and page2["next_cursor"] is None
    assert not page2["complete"] and page2["withheld"][0]["count"] == 2
    # 倒序：被挡住的两天排在 11-11 前面，都在第一页的时间段里；同一条只报一次
    counts, cursor = [], None
    while True:
        pg = lt_list(svc, AS, limit=1, **({"cursor": cursor} if cursor else {}))
        counts.append(sum(w["count"] for w in pg["withheld"]))
        cursor = pg["next_cursor"]
        if not cursor:
            break
    assert counts == [2, 0]
    from kristal.api.access.authorization import ApproveRequest, TicketReadRequest
    w = page2["withheld"][0]
    assert (w["subtype"], w["by_visibility"]) == ("recording.call", {"once": 2})
    svc.authorization.approve(AS, ApproveRequest.model_validate({"level": "once",
                                                                 "grants": [{"ticket": w["ticket"], "all": True}]}))
    got = svc.authorization.ticket_read(AS, w["ticket"], TicketReadRequest())
    assert got["complete"] and sorted(m["data"]["period"] for m in got["memories"]) == ["2026-11-12", "2026-11-13"]
    assert "sections" not in got and "next_cursor" not in got
    assert svc.ctx.audits.list("demo", "u_alice", None, 1)[0]["action"] == "tickets.read"


def test_life_timeline_get_withheld_and_item_once(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("g-1", 0))
    queue.run_until_idle()
    day = lt_get(svc, AS, periods=["2026-11-10"])
    assert day["complete"] and len(day["memories"]) == 1
    # 指定条目 once：用到这条原文的记忆需要确认（配料表本身能读）
    from kristal.api.access.authorization import PermissionPutRequest
    svc.authorization.put_permission(REC, PermissionPutRequest.model_validate({
        "owner_app_id": "recorder", "target": {"item_ids": [r["item_id"]]}, "grantee_app_id": "assistant",
        "level": "once"}))
    held = lt_get(svc, AS, periods=["2026-11-10", "2026-11"])
    assert held["memories"] == [] and not held["complete"] and held["withheld"][0]["count"] == 1
    listed = lt_list(svc, AS, levels=["day", "month", "year"])
    assert listed["memories"] == [] and listed["withheld"][0]["count"] == 1
    from pydantic import ValidationError
    for bad in ({}, {"memory_ids": ["a"], "periods": ["2026"]}, {"periods": ["2026-13"]}, {"periods": ["26-11"]},
                {"periods": ["2026-11-31"]}):
        with pytest.raises((DomainError, ValidationError)):
            lt_get(svc, AS, **bad)
    with pytest.raises(ValidationError):
        lt_get(svc, AS, memory_ids=[f"m{i}" for i in range(51)])


def test_life_timeline_status(env):
    svc, clock, queue, gen = env
    clock.set(START + timedelta(minutes=1))
    write(svc, recording("st-1", 0))
    queue.drain()  # 尾部还没静默：素材线开着、叙事还没写
    st = lt_status(svc, REC, periods=["2026-11-10", "2026-11", "2026-11-08"])["units"]
    assert st[0]["level"] == "day" and st[0]["state"] == "none" and st[0]["waiting_material"] is True
    assert st[1]["level"] == "month" and "waiting_material" not in st[1]
    assert st[2]["state"] == "none" and st[2]["waiting_material"] is False
    queue.run_until_idle()
    st = lt_status(svc, REC, periods=["2026-11-10", "2026-11", "2026"])["units"]
    assert [x["state"] for x in st] == ["ready"] * 3 and st[0]["waiting_material"] is False
    assert st[0]["memory_id"].startswith("mem_") and st[0]["version"] == 1 and st[0]["updated_at"]
    p = rt(svc)
    p.dirty.mark("demo", "u_alice", "life_timeline", {"month:2026-11": 99})
    st = lt_status(svc, REC, periods=["2026-11"])["units"]
    assert st[0]["state"] == "pending" and st[0]["memory_id"]  # 待重写时指向旧版本
    with pytest.raises(DomainError):
        lt_status(svc, REC, periods=["2026/11"])


def test_life_timeline_without_pipeline_is_empty():
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test")
    assert lt_list(svc, REC)["memories"] == [] and lt_get(svc, REC, periods=["2026"])["memories"] == []
    assert lt_status(svc, REC, periods=["2026-11-10"])["units"][0]["state"] == "none"


def test_regenerate_same_revision_overwrites_and_rolls_up(env):
    """重新生成（提示词升级）：同一 revision 的新结果覆盖旧结果、版本 +1，内容变了照常往上重建月、年；更旧的结果不能覆盖。"""
    svc, clock, queue, gen = env
    write(svc, recording("ext-r", 0))
    queue.run_until_idle()
    p = rt(svc)
    day0 = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    month0 = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    orig = gen.run

    def upgraded(spec, payload, *, trace="-"):  # 换了提示词：同样的输入，写出不同的结果
        out = orig(spec, payload, trace=trace)
        return {**out, "narrative": "新版：" + out["narrative"]} if "narrative" in out else out

    gen.run = upgraded
    assert p.regenerate("demo", "u_alice", "life_timeline", ["day:2026-11-10"], "regen") == 1
    queue.run_until_idle()
    day1 = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    month1 = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    assert day1.memory_id == day0.memory_id and day1.version == day0.version + 1
    assert day1.content_template.startswith("新版：") and day1.built_revision == day0.built_revision
    assert month1.version == month0.version + 1 and month1.content_template.startswith("新版：")
    stale = replace(day1, content_template="旧", built_revision=day1.built_revision - 1)
    assert p.memories.save(stale) is False  # 更旧的 revision 不能覆盖


def test_day_waits_for_open_threads_so_first_version_is_complete(env):
    """当天还有素材线没闭合时不写日叙事：第一次落库就是收全素材的 v1，不产生半截的中间版本。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    # 原文的到达时间是真实时间，假时钟停在 2026-11-10：差距每天在变。等待上限按实际差距再加 72 小时，只验证“等收全再写”
    lag_h = (datetime.now(timezone.utc) - clock.now()).total_seconds() / 3600
    p.config = replace(p.config, ready_max_wait_hours=max(0.0, lag_h) + 72)
    write(svc, recording("ext-w1", 0, thread="t-long"))
    queue.drain()  # 跑完到期的任务：段已经提交（还有尾部在等），日叙事因为素材线没闭合被推迟
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10") is None
    write(svc, recording("ext-w2", 12, thread="t-long"))  # 同一段录音的下一个文件
    queue.run_until_idle()
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert day is not None and day.version == 1 and len(day.sources) >= 1
    assert gen.calls.count("life_timeline.day") == 1  # 只写了一次


def test_modified_reupload_rebuilds_and_moved_material_deletes_old_day(env):
    """F2 / F3 / F4：原样重传不动；修改后重传 → 日 version + 1（memory_id 不变）、月随之重建；
    修改后挪到另一天 → 原来那天的记忆删除、新的一天生成，消费时只读到最新版本。"""
    svc, clock, queue, gen = env
    write(svc, recording("ext-m", 0))
    queue.run_until_idle()
    p = rt(svc)
    get = lambda unit: p.memories.get("demo", "u_alice", "life_timeline", unit)  # noqa: E731
    d0, m0 = get("day:2026-11-10"), get("month:2026-11")
    assert d0.version == 1
    assert write(svc, recording("ext-m", 0))[0]["status"] == "duplicate"
    queue.run_until_idle()
    assert get("day:2026-11-10").version == 1 and gen.calls.count("life_timeline.day") == 1
    r = write(svc, recording("ext-m", 0, texts=("这周把检索方案定下来。", "我改主意了，先做关键词召回。")))[0]
    assert r["status"] == "updated" and r["version"] == 2
    queue.run_until_idle()
    d1, m1 = get("day:2026-11-10"), get("month:2026-11")
    assert d1.memory_id == d0.memory_id and d1.version == 2 and "关键词召回" in d1.content_template
    assert m1.version == m0.version + 1
    moved = recording("ext-m", 24 * 60 * 2, texts=("这周把检索方案定下来。", "我改主意了，先做关键词召回。"))
    assert write(svc, moved)[0]["version"] == 3
    queue.run_until_idle()
    assert get("day:2026-11-10") is None and get("day:2026-11-12").version == 1
    month = get("month:2026-11")
    assert [c["period"] for c in month.data["children"]] == ["2026-11-12"]
    pkg = ctx_query(svc, REC, time_range={"from": "2026-11-09T00:00:00+08:00", "to": "2026-11-14T00:00:00+08:00"})
    assert [m["data"]["period"] for m in pkg["sections"][0]["memories"]] == ["2026-11-12"]


def test_build_marks_parents_before_clearing_itself(env):
    """T4 先给父单元标脏再清自己：任何时刻“还有待重建的单元”都成立，中途崩溃不会丢掉月、年的重建。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    seen = []
    clear = p.dirty.clear

    def checked(d, u, mt, unit, rev, stamp=None):
        if unit.startswith("day:"):
            seen.append(p.dirty.get(d, u, mt, "month:2026-11") is not None)
        return clear(d, u, mt, unit, rev, stamp)

    p.dirty.clear = checked
    write(svc, recording("ext-o", 0))
    queue.run_until_idle()
    assert seen == [True]
    assert p.memories.get("demo", "u_alice", "life_timeline", "year:2026") is not None


def test_memory_version_history_is_complete_and_explained(env):
    """版本历史一版不缺：首次生成 v1 → 素材变了 v2 → 重新生成 v3；月跟着日变（下级变了）；每一版都记下为什么改。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    write(svc, recording("ext-h", 0))
    queue.run_until_idle()
    write(svc, recording("ext-h", 0, texts=("这周把检索方案定下来。", "我改主意了。")))
    queue.run_until_idle()
    p.regenerate("demo", "u_alice", "life_timeline", ["day:2026-11-10"], "regen")
    orig = gen.run
    gen.run = lambda spec, payload, *, trace="-": ({**out, "narrative": out["narrative"] + "（新版）"}
                                                   if "narrative" in (out := orig(spec, payload, trace=trace)) else out)
    queue.run_until_idle()
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    hist = p.memories.history("demo", "u_alice", day.memory_id)
    assert [h["version"] for h in hist] == [1, 2, 3] == list(range(1, day.version + 1))
    assert [h["reason"] for h in hist] == ["created", "sources_changed", "regenerated"]
    month = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    mh = p.memories.history("demo", "u_alice", month.memory_id)
    assert [h["version"] for h in mh] == list(range(1, month.version + 1))
    assert [h["reason"] for h in mh][0] == "created" and set(h["reason"] for h in mh[1:]) == {"children_changed"}


def test_build_skips_when_existing_already_saw_the_newer_segments(env):
    """素材变化标脏时，如果已有的结果生成时已经读到了更新的段，就不再写一遍（不多一个版本、不多一次模型调用）。"""
    svc, clock, queue, gen = env
    write(svc, recording("ext-s", 0))
    queue.run_until_idle()
    p = rt(svc)
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    n = gen.calls.count("life_timeline.day")
    p.dirty.mark("demo", "u_alice", "life_timeline", {"day:2026-11-10": day.built_revision})
    p.submit_build("demo", "u_alice", "life_timeline", "day:2026-11-10", Lane.RT, "t")
    queue.run_until_idle()
    assert gen.calls.count("life_timeline.day") == n
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10").version == day.version
    assert p.dirty.get("demo", "u_alice", "life_timeline", "day:2026-11-10") is None


def test_modified_middle_file_is_recut_in_one_commit(env):
    """修改中间的文件：受影响的段在同一次提交里作废并换成新段，不当作尾部等静默期（中间不缺段、日叙事不多写一版）。"""
    svc, clock, queue, gen = env
    write(svc, *(recording(f"ext-mid-{i}", i * 10, thread="t-mid") for i in range(3)))  # 间隔 10 分钟：各自一段
    queue.run_until_idle()
    p = rt(svc)
    lo, hi = START - timedelta(days=1), START + timedelta(days=1)
    before = {s.segment_id for s in p.segments.between("demo", "u_alice", lo, hi)}
    day_v = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10").version
    write(svc, recording("ext-mid-1", 10, thread="t-mid", texts=("这周把检索方案定下来。", "我改主意了。")))
    queue.drain()  # 只跑到期的任务，不等静默期
    after = p.segments.between("demo", "u_alice", lo, hi)
    assert len(after) == 3 and len(before - {s.segment_id for s in after}) == 1  # 只换了中间那一段
    queue.run_until_idle()
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10").version == day_v + 1  # 只多一版


def test_delayed_task_dedup_outlives_the_delay():
    """延迟比去重有效期长时（默认静默期 10 分钟 > 去重 600 秒），在途期间同一个键也不能再投第二条。"""
    from kristal.application.pipeline.tasks import Dispatcher, Task, TaskName
    from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
    ttls, sent = [], []

    class Dedup(MemoryDedup):
        def claim(self, key, ttl_seconds, holder=""):
            ttls.append(ttl_seconds)
            return super().claim(key, ttl_seconds, holder)

    class Queue:
        def send(self, task, delay_seconds=0):
            sent.append(delay_seconds)

    d = Dispatcher(Queue(), Dedup(), MemoryLocker(), MemoryCounter())
    t = Task(TaskName.SEGMENT, {}, "obs:x:tail", Lane.RT, "t")
    assert d.submit(t, 601) and not d.submit(t, 601)
    assert ttls[0] >= 601 + d.config.dedup_ttl and sent == [601]


def test_memory_type_only_marks_units_for_the_materials_it_reads(env):
    """记忆类型声明了 sources，T3 只为这些素材的段变化标脏；不读的素材跳过，游标照样推进。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    model = p.models.get("life_timeline")
    model.sources = ("event/*",)  # 只读事件类素材
    write(svc, recording("ext-src", 0))
    queue.run_until_idle()
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10") is None
    assert p.cursors.get("demo", "u_alice", "life_timeline") == p.segments.latest_revision("demo", "u_alice") > 0
    changes = p.segments.log_after("demo", "u_alice", 0, 10)
    assert changes and all(c.kind == "media" and c.subtype for c in changes)  # 变化记录带着素材类型
    del model.sources
    assert model.consumes("media", "recording.ambient") and model.consumes("", "")


def test_lane_follows_the_newest_content_not_the_start(env):
    """几个月前开始的会话今天接着聊：原文的 occurred_at 很早，但最后一条消息是刚发的，走实时车道。"""
    from kristal.domain import timeutil
    from kristal.domain.models import ItemRecord
    svc, clock, queue, gen = env
    p = rt(svc)
    now = clock.now()
    old = timeutil.iso(now - timedelta(days=90))
    item = ItemRecord(item_id="itm_c", account_domain="demo", user_id="u_alice", owner_app_id="app_x", kind="conversation",
                      subtype="agent.session", external_id="s1", schema_version="1.0", kind_version="1",
                      payload={"messages": [{"id": "m1", "at": old}, {"id": "m2", "at": timeutil.iso(now - timedelta(minutes=5))}]},
                      visibility="app", visibility_source="default", created_at=old, updated_at=old, occurred_at=old)
    assert p.item_task(item, "t").lane is Lane.RT
    item.payload = {"messages": [{"id": "m1", "at": old}]}
    assert p.item_task(item, "t").lane is Lane.BULK


def test_ready_only_waits_for_material_lines_the_memory_reads(env):
    """“当天素材没收完就不写”只看这种记忆读的素材线：不读的素材线还开着，不挡住它。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    write(svc, recording("ext-open", 0))
    queue.drain()  # 只跑到期的任务：录音的尾部还在等静默期，素材线没闭合
    model = p.models.get("life_timeline")
    from kristal.domain.memory.model import UserKey
    key = UserKey("demo", "u_alice")
    assert not model.ready(key, "day:2026-11-10", p.reader)
    model.sources = ("event/*",)
    try:
        assert model.ready(key, "day:2026-11-10", p.reader)
    finally:
        del model.sources


# ---------------- 多种记忆类型并发时的问题（review 2026-11-11）----------------

def test_regenerate_is_not_swallowed_by_a_queued_build(env):
    """这个单元已经有一条 T4 在排队（素材变化触发的）时调用重新生成：重新生成不能被去重吞掉，也不能被“已是最新”跳过。"""
    svc, clock, queue, gen = env
    write(svc, recording("ext-rg", 0))
    queue.run_until_idle()
    p = rt(svc)
    n = gen.calls.count("life_timeline.day")
    latest = p.segments.latest_revision("demo", "u_alice")
    p.dirty.mark("demo", "u_alice", "life_timeline", {"day:2026-11-10": latest})
    p.submit_build("demo", "u_alice", "life_timeline", "day:2026-11-10", Lane.RT, "t", delay=30)  # 已在排队
    p.regenerate("demo", "u_alice", "life_timeline", ["day:2026-11-10"], "t")
    queue.run_until_idle()
    assert gen.calls.count("life_timeline.day") == n + 1


def test_parent_unit_is_never_skipped_as_already_latest(env):
    """月、年读的是下一级的记忆：下一级变了，素材 revision 却可能没变，不能按 revision 判“已是最新”跳过。"""
    svc, clock, queue, gen = env
    write(svc, recording("ext-pm", 0))
    queue.run_until_idle()
    p = rt(svc)
    month = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    n = gen.calls.count("life_timeline.rollup")
    p.dirty.mark("demo", "u_alice", "life_timeline", {"month:2026-11": month.built_revision})
    p.submit_build("demo", "u_alice", "life_timeline", "month:2026-11", Lane.RT, "t")  # 不带 reason（被去重合并时的样子）
    queue.run_until_idle()
    assert gen.calls.count("life_timeline.rollup") == n + 1


def test_build_does_not_wait_forever_for_a_stuck_material_line(env, monkeypatch):
    """素材线一直不闭合（比如切段反复失败成了毒数据）：等待有上限，超过后照常生成，不无限推迟。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    monkeypatch.setattr(type(p.reader), "open_threads", lambda self, *a, **k: 1)  # 永远有没闭合的素材线
    write(svc, recording("ext-stuck", 0))
    queue.run_until_idle()  # 写入时间取真实时钟、链路用假时钟：给足推进的时间，不依赖今天是几号
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10") is not None


def test_backfill_of_old_segments_goes_to_bulk_lane(env):
    """新记忆类型上线（游标从 0 开始）时由实时车道的 T3 触发补历史：很久以前的单元走批量车道，不挤占实时车道。"""
    svc, clock, queue, gen = env
    write(svc, recording("ext-old", 0))
    queue.run_until_idle()
    p = rt(svc)
    clock.advance(30 * 24 * 3600)                      # 一个月后
    sent = []
    orig = queue.send
    queue.send = lambda task, delay_seconds=0: (sent.append(task), orig(task, delay_seconds))[1]
    from kristal.application.pipeline.tasks import Task, TaskName
    consume = Task(TaskName.CONSUME, {"account_domain": "demo", "user_id": "u_alice", "memory_type": "life_timeline"},
                   "consume:demo:u_alice:life_timeline", Lane.RT, "t")
    p.cursors._c[("demo", "u_alice", "life_timeline")] = 0  # 模拟新记忆类型：游标从 0 开始
    p.dispatcher.handle(consume)
    builds = [t for t in sent if t.name == TaskName.BUILD]
    assert builds and all(t.lane is Lane.BULK for t in builds)


# ---------------- 带问题读取：规划 → 精确 + 语义两路 → 精排（proposal 2026-11-12 §6） ----------------

def _topic_days(svc, queue):
    """三天三件不同的事：11-10 开周会定检索方案，11-11 和老朋友去海边骑车，11-12 搬家整理旧书。"""
    days = [("t-0", 0, ("这周把检索方案定下来。", "我倾向混合检索。")),
            ("t-1", 24 * 60, ("周末和老朋友骑车去海边。", "海风很大，我们聊起大学时的面包店梦想。")),
            ("t-2", 48 * 60, ("今天搬家，整理了一箱旧书。", "翻到一本大学时的诗集。"))]
    for ext, off, texts in days:
        write(svc, recording(ext, off, thread=f"{ext}-th", texts=texts))
    queue.run_until_idle()


def _vectors(svc):
    return svc.ctx.retrieval.vectors


def test_memory_index_follows_memories(env):
    """T4 写入 / 更新 / 删除、改配料表后，向量索引里的块和记忆一致；重复执行结果不变。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("ix-1", 0))
    queue.run_until_idle()
    p = rt(svc)
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    month = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    v = _vectors(svc)
    assert v.count(day.memory_id) >= 2 and v.count(month.memory_id) >= 2  # 标题块 + 正文段落
    before = v.count(day.memory_id)
    p.submit_index("demo", "u_alice", "life_timeline", [day.memory_id], Lane.RT, "redo")
    queue.run_until_idle()
    assert v.count(day.memory_id) == before  # 重复执行：块数不变
    # 改密级（变严）：配料表立即收紧，索引里的配料表随之更新
    from kristal.api.capture.items import SetVisibilityRequest
    svc.items.set_visibility(REC, r["item_id"], SetVisibilityRequest(visibility="once"))
    queue.run_until_idle()
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    labels = {d.label_id for (mid, _), (d, _v) in v._chunks.items() if mid == day.memory_id}
    assert labels == {day.label_id}
    # 覆盖成另一天：11-10 没有素材了，日叙事被删，它的块也删掉
    moved = recording("ix-1", 3 * 24 * 60)
    write(svc, moved)
    queue.run_until_idle()
    assert p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10") is None
    assert v.count(day.memory_id) == 0
    assert v.count(p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-13").memory_id) >= 2
    # 注销：整个用户的块都删掉
    p.delete_user("demo", "u_alice")
    assert not v._chunks


def test_context_query_with_question_ranks_by_relevance(env):
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=5))
    _topic_days(svc, queue)
    pkg = ctx_query(svc, REC, query="和老朋友骑车去海边那次聊了什么",
                    conversation=[{"role": "user", "text": "帮我回忆一下"}])
    mems = pkg["sections"][0]["memories"]
    assert mems and mems[0]["data"]["period"] == "2026-11-11"  # 最相关的排第一
    scores = [m["score"] for m in mems]
    assert scores == sorted(scores, reverse=True) and all(0 <= s <= 1 for s in scores)
    assert pkg["complete"] and "plan" in str(gen.calls)
    # 问题里写了日期：精确路按周期取到那一天
    pkg = ctx_query(svc, REC, query="2026-11-12 那天做了什么")
    assert "2026-11-12" in [m["data"]["period"] for m in pkg["sections"][0]["memories"]]
    # 不带问题：不调规划、不精排，和原来一样按时间
    calls = len(gen.calls)
    pkg = ctx_query(svc, REC, time_range=WEEK)
    assert all("score" not in m for m in pkg["sections"][0]["memories"]) and len(gen.calls) == calls
    from pydantic import ValidationError
    for bad in ({"conversation": [{"role": "system", "text": "x"}]},
                {"conversation": [{"role": "user", "text": "x" * 5000}] * 2},
                {"conversation": [{"role": "user", "text": "x"}] * 21}):
        with pytest.raises(ValidationError):
            ctx_query(svc, REC, query="q", **bad)


def test_context_query_with_question_degrades(env):
    """规划失败 / 超时、语义检索失败、精排失败：各自退回，结果完整，不报错。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=5))
    _topic_days(svc, queue)
    r = svc.ctx.retrieval
    orig_run = gen.run

    def broken(spec, payload, *, trace="-"):
        if spec.stage == "life_timeline.plan":
            raise RuntimeError("plan down")
        return orig_run(spec, payload, trace=trace)
    gen.run = broken

    class Boom:
        dim = 64

        def embed(self, texts, *, query=False):
            raise RuntimeError("embedding down")

        def score(self, query, docs):
            raise RuntimeError("rerank down")
    emb, rr = r.embedder, r.reranker
    r.embedder, r.reranker = Boom(), Boom()
    try:
        pkg = ctx_query(svc, REC, query="和老朋友骑车去海边")
        mems = pkg["sections"][0]["memories"]
        assert len(mems) == 3 and all("score" not in m for m in mems) and pkg["complete"]  # 退回按时间
        # 规划超时：照样返回
        import time as _t
        gen.run = lambda spec, payload, *, trace="-": (_t.sleep(0.5), orig_run(spec, payload, trace=trace))[1]
        r.plan_timeout = 0.05
        r.embedder, r.reranker = emb, rr
        pkg = ctx_query(svc, REC, query="和老朋友骑车去海边")
        assert len(pkg["sections"][0]["memories"]) == 3
    finally:
        gen.run, r.embedder, r.reranker, r.plan_timeout = orig_run, emb, rr, 1.5


def test_context_query_with_question_respects_permissions(env):
    """语义命中只是候选：向量索引里的配料表滞后（还标着能读）时，按 MySQL 的配料表判断，需要确认的进 withheld。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=5))
    _topic_days(svc, queue)
    [p] = svc.ctx.permissions.of_user("demo", "u_alice")
    p.level = "once"  # 录音共享给助理改成“每次询问”：叙事对助理都需要确认
    svc.ctx.permissions.save(p)
    pkg = ctx_query(svc, AS, query="和老朋友骑车去海边", access={"session_id": "s1"})
    assert pkg["sections"][0]["memories"] == [] and not pkg["complete"] and pkg["withheld"][0]["count"] >= 1
    # 票据取回：按 ID 读当时被挡住的，不重跑规划
    from kristal.api.access.authorization import ApproveRequest, TicketReadRequest
    w = pkg["withheld"][0]
    svc.authorization.approve(AS, ApproveRequest.model_validate({"level": "once",
                                                                 "grants": [{"ticket": w["ticket"], "all": True}]}))
    calls = len(gen.calls)
    back = svc.authorization.ticket_read(AS, w["ticket"], TicketReadRequest())
    assert back["sections"][0]["memories"] and len(gen.calls) == calls


def test_index_text_has_no_names_and_query_uses_type_task(env):
    """向量里不放人名和代号（改名、合并人物不用重建向量）；问题向量化时带上记忆类型自己的任务说明。"""
    svc, clock, queue, gen = env
    write(svc, recording("nm-1", 0))
    queue.run_until_idle()
    p = rt(svc)
    day = p.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    from kristal.application.memory.read import index_renderer
    texts = p.models.get("life_timeline").chunks(day, index_renderer(p.models, day))
    joined = "".join(texts)
    assert "{{" not in joined and "张三" not in joined and "张总" not in joined
    r = svc.ctx.retrieval
    seen = []
    orig = r.embedder.embed
    r.embedder.embed = lambda texts, *, query=False, instruct="": (seen.append((query, instruct)), orig(texts))[1]
    try:
        ctx_query(svc, REC, query="周会定方案")
    finally:
        r.embedder.embed = orig
    assert (True, p.models.get("life_timeline").retrieval_task) in seen


def test_plan_failure_still_searches_with_question(env):
    """规划失败：时间路 + 用问题原文做语义检索（不只看最近的几十条）。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=5))
    _topic_days(svc, queue)
    orig_run = gen.run

    def broken(spec, payload, *, trace="-"):
        if spec.stage == "life_timeline.plan":
            raise RuntimeError("plan down")
        return orig_run(spec, payload, trace=trace)
    r = svc.ctx.retrieval
    seen = []
    orig_embed = r.embedder.embed
    r.embedder.embed = lambda texts, *, query=False, instruct="": (seen.append((query, list(texts))), orig_embed(texts))[1]
    gen.run = broken
    try:
        pkg = ctx_query(svc, REC, query="和老朋友骑车去海边")
    finally:
        gen.run, r.embedder.embed = orig_run, orig_embed
    assert (True, ["和老朋友骑车去海边"]) in seen
    assert pkg["sections"][0]["memories"][0]["data"]["period"] == "2026-11-11"


def test_t4_goes_to_heavy_pool_rest_stay_main(env):
    """池由处理器声明、分发层盖章：T2 切段理解、全部 T4（日 / 月 / 年上卷、重新生成）和画像补写、画像的解读进 heavy，T1 / T3 和写索引留在 main；
    车道规则不变（重新生成固定是 heavy-bulk）。"""
    svc, clock, queue, gen = env
    write(svc, *[recording(f"rec-p{i}", i) for i in range(2)])
    queue.run_until_idle()
    by_name: dict[str, set] = {}
    for t, _ in queue.sent:
        by_name.setdefault(t.name, set()).add(t.queue)
    assert by_name["observation.segment"] and by_name["observation.segment"] <= {"heavy-rt", "heavy-bulk"}, by_name
    assert by_name["memory.build"] and by_name["memory.build"] <= {"heavy-rt", "heavy-bulk"}, by_name
    heavy = {"observation.segment", "memory.build", "person.profile", "person.interpret",
             "life_timeline.assign", "life_timeline.tidy", "social_graph.extract", "social_graph.tidy"}
    assert by_name["person.profile"] == {"heavy-bulk"}, by_name   # 画像只走批量车道：不和实时的叙事抢
    assert by_name["person.interpret"] == {"heavy-bulk"}, by_name   # 画像的解读同样只走批量车道
    assert all(q <= {"rt", "bulk"} for n, q in by_name.items() if n not in heavy), by_name
    units = {t.args["unit"] for t, _ in queue.sent if t.name == "memory.build"}
    assert {"day:2026-11-10", "month:2026-11", "year:2026"} <= units
    queue.sent.clear()
    rt(svc).regenerate("demo", "u_alice", "life_timeline", ["day:2026-11-10"], "t")
    assert [t.queue for t, _ in queue.sent] == ["heavy-bulk"]


def test_lock_busy_resubmit_keeps_pool():
    """锁忙、限速的延迟重投，以及本地失败重投，都留在原来的池（不会掉回 main 挤占秒级任务）。"""
    from kristal.application.pipeline.tasks import Dispatcher, TaskHandler
    from kristal.domain.models import Pool
    from kristal.domain.ports import Task
    from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
    queue = LocalTaskQueue(ManualClock(START))
    locker = MemoryLocker()
    d = Dispatcher(queue, MemoryDedup(), locker, MemoryCounter())
    queue.bind(d.handle)

    class Slow(TaskHandler):
        name, pool = "slow", Pool.HEAVY

        def lock_key(self, task):
            return "k"

        def run(self, task):
            pass

    d.register(Slow())
    assert d.submit(Task("slow", {}, "s"))
    held = locker.acquire("k", 60)
    queue.drain()
    held.release()
    queue.run_until_idle()
    assert [(t.pool, t.args.get("_busy")) for t, _ in queue.sent] == [(Pool.HEAVY, None), (Pool.HEAVY, 1)]


def test_local_queue_separate_pools_do_not_block_each_other():
    """本地按池分线程（模拟两组 kristal-worker）：heavy 池的任务全卡住时，main 池照常执行。"""
    import threading
    import time
    from kristal.domain.models import Pool
    from kristal.domain.ports import Task
    from kristal.infrastructure.tasks.local import SystemClock
    queue = LocalTaskQueue(SystemClock(), autostart=True, poll_seconds=0.05, workers={"main": 1, "heavy": 1})
    gate, done = threading.Event(), []

    def handle(task):
        if task.pool is Pool.HEAVY:
            gate.wait(5)
        done.append(task.name)

    queue.bind(handle)
    try:
        queue.send(Task("build", {}, "b", pool=Pool.HEAVY))
        queue.send(Task("build2", {}, "b2", pool=Pool.HEAVY))
        for i in range(3):
            queue.send(Task(f"t{i}", {}, f"t{i}"))
        deadline = time.time() + 3
        while len(done) < 3 and time.time() < deadline:
            time.sleep(0.02)
        assert done == ["t0", "t1", "t2"]  # heavy 还卡着，main 已经全部做完
        gate.set()
        while not queue.idle() and time.time() < deadline + 3:
            time.sleep(0.02)
        assert sorted(done) == ["build", "build2", "t0", "t1", "t2"]
    finally:
        gate.set()
        queue.close()


def test_month_not_lost_when_a_day_is_rewritten_during_its_build(env):
    """竞态（链路验收里出现过）：月在生成时，某一天正好重写完并给月标脏（revision 不变）。
    月生成完不能把这次标脏清掉——否则下一次月的 T4 认为“无待重建”，月的目录里永远少这一天。"""
    svc, clock, queue, gen = env
    p = rt(svc)
    write(svc, recording("ext-race", 0))
    queue.run_until_idle()
    month = p.memories.get("demo", "u_alice", "life_timeline", "month:2026-11")
    rev = month.built_revision
    p.dirty.mark("demo", "u_alice", "life_timeline", {"month:2026-11": rev})
    orig = gen.run

    def during(spec, payload, *, trace="-"):
        if spec.name == "life_timeline.rollup" and not during.done:
            during.done = True   # 月正在写：某一天写完了，给月标脏（素材 revision 没变）
            p.dirty.mark("demo", "u_alice", "life_timeline", {"month:2026-11": rev})
        return orig(spec, payload, trace=trace)
    during.done = False
    gen.run = during
    p.submit_build("demo", "u_alice", "life_timeline", "month:2026-11", Lane.BULK, "t", reason="children_changed")
    queue.run_until_idle()
    assert during.done, "月确实重新生成了"
    assert p.dirty.get("demo", "u_alice", "life_timeline", "month:2026-11") is not None, "生成期间的标脏留给下一次"
    p.submit_build("demo", "u_alice", "life_timeline", "month:2026-11", Lane.BULK, "t", reason="children_changed")
    queue.run_until_idle()
    assert p.dirty.get("demo", "u_alice", "life_timeline", "month:2026-11") is None


def test_acquire_short_waits_briefly_for_short_locks():
    """只保护一小段读写的锁：被占着时先在本地短暂等；持有者马上放掉就拿得到，一直占着才交给退避。"""
    import threading
    import time

    from kristal.application.pipeline.tasks import acquire_short
    from kristal.infrastructure.memory.pipeline import MemoryLocker
    locker = MemoryLocker()
    held = locker.acquire("k", 60)
    threading.Timer(0.2, held.release).start()
    t0 = time.monotonic()
    got = acquire_short(locker, "k", 60, wait_seconds=3)
    assert got is not None and time.monotonic() - t0 < 2
    assert acquire_short(locker, "k", 60, wait_seconds=0.2) is None        # 一直被占着：等不到就返回 None
