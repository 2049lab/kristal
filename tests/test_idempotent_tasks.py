"""任务幂等（application/pipeline/tasks.py 的完成标记）：同一个任务、同一份输入已经成功处理过 → 重复投递直接结束（消息确认、
不再重投、不调模型）；输入变了照常执行；执行失败不记完成。另含：只重发 participants 时说话人映射的回填。"""

from datetime import timedelta

from kristal.api.graph.persons import PersonCreateRequest
from kristal.application.pipeline.tasks import Dispatcher, TaskHandler
from kristal.domain.ports import Task
from kristal.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

import test_profiles as tp
import pytest

from test_speaker_bindings import active_segments, chunk, settle, speakers


class Counting(TaskHandler):
    name = "test.counting"

    def __init__(self):
        self.runs, self.fp, self.fail = 0, "v1", False

    def fingerprint(self, task):
        return self.fp

    def run(self, task):
        self.runs += 1
        if self.fail:
            raise RuntimeError("boom")


@pytest.fixture()
def bind_env():
    """同 test_speaker_bindings 的 env：内存实现 + 假时钟手动驱动。"""
    from kristal.application.container import build_services
    from kristal.domain.observation.kinds.common import GapDurationSegmentation
    clock = ManualClock(tp.START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = tp.Spy()
    svc = build_services(tp.ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    return svc, clock, queue, gen


def _dispatcher():
    clock = ManualClock(tp.START)
    q = LocalTaskQueue(clock)
    d = Dispatcher(q, MemoryDedup(), MemoryLocker(), MemoryCounter())
    h = Counting()
    d.register(h)
    return d, h


def test_same_input_runs_once_changed_input_runs_again_failure_not_marked():
    d, h = _dispatcher()
    t = Task(h.name, {"k": 1}, "test:1", "rt", "-")
    d.handle(t)
    d.handle(t)                 # 重投：同一份输入 → 跳过
    assert h.runs == 1
    h.fp = "v2"                 # 输入变了 → 照常执行
    d.handle(t)
    assert h.runs == 2
    h.fp, h.fail = "v3", True   # 执行失败：不记完成，重投时还会再跑（分发器把异常抛给队列去重试）
    try:
        d.handle(t)
    except RuntimeError:
        pass
    h.fail = False
    d.handle(t)
    assert h.runs == 4
    d.handle(t)                 # 这次成功了 → 再来就跳过
    assert h.runs == 4


def test_handler_without_fingerprint_always_runs():
    d, h = _dispatcher()
    h.fp = None
    t = Task(h.name, {}, "test:2", "rt", "-")
    d.handle(t)
    d.handle(t)
    assert h.runs == 2


def test_profile_task_redelivered_skips_model_but_rewritten_day_runs(monkeypatch):
    """快照任务：同一天同一版叙事重投 → 不调模型；那一天的叙事重写后（材料变了）→ 照常更新。"""
    clock = ManualClock(tp.START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = tp.Spy()
    from kristal.application.container import build_services
    from kristal.domain.observation.kinds.common import GapDurationSegmentation
    svc = build_services(tp.ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    tp.write(svc, tp.recording("d10", 0, texts=tp.talk("10 日")))
    queue.run_until_idle()
    rt = svc.ctx.pipeline
    n0 = len(gen.of("person.profile"))
    me = tp.me_id(svc)
    task = Task("person.profile", {"account_domain": "demo", "user_id": "u_alice", "person_id": me,
                                   "source": "life_timeline", "unit": "day:2026-11-10"},
                f"profile:demo:u_alice:{me}:life_timeline:day:2026-11-10", "bulk", "-")   # 和投递时同一个去重键（重投）
    rt.dispatcher.handle(task)                     # 和已经跑过的那次输入一样（模拟消息重投）
    assert len(gen.of("person.profile")) == n0, "重投的同一份输入不该再调模型"
    tp.write(svc, tp.recording("d10b", 0, minute=30, texts=tp.talk("10 日下午")))   # 同一天来了新素材：叙事重写
    queue.run_until_idle()
    clock.advance(700)
    queue.run_until_idle()
    assert len(gen.of("person.profile")) > n0, "叙事重写后快照要照常更新"


def test_resend_only_participants_backfills_thread(bind_env):
    """只重发最新的文件、只带新的 participants（spk1: 张三 → 李四）：整段录音里 spk1 的句子回填成李四，受影响的段被替换。"""
    svc, clock, queue, gen = bind_env
    zs = svc.persons.create(tp.REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(tp.REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    files = [chunk("q1", 0, thread="pq"), chunk("q2", 3, thread="pq")]
    for f in files:
        f["payload"]["participants"] = [{"id": "spk1", "person_id": zs}]
    r1, r2 = tp.write(svc, *files)
    settle(svc, clock, queue)
    assert set(speakers(svc, r1["item_id"]).values()) == {zs} == set(speakers(svc, r2["item_id"]).values())
    from kristal.domain.observation.model import Observation
    oid = Observation.id_of("demo", "u_alice", "recorder", "pq")
    before = {s.segment_id for s in active_segments(svc, oid)}
    again = chunk("q2", 3, thread="pq")
    again["payload"] = {"participants": [{"id": "spk1", "person_id": ls}], "messages": []}
    res, = tp.write(svc, again)
    assert res["status"] == "updated"
    settle(svc, clock, queue)
    assert set(speakers(svc, r1["item_id"]).values()) == {ls} and set(speakers(svc, r2["item_id"]).values()) == {ls}
    assert not (before & {s.segment_id for s in active_segments(svc, oid)})
