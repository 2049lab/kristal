"""人生事件线（internals/life-events.md）：规则、归事件的解析校验、仓储契约（内存 + MySQL）、
生产链路端到端（写入 → T2 → T3 → 归事件 → 事件梗概）、幂等、段作废、权限、并发。

MySQL 的仓储用例只在设置了 KRISTAL_TEST_MYSQL_URL 时跑；每个用例用随机账号域，结束时 delete_user 并核对零残留。
"""

from __future__ import annotations

import os
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from conftest import sqlite_db

import pytest

from kristal.api.capture.items import ItemsBatchRequest, SetVisibilityRequest
from kristal.api.common import Caller
from kristal.api.memory.types.life_timeline import LifeEventsGetRequest, LifeEventsListRequest, LifeTimelineGetRequest
from kristal.application.container import build_services
from kristal.domain.memory.types.life_timeline.event_prompts import ASSIGN
from kristal.domain.memory.types.life_timeline.events import (CONSUMER, AssignResult, EventEntry, EventLink,
                                                                 LifeEvent, LooseTopic, attention, can_transition,
                                                                 event_unit, link_key)
from kristal.domain.models import (EventCategory, EventLinkKind, EventNature, EventOutcome, EventStatus, Lane,
                                      LooseReason)
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.memory.types.life_timeline import MemoryLifeEventRepo
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

ROOT = Path(__file__).resolve().parents[1]
BEIJING = timezone(timedelta(hours=8))
START = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)
REC = Caller("recorder", "demo", "u_alice", None, "aksk")
AS = Caller("assistant", "demo", "u_alice", None, "aksk")
D, U = "demo", "u_alice"


# ---------------------------------------------------------------- 规则

def _entry(seg, eid, day, span=0.5, start=0, d="d", u="u"):
    return EventEntry(seg, eid, d, u, day, start, "f", "happened", 0.5, False, span, [0], "lbl")


def test_attention_and_status_rules():
    xs = [_entry("s1", "e", date(2026, 11, 8), 1.0), _entry("s2", "e", date(2026, 11, 9), 0.5),
          _entry("s3", "e", date(2026, 11, 9), 0.2)]
    assert attention([]) == 0.0
    assert attention(xs) == round(0.4 * 2 / 3 + 0.6 * 1.7 / 3, 3)
    assert attention(xs * 3) == round(0.4 * 2 / 3 + 0.6, 3)  # 篇幅封顶，天数没满
    P, H, R = EventNature.PURSUIT, EventNature.HAPPENING, EventNature.ROUTINE
    assert can_transition(P, EventStatus.BREWING, EventStatus.ACTIVE, None)
    assert not can_transition(P, EventStatus.BREWING, EventStatus.ENDED, EventOutcome.ACHIEVED)  # 酝酿不能直接达成
    assert can_transition(P, EventStatus.BREWING, EventStatus.ENDED, EventOutcome.ABANDONED)
    assert not can_transition(P, EventStatus.ACTIVE, EventStatus.ENDED, None)  # 结束要带结局
    assert not can_transition(H, EventStatus.ACTIVE, EventStatus.BREWING, None)
    assert not can_transition(R, EventStatus.ACTIVE, EventStatus.ENDED, EventOutcome.LAPSED)  # 习惯没有结束
    assert not can_transition(P, EventStatus.ACTIVE, EventStatus.DORMANT, None)  # 沉寂只由时间判定
    e = LifeEvent("e1", "d", "u", "t", P, EventCategory.WORK, EventStatus.ENDED, EventOutcome.ACHIEVED,
                  [{"day": "2026-11-08", "status": "brewing", "outcome": None},
                   {"day": "2026-11-09", "status": "active", "outcome": None},
                   {"day": "2026-11-12", "status": "ended", "outcome": "achieved"}],
                  last_ms=int(START.timestamp() * 1000))
    assert e.status_at(date(2026, 11, 9)) == (EventStatus.BREWING, None)   # 写 11-09 时只知道它在酝酿
    assert e.status_at(date(2026, 11, 10)) == (EventStatus.ACTIVE, None)
    assert e.status_at(None) == (EventStatus.ENDED, EventOutcome.ACHIEVED)
    e.status = EventStatus.ACTIVE
    assert e.shown_status(START + timedelta(days=31)) is EventStatus.DORMANT
    assert e.shown_status(START + timedelta(days=5)) is EventStatus.ACTIVE
    k1, f1, t1 = link_key("d", "u", "evt_b", "evt_a", EventLinkKind.CONFLICTS)
    k2, f2, t2 = link_key("d", "u", "evt_a", "evt_b", EventLinkKind.CONFLICTS)
    assert k1 == k2 and (f1, t1) == ("evt_a", "evt_b")  # 牵制无方向
    assert link_key("d", "u", "evt_b", "evt_a", EventLinkKind.CAUSES)[0] != link_key("d", "u", "evt_a", "evt_b",
                                                                                      EventLinkKind.CAUSES)[0]


def _assign_payload():
    return {"candidates": [{"ref": "E1"}],
            "segments": [{"ref": "c1", "topics": [{"ref": "c1.t1", "what": "{{me}}和同事推进项目"},
                                                  {"ref": "c1.t2", "what": "同事在部署模型"}]},
                         {"ref": "c2", "topics": [{"ref": "c2.t1", "what": "{{me}}要搬家"}]}]}


def test_assign_parse_hard_checks():
    p = _assign_payload()
    ok = {"routes": [{"topic": "c1.t1", "to": "E1", "whose": "shared", "span": "大半段"}, {"topic": "c1.t2", "to": "N1"}, {"topic": "c2.t1", "to": "none", "reason": "看法"}],
          "new": [{"id": "N1", "title": "拉老友进团队", "nature": "推进", "category": "关系", "status": "酝酿"},
                  {"id": "N2", "title": "没人用的新事件", "nature": "推进", "category": "其他"}],
          "entries": [{"segment": "c1", "event": "E1", "fact": "推进了", "mode": "发生", "weight": 0.9, "milestone": True},
                      {"segment": "c1", "event": "N1", "fact": "约了老板", "mode": "打算", "weight": 2}],
          "status": [{"event": "E1", "to": "结束", "outcome": "达成", "evidence": "c1.t1"},
                     {"event": "E1", "to": "结束", "evidence": "c9.t9"}],
          "links": [{"from": "E1", "to": "N1", "kind": "enables", "reason": "r", "evidence": "c1.t2"},
                    {"from": "E1", "to": "N1", "kind": "part_of", "reason": "r", "evidence": "c1.t2"},
                    {"from": "E1", "to": "E1", "kind": "causes", "reason": "r", "evidence": "c1.t2"}]}
    out = ASSIGN.parse(ok, p)
    assert [n["id"] for n in out["new"]] == ["N1"]  # 没有记录的新事件丢掉
    assert out["new"][0]["category"] is EventCategory.RELATIONSHIP and out["new"][0]["status"] is EventStatus.BREWING
    assert out["routes"][0] == {"topic": "c1.t1", "to": "E1", "whose": "shared", "span": "most"}
    assert out["routes"][2] == {"topic": "c2.t1", "to": "none", "reason": LooseReason.OPINION, "whose": "me", "span": "few"}  # 没写的取默认
    assert out["entries"][1]["weight"] == 1.0 and out["entries"][1]["mode"] == "planned"
    assert len(out["status"]) == 1 and out["status"][0]["outcome"] is EventOutcome.ACHIEVED  # 证据不存在的丢掉
    assert [x["kind"] for x in out["links"]] == [EventLinkKind.ENABLES]  # 属于只由整理建；自环丢掉
    with pytest.raises(ValueError, match="没有给出去向"):
        ASSIGN.parse({**ok, "routes": ok["routes"][:2]}, p)
    with pytest.raises(ValueError, match="没有记录"):
        ASSIGN.parse({**ok, "entries": ok["entries"][:1]}, p)


def test_assign_never_opens_an_event_for_things_that_are_only_other_peoples():
    """同事自己在忙的事，{{me}}只是在场：模型新建了事件也不收，话题记成“他人之事”；归入已有事件的不受影响。"""
    out = ASSIGN.parse({
        "routes": [{"topic": "c1.t2", "whose": "shared", "to": "N1"}, {"topic": "c1.t1", "whose": "others", "to": "E1"},
                   {"topic": "c2.t1", "whose": "me", "to": "N2"}],
        "new": [{"id": "N1", "title": "同事部署模型"}, {"id": "N2", "title": "搬家"}],
        "entries": [{"segment": "c1", "event": "N1", "fact": "同事在部署"}, {"segment": "c1", "event": "E1", "fact": "推进了"},
                    {"segment": "c2", "event": "N2", "fact": "定了搬家"}]}, _assign_payload())
    assert [n["id"] for n in out["new"]] == ["N2"]
    assert (out["routes"][0]["to"], out["routes"][0]["reason"]) == ("none", LooseReason.OTHERS)
    assert out["routes"][1]["to"] == "E1" and [e["event"] for e in out["entries"]] == ["E1", "N2"]
    # 家人的大事算{{me}}的（提示词里归到 me）：话题里没写到{{me}}也能新建
    p = _assign_payload()
    p["segments"][1]["topics"][0]["what"] = "妈妈下周做手术"
    family = ASSIGN.parse({"routes": [{"topic": t, "to": "none"} for t in ("c1.t1", "c1.t2")] +
                                     [{"topic": "c2.t1", "whose": "me", "to": "N1"}],
                           "new": [{"id": "N1", "title": "妈妈做手术"}],
                           "entries": [{"segment": "c2", "event": "N1", "fact": "妈妈下周做手术"}]}, p)
    assert [n["id"] for n in family["new"]] == ["N1"]


# ---------------------------------------------------------------- 仓储契约

def _mysql():
    from conftest import mysql_db
    return mysql_db()


REPOS = ["memory", "sqlite"] + (["mysql"] if os.environ.get("KRISTAL_TEST_MYSQL_URL") else [])


@pytest.fixture(params=REPOS)
def repo(request):
    d, u = "t" + secrets.token_hex(4), "u1"
    if request.param == "memory":
        yield MemoryLifeEventRepo(), d, u
        return
    from kristal.infrastructure.storage.mysql.types.life_timeline import MySQLLifeEventRepo
    db = _mysql() if request.param == "mysql" else sqlite_db()
    r = MySQLLifeEventRepo(db)
    try:
        yield r, d, u
    finally:
        r.delete_user(d, u)
        left = {t: db.fetch_one(f"SELECT COUNT(*) n FROM {db.table(t)} WHERE account_domain=%s", (d,))["n"]
                for t in ("life_events", "life_event_entries", "life_event_links", "life_event_loose")}
        db.close()
        assert not any(left.values()), f"有残留：{left}"


def _event(eid, d, u, last, first=None, nature=EventNature.PURSUIT, cat=EventCategory.WORK):
    return LifeEvent(eid, d, u, f"事件{eid}", nature, cat, EventStatus.ACTIVE, None,
                     [{"day": "2026-11-08", "status": "active", "outcome": None, "segment_id": "s"}],
                     first if first is not None else last, last, 1, 0.3, origin="assign:s", created_ms=1, updated_ms=1)


def test_repo_apply_query_and_remove(repo):
    r, d, u = repo
    e1, e2 = _event("evt_1", d, u, 2000, 1000), _event("evt_2", d, u, 5000, 4000, EventNature.HAPPENING, EventCategory.FAMILY)
    x1 = _entry("seg_a", "evt_1", date(2026, 11, 8), start=1000, d=d, u=u)
    x2 = _entry("seg_b", "evt_1", date(2026, 11, 9), start=2000, d=d, u=u)
    x3 = _entry("seg_b", "evt_2", date(2026, 11, 9), start=2000, d=d, u=u)
    key, f, t = link_key(d, u, "evt_1", "evt_2", EventLinkKind.CAUSES)
    link = EventLink(key, d, u, f, t, EventLinkKind.CAUSES, "因为", ["seg_b"], "assign:seg_b", date(2026, 11, 9), 1)
    loose = LooseTopic("seg_c", 0, d, u, date(2026, 11, 9), "看法", "me", LooseReason.OPINION, created_ms=1)
    r.apply(d, u, [], AssignResult([e1, e2], [x1, x2, x3], [], [link], [loose]), [e1, e2])
    assert set(r.get_many(d, u, ["evt_1", "evt_2", "nope"])) == {"evt_1", "evt_2"}
    assert r.get_many(d, "other", ["evt_1"]) == {}  # 用户隔离
    assert [e.event_id for e in r.candidates(d, u, 1500, 10)] == ["evt_2", "evt_1"]
    assert [e.event_id for e in r.candidates(d, u, 3000, 10)] == ["evt_2"]
    assert [x.segment_id for x in r.entries_of(d, u, ["evt_1"])] == ["seg_a", "seg_b"]
    assert {(x.segment_id, x.event_id) for x in r.entries_on_day(d, u, date(2026, 11, 9))} == {("seg_b", "evt_1"), ("seg_b", "evt_2")}
    assert r.processed(d, u, ["seg_a", "seg_c", "seg_z"]) == {"seg_a", "seg_c"}
    assert [l.kind for l in r.links_of(d, u, ["evt_2"])] == [EventLinkKind.CAUSES]
    assert [x.what for x in r.loose(d, u, consumed=False)] == ["看法"]
    # 列表：按 last_ms 倒序翻页、按类别筛、按活跃区间筛
    page1 = r.list(d, u, [], [], None, None, "last_desc", None, 1)
    page2 = r.list(d, u, [], [], None, None, "last_desc", (page1[0].last_ms, page1[0].event_id), 1)
    assert [e.event_id for e in page1 + page2] == ["evt_2", "evt_1"]
    assert [e.event_id for e in r.list(d, u, [], [], None, None, "first_asc", None, 5)] == ["evt_1", "evt_2"]
    assert [e.event_id for e in r.list(d, u, [], ["family"], None, None, "last_desc", None, 5)] == ["evt_2"]
    assert [e.event_id for e in r.list(d, u, ["pursuit"], [], 1500, 4000, "last_desc", None, 5)] == ["evt_1"]
    # 段作废：它的记录、候补删掉；关系由调用方合好（证据全没了才删），按键显式删除；按来源能找到它发现的关系
    assert [l.link_key for l in r.links_by_origin(d, u, ["assign:seg_b"])] == [key]
    gone = AssignResult()
    gone.links_delete = [key]
    r.apply(d, u, ["seg_b", "seg_c"], gone, [])
    assert [x.segment_id for x in r.entries_of(d, u, ["evt_1", "evt_2"])] == ["seg_a"]
    assert r.links_of(d, u, ["evt_1"]) == [] and r.loose(d, u) == []
    # 关系整行存取：状态、失效日期、历史
    from kristal.domain.models import LinkStatus
    ended = EventLink(key, d, u, f, t, EventLinkKind.CAUSES, "因为", ["seg_a"], "tidy:x", date(2026, 11, 8), 1,
                      LinkStatus.ENDED, date(2026, 11, 20), [{"day": "2026-11-20", "op": "ended", "kind": "causes",
                                                              "reason": "不再相关", "origin": "tidy:x"}], 5)
    r.apply(d, u, [], AssignResult(links=[ended]), [])
    [back] = r.links_of(d, u, ["evt_1"])
    assert (back.status, back.until_day, back.history[0]["op"], back.updated_ms) == (LinkStatus.ENDED, date(2026, 11, 20), "ended", 5)
    # 条件写回：version 对得上才写
    cur = r.get_many(d, u, ["evt_1"])["evt_1"]
    cur.title = "新标题"
    assert r.save_events(d, u, [cur]) == ["evt_1"] and cur.version == 2
    stale = r.get_many(d, u, ["evt_1"])["evt_1"]
    stale.version = 1
    assert r.save_events(d, u, [stale]) == []
    assert r.get_many(d, u, ["evt_1"])["evt_1"].title == "新标题"


# ---------------------------------------------------------------- 端到端

def recording(ext, offset_min, thread="meeting-1", texts=("这周把检索方案定下来。", "我倾向混合检索。"), **kw):
    at = (START + timedelta(minutes=offset_min)).astimezone(BEIJING).isoformat()
    segs = [{"time_ms": [i * 5000, i * 5000 + 4000], "sender": {"id": "s1" if i % 2 == 0 else "s2"}, "text": t}
            for i, t in enumerate(texts)]
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": kw.get("subtype", "audio"),
            "external_id": ext, "thread_id": thread, "occurred_at": at, **({"visibility": kw["visibility"]} if "visibility" in kw else {}),
            "payload": {"media_type": "audio", "ref": {"blob_id": "blob_101"},
                        "participants": [{"id": "s1", "person_id": "p_3", "name": "张总"}, {"id": "s2", "role": "user"}],
                        "transcript": {"segments": segs}}}


def make():
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=120, event_debounce=30,
                         story_debounce=30)
    return svc, clock, queue, gen


@pytest.fixture()
def env():
    return make()


def write(svc, *items):
    return svc.items.write_batch(REC, ItemsBatchRequest(items=list(items)))["results"]


def test_segments_to_event_line_and_api(env):
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="meeting-2", texts=("下午接着聊上线。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    repo = p.life_events
    segs = p.segments.between(D, U, START - timedelta(days=1), START + timedelta(days=1))
    assert len(segs) == 2 and all(s.points for s in segs)  # 要点存进了段，就是归事件的话题
    [ev] = repo.candidates(D, U, 0, 10)
    assert sorted(x.segment_id for x in repo.entries_of(D, U, [ev.event_id])) == sorted(s.segment_id for s in segs)
    assert ev.days == 1 and ev.first_ms <= ev.last_ms and ev.attention > 0
    assert p.cursors.get(D, U, CONSUMER) == p.segments.latest_revision(D, U)
    assert gen.calls.count("life_timeline.assign") == 1  # 30 分钟（测试里 120 秒）防抖内闭合的两段一次归完
    card = p.memories.get(D, U, "life_timeline", event_unit(ev.event_id))
    assert card is not None and card.level == "event" and card.data["event_id"] == ev.event_id
    assert card.data["period"] == "2026-11-10" and len(card.data["period"]) <= 16  # 向量索引的 period 列上限 16
    assert {s for s, _ in card.sources} == {s.segment_id for s in segs}
    assert card.label.groups == {g for s in segs for g in s.label.groups}  # 配料表 = 记录的出处段
    # 读接口
    got = svc.life_events.list(REC, LifeEventsListRequest())
    assert got["complete"] and [e["event_id"] for e in got["events"]] == [ev.event_id]
    assert got["events"][0]["status"] == "active" and "entries" not in got["events"][0] or got["events"][0].get("entries") is None
    full = svc.life_events.get(REC, LifeEventsGetRequest(event_ids=[ev.event_id], include_segments=True))
    item = full["events"][0]
    assert len(item["entries"]) == 2 and item["links"] == [] and {s["segment_id"] for s in full["segments"]} == \
        {s.segment_id for s in segs}
    assert "{{" not in item["summary"] and "{{" not in "".join(x["fact"] for x in item["entries"])  # 代号已渲染
    # 事件的记忆不从叙事接口出来；变更流发 life_event.*
    assert svc.life_timeline.get(REC, LifeTimelineGetRequest(memory_ids=[card.memory_id]))["memories"] == []
    types = [c["type"] for c in svc.observe.changes(REC, None, 200, "c_10001")["changes"]]
    assert "life_event.updated" in types
    assert svc.life_events.list(REC, LifeEventsListRequest(status=["ended"]))["events"] == []
    assert svc.life_events.list(REC, LifeEventsListRequest(min_importance=0.99))["events"] == []


def test_assign_is_idempotent(env):
    """重复投递、游标回退（模拟崩在写入和推进游标之间）：已经归过的段跳过，不重复建事件、不重复调模型。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    before = (len([e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]), gen.calls.count("life_timeline.assign"))
    p.submit_followup("life_timeline.assign", D, U, Lane.RT, "redo")
    queue.run_until_idle()
    p.cursors.advance(D, U, CONSUMER, p.cursors.get(D, U, CONSUMER), p.cursors.get(D, U, CONSUMER))  # 不变
    # 游标回退到 0：重读全部日志
    p.cursors._c[(D, U, CONSUMER)] = 0  # noqa: SLF001  内存实现：直接改游标模拟崩溃
    p.submit_followup("life_timeline.assign", D, U, Lane.RT, "redo2")
    queue.run_until_idle()
    assert (len([e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]), gen.calls.count("life_timeline.assign")) == before
    assert p.cursors.get(D, U, CONSUMER) == p.segments.latest_revision(D, U)


def test_overwrite_moves_entries_and_empty_event_is_deleted(env):
    """原文覆盖 → 旧段作废、新段生成：旧段的记录删掉，新段重新归（归进已有事件）；事件一条记录都不剩时删除，梗概随之删除。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    old = {x.segment_id for x in p.life_events.entries_of(D, U, [ev.event_id])}
    write(svc, recording("r-0", 0, texts=("改了内容。",)))
    queue.run_until_idle()
    now = {x.segment_id for x in p.life_events.entries_of(D, U, [ev.event_id])}
    assert now and not (now & old) and len([e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]) == 1
    # 只作废、不新增：直接从素材线上作废这一段
    from kristal.domain.observation.repositories import CommitBatch
    [seg] = p.segments.get_many(D, U, sorted(now))
    obs = p.observations.get(D, U, seg.observation_id)
    p.segments.commit(CommitBatch(obs, [], [seg]))
    p.submit_consume(D, U, Lane.RT, "t")
    queue.run_until_idle()
    e = p.life_events.get_many(D, U, [ev.event_id])[ev.event_id]
    assert e.deleted and p.life_events.entries_of(D, U, [ev.event_id]) == []
    assert p.memories.get(D, U, "life_timeline", event_unit(ev.event_id)) is None
    assert svc.life_events.list(REC, LifeEventsListRequest())["events"] == []
    assert "life_event.deleted" in [c["type"] for c in svc.observe.changes(REC, None, 500, "c_10001")["changes"]]


def test_events_permissions_and_withheld(env):
    """事件的权限按梗概的配料表：读取方对其中某类数据要确认时，事件进 withheld；批准后凭票据取回，形状同 events:get。"""
    svc, clock, queue, gen = env
    it = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
          "external_id": "c-0", "occurred_at": START.astimezone(BEIJING).isoformat(), "visibility": "once",
          "payload": {"messages": [{"id": "m1", "role": "user", "at": START.astimezone(BEIJING).isoformat(),
                                    "content": [{"type": "text", "text": "这周把检索方案定下来。"}]}]}}
    write(svc, it)
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    mine = svc.life_events.list(REC, LifeEventsListRequest())
    assert mine["events"] == [] and mine["withheld"]  # once：没有权限设置时写入方自己也要确认（concepts §6.5）
    other = svc.life_events.list(AS, LifeEventsListRequest())
    assert other["events"] == [] and not other["complete"] and other["withheld"][0]["subtype"] == "transcript.ambient"
    got = svc.life_events.get(AS, LifeEventsGetRequest(event_ids=[ev.event_id]))
    assert got["events"] == [] and got["withheld"]
    from kristal.api.access.authorization import ApproveRequest, TicketReadRequest
    w = got["withheld"][0]
    svc.authorization.approve(AS, ApproveRequest.model_validate({"level": "once", "grants": [{"ticket": w["ticket"], "all": True}]}))
    back = svc.authorization.ticket_read(AS, w["ticket"], TicketReadRequest())
    assert back["complete"] and [e["event_id"] for e in back["events"]] == [ev.event_id] and back["events"][0]["entries"]
    bob = Caller("recorder", "demo", "u_bob", None, "aksk")
    assert svc.life_events.list(bob, LifeEventsListRequest())["events"] == []  # 用户隔离
    assert svc.life_events.get(bob, LifeEventsGetRequest(event_ids=[ev.event_id]))["events"] == []


def test_concurrent_assign_does_not_duplicate(env):
    """两个“实例”同时执行同一用户的归事件：用户锁串行，拿不到锁的延迟重投；最后只有一个事件、每段只归一次。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="meeting-2", texts=("另一件事。",)))
    queue.drain()  # 段都切好、T3 已投了归事件（延迟中）
    for _ in range(5):
        queue.run_until_idle()
    p = svc.ctx.pipeline
    from kristal.domain.ports import Task
    p.cursors._c[(D, U, CONSUMER)] = 0  # noqa: SLF001
    task = Task("life_timeline.assign", {"account_domain": D, "user_id": U}, "x", Lane.RT, "t")
    errors = []

    def go():
        try:
            p.dispatcher.handle(task)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    queue.run_until_idle()
    assert not errors
    evs = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    entries = p.life_events.entries_of(D, U, [e.event_id for e in evs])
    assert len(evs) == 1 and len(entries) == len({x.segment_id for x in entries}) == 2


def test_visibility_tightened_updates_event_label(env):
    """原文密级变严：段重切（配料表不同就是另一个段），旧段的记录删掉、新段重新归，事件梗概的配料表随之收紧。"""
    svc, clock, queue, gen = env
    [r] = write(svc, recording("v-0", 0))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    svc.items.set_visibility(REC, r["item_id"], SetVisibilityRequest(visibility="once"))
    queue.run_until_idle()
    card = p.memories.get(D, U, "life_timeline", event_unit(ev.event_id))
    assert card is not None and card.label.visibility == "once"


# ---------------------------------------------------------------- 第 2 步：事件叙事、整理

def _run_tidy(p, queue):
    from kristal.domain.ports import Task
    p.dispatcher.handle(Task("life_timeline.tidy", {"account_domain": D, "user_id": U}, "tidy", Lane.BULK, "t"))
    queue.run_until_idle()


def test_story_written_above_threshold_only(env):
    """事件叙事只给够分量的事件写：门槛之下没有；调低门槛后写出 story:<id>，events:get 带上它。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    assert p.memories.get(D, U, "life_timeline", f"story:{ev.event_id}") is None  # 1 天、mock 影响度 0.4：门槛之下
    model = p.models.get("life_timeline")
    model.story_min_importance = 0.1
    p.regenerate(D, U, "life_timeline", [f"story:{ev.event_id}"], "t")  # 梗概没变时不会带起叙事：直接重写这一单元
    queue.run_until_idle()
    story = p.memories.get(D, U, "life_timeline", f"story:{ev.event_id}")
    assert story is not None and story.level == "story" and story.content_template
    got = svc.life_events.get(REC, LifeEventsGetRequest(event_ids=[ev.event_id]))["events"][0]
    assert got["story"]["narrative"] and "{{" not in got["story"]["narrative"]
    assert svc.life_timeline.get(REC, LifeTimelineGetRequest(memory_ids=[story.memory_id]))["memories"] == []


def _seed_two(p, title_b="同一件事", cat_b=EventCategory.WORK, attention_b=0.2):
    """两段、两个事件（绕开归事件直接写）：A 有两段记录，B 一段。"""
    from kristal.domain.memory.types.life_timeline.events import refresh
    segs = sorted(p.segments.between(D, U, START - timedelta(days=1), START + timedelta(days=1)), key=lambda s: s.start_at)
    now = int(START.timestamp() * 1000)
    a = _event("evt_a", D, U, now, now)
    b = _event("evt_b", D, U, now, now, cat=cat_b)
    a.title, b.title = "同一件事", title_b
    xa = [EventEntry(s.segment_id, "evt_a", D, U, s.local_day, int(s.start_at.timestamp() * 1000), "a 的记录", "happened",
                     0.6, False, 0.5, [0], s.label_id) for s in segs]
    xb = [EventEntry(segs[0].segment_id, "evt_b", D, U, segs[0].local_day, int(segs[0].start_at.timestamp() * 1000), "b 的记录",
                     "mentioned", 0.3, False, 0.2, [1], segs[0].label_id)]
    refresh(a, xa, now)
    refresh(b, xb, now)
    b.attention = attention_b
    p.life_events.apply(D, U, [], AssignResult([a, b], xa + xb, [], [], []), [a, b])
    for e in ("evt_a", "evt_b"):
        p.regenerate(D, U, "life_timeline", [f"event:{e}"], "t")
    return segs


def test_tidy_merges_and_redirects(env):
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="m2", texts=("另一段。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    p.life_events.delete_user(D, U)
    segs = _seed_two(p)
    queue.run_until_idle()
    _run_tidy(p, queue)  # mock 整理：同名的合并
    a, b = (p.life_events.get_many(D, U, ["evt_a", "evt_b"])[k] for k in ("evt_a", "evt_b"))
    assert b.merged_into == "evt_a" and b.deleted and not a.deleted
    xs = p.life_events.entries_of(D, U, ["evt_a", "evt_b"])
    assert {x.event_id for x in xs} == {"evt_a"} and len(xs) == len(segs)  # 同一段两边都有：合成一条
    both = [x for x in xs if x.segment_id == segs[0].segment_id][0]
    assert "a 的记录" in both.fact and "b 的记录" in both.fact
    got = svc.life_events.get(REC, LifeEventsGetRequest(event_ids=["evt_b"]))["events"]
    assert [(e["event_id"], e.get("requested_id")) for e in got] == [("evt_a", "evt_b")]  # 跟一跳重定向
    assert p.memories.get(D, U, "life_timeline", "event:evt_b") is None
    types = [c["type"] for c in svc.observe.changes(REC, None, 500, "c_10001")["changes"]]
    assert "life_event.merged" in types
    assert p.life_events.tidy_state(D, U)[0] > 0


def test_tidy_guards_and_version_conflict(env):
    """护栏：不同类别不合并；version 变了（整理期间被归事件改过）的跳过。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="m2", texts=("另一段。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    p.life_events.delete_user(D, U)
    _seed_two(p, cat_b=EventCategory.FAMILY)
    queue.run_until_idle()
    _run_tidy(p, queue)
    assert p.life_events.get_many(D, U, ["evt_b"])["evt_b"].merged_into is None  # 类别不同：不合并
    # version 冲突：在“想”和“改”之间别人改了 evt_b
    p.life_events.delete_user(D, U)
    _seed_two(p)
    queue.run_until_idle()
    from kristal.application.memory.types.life_timeline import tidy as tidy_mod
    orig = tidy_mod.TidyEvents._apply

    def racing(self, d, u, *args):
        e = p.life_events.get_many(d, u, ["evt_b"])["evt_b"]
        p.life_events.save_events(d, u, [e])  # version + 1
        return orig(self, d, u, *args)
    tidy_mod.TidyEvents._apply = racing
    try:
        _run_tidy(p, queue)
    finally:
        tidy_mod.TidyEvents._apply = orig
    assert p.life_events.get_many(D, U, ["evt_b"])["evt_b"].merged_into is None


def test_tidy_demote_guard_and_dormant(env):
    """模型的退回只对重要程度 < 0.5 的生效；满 30 天没有记录的进行中事件落库为沉寂。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="m2", texts=("另一段。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    p.life_events.delete_user(D, U)
    _seed_two(p, title_b="别的事", attention_b=0.9)
    queue.run_until_idle()
    gen.overrides = {"life_timeline.tidy": {"merges": [], "promotes": [], "links": [], "fixes": [],
                                            "demotes": [{"event": "E1", "reason": "x"}, {"event": "E2", "reason": "x"}]}}
    clock.set(START + timedelta(days=40))
    _run_tidy(p, queue)
    gen.overrides = {}
    a, b = (p.life_events.get_many(D, U, ["evt_a", "evt_b"])[k] for k in ("evt_a", "evt_b"))
    kept = [e for e in (a, b) if not e.deleted]
    assert kept and all(e.status is EventStatus.DORMANT for e in kept)
    assert not b.deleted  # 关注度 0.9：护栏挡住退回


# ---------------------------------------------------------------- 第 3–5 步：叙事读事件、画像、上下文包

def test_events_view_never_uses_the_future():
    """写 11-09 那一章：前情只到 11-08，11-10 的记录、11-10 才成立的关系、11-10 的状态变化都看不到；按关系排成链。"""
    from kristal.domain.memory.types.life_timeline.events import events_view
    e1 = _event("e1", "d", "u", 3, 1)
    e1.status_log = [{"day": "2026-11-08", "status": "active", "outcome": None},
                     {"day": "2026-11-10", "status": "ended", "outcome": "achieved"}]
    e2 = _event("e2", "d", "u", 2, 2)
    xs = [EventEntry("s8", "e1", "d", "u", date(2026, 11, 8), 1, "起头的事", "happened", 0.5, True, 0.5, [0], "l"),
          EventEntry("s9", "e1", "d", "u", date(2026, 11, 9), 2, "今天推进", "happened", 0.5, False, 0.5, [0], "l"),
          EventEntry("s10", "e1", "d", "u", date(2026, 11, 10), 3, "明天才发生", "happened", 0.5, True, 0.5, [0], "l"),
          EventEntry("s9", "e2", "d", "u", date(2026, 11, 9), 2, "另一件今天的事", "happened", 0.5, False, 0.5, [1], "l")]
    k1 = link_key("d", "u", "e1", "e2", EventLinkKind.ENABLES)
    k2 = link_key("d", "u", "e2", "e1", EventLinkKind.CAUSES)
    links = [EventLink(k1[0], "d", "u", "e1", "e2", EventLinkKind.ENABLES, "e1 给 e2 创造了条件", ["s9"], "assign:s9", date(2026, 11, 9)),
             EventLink(k2[0], "d", "u", "e2", "e1", EventLinkKind.CAUSES, "以后才知道的因果", ["s10"], "assign:s10", date(2026, 11, 10))]
    v = events_view(date(2026, 11, 9), date(2026, 11, 9), {"e1": e1, "e2": e2}, {"e1": "事件一"}, xs, links,
                    {"s9": "c3"}, True)
    assert "起头的事" in v.text and "今天推进（c3）" in v.text and "另一件今天的事" in v.text
    assert "明天才发生" not in v.text and "以后才知道的因果" not in v.text and "结束" not in v.text
    assert "促成" in v.text and v.text.index("事件一") < v.text.index("另一件今天的事")  # 链：e1 促成 e2
    assert set(v.refs.values()) == {"e1", "e2"} and v.prior_segments == ["s8"]
    month = events_view(date(2026, 11, 1), date(2026, 11, 30), {"e1": e1, "e2": e2}, {}, xs, links, {}, False)
    assert "明天才发生" in month.text and "这段时间涉及的事" in month.text


def test_day_narrative_reads_events_and_links_chapters(env):
    """11-10、11-11 两天：11-11 的日叙事读到事件的前情；立意判定的事件写进章节关系表，
    life_timeline:get 的 data.events 带当前标题，events:get 的 chapters 反查得到两天的章节。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=3))
    write(svc, recording("d10", 0), recording("d11", 24 * 60, thread="t11", texts=("接着昨天的事往下推。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    styles = [x for x in gen.calls if x == "life_timeline.style"]
    assert styles
    day11 = p.memories.get(D, U, "life_timeline", "day:2026-11-11")
    assert day11.data["events"] == [{"event_id": ev.event_id, "role": "main"}]
    prior = {s for s, _ in p.memories.get(D, U, "life_timeline", "day:2026-11-10").sources}
    assert day11.label.groups >= {g for s in p.segments.get_many(D, U, sorted(prior)) for g in s.label.groups}  # 前情算配料表
    got = svc.life_timeline.get(REC, LifeTimelineGetRequest(periods=["2026-11-11"]))["memories"][0]
    assert got["data"]["events"][0]["event_id"] == ev.event_id and got["data"]["events"][0]["title"]
    chapters = svc.life_events.get(REC, LifeEventsGetRequest(event_ids=[ev.event_id]))["events"][0]["chapters"]
    assert {c["period"] for c in chapters} >= {"2026-11-10", "2026-11-11"} and all(c["title"] for c in chapters)
    from kristal.api.memory.types.life_timeline import LifeTimelineStatusRequest
    st = svc.life_timeline.status(REC, LifeTimelineStatusRequest(periods=["2026-11-11"]))["units"][0]
    assert st["waiting_events"] is False and st["state"] == "ready"
    rows = p.life_events.chapters_of_events(D, U, [ev.event_id])
    assert {r.unit for r in rows} >= {"day:2026-11-10", "day:2026-11-11", "month:2026-11"}  # 月也判定了事件


def test_day_waits_for_event_assignment(env):
    """段都闭合了、但还没归事件：日叙事不写（:status 报 waiting_events）；归完后再写，写的时候已经读得到事件。"""
    svc, clock, queue, gen = env
    write(svc, recording("w-0", 0))
    p = svc.ctx.pipeline
    from kristal.api.memory.types.life_timeline import LifeTimelineStatusRequest
    while p.segments.latest_revision(D, U) == 0:  # 等尾部静默期满、段闭合（T3 随即投出：日叙事 60 秒后、归事件 120 秒后）
        queue.drain()
        clock.advance(30)
    queue.drain()
    clock.advance(70)  # 日叙事的 T4 到期了，归事件还没到
    queue.drain()
    assert p.cursors.get(D, U, CONSUMER) == 0 and p.segments.latest_revision(D, U) > 0
    st = svc.life_timeline.status(REC, LifeTimelineStatusRequest(periods=["2026-11-10"]))["units"][0]
    assert st["waiting_events"] is True
    assert p.memories.get(D, U, "life_timeline", "day:2026-11-10") is None
    queue.run_until_idle()
    day = p.memories.get(D, U, "life_timeline", "day:2026-11-10")
    assert day is not None and day.data["events"]


def test_profile_only_from_the_ready_version(env):
    """画像只在素材收完后的那一版触发：到了等待上限强制写的中间版不触发。"""
    svc, clock, queue, gen = env
    p = svc.ctx.pipeline
    model = p.models.get("life_timeline")
    orig = model.events_assigned
    model.events_assigned = lambda key, day, reader: False  # 一直等不到：只能靠 3 小时上限强制写
    try:
        write(svc, recording("f-0", 0))
        queue.run_until_idle()
        assert p.memories.get(D, U, "life_timeline", "day:2026-11-10") is not None
        assert not [c for c in gen.calls if c.startswith("person.profile")]
    finally:
        model.events_assigned = orig
    p.regenerate(D, U, "life_timeline", ["day:2026-11-10"], "t")
    queue.run_until_idle()
    assert [c for c in gen.calls if c.startswith("person.profile")]  # 收完后那一版内容没变也触发（中间版没触发过）


def test_late_change_waits_from_this_round_and_profiles(env):
    """日叙事写好很久之后这一天又来了新段（补传、订正归属）：等待上限从这一轮开始等算，不从上一版写成算。
    要等新段归过事件再写，写的是收完后的那一版，照常投画像；不会一来就当成等满 3 小时、写个不投画像的中间版就收工。"""
    svc, clock, queue, gen = env
    p = svc.ctx.pipeline
    write(svc, recording("l-0", 0))
    queue.run_until_idle()
    v1 = p.memories.get(D, U, "life_timeline", "day:2026-11-10")
    assert v1 is not None
    clock.advance(4 * 3600)  # 上一版写成 4 小时后
    gen.calls.clear()
    write(svc, recording("l-1", 30, thread="late-1", texts=("补传的一段：下周去杭州出差。",)))
    queue.run_until_idle()
    day = p.memories.get(D, U, "life_timeline", "day:2026-11-10")
    assert day.version > v1.version and day.built_revision >= p.segments.latest_revision(D, U)
    assert [c for c in gen.calls if c.startswith("person.profile")]  # 收完后的那一版：投了画像
    assert p.dirty.stamped(D, U, "life_timeline", "day:2026-11-10") is None


def test_stale_waiting_since_cannot_force_interim(env):
    """重投的过期任务带着上一轮的 _waiting_since：起点不早于上一版写成的时间，不会让新一轮刚开始就被当成等满。"""
    svc, clock, queue, gen = env
    p = svc.ctx.pipeline
    model = p.models.get("life_timeline")
    write(svc, recording("s-0", 0))
    queue.run_until_idle()
    v1 = p.memories.get(D, U, "life_timeline", "day:2026-11-10")
    clock.advance(20 * 60)  # 上一版刚写成 20 分钟，新一轮开始等
    orig = model.events_assigned
    model.events_assigned = lambda key, day, reader: False  # 新一轮还没准备好
    try:
        p.dirty.mark(D, U, "life_timeline", {"day:2026-11-10": p.segments.latest_revision(D, U) + 1})
        old_start = clock.now().timestamp() - 8 * 3600  # 比上一版写成还早的起点
        p.submit_build(D, U, "life_timeline", "day:2026-11-10", Lane.BULK, "t", extra={"_waiting_since": old_start})
        clock.advance(1)
        queue.drain()
        assert p.memories.get(D, U, "life_timeline", "day:2026-11-10").version == v1.version  # 没有被逼出中间版
        assert p.dirty.stamped(D, U, "life_timeline", "day:2026-11-10") is not None  # 还在等
    finally:
        model.events_assigned = orig


def test_merge_moves_chapter_links(env):
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="m2", texts=("另一段。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    from kristal.domain.memory.types.life_timeline.events import LifeChapterLink
    day = p.memories.get(D, U, "life_timeline", "day:2026-11-10")
    p.life_events.delete_user(D, U)
    _seed_two(p)
    p.life_events.replace_chapter(D, U, day.memory_id, [LifeChapterLink(day.memory_id, "evt_b", D, U, day.unit, "main", 1)])
    queue.run_until_idle()
    _run_tidy(p, queue)
    assert [(c.event_id, c.role) for c in p.life_events.chapters_of_memories(D, U, [day.memory_id])] == [("evt_a", "main")]


def test_context_query_recalls_events(env):
    """上下文包的 levels 可以选 event：返回事件梗概（data 是事件卡片），权限照常按配料表。"""
    svc, clock, queue, gen = env
    write(svc, recording("q-0", 0))
    queue.run_until_idle()
    from kristal.api.memory.context import ContextQueryRequest
    from kristal.api.objects import AppProfile
    svc.config.put_profile(REC, AppProfile.model_validate({"context_recipes": {"ev": {
        "types": {"life_timeline": {"limit": 5, "params": {"levels": ["event"]}}}}}}))
    pkg = svc.context.query(REC, ContextQueryRequest.model_validate({"recipe": "ev", "time_range": {
        "from": "2026-11-01T00:00:00+08:00", "to": "2026-12-01T00:00:00+08:00"}}))
    mems = pkg["sections"][0]["memories"]
    assert mems and all(m["data"].get("event_id") and m["data"].get("summary") for m in mems)


# ---------------------------------------------------------------- 标题：不写会变的细节；归事件、整理可以改名

def test_title_rule_in_prompts_and_card_never_renames():
    from kristal.domain.memory.types.life_timeline.event_prompts import EVENT, TIDY
    for spec in (ASSIGN, TIDY):   # 事件标题的规则只写在 TITLE_RULE 一处，归事件、整理都带上（措辞以提示词为准，这里不断言）
        assert "【事件的标题起名规范】" in spec.system
    assert "renames" in ASSIGN.system and '"title"' not in EVENT.system.split("只输出一个 JSON 对象")[1]
    p = _assign_payload()
    out = ASSIGN.parse({"routes": [{"topic": "c1.t1", "to": "E1"}, {"topic": "c1.t2", "to": "E1"},
                                   {"topic": "c2.t1", "to": "none", "reason": "日常"}],
                        "entries": [{"segment": "c1", "event": "E1", "fact": "说攒到 1000 万再全职交易"}],
                        "renames": [{"event": "E1", "title": "做全职交易", "reason": "数字会变"},
                                    {"event": "N9", "title": "不存在的事件"}, {"event": "E1", "title": ""}]}, p)
    assert out["renames"] == [{"event": "E1", "title": "做全职交易", "reason": "数字会变"}]


def test_assign_renames_existing_event_and_card_follows(env):
    """新素材说明已有事件的标题太窄（写进了会变的数字）：归事件改名，事件表、梗概、接口、叙事里的标题都跟着变。"""
    svc, clock, queue, gen = env
    write(svc, recording("t-0", 0))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    old_title = ev.title

    def renaming(payload):
        segs = payload["segments"]
        return {"routes": [{"topic": t["ref"], "to": "E1"} for s in segs for t in s["topics"]],
                "entries": [{"segment": s["ref"], "event": "E1", "fact": "又说起这件事", "mode": "谈到", "weight": 0.5}
                            for s in segs if s["topics"]],
                "renames": [{"event": "E1", "title": "做全职交易", "reason": "原标题写死了数字"}]}
    orig = ASSIGN.mock
    object.__setattr__(ASSIGN, "mock", renaming)
    try:
        write(svc, recording("t-1", 60, thread="t2", texts=("目标改成攒到一千万再全职交易。",)))
        queue.run_until_idle()
    finally:
        object.__setattr__(ASSIGN, "mock", orig)
    e = p.life_events.get_many(D, U, [ev.event_id])[ev.event_id]
    assert old_title != "做全职交易" and e.title == "做全职交易" and len(p.life_events.entries_of(D, U, [ev.event_id])) == 2
    card = p.memories.get(D, U, "life_timeline", f"event:{ev.event_id}")
    assert card.data["title"] == "做全职交易"  # 梗概不自己起标题，跟着事件表
    got = svc.life_events.get(REC, LifeEventsGetRequest(event_ids=[ev.event_id]))["events"][0]
    assert got["title"] == "做全职交易"
    day = svc.life_timeline.get(REC, LifeTimelineGetRequest(periods=["2026-11-10"]))["memories"][0]
    assert [x["title"] for x in day["data"]["events"]] == ["做全职交易"]


def test_tidy_fixes_title(env):
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="m2", texts=("另一段。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    p.life_events.delete_user(D, U)
    _seed_two(p, title_b="攒到700万全职交易", cat_b=EventCategory.AFFAIRS)
    queue.run_until_idle()
    gen.overrides = {"life_timeline.tidy": {"merges": [], "demotes": [], "promotes": [], "links": [],
                                            "fixes": [{"event": "E2", "title": "做全职交易", "reason": "数字会变"}]}}
    _run_tidy(p, queue)
    gen.overrides = {}
    titles = {e.event_id: e.title for e in p.life_events.get_many(D, U, ["evt_a", "evt_b"]).values()}
    assert "做全职交易" in titles.values() and "攒到700万全职交易" not in titles.values()


def test_item_deny_on_prior_or_context_segment_blocks_the_narrative(env):
    """指定条目的 deny 按来源找记忆：11-11 的日叙事用到了 11-10 的段（承接的摘要、事件前情的记录），
    对 11-10 那条原文设 deny 后，11-11 的叙事对这个读取方也不存在（只算进配料表、不记进来源时挡不住）。"""
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=3))
    [r10, _] = write(svc, recording("d10", 0), recording("d11", 24 * 60, thread="t11", texts=("接着昨天的事往下推。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    day11 = p.memories.get(D, U, "life_timeline", "day:2026-11-11")
    seg10 = [s.segment_id for s in p.segments.using_items(D, U, [r10["item_id"]])]
    assert seg10 and set(seg10) <= {s for s, _ in day11.sources}  # 前一天的段以权重 0 记进来源
    assert all(w == 0.0 for s, w in day11.sources if s in seg10)
    from kristal.api.access.authorization import PermissionPutRequest
    assert len(svc.life_timeline.get(AS, LifeTimelineGetRequest(periods=["2026-11-10", "2026-11-11"]))["memories"]) == 2
    svc.authorization.put_permission(REC, PermissionPutRequest.model_validate({
        "owner_app_id": "recorder", "target": {"item_ids": [r10["item_id"]]}, "grantee_app_id": "assistant", "level": "deny"}))
    got = svc.life_timeline.get(AS, LifeTimelineGetRequest(periods=["2026-11-10", "2026-11-11"]))
    assert got["memories"] == [] and got["withheld"] == []  # deny：两天都当作不存在


# ---------------------------------------------------------------- 关系的生命周期：新增、补证据、改类型、失效、恢复、撤销

def _lk(frm, to, kind, ev, day, origin="assign:x"):
    k, f, t = link_key("d", "u", frm, to, kind)
    return EventLink(k, "d", "u", f, t, kind, "理由", [ev], origin, day, 1)


def test_link_lifecycle_rules():
    from kristal.domain.memory.types.life_timeline.events import add_link, apply_link_op, drop_evidence
    from kristal.domain.models import LinkStatus
    ex: dict = {}
    a = add_link(ex, _lk("e1", "e2", EventLinkKind.ENABLES, "s1", date(2026, 11, 9)), 10)
    assert a.history[0]["op"] == "created" and a.status is LinkStatus.ACTIVE
    # 多种关系可以并存：同一对事件再加一条“牵制”
    b = add_link(ex, _lk("e1", "e2", EventLinkKind.CONFLICTS, "s2", date(2026, 11, 9)), 10)
    assert len(ex) == 2 and b.link_key != a.link_key
    # 补证据：同样的证据不重复记；新证据累加，建立日期取更早的
    assert add_link(ex, _lk("e1", "e2", EventLinkKind.ENABLES, "s1", date(2026, 11, 9)), 11) is None
    a2 = add_link(ex, _lk("e1", "e2", EventLinkKind.ENABLES, "s0", date(2026, 11, 8)), 11)
    assert a2.evidence == ["s1", "s0"] and a2.since_day == date(2026, 11, 8) and a2.history[-1]["op"] == "evidence"
    # 失效：不删，带失效日期；以前的日子照样成立，之后不再成立
    [e], dels = apply_link_op(ex, a2, "end", date(2026, 11, 20), "条件没了", "tidy:b", "s9", None, 12)
    assert not dels and e.status is LinkStatus.ENDED and e.until_day == date(2026, 11, 20)
    assert e.live(date(2026, 11, 10), date(2026, 11, 10)) and not e.live(date(2026, 11, 21), date(2026, 11, 21))
    # 失效后又有更晚的新证据：恢复
    e2 = add_link(ex, _lk("e1", "e2", EventLinkKind.ENABLES, "s10", date(2026, 11, 25)), 13)
    assert e2.status is LinkStatus.ACTIVE and e2.until_day is None and e2.history[-1]["op"] == "reopened"
    # 改类型：原地改、键随类型变；改成已有的那种就合成一条
    [c], dels = apply_link_op(ex, e2, "change", date(2026, 11, 26), "其实是牵制", "tidy:c", None, EventLinkKind.CONFLICTS, 14)
    assert dels == [e2.link_key] and c.link_key == b.link_key and set(c.evidence) >= {"s1", "s2"}
    assert c.history[-1]["op"] == "changed" and len(ex) == 1
    # 撤销（误判）：留着，读取时不用；同样的证据不再建，拿出新证据才重新建
    [r], _ = apply_link_op(ex, c, "retract", date(2026, 11, 27), "其实没关系", "tidy:d", None, None, 15)
    assert r.status is LinkStatus.RETRACTED and not r.live(date(2026, 11, 9), date(2026, 11, 30))
    assert add_link(ex, _lk("e1", "e2", EventLinkKind.CONFLICTS, "s2", date(2026, 11, 28)), 16) is None
    again = add_link(ex, _lk("e1", "e2", EventLinkKind.CONFLICTS, "s99", date(2026, 11, 28)), 16)
    assert again.status is LinkStatus.ACTIVE and again.history[-1]["op"] == "created"
    # 段作废：只去掉这段证据；证据全没了才删
    keep, gone = drop_evidence([again, _lk("e3", "e4", EventLinkKind.CAUSES, "sX", date(2026, 11, 1))], {"s99", "sX"}, 17)
    assert [k.link_key for k in keep] == [again.link_key] and "s99" not in keep[0].evidence and len(gone) == 1


def test_assign_parses_link_updates():
    p = {**_assign_payload(), "links": ["R1", "R2"]}
    out = ASSIGN.parse({"routes": [{"topic": "c1.t1", "to": "none", "reason": "日常"}, {"topic": "c1.t2", "to": "none", "reason": "日常"},
                                   {"topic": "c2.t1", "to": "none", "reason": "日常"}],
                        "link_updates": [{"link": "R1", "op": "end", "reason": "不再抢精力", "evidence": "c1.t1"},
                                         {"link": "R2", "op": "change", "kind": "part_of", "reason": "其实是一部分", "evidence": "c1.t2"},
                                         {"link": "R2", "op": "end", "reason": "重复", "evidence": "c1.t2"},
                                         {"link": "R9", "op": "end", "reason": "x", "evidence": "c1.t1"},
                                         {"link": "R1", "op": "retract", "reason": "归事件不能删", "evidence": "c1.t1"}]}, p)
    assert [(x["link"], x["op"]) for x in out["link_updates"]] == [("R1", "end"), ("R2", "change")]
    assert out["link_updates"][1]["kind"] is EventLinkKind.PART_OF


def test_tidy_changes_retracts_and_ends_links_and_reads_respect_them(env):
    """整理：把“延续”改成更准的“属于”（和已有的那条合成一条），撤销误判的关系，让一条关系失效；
    events:get 不再返回撤销的，失效的标出状态和日期；叙事只用当天成立的。"""
    svc, clock, queue, gen = env
    write(svc, recording("r-0", 0), recording("r-1", 20, thread="m2", texts=("另一段。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    p.life_events.delete_user(D, U)
    segs = _seed_two(p, title_b="别的事", cat_b=EventCategory.FAMILY)
    sid = segs[0].segment_id
    links = [_lk2(p, "evt_a", "evt_b", k, sid) for k in (EventLinkKind.CONTINUES, EventLinkKind.PART_OF,
                                                          EventLinkKind.CONFLICTS, EventLinkKind.CAUSES)]
    p.life_events.apply(D, U, [], AssignResult(links=links), [])
    queue.run_until_idle()
    # 整理看到的关系短标按 links_of 的顺序：用 mock 覆盖，按种类找到它们的短标
    order = [l.kind for l in p.life_events.links_of(D, U, ["evt_a"])]
    ref = {k: f"R{i}" for i, k in enumerate(order, 1)}
    gen.overrides = {"life_timeline.tidy": {"merges": [], "demotes": [], "promotes": [], "links": [], "fixes": [],
                                            "link_changes": [
                                                {"link": ref[EventLinkKind.CONTINUES], "op": "change", "kind": "part_of", "reason": "其实是一部分"},
                                                {"link": ref[EventLinkKind.CAUSES], "op": "retract", "reason": "两件事没有因果"},
                                                {"link": ref[EventLinkKind.CONFLICTS], "op": "end", "reason": "不再抢精力"}]}}
    clock.set(START + timedelta(days=2))
    _run_tidy(p, queue)
    gen.overrides = {}
    from kristal.domain.models import LinkStatus
    now = {l.kind: l for l in p.life_events.links_of(D, U, ["evt_a"])}
    assert EventLinkKind.CONTINUES not in now  # 改成“属于”，和已有的“属于”合成一条
    assert now[EventLinkKind.PART_OF].history[-1]["op"] == "changed"
    assert now[EventLinkKind.CAUSES].status is LinkStatus.RETRACTED
    assert now[EventLinkKind.CONFLICTS].status is LinkStatus.ENDED and now[EventLinkKind.CONFLICTS].until_day == date(2026, 11, 12)
    got = svc.life_events.get(REC, LifeEventsGetRequest(event_ids=["evt_a"]))["events"][0]["links"]
    kinds = {(x["kind"], x["status"]) for x in got}
    assert ("causes", "retracted") not in kinds and ("conflicts", "ended") in kinds and ("part_of", "active") in kinds
    from kristal.domain.memory.types.life_timeline.events import events_view
    evs = p.life_events.get_many(D, U, ["evt_a", "evt_b"])
    xs = p.life_events.entries_of(D, U, ["evt_a", "evt_b"])
    ls = p.life_events.links_of(D, U, ["evt_a"])
    before = events_view(date(2026, 11, 10), date(2026, 11, 10), evs, {}, xs, ls, {}, True).text
    after = events_view(date(2026, 11, 13), date(2026, 11, 13), evs, {}, xs, ls, {}, True).text
    assert "牵制" in before and "导致" not in before and "属于" in before  # 11-10 时牵制还成立；撤销的“导致”任何时候都不用
    assert "牵制" not in after


def _lk2(p, frm, to, kind, sid):
    k, f, t = link_key(D, U, frm, to, kind)
    return EventLink(k, D, U, f, t, kind, f"{kind.value} 的理由", [sid], f"assign:{sid}", date(2026, 11, 10), 1,
                     history=[{"day": "2026-11-10", "op": "created", "kind": kind.value, "reason": "", "origin": "assign"}])


# ---------------------------------------------------------------- 人生快照：基础部分 + 人生叙事负责的节（模型写 / 代码算）、版本

def test_snapshot_has_basic_and_life_timeline_sections_and_versions(env):
    from kristal.api.graph.persons import SnapshotsListRequest
    svc, clock, queue, gen = env
    clock.set(START + timedelta(days=3))
    write(svc, recording("d10", 0), recording("d11", 24 * 60, thread="t11", texts=("接着昨天的事往下推。",)))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    [ev] = [e for e in p.life_events.candidates(D, U, 0, 10) if not e.deleted]
    me = svc.persons.get(REC, "me")["person"]["profile"]
    # 基础部分（模型写）+ 人生叙事要模型写的“人生经历”+ 代码从事件线算的“正在经历的事”+ 信号 + 这一版的来路
    for k in ("situation", "disposition", "pursuits", "core", "self_story", "tension", "arc", "life_timeline_experience"):
        assert me[k]["source"] == "inferred", k
    assert "with_user" not in me and "life_timeline_shared" not in me
    ongoing = me["life_timeline_ongoing"]
    assert ongoing["source"] == "derived" and [x["event_id"] for x in ongoing["value"]] == [ev.event_id]
    assert ongoing["value"][0]["status"] == "active" and ongoing["value"][0]["latest_day"] == "2026-11-11"
    assert "{{" not in ongoing["value"][0]["latest"]  # 代号换成了名字
    assert me["_meta"]["trigger"] == {"memory_type": "life_timeline", "unit": "day:2026-11-11"}
    # 版本列表：每天一版，带触发来源和改了哪几项，不带正文
    vs = svc.persons.snapshots(REC, "me", None, None, None, None)
    assert [v["as_of"] for v in vs["versions"]] == ["2026-11-10", "2026-11-11"] and vs["next_cursor"] is None
    assert vs["versions"][0]["trigger"]["unit"] == "day:2026-11-10" and "life_timeline_experience" in vs["versions"][0]["changed"]
    page1 = svc.persons.snapshots(REC, "me", None, None, 1, None)
    page2 = svc.persons.snapshots(REC, "me", None, None, 1, page1["next_cursor"])
    assert [v["as_of"] for v in page1["versions"] + page2["versions"]] == ["2026-11-10", "2026-11-11"]
    # 批量：全部人物的全部版本（带正文）、按日期筛、每人只要最新一版
    allv = svc.persons.snapshots_list(REC, SnapshotsListRequest())["snapshots"]
    mine = [s for s in allv if s["person_id"] == vs["person_id"]]
    assert [s["as_of"] for s in mine] == ["2026-11-10", "2026-11-11"] and mine[0]["profile"]["life_timeline_experience"]["value"]
    # 11-10 那一版的“正在经历的事”只看到 11-10 为止的进展
    assert mine[0]["profile"]["life_timeline_ongoing"]["value"][0]["latest_day"] == "2026-11-10"
    only = svc.persons.snapshots_list(REC, SnapshotsListRequest(person_ids=["me"], to_day="2026-11-10"))["snapshots"]
    assert [s["as_of"] for s in only] == ["2026-11-10"]
    latest = svc.persons.snapshots_list(REC, SnapshotsListRequest(latest_only=True))["snapshots"]
    assert all(s["as_of"] == max(x["as_of"] for x in allv if x["person_id"] == s["person_id"]) for s in latest)
    assert len({s["person_id"] for s in latest}) == len(latest)
    bob = Caller("recorder", "demo", "u_bob", None, "aksk")
    assert svc.persons.snapshots_list(bob, SnapshotsListRequest())["snapshots"] == []  # 用户隔离


def test_ongoing_is_computed_by_code_as_of_the_day(env):
    """“正在经历的事”不调模型，从事件线按日期算：那天之前没有的事件不列；结束了的不列；满 30 天没有记录的不列。"""
    from kristal.domain.memory.base import ProfileSubject
    from kristal.domain.memory.model import UserKey
    svc, clock, queue, gen = env
    write(svc, recording("o-0", 0))
    queue.run_until_idle()
    p = svc.ctx.pipeline
    model = p.models.get("life_timeline")
    subj, key = ProfileSubject("p_me", frozenset({"me"}), True), UserKey(D, U)
    calls = gen.calls.count("person.profile.user")
    assert model._ongoing(key, "", subj, p.reader, date(2026, 11, 9)) == []
    [row] = model._ongoing(key, "", subj, p.reader, date(2026, 11, 10))
    assert gen.calls.count("person.profile.user") == calls  # 不调模型
    assert model._ongoing(key, "", subj, p.reader, date(2026, 12, 20)) == []  # 满 30 天没有新记录：沉寂，不算正在经历
    e = p.life_events.get_many(D, U, [row["event_id"]])[row["event_id"]]
    e.status_log = [*e.status_log, {"day": "2026-11-10", "status": "ended", "outcome": "achieved", "segment_id": None}]
    p.life_events.save_events(D, U, [e])
    assert model._ongoing(key, "", subj, p.reader, date(2026, 11, 10)) == []  # 当天结束了
    sections = {s.key: s.by for s in model.profile_sections(subj)}
    assert sections == {"experience": "model", "ongoing": "code"}
    assert model.profile_sections(ProfileSubject("p_3", frozenset({"p_3"}), False)) == []

