"""删除原文后的级联（concepts §6.7、internals/pipeline.md §6.5）：内存实现 + 假时钟手动驱动。

删除 = 覆盖成空：没归入素材线的直接删；已归入的打墓碑，立即对所有读取“不存在”，T2 作废它参与的段、重切其余内容、
提交时物理删除，记忆随之增量更新。覆盖：
- 过去的日子：删掉一段录音的中间一个文件（重切、日叙事更新）、删掉当天唯一的录音（日叙事、人生事件删除）；
- 今天正在录音：还没进 T1 的、还在尾部缓冲里的、刚闭合成段的文件；
- 读取：溯源、批量读、lookup、目录、变更流；删后再写（墓碑复活 / 物理删除后新建 / 换 thread 冲突）；
- 交错与并发：T2 进行中被删除、被覆盖；多线程同时删同一条；多线程对同一 external_id 写删交错；
- 兜底与时效：信号丢了巡检补发；flush 立即生效；社交图谱线索和角色撤回；按条件删除。
"""

from __future__ import annotations

import os
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kristal.api.capture.items import DataDeleteRequest, ItemsBatchRequest, ItemsGetRequest
from kristal.api.common import Access, Caller
from kristal.api.memory.flush import MemoryFlushRequest
from kristal.application.container import build_services
from kristal.domain.errors import DomainError
from kristal.domain.models import StageStatus
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

ROOT = Path(__file__).resolve().parents[1]
BEIJING = timezone(timedelta(hours=8))
START = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)   # 北京时间 2026-11-10 10:00
REC = Caller("recorder", "demo", "u_alice", None, "aksk")
D, U = "demo", "u_alice"
DAY = "day:2026-11-10"


@pytest.fixture()
def env():
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    return svc, clock, queue, gen


def recording(ext, minute, text, thread="meeting-1"):
    """一段录音拆成的一个文件：同一 thread、按分钟排开，每个文件一句转写。"""
    at = (START + timedelta(minutes=minute)).astimezone(BEIJING).isoformat()
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": ext, "thread_id": thread, "occurred_at": at, "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101"},
                "participants": [{"id": "s1", "person_id": "p_3", "name": "张总"}, {"id": "s2", "role": "user"}],
                "transcript": {"segments": [{"time_ms": [0, 4000], "sender": {"id": "s1"}, "text": text}]}}}


def write(svc, *items):
    return svc.items.write_batch(REC, ItemsBatchRequest(items=list(items)))["results"]


def active(svc):
    p = svc.ctx.pipeline
    return p.segments.between(D, U, START - timedelta(days=3), START + timedelta(days=5))


def sources(seg):
    return {s["item_id"] for s in seg.sources}


def memory(svc, unit):
    return svc.ctx.pipeline.memories.get(D, U, "life_timeline", unit)


def feed(svc):
    """变更流当前的位置（序号起点由存储决定，不假设固定值）。"""
    return svc.observe.changes(REC, None, 1, None)["next_cursor"]


def change_types(svc, cursor):
    return [c["type"] for c in svc.observe.changes(REC, None, 500, cursor)["changes"]]


def assert_gone(svc, item_id, external_id):
    """删除后立即对所有读取“不存在”。"""
    for read in (lambda: svc.items.get(REC, item_id, Access()), lambda: svc.items.lookup(REC, "media", external_id),
                 lambda: svc.items.delete(REC, item_id)):
        with pytest.raises(DomainError) as e:
            read()
        assert e.value.http_status == 404
    assert svc.items.get_many(REC, ItemsGetRequest(item_ids=[item_id]))["not_found"] == [item_id]
    assert item_id not in {i.item_id for i in svc.ctx.items.of_user(D, U)}


def assert_settled(svc):
    """收敛后：没有墓碑残留，活着的段只引用还在的原文。"""
    left = [i for i in svc.ctx.items.unsettled_of_user(D, U) if i.deleted]
    assert not left, f"墓碑没有被撤回：{[(i.item_id, i.version) for i in left]}"
    live = {i.item_id for i in svc.ctx.items.of_user(D, U)}
    for seg in active(svc):
        assert sources(seg) <= live, f"段 {seg.segment_id} 还引用着已删除的原文 {sources(seg) - live}"


# ---------------------------------------------------------------- 过去的日子

def test_delete_one_file_of_a_past_recording_recuts_and_updates_day(env):
    svc, clock, queue, gen = env
    res = write(svc, recording("rec-0", 0, "早上同步进度。"), recording("rec-1", 1, "顺便聊了裁员传闻。"),
                recording("rec-2", 2, "最后定了周五上线。"))
    queue.run_until_idle()
    [seg] = active(svc)
    day0 = memory(svc, DAY)
    assert "裁员传闻" in seg.text and "裁员传闻" in day0.content_template
    keep, gone = {res[0]["item_id"], res[2]["item_id"]}, res[1]["item_id"]
    cursor = feed(svc)

    svc.items.delete(REC, gone)
    assert_gone(svc, gone, "rec-1")
    tomb = svc.ctx.items.get(D, U, gone, with_deleted=True)
    assert tomb.deleted and tomb.payload == {} and tomb.version == 2      # 墓碑：等 T2 撤回
    assert svc.ctx.blobs.get("blob_101") is not None                       # 别的原文还引用着这个文件

    queue.run_until_idle()
    [seg2] = active(svc)
    assert seg2.segment_id != seg.segment_id and sources(seg2) == keep and "裁员传闻" not in seg2.text
    assert svc.ctx.pipeline.segments.get_many(D, U, [seg.segment_id])[0].superseded
    day = memory(svc, DAY)
    assert day.memory_id == day0.memory_id and day.version == day0.version + 1
    assert "裁员传闻" not in day.content_template and day.sources[0][0] == seg2.segment_id
    assert svc.ctx.items.get(D, U, gone, with_deleted=True) is None        # 墓碑已物理删除
    assert all(svc.ctx.items.get(D, U, i).processing["segmenting"] == "done" for i in keep)
    types = change_types(svc, cursor)
    assert "item.deleted" in types and "memory.updated" in types
    assert_settled(svc)


def test_delete_the_only_recording_of_a_day_removes_that_day_and_its_events(env):
    svc, clock, queue, gen = env
    [a] = write(svc, recording("rec-a", 0, "和张总吵了一架。"))
    write(svc, recording("rec-b", 2 * 24 * 60, "周末去爬山。", thread="hike"))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    assert memory(svc, DAY) is not None
    events_before = [e for e in p.life_events.candidates(D, U, 0, 50) if not e.deleted]
    assert events_before
    cursor = feed(svc)

    svc.items.delete(REC, a["item_id"])
    queue.run_until_idle()
    assert memory(svc, DAY) is None and memory(svc, "day:2026-11-12") is not None
    month = memory(svc, "month:2026-11")
    assert [c["period"] for c in month.data["children"]] == ["2026-11-12"]
    alive = {x.segment_id for e in p.life_events.candidates(D, U, 0, 50) if not e.deleted
             for x in p.life_events.entries_of(D, U, [e.event_id])}
    assert alive and all(s.segment_id in alive or s.local_day.isoformat() == "2026-11-12" for s in active(svc))
    assert not any(x.local_day.isoformat() == "2026-11-10" for x in p.life_events.entries_of(
        D, U, [e.event_id for e in events_before]))
    assert "memory.deleted" in change_types(svc, cursor)
    assert_settled(svc)


# ---------------------------------------------------------------- 今天正在录音

def test_live_recording_delete_pending_and_tail_files(env):
    """正在录音：还没进 T1 的直接物理删除；还在尾部缓冲里的打墓碑，T2 把它的单元从缓冲里拿掉；之后闭合的段里没有它们。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(minutes=2))
    r0, r1 = write(svc, recording("live-0", 0, "开始录音。"), recording("live-1", 1, "这句要删掉。"))
    queue.drain()
    assert active(svc) == []                                               # 还没静默满：都在尾部
    t1 = svc.ctx.items.get(D, U, r1["item_id"])
    assert t1.processing["segmenting"] == "running" and t1.observation_id

    [r2] = write(svc, recording("live-2", 2, "这句还没处理就删了。"))     # T1 还没跑
    svc.items.delete(REC, r2["item_id"])
    assert svc.ctx.items.get(D, U, r2["item_id"], with_deleted=True) is None   # 没归入素材线：直接删
    svc.items.delete(REC, r1["item_id"])
    assert svc.ctx.items.get(D, U, r1["item_id"], with_deleted=True).deleted
    queue.drain()
    obs = svc.ctx.pipeline.observations.get(D, U, t1.observation_id)
    assert {r.item_id for r in obs.pending} == {r0["item_id"]}             # 尾部缓冲里只剩还在的
    assert svc.ctx.items.get(D, U, r1["item_id"], with_deleted=True) is None

    clock.advance(60)
    [r3] = write(svc, recording("live-3", 3, "录音继续。"))
    queue.run_until_idle()
    [seg] = active(svc)
    assert sources(seg) == {r0["item_id"], r3["item_id"]}
    assert "这句要删掉" not in seg.text and "还没处理" not in seg.text
    assert_settled(svc)


def test_delete_just_closed_file_today_recuts_without_waiting_for_silence(env):
    """录音结束、尾部刚闭合成段后删掉一个文件：删除不算新到达，重切出的尾段立即闭合，不再等 10 分钟静默。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(minutes=2))
    r0, r1 = write(svc, recording("t-0", 0, "上午的讨论。"), recording("t-1", 1, "讨论的补充。"))
    queue.run_until_idle()
    [seg] = active(svc)
    svc.items.delete(REC, r1["item_id"])
    queue.drain()                                                          # 不推进时钟
    [seg2] = active(svc)
    assert seg2.segment_id != seg.segment_id and sources(seg2) == {r0["item_id"]}
    assert_settled(svc)


# ---------------------------------------------------------------- 删后再写

def test_rewrite_before_retraction_revives_the_tombstone(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rw-a", 0, "原来的内容。"))
    queue.run_until_idle()
    svc.items.delete(REC, r["item_id"])
    [again] = write(svc, recording("rw-a", 0, "重新写入的内容。"))
    assert again["status"] == "accepted" and again["item_id"] == r["item_id"] and again["version"] == 3
    queue.run_until_idle()
    [seg] = active(svc)
    assert sources(seg) == {r["item_id"]} and "重新写入" in seg.text and "原来的内容" not in seg.text
    item = svc.ctx.items.get(D, U, r["item_id"])
    assert item and not item.deleted and item.processing["segmenting"] == "done"
    assert "重新写入" in memory(svc, DAY).content_template
    assert_settled(svc)


def test_rewrite_with_another_thread_while_tombstone_pending_is_rejected(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rw-t", 0, "内容。"))
    queue.run_until_idle()
    svc.items.delete(REC, r["item_id"])
    [res] = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("rw-t", 0, "x", thread="other")]))["results"]
    assert res["status"] == "rejected" and res["error"]["code"] == 40901
    queue.run_until_idle()                                                 # 撤回完成后就是新数据了，可以换 thread
    [ok] = write(svc, recording("rw-t", 0, "新内容。", thread="other"))
    assert ok["status"] == "accepted" and ok["item_id"] != r["item_id"]


def test_rewrite_after_retraction_creates_a_new_item(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("rw-b", 0, "第一次。"))
    queue.run_until_idle()
    svc.items.delete(REC, r["item_id"])
    queue.run_until_idle()
    assert active(svc) == [] and memory(svc, DAY) is None
    [again] = write(svc, recording("rw-b", 0, "第二次。"))
    assert again["status"] == "accepted" and again["item_id"] != r["item_id"] and again["version"] == 1
    assert svc.items.lookup(REC, "media", "rw-b")["item_id"] == again["item_id"]
    queue.run_until_idle()
    [seg] = active(svc)
    assert sources(seg) == {again["item_id"]} and "第二次" in memory(svc, DAY).content_template
    assert_settled(svc)


# ---------------------------------------------------------------- 交错与并发

def _during_understanding(gen, action):
    """T2 读完原文、正在调理解模型时（还没提交）做一件事，只做一次。"""
    orig, done = gen.run, []

    def run(spec, payload, *, trace="-"):
        if spec.name.startswith("observation.understand") and not done:
            done.append(True)
            action()
        return orig(spec, payload, trace=trace)

    gen.run = run


def test_delete_while_t2_is_running(env):
    svc, clock, queue, gen = env
    r0, r1 = write(svc, recording("c-0", 0, "保留的一句。"), recording("c-1", 1, "T2 进行中被删的一句。"))
    _during_understanding(gen, lambda: svc.items.delete(REC, r1["item_id"]))
    queue.run_until_idle()
    [seg] = active(svc)
    assert sources(seg) == {r0["item_id"]} and "被删" not in seg.text
    assert "被删" not in memory(svc, DAY).content_template
    assert_settled(svc)


def test_overwrite_while_t2_is_running_is_not_lost(env):
    """T2 进行中原文被覆盖：提交时进度只推进到 T2 读到的版本，新版本保持 pending，新版本的 T1 照常把它收进来。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("ow", 0, "旧版本。"))
    _during_understanding(gen, lambda: write(svc, recording("ow", 0, "新版本。")))
    queue.run_until_idle()
    [seg] = active(svc)
    assert "新版本" in seg.text and "旧版本" not in seg.text
    item = svc.ctx.items.get(D, U, r["item_id"])
    assert item.version == 2 and item.received_version == 2 and item.processing["segmenting"] == "done"


def test_concurrent_deletes_of_the_same_item(env):
    svc, clock, queue, gen = env
    [r] = write(svc, recording("cc", 0, "同时被删。"))
    queue.run_until_idle()
    cursor = feed(svc)
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        try:
            svc.items.delete(REC, r["item_id"])
            return "ok"
        except DomainError as e:
            return e.http_status

    with ThreadPoolExecutor(8) as ex:
        outcomes = list(ex.map(lambda _: go(), range(8)))
    assert set(outcomes) <= {"ok", 404} and "ok" in outcomes
    assert change_types(svc, cursor).count("item.deleted") == 1
    assert svc.ctx.items.get(D, U, r["item_id"], with_deleted=True).version == 2
    queue.run_until_idle()
    assert active(svc) == [] and memory(svc, DAY) is None
    assert_settled(svc)


def test_concurrent_writes_and_deletes_converge(env):
    """多个线程对同一段录音的几个文件反复写、删：不出意外错误；收敛后段只引用还在的原文，没有墓碑残留。"""
    svc, clock, queue, gen = env
    write(svc, *[recording(f"mix-{i}", i, f"第{i}句。") for i in range(4)])
    queue.run_until_idle()
    errors: list[BaseException] = []

    def worker(n):
        for k in range(6):
            ext = f"mix-{(n + k) % 4}"
            try:
                if (n + k) % 2:
                    hit = svc.ctx.items.find(D, U, "recorder", "media", ext)
                    if hit:
                        svc.items.delete(REC, hit.item_id)
                else:
                    write(svc, recording(ext, (n + k) % 4, f"线程{n}第{k}次写。"))
            except DomainError as e:
                if e.http_status not in (404, 409):
                    errors.append(e)
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    queue.run_until_idle()
    assert_settled(svc)
    live = svc.ctx.items.of_user(D, U, "recorder")
    mine = [i for i in live if i.external_id.startswith("mix-")]
    if mine:
        assert {x for s in active(svc) for x in sources(s)} >= {i.item_id for i in mine}


# ---------------------------------------------------------------- 兜底与时效

def test_lost_signal_is_recovered_by_sweeper(env):
    """删除后唤醒 T2 的那张便签丢了：墓碑一直是 pending，巡检补发 T1，T1 见到墓碑只唤醒 T2。"""
    from kristal.application.pipeline.sweeper import Sweeper
    from kristal.infrastructure.memory.pipeline import MemoryLocker
    svc, clock, queue, gen = env
    r0, r1 = write(svc, recording("sw-0", 0, "留下。"), recording("sw-1", 1, "删掉。"))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    p.item_deleted = lambda tomb, trace: None                              # 信号丢了
    svc.items.delete(REC, r1["item_id"])
    queue.run_until_idle()
    tomb = svc.ctx.items.get(D, U, r1["item_id"], with_deleted=True)
    assert tomb.deleted and tomb.processing["segmenting"] == StageStatus.PENDING

    class Source:
        def stuck_items(self, shard, before_ms, limit):
            return [tomb] if shard == 0 else []

        def touch_items(self, item_ids):
            pass

        def lagging_users(self, shard, consumer, limit, closed_before=None):
            return []

        def stale_dirty(self, shard, before_ms, limit):
            return []

    assert Sweeper(p, Source(), MemoryLocker()).sweep_shard(0)["stuck"] == 1
    queue.run_until_idle()
    [seg] = active(svc)
    assert sources(seg) == {r0["item_id"]}
    assert_settled(svc)


def test_flush_after_delete_updates_memories_immediately(env):
    svc, clock, queue, gen = env
    r0, r1 = write(svc, recording("fl-0", 0, "保留。"), recording("fl-1", 1, "要删的秘密。"))
    queue.run_until_idle()
    v0 = memory(svc, DAY).version
    svc.items.delete(REC, r1["item_id"])
    out = svc.memory_flush.flush(REC, MemoryFlushRequest(memory_types=["life_timeline"]))
    queue.drain()                                                          # 不推进时钟：不靠防抖到期
    assert svc.memory_flush.get_flush(REC, out["flush_id"])["status"] == "done"
    day = memory(svc, DAY)
    assert day.version == v0 + 1 and "秘密" not in day.content_template
    assert_settled(svc)


def test_delete_by_filter_cascades_evidence(env):
    svc, clock, queue, gen = env
    write(svc, recording("df-0", 0, "这天的第一段。"), recording("df-1", 1, "这天的第二段。"))
    write(svc, recording("df-2", 2 * 24 * 60, "另一天。", thread="other"))
    queue.run_until_idle()
    did = svc.items.delete_by_filter(REC, DataDeleteRequest.model_validate({"filter": {"occurred_at": {
        "from": "2026-11-10T00:00:00+08:00", "to": "2026-11-11T00:00:00+08:00"}}}))["deletion_id"]
    st = svc.items.deletion_status(REC, did)
    assert st["deleted"] == 2 and st["skipped"] == 0
    queue.run_until_idle()
    assert memory(svc, DAY) is None and memory(svc, "day:2026-11-12") is not None
    assert_settled(svc)


# ---------------------------------------------------------------- 社交图谱

def test_delete_retracts_social_graph_clues_and_person():
    sg_start = datetime(2026, 11, 20, 2, 0, tzinfo=timezone.utc)
    clock = ManualClock(sg_start + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=MockGenerator(),
                         segmentation=GapDurationSegmentation(gap=60, max_duration=300, silence=60),
                         debounce_seconds=5, assign_delay=5, event_debounce=5, story_debounce=30, social_delay=2)
    asst = Caller("assistant", D, U, None, "aksk")
    at = (sg_start).astimezone(BEIJING).isoformat()

    def chat(ext, text):
        return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
                "external_id": ext, "thread_id": f"th-{ext}", "occurred_at": at, "visibility": "domain",
                "payload": {"messages": [
                    {"id": "m1", "role": "user", "at": at, "content": [{"type": "text", "text": text}]},
                    {"id": "m2", "role": "assistant", "at": at, "content": [{"type": "text", "text": "好的。"}]}]}}

    [res] = svc.items.write_batch(asst, ItemsBatchRequest(items=[chat("c1", "我直属老板王凯今天让我重写方案。")]))["results"]
    clock.advance(700)
    queue.run_until_idle()
    [boss] = [x for x in svc.ctx.people.visible_humans(D, U) if x.name == "王凯"]
    sg = svc.ctx.pipeline.social_graph
    assert sg.clues_of(D, U, [boss.person_id])
    assert svc.ctx.pipeline.memories.get(D, U, "social_graph", f"person:{boss.person_id}") is not None

    svc.items.delete(asst, res["item_id"])
    clock.advance(700)
    queue.run_until_idle()
    assert sg.clues_of(D, U, [boss.person_id]) == []
    assert not [x for x in svc.ctx.people.visible_humans(D, U) if x.name == "王凯"]   # 只来自这条原文的角色撤回
    assert svc.ctx.pipeline.memories.get(D, U, "social_graph", f"person:{boss.person_id}") is None


# ---------------------------------------------------------------- 仓储契约（内存 / SQLite / MySQL 跑同一套）

REPOS = ["memory", "sqlite"] + (["mysql"] if os.environ.get("KRISTAL_TEST_MYSQL_URL") else [])


@pytest.fixture(params=REPOS)
def repos(request):
    from kristal.infrastructure.memory.capture import MemoryItemRepo
    from kristal.infrastructure.memory.pipeline import MemoryObservationRepo, MemorySegmentRepo
    d, u = "t" + secrets.token_hex(4), "u1"
    if request.param == "memory":
        items, obs = MemoryItemRepo(), MemoryObservationRepo()
        yield items, obs, MemorySegmentRepo(obs, items), d, u
        return
    from conftest import mysql_db, sqlite_db
    from kristal.infrastructure.storage.mysql.capture import MySQLItemRepo
    from kristal.infrastructure.storage.mysql.pipeline import MySQLObservationRepo, MySQLSegmentRepo
    db = mysql_db() if request.param == "mysql" else sqlite_db()
    items, obs, segs = MySQLItemRepo(db), MySQLObservationRepo(db), MySQLSegmentRepo(db)
    try:
        yield items, obs, segs, d, u
    finally:
        items.delete_user(d, u)
        segs.delete_user(d, u)
        obs.delete_user(d, u)
        db.close()


def _item(d, u, ext, observation_id=None, version=1, received=0):
    from kristal.domain.models import ItemRecord, Stage
    status = StageStatus.RUNNING if observation_id else StageStatus.PENDING
    return ItemRecord(item_id=f"itm_{secrets.token_hex(6)}", account_domain=d, user_id=u, owner_app_id="recorder",
                      kind="media", subtype="recording.meeting", external_id=ext, schema_version="1.0",
                      kind_version="1", payload={"media_type": "audio", "ref": {"blob_id": "blob_x"}},
                      visibility="app", visibility_source="declared", created_at="2026-11-10T10:00:00+08:00",
                      updated_at="2026-11-10T10:00:00+08:00", occurred_at="2026-11-10T10:00:00+08:00", version=version,
                      processing={Stage.SEGMENTING: status}, thread_id="th-1", observation_id=observation_id,
                      received_version=received)


def test_repo_tombstones_are_hidden_from_reads_and_purged_on_commit(repos):
    from kristal.domain.observation.model import Observation
    from kristal.domain.observation.repositories import CommitBatch, ItemProgress
    from kristal.domain.sharding import shard_of
    items, obs_repo, segs, d, u = repos
    assert items.supports_tombstones()
    oid = Observation.id_of(d, u, "recorder", "th-1")
    obs = obs_repo.upsert(Observation(oid, d, u, "recorder", "media", "recording.meeting", "th-1", "audio"))
    loose, attached, racing = _item(d, u, "a"), _item(d, u, "b", oid), _item(d, u, "c", oid, version=2, received=1)
    for rec in (loose, attached, racing):
        assert items.insert(rec)

    # 没归入素材线的：按版本、按“仍未归入”条件物理删除
    assert not items.delete_unattached(replace(loose, version=9))
    assert not items.delete_unattached(attached)
    assert items.delete_unattached(loose) and items.get(d, u, loose.item_id, with_deleted=True) is None

    # 已归入的打墓碑：所有读取看不到，调谐查询看得到
    tomb = attached.tombstone(1_000, "2026-11-10T11:00:00+08:00")
    assert items.update(tomb, attached.version)
    assert items.get(d, u, attached.item_id) is None
    assert items.get(d, u, attached.item_id, with_deleted=True).deleted
    assert items.get_many(d, u, [attached.item_id]) == {}
    assert items.find(d, u, "recorder", "media", "b") is None
    assert items.find(d, u, "recorder", "media", "b", with_deleted=True).version == 2
    assert attached.item_id not in {i.item_id for i in items.of_user(d, u)}
    assert attached.item_id not in {i.item_id for i in items.page_of_owner(d, u, "recorder", "", 50)}
    assert attached.item_id not in {i.item_id for i in items.of_observation(d, u, oid)}
    assert sum(r.count for r in items.catalog(d, u)) == 1
    assert items.referencing_blob(d, u, "blob_x") == [items.get(d, u, racing.item_id)]
    assert items.thread_sibling(d, u, "recorder", "th-1", racing.item_id) is None
    assert attached.item_id in {i.item_id for i in items.unsettled(d, u, oid)}
    assert attached.item_id in {i.item_id for i in items.unsettled_of_user(d, u)}
    if hasattr(items, "stuck"):
        assert attached.item_id in {i.item_id for i in items.stuck(shard_of(d, u), 2 ** 62, 50)}

    # 提交：版本不对的墓碑不删（期间被重新写入）；进度只推进到 T2 读到的版本，库里更新的保持 pending
    segs.commit(CommitBatch(obs, items=[ItemProgress(racing.item_id, 1, StageStatus.DONE, oid)],
                            tombstones=[replace(tomb, version=1)]))
    assert items.get(d, u, attached.item_id, with_deleted=True) is not None
    cur = items.get(d, u, racing.item_id)
    assert cur.received_version == 1 and cur.processing["segmenting"] == StageStatus.PENDING
    segs.commit(CommitBatch(obs, items=[ItemProgress(racing.item_id, 2, StageStatus.DONE, oid)], tombstones=[tomb]))
    assert items.get(d, u, attached.item_id, with_deleted=True) is None
    assert items.get(d, u, racing.item_id).processing["segmenting"] == StageStatus.DONE


def test_sql_repo_without_tombstone_column_keeps_working_and_refuses_evidence_delete(tmp_path):
    """改表之前代码就能上线：库里没有 deleted_ms 时读写照常，已归入素材线的原文删除返回 409，没归入的照常删。"""
    from conftest import sqlite_db
    from kristal.infrastructure.storage.mysql.capture import MySQLItemRepo
    db = sqlite_db()
    db.execute(f"ALTER TABLE {db.table('items')} DROP COLUMN deleted_ms")
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", db=db)
    assert not MySQLItemRepo(db).supports_tombstones()
    [r] = write(svc, recording("nc-0", 0, "没有墓碑列。"))
    assert svc.items.get(REC, r["item_id"], Access())["item"]["external_id"] == "nc-0"
    rec = svc.ctx.items.get(D, U, r["item_id"])
    rec.observation_id = "obs_1"
    svc.ctx.items.update(rec, rec.version)
    with pytest.raises(DomainError) as e:
        svc.items.delete(REC, r["item_id"])
    assert e.value.http_status == 409
    st = svc.items.deletion_status(REC, svc.items.delete_by_filter(REC, DataDeleteRequest())["deletion_id"])
    assert st["skipped"] >= 1
    [r2] = write(svc, recording("nc-1", 1, "没归入的照常删。"))
    svc.items.delete(REC, r2["item_id"])
    assert svc.ctx.items.get(D, U, r2["item_id"]) is None


# ---------------------------------------------------------------- HTTP

def test_http_delete_returns_202_and_item_disappears(tmp_path):
    from fastapi.testclient import TestClient
    from kristal.starter.config import Settings
    from kristal.starter.web.app import create_app
    s = Settings(log_dir=tmp_path / "logs", mock_data_dir=ROOT / "tests" / "fixtures" / "mock_data",
                 public_base_url="http://testserver", _env_file=None)
    c = TestClient(create_app(s), base_url="http://testserver" + s.base_path)
    hdr = {"X-App-Key": "ak_mock_recorder", "X-User-Id": "u_alice"}
    got = c.get("/v1/items/itm_101", headers=hdr)
    assert got.status_code == 200, got.text
    resp = c.delete("/v1/items/itm_101", headers=hdr)
    assert resp.status_code == 202 and resp.json()["data"] is None
    assert c.get("/v1/items/itm_101", headers=hdr).status_code == 404
    assert c.delete("/v1/items/itm_101", headers=hdr).status_code == 404
    gm = c.post("/v1/items:get", headers=hdr, json={"item_ids": ["itm_101"]})
    assert gm.status_code == 200 and gm.json()["data"]["not_found"] == ["itm_101"]
