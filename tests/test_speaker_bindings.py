"""说话人标签 → 人物（concepts §8.3）：以写入方最新声明的身份为准，身份变了回填同一条素材线里之前的句子并重写受影响的段。
覆盖：规则表、声明的提取（对话 / 转写分段）、写入校验、链路（张三 → 不带 → 李四 → null）、用户订正优先、
只替换说话人变了的段、没变时不重写、对话和录音两种写法、映射仓储契约、缓存续期和不可用时退回读表、注销清理。
"""

from dataclasses import replace
from datetime import timedelta

import pytest

from mem_server.api.graph.persons import AssignRequest, PersonCreateRequest
from mem_server.domain.errors import DomainError
from mem_server.domain.graph.bindings import ABSENT, SpeakerBinding, binding_key, decide, declared_speakers
from mem_server.domain.observation.model import Observation
from mem_server.infrastructure.memory.graph import MemoryPersonRepo

from mem_server.application.container import build_services
from mem_server.domain.observation.kinds.common import GapDurationSegmentation
from mem_server.infrastructure.llm.mock import MockGenerator
from mem_server.infrastructure.tasks.local import LocalTaskQueue, ManualClock

from test_pipeline import BEIJING, REC, ROOT, START, rt, write

D, U = "demo", "u_alice"


@pytest.fixture()
def env():
    """同 test_pipeline：内存实现 + 假时钟手动驱动。"""
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(ROOT / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    return svc, clock, queue, gen


# ---------------- 规则 ----------------
def _b(cluster, pid, declared=True, version=1):
    return SpeakerBinding(binding_key(D, U, "app", "t", cluster), D, U, "app", "t", cluster, pid, declared, "itm_0",
                          version, 0, 0)


@pytest.mark.parametrize("old, value, resolved, changed, upsert", [
    (None, ABSENT, None, False, True),            # 第一次出现、没带：记成“还没有身份”
    (_b("s", None, False), "p_1", "p_1", True, True),   # 还没身份 → 有了：变了，回填
    (_b("s", "p_1"), ABSENT, "p_1", False, False),     # 有身份、这次没带：沿用
    (_b("s", "p_1"), "p_1", "p_1", False, False),      # 一样：什么都不做
    (_b("s", "p_1"), "p_2", "p_2", True, True),        # 换人：变了
    (_b("s", "p_1"), None, None, True, True),          # 显式 null：变了，改回其他人
    (_b("s", None, False), None, None, False, True),   # 还没身份 → 显式认不出：记成声明过，但说话人没变
])
def test_decide_rules(old, value, resolved, changed, upsert):
    dec = decide(D, U, "app", "t", "itm_9", {"s": old} if old else {}, {"s": value}, 100)
    assert dec.resolved["s"] == resolved
    assert ("s" in dec.changed) is changed
    assert bool(dec.upserts) is upsert
    if upsert and old is not None:
        assert dec.upserts[0].version == old.version + 1 and dec.upserts[0].item_id == "itm_9"


def test_declared_speakers_conversation_and_media():
    conv = {"messages": [
        {"id": "m1", "role": "user", "sender": {"id": "me"}},
        {"id": "m2", "role": "participant", "sender": {"id": "spk1"}},
        {"id": "m3", "role": "participant", "sender": {"id": "spk1", "person_id": "p_1"}},
        {"id": "m4", "role": "participant", "sender": {"id": "spk2", "person_id": None}},
        {"id": "m5", "role": "participant"}]}
    assert declared_speakers("conversation", conv) == {"spk1": "p_1", "spk2": None}
    media = {"participants": [{"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}],
             "transcript": {"segments": [{"sender": {"id": "s1"}}, {"sender": {"id": "s2"}}, {"sender": {"id": "s3"}}]}}
    assert declared_speakers("media", media) == {"s1": "p_3", "s3": ABSENT}
    assert declared_speakers("document", {"content": []}) == {}


def test_person_id_must_be_string_or_null():
    from mem_server.domain.capture.validation import validate_payload
    base = {"id": "m1", "role": "participant", "at": "2026-11-10T10:00:00+08:00", "content": [{"type": "text", "text": "x"}]}
    validate_payload("conversation", {"messages": [{**base, "sender": {"id": "s", "person_id": None}}]}, base["at"])
    with pytest.raises(DomainError) as e:
        validate_payload("conversation", {"messages": [{**base, "sender": {"id": "s", "person_id": 3}}]}, base["at"])
    assert e.value.details["path"].endswith("sender.person_id")


# ---------------- 存储 ----------------
def test_binding_repo_contract():
    repo = MemoryPersonRepo()
    rows = [_b("s1", "p_1"), _b("s2", None, False)]
    repo.put_bindings(rows)
    got = repo.bindings_of_thread(D, U, "app", "t")
    assert {c: (b.person_id, b.declared) for c, b in got.items()} == {"s1": ("p_1", True), "s2": (None, False)}
    repo.put_bindings([_b("s1", "p_2", version=2)])
    assert repo.bindings_of_thread(D, U, "app", "t")["s1"].person_id == "p_2"
    assert repo.bindings_of_thread(D, U, "app", "other") == {}
    repo.delete_user(D, U)
    assert repo.bindings_of_thread(D, U, "app", "t") == {}


# ---------------- 链路 ----------------
def chunk(ext, minute, pid=ABSENT, thread="rec-1", lines=3):
    """一段录音的一个文件：本人一句 + spk1 几句。pid：spk1 声明的身份（ABSENT 不带、None 显式认不出）。"""
    sender = {"id": "spk1"} if pid is ABSENT else {"id": "spk1", "person_id": pid}
    at = lambda s: (START + timedelta(minutes=minute, seconds=s)).astimezone(BEIJING).isoformat()  # noqa: E731
    msgs = [{"id": f"{ext}-u", "role": "user", "at": at(0), "content": [{"type": "text", "text": "最近忙什么呢？"}]}]
    msgs += [{"id": f"{ext}-o{i}", "role": "participant", "sender": dict(sender), "at": at(10 + i * 10),
              "content": [{"type": "text", "text": f"在准备换工作的事，第{i}件。"}]} for i in range(lines)]
    return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": ext, "thread_id": thread, "occurred_at": at(0), "payload": {"messages": msgs}}


def speakers(svc, item_id):
    """这条原文里 spk1 那几句（-o*）的说话人归属。"""
    return {a.locator["message_id"]: a.person_id for a in svc.ctx.people.repo.attributions_of_items(D, U, [item_id])
            if a.role == "speaker" and a.locator.get("message_id", "").split("-")[-1].startswith("o")}


def active_segments(svc, oid):
    p = rt(svc)
    return [s for s in p.segments.of_observation(D, U, oid, START - timedelta(days=1), START + timedelta(days=2))
            if not s.superseded]


def settle(svc, clock, queue, minutes=15):
    queue.run_until_idle()
    clock.advance(minutes * 60)
    queue.run_until_idle()


def test_identity_change_backfills_thread_and_rewrites_only_changed_segments(env):
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    oid = Observation.id_of(D, U, "recorder", "rec-1")

    # 文件 1 声明 spk1 = 张三；文件 2 不带身份：沿用张三
    r1, = write(svc, chunk("f1", 0, zs))
    r2, = write(svc, chunk("f2", 2))
    settle(svc, clock, queue)
    f1, f2 = r1["item_id"], r2["item_id"]
    assert set(speakers(svc, f1).values()) == {zs} and set(speakers(svc, f2).values()) == {zs}
    before = {s.segment_id for s in active_segments(svc, oid)}
    assert before and all(zs in s.persons for s in active_segments(svc, oid))

    # 用户手动把文件 1 的一句订正给李四以外的本人（用户订正优先，之后的回填不覆盖）
    svc.persons.assign(REC, AssignRequest(item_id=f1, locators=[{"message_id": "f1-o0"}], scope="segment",
                                          person_id="me"))
    settle(svc, clock, queue)

    # 文件 3（同一段录音、隔 1 小时，是新的一段）声明 spk1 = 李四：之前两个文件里 spk1 的句子回填成李四
    r3, = write(svc, chunk("f3", 60, ls))
    settle(svc, clock, queue)
    s1 = speakers(svc, f1)
    me_id = svc.ctx.people.ensure_me(D, U).person_id
    assert s1["f1-o0"] == me_id                       # 用户订正过的不动
    assert {s1["f1-o1"], s1["f1-o2"]} == {ls}
    assert set(speakers(svc, f2).values()) == {ls}
    assert set(speakers(svc, r3["item_id"]).values()) == {ls}
    now = active_segments(svc, oid)
    assert all(zs not in s.persons for s in now) and any(ls in s.persons for s in now)
    assert not (before & {s.segment_id for s in now})   # 说话人变了的旧段都被替换
    b = svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "rec-1")["spk1"]
    assert (b.person_id, b.declared, b.item_id) == (ls, True, r3["item_id"])

    # 再写一个同样声明李四的文件：没变，不回填、旧段不动
    kept = {s.segment_id for s in active_segments(svc, oid)}
    write(svc, chunk("f4", 62, ls))
    settle(svc, clock, queue)
    assert kept <= {s.segment_id for s in active_segments(svc, oid)} | kept
    assert {s.segment_id for s in active_segments(svc, oid) if s.start_at < START + timedelta(minutes=50)} == \
        {s.segment_id for s in active_segments(svc, oid) if s.segment_id in kept and s.start_at < START + timedelta(minutes=50)}

    # 显式 null：认不出了 → 这条素材线里 spk1 的句子都改回其他人（用户订正的那句还是本人）
    write(svc, chunk("f5", 64, None))
    settle(svc, clock, queue)
    assert set(speakers(svc, f2).values()) == set() and speakers(svc, f1) == {"f1-o0": me_id}
    assert all(ls not in s.persons for s in active_segments(svc, oid))


def test_identity_change_in_recording_transcript(env):
    """录音转写分段（media）同样适用：participants / segments 的 sender。"""
    svc, clock, queue, gen = env
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    from test_pipeline import recording
    r1, = write(svc, recording("rec-a", 0, thread="mt"))        # 文件里写的是 s1 = 张总（p_3）
    settle(svc, clock, queue)
    item = recording("rec-b", 3, thread="mt")
    item["payload"]["participants"][0]["person_id"] = ls          # 之后认出 s1 是李四
    write(svc, item)
    settle(svc, clock, queue)
    got = {a.person_id for a in svc.ctx.people.repo.attributions_of_items(D, U, [r1["item_id"]])
           if a.role == "speaker" and a.cluster_id.endswith(":s1")}
    assert got == {ls}


def test_no_sender_labels_skip_binding(env):
    """没有说话人标签的数据（文档、没有 sender.id 的对话）不进映射。"""
    svc, clock, queue, gen = env
    doc = {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note", "external_id": "n1",
           "occurred_at": START.astimezone(BEIJING).isoformat(), "payload": {"content": [{"type": "text", "text": "记一笔"}]}}
    write(svc, doc)
    settle(svc, clock, queue)
    assert not svc.ctx.people.repo.bindings


# ---------------- 缓存 ----------------
class FakeCache:
    def __init__(self, broken=False):
        self.data, self.gets, self.puts, self.broken = {}, 0, 0, broken

    def get(self, d, u, app, thread):
        self.gets += 1
        if self.broken:
            raise ConnectionError("redis down")
        return self.data.get((d, u, app, thread))

    def put(self, d, u, app, thread, rows):
        self.puts += 1
        if self.broken:
            raise ConnectionError("redis down")
        self.data[(d, u, app, thread)] = dict(rows)


@pytest.mark.parametrize("broken", [False, True])
def test_cache_hit_and_fallback(env, broken):
    svc, clock, queue, gen = env
    cache = FakeCache(broken)
    svc.ctx.people.binding_cache = cache
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    write(svc, chunk("c1", 0, zs, thread="rc"))
    write(svc, chunk("c2", 2, thread="rc"))
    settle(svc, clock, queue)
    assert cache.gets >= 2
    if not broken:
        assert cache.data[(D, U, "recorder", "rc")]["spk1"].person_id == zs
    # 缓存坏了也照样从表里拿到映射：文件 2 沿用张三
    items = {i.external_id: i.item_id for i in svc.ctx.items.of_user(D, U) if i.thread_id == "rc"}
    assert set(speakers(svc, items["c2"]).values()) == {zs}


def test_thread_lock_busy_retries_then_binds(env):
    """同一条素材线的比对串行：锁被别的实例占着时 T1 退避重投，还没挂到素材线，放锁后重投时照常比对。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    oid = Observation.id_of(D, U, "recorder", "rl")
    lock = rt(svc).dispatcher.locker.acquire(f"bind:{D}:{U}:{oid}", 600)
    r1, = write(svc, chunk("l1", 0, zs, thread="rl"))
    queue.drain()                                                             # 只跑到期的：T1 遇锁退避、重投到以后
    assert svc.ctx.items.get(D, U, r1["item_id"]).observation_id is None     # 没挂上：等锁
    assert queue.pending() >= 1
    lock.release()
    queue.run_until_idle()
    assert svc.ctx.items.get(D, U, r1["item_id"]).observation_id == oid
    assert svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "rl")["spk1"].person_id == zs


def test_day_narrative_rewritten_once_per_change(env):
    """身份变了：那一天的叙事重写（标脏合并、按就绪规则写），版本只多一次；没变的写入不让叙事多写。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    write(svc, chunk("n1", 0, zs, thread="rn"), chunk("n2", 2, thread="rn"))
    settle(svc, clock, queue, 30)
    mem = rt(svc).memories.get(D, U, "life_timeline", "day:2026-11-10")
    assert mem is not None
    v0 = mem.version
    write(svc, chunk("n3", 4, ls, thread="rn"))      # 同一段里改口：spk1 是李四
    settle(svc, clock, queue, 30)
    m1 = rt(svc).memories.get(D, U, "life_timeline", "day:2026-11-10")
    assert m1.version == v0 + 1
    segs = active_segments(svc, Observation.id_of(D, U, "recorder", "rn"))
    assert all(zs not in s.persons for s in segs) and any(ls in s.persons for s in segs)
    write(svc, chunk("n4", 6, ls, thread="rn"))      # 再来一条同样声明的：段接着长，叙事按正常的新素材重写
    settle(svc, clock, queue, 30)
    assert rt(svc).memories.get(D, U, "life_timeline", "day:2026-11-10").version == v0 + 2


def test_asr_relabels_sentences_in_an_earlier_file(env):
    """ASR 把第一个文件里 spk1 的几句改标成 spk2：调用方重发这个文件（同 external_id、同句子 id，只传改了的句子），
    这几句归到 spk2 的身份（不带 person_id 时沿用 spk2 在这段录音里的身份），受影响的段重写，spk1 的映射不受影响。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    at = lambda m: (START + timedelta(minutes=m)).astimezone(BEIJING).isoformat()  # noqa: E731

    def msg(i, spk, pid=ABSENT):
        sender = {"id": spk} if pid is ABSENT else {"id": spk, "person_id": pid}
        return {"id": f"m{i}", "role": "participant", "sender": sender, "at": at(i),
                "content": [{"type": "text", "text": f"第{i}句话。"}]}

    def item(msgs, ext="r1"):
        return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
                "external_id": ext, "thread_id": "relabel", "occurred_at": at(0), "payload": {"messages": msgs}}

    r1, = write(svc, item([msg(0, "spk1", zs), msg(1, "spk1", zs), msg(2, "spk2", ls), msg(3, "spk2", ls)]))
    settle(svc, clock, queue)
    iid = r1["item_id"]
    oid = Observation.id_of(D, U, "recorder", "relabel")
    who = lambda: {a.locator["message_id"]: a.person_id  # noqa: E731
                   for a in svc.ctx.people.repo.attributions_of_items(D, U, [iid]) if a.role == "speaker"}
    assert who() == {"m0": zs, "m1": zs, "m2": ls, "m3": ls}
    before = {s.segment_id for s in active_segments(svc, oid)}
    # ASR 改标：m1 其实是 spk2 说的；重发这一句，不带 person_id（沿用 spk2 在这段录音里的身份）
    res, = write(svc, item([msg(1, "spk2")]))
    assert res["status"] == "updated" and res["messages"] == {"added": 0, "updated": 1, "unchanged": 0}
    settle(svc, clock, queue)
    assert who() == {"m0": zs, "m1": ls, "m2": ls, "m3": ls}
    after = active_segments(svc, oid)
    assert not (before & {s.segment_id for s in after})            # 这句所在的段重写了
    binds = svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "relabel")
    assert binds["spk1"].person_id == zs and binds["spk2"].person_id == ls


def test_person_id_declared_once_per_file_is_enough(env):
    """同一个文件里一个标签只要有一句带 person_id，这个标签的句子都归给他；不用每句都写。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    item = chunk("once", 0, thread="once", lines=4)
    item["payload"]["messages"][3]["sender"]["person_id"] = zs          # 只在最后一句写了身份
    r, = write(svc, item)
    settle(svc, clock, queue)
    assert set(speakers(svc, r["item_id"]).values()) == {zs} and len(speakers(svc, r["item_id"])) == 4
    r2, = write(svc, chunk("once-2", 3, thread="once"))                 # 下一个文件一句都不写：沿用
    settle(svc, clock, queue)
    assert set(speakers(svc, r2["item_id"]).values()) == {zs}


def test_conversation_participants_table_and_message_override():
    """对话的 participants 是这个文件的声明表；消息上的 sender.person_id 和它冲突时以消息为准。"""
    payload = {"participants": [{"id": "spk1", "person_id": "p1"}, {"id": "spk2", "person_id": None}, {"id": "spk3"},
                                {"id": "spk4", "person_id": "p4"}],
               "messages": [{"id": "a", "role": "participant", "sender": {"id": "spk1"}},
                            {"id": "b", "role": "participant", "sender": {"id": "spk1", "person_id": "p2"}},
                            {"id": "c", "role": "participant", "sender": {"id": "spk2"}},
                            {"id": "d", "role": "participant", "sender": {"id": "spk3"}}]}
    # spk4 在表里但没说话：不算这个文件的声明
    assert declared_speakers("conversation", payload) == {"spk1": "p2", "spk2": None, "spk3": ABSENT}
    # agent 会话：没有 participants、没有 sender → 不进映射
    assert declared_speakers("conversation", {"messages": [{"id": "x", "role": "user"}, {"id": "y", "role": "assistant"}]}) == {}


def test_conversation_participants_validation():
    from mem_server.domain.capture.validation import validate_payload
    at = "2026-11-10T10:00:00+08:00"
    m = {"id": "m1", "role": "participant", "at": at, "content": [{"type": "text", "text": "x"}], "sender": {"id": "spk9"}}
    for parts, path in [([{"id": "spk1"}], "messages[0].sender.id"),                 # sender.id 不在表里
                        ([{"id": "spk9"}, {"id": "spk9"}], "participants[1].id"),    # 表里 id 重复
                        ([{"id": "spk9", "person_id": 5}], "participants[0].person_id"),
                        ("spk9", "participants")]:
        with pytest.raises(DomainError) as e:
            validate_payload("conversation", {"participants": parts, "messages": [m]}, at)
        assert e.value.details["path"].endswith(path), (parts, e.value.details)
    validate_payload("conversation", {"participants": [{"id": "spk9", "person_id": None}], "messages": [m]}, at)
    validate_payload("conversation", {"messages": [{**m, "sender": None, "role": "assistant"}]}, at)   # 都不传也行


def test_participants_table_attributes_and_follows_thread(env):
    """只在 participants 里声明一次：这个文件里这个标签的句子都归给他；消息上写了别人时这一句（及这个标签）以消息为准；
    下一个文件不带表：沿用；表里改成别人：改口回填。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    at = lambda m: (START + timedelta(minutes=m)).astimezone(BEIJING).isoformat()  # noqa: E731

    def item(ext, minute, parts, senders):
        msgs = [{"id": f"{ext}-{i}", "role": "participant", "sender": s, "at": at(minute + i),
                 "content": [{"type": "text", "text": f"第{i}句。"}]} for i, s in enumerate(senders)]
        payload = {"messages": msgs, **({"participants": parts} if parts is not None else {})}
        return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
                "external_id": ext, "thread_id": "pt", "occurred_at": at(minute), "payload": payload}

    who = lambda iid: {a.locator["message_id"]: a.person_id  # noqa: E731
                       for a in svc.ctx.people.repo.attributions_of_items(D, U, [iid]) if a.role == "speaker"}
    r1, = write(svc, item("p1", 0, [{"id": "spk1", "person_id": zs}, {"id": "spk2"}],
                          [{"id": "spk1"}, {"id": "spk1"}, {"id": "spk2"}]))
    settle(svc, clock, queue)
    assert who(r1["item_id"]) == {"p1-0": zs, "p1-1": zs}                 # spk2 没身份：不归属
    r2, = write(svc, item("p2", 5, None, [{"id": "spk1"}]))               # 不带表：沿用张三
    settle(svc, clock, queue)
    assert who(r2["item_id"]) == {"p2-0": zs}
    r3, = write(svc, item("p3", 8, [{"id": "spk1", "person_id": zs}], [{"id": "spk1", "person_id": ls}]))  # 消息为准
    settle(svc, clock, queue)
    assert who(r3["item_id"]) == {"p3-0": ls}
    assert who(r1["item_id"]) == {"p1-0": ls, "p1-1": ls} and who(r2["item_id"]) == {"p2-0": ls}   # 改口回填


def test_item_follows_current_mapping_even_if_it_declares_the_same(env):
    """一个文件被别的文件回填成别人之后，再处理它自己时（它声明的和映射一样）也要按映射改回来：
    一批里先声明李四、后声明张三，处理完所有句子都要和映射一致，不能停在中间状态。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    rs = write(svc, chunk("x2", 5, ls, thread="mix"), chunk("x1", 0, zs, thread="mix"), chunk("x3", 9, ls, thread="mix"))
    settle(svc, clock, queue)
    final = svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "mix")["spk1"].person_id
    for r in rs:
        assert set(speakers(svc, r["item_id"]).values()) == {final}, (r["external_id"], speakers(svc, r["item_id"]), final)


@pytest.mark.parametrize("seed", range(30))
def test_random_processing_order_converges(env, seed):
    """多个 worker 处理顺序不定（SIT 上一批 27 个文件、前一半声明老周后一半声明王总）：不管什么顺序，
    最后每句 spk1 的话都和这段录音记下的映射一致，没有停在中间状态的文件。"""
    import random
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    files = [chunk(f"r{i:02d}", i * 2, zs if i < 4 else ls, thread="rand") for i in range(8)]
    random.Random(seed).shuffle(files)
    rs = [write(svc, f)[0] for f in files]
    settle(svc, clock, queue)
    final = svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "rand")["spk1"].person_id
    assert final == ls          # 以时间最晚的文件声明的为准，和处理顺序无关
    bad = {r["external_id"]: speakers(svc, r["item_id"]) for r in rs if set(speakers(svc, r["item_id"]).values()) != {final}}
    assert not bad, (final, bad)


def test_decide_older_file_does_not_override():
    old = replace(_b("s", "p_new"), declared_ms=2000, written_ms=50)
    dec = decide(D, U, "app", "t", "itm_old", {"s": old}, {"s": "p_old"}, 100, file_ms=1000, written_ms=90)
    assert dec.resolved["s"] == "p_new" and not dec.changed and not dec.upserts      # 更早的文件：不改映射，句子按最新的
    dec = decide(D, U, "app", "t", "itm_same", {"s": old}, {"s": "p_x"}, 100, file_ms=2000, written_ms=60)
    assert dec.resolved["s"] == "p_x" and dec.changed == {"s"}                       # 同一时间、后写入：生效
    dec = decide(D, U, "app", "t", "itm_new", {"s": old}, {"s": "p_new"}, 100, file_ms=3000, written_ms=1)
    assert not dec.changed and dec.upserts[0].declared_ms == 3000 and dec.upserts[0].version == old.version  # 更新时间，身份没变


def test_late_old_file_with_stale_identity_does_not_revert(env):
    """补传：旧文件带着旧身份晚到，不会把整段录音改回去；重发最新那个文件、换了身份，才算改口。"""
    svc, clock, queue, gen = env
    zs = svc.persons.create(REC, PersonCreateRequest(name="张三"))["person"]["person_id"]
    ls = svc.persons.create(REC, PersonCreateRequest(name="李四"))["person"]["person_id"]
    r2, = write(svc, chunk("s2", 10, ls, thread="late"))
    settle(svc, clock, queue)
    r1, = write(svc, chunk("s1", 0, zs, thread="late"))          # 更早的文件、旧身份、晚到
    settle(svc, clock, queue)
    assert svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "late")["spk1"].person_id == ls
    assert set(speakers(svc, r1["item_id"]).values()) == {ls} and set(speakers(svc, r2["item_id"]).values()) == {ls}
    item = chunk("s2", 10, zs, thread="late")                    # 重发最新的文件，换成张三：生效
    write(svc, item)
    settle(svc, clock, queue)
    assert svc.ctx.people.repo.bindings_of_thread(D, U, "recorder", "late")["spk1"].person_id == zs
    assert set(speakers(svc, r1["item_id"]).values()) == {zs}

