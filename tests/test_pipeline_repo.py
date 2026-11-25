"""观察层仓储（段、素材线）的契约用例：内存和 MySQL 两个实现跑同一套，重点是时间和时区（decisions/0017）。

- 段按用户当地的日期（Segment.local_day，落库成一列）取；加列之前写的行（local_day 为空）照样取得到；
- 用户现在的时区 = 最近一段的时区；
- 素材线尾部落在哪几天（tail_days）存取一致，加列之前的行读出来是“不知道”。

MySQL 的只在 KRISTAL_TEST_MYSQL=1 时跑（连 SIT，读 .env）；每个用例用随机账号域，结束时 delete_user 清理并核对零残留。
"""

from __future__ import annotations

import os
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path

from conftest import sqlite_db

import pytest

from kristal.domain import timeutil
from kristal.domain.access.labels import Label, PermissionGroup
from kristal.domain.observation.model import Observation, Segment, UnitRef
from kristal.domain.observation.repositories import CommitBatch
from kristal.infrastructure.memory.capture import MemoryItemRepo
from kristal.infrastructure.memory.pipeline import MemoryObservationRepo, MemorySegmentRepo

ROOT = Path(__file__).resolve().parents[1]
G = PermissionGroup("glasses", "media", "recording.meeting", "app")


def _mysql():
    from dotenv import dotenv_values
    from kristal.infrastructure.clients.mysql import MySQL
    env = dotenv_values(ROOT / ".env")
    return MySQL(host=env["KRISTAL_MYSQL_HOST"], port=int(env.get("KRISTAL_MYSQL_PORT") or 3306),
                 user=env["KRISTAL_MYSQL_USER"], password=env["KRISTAL_MYSQL_PASSWORD"],
                 database=env["KRISTAL_MYSQL_DATABASE"], pool_size=2, max_overflow=2)


REPOS = ["memory", "sqlite"] + (["mysql"] if os.environ.get("KRISTAL_TEST_MYSQL") == "1" else [])


@pytest.fixture(params=REPOS)
def env(request):
    domain, user = "t" + secrets.token_hex(4), "u1"
    if request.param == "memory":
        obs = MemoryObservationRepo()
        yield obs, MemorySegmentRepo(obs, MemoryItemRepo()), domain, user, None
        return
    from kristal.infrastructure.storage.mysql.pipeline import MySQLObservationRepo, MySQLSegmentRepo
    db = _mysql() if request.param == "mysql" else sqlite_db()
    obs, segs = MySQLObservationRepo(db), MySQLSegmentRepo(db)
    try:
        yield obs, segs, domain, user, db
    finally:
        segs.delete_user(domain, user)
        obs.delete_user(domain, user)
        left = {t: db.fetch_one(f"SELECT COUNT(*) n FROM {db.table(t)} WHERE account_domain=%s", (domain,))["n"]
                for t in ("segments", "segment_log", "user_revisions", "observations")}
        db.close()
        assert not any(left.values()), f"有残留：{left}"


def observation(d, u, tid="t1", **kw):
    return Observation(Observation.id_of(d, u, "glasses", tid), d, u, "glasses", "media", "recording.meeting", tid,
                       "audio", **kw)


def segment(o: Observation, local: str, minutes: int = 10) -> Segment:
    """local：用户当地的开始时间（带当地偏移）。"""
    start = timeutil.parse(local)
    key = secrets.token_hex(20)
    return Segment(Segment.segment_id_of(key), key, o.account_domain, o.user_id, o.observation_id, o.owner_app_id,
                   o.kind, o.subtype, start, start + timedelta(minutes=minutes), timeutil.offset_of(local), [], "t", {},
                   local, "", [], [], [{"item_id": "itm_x", "item_version": 1}], [], "lbl", Label.of([G]), [],
                   created_at=timeutil.iso(start))


def commit(obs_repo, seg_repo, o, segs):
    obs_repo.upsert(o)
    seg_repo.commit(CommitBatch(o, segs))


def test_on_day_by_each_segments_local_date(env):
    """同一刻（UTC 11-11 06:30）不同时区的段挂在不同的日子；跨零点的段挂在开始那天。"""
    obs_repo, seg_repo, d, u, _ = env
    o = observation(d, u)
    segs = [segment(o, "2026-11-11T14:30:00+08:00"),   # 北京 11-11
            segment(o, "2026-11-10T22:30:00-08:00"),   # 洛杉矶 11-10（同一刻）
            segment(o, "2026-11-10T23:55:00+05:45", 30),  # 加德满都 11-10，跨零点
            segment(o, "2026-11-12T00:10:00+14:00")]   # 最东 11-12（UTC 还是 11-11）
    commit(obs_repo, seg_repo, o, segs)
    titles = lambda day: [s.title for s in seg_repo.on_day(d, u, day)]  # noqa: E731
    assert titles(date(2026, 11, 10)) == ["2026-11-10T23:55:00+05:45", "2026-11-10T22:30:00-08:00"]  # 按开始时间排
    assert titles(date(2026, 11, 11)) == ["2026-11-11T14:30:00+08:00"]
    assert titles(date(2026, 11, 12)) == ["2026-11-12T00:10:00+14:00"]
    assert titles(date(2026, 11, 9)) == []
    assert seg_repo.on_day(d, "other", date(2026, 11, 11)) == []  # 用户隔离


def test_on_day_skips_superseded(env):
    obs_repo, seg_repo, d, u, _ = env
    o = observation(d, u)
    a, b = segment(o, "2026-11-10T09:00:00-05:00"), segment(o, "2026-11-10T10:00:00-05:00")
    commit(obs_repo, seg_repo, o, [a, b])
    seg_repo.commit(CommitBatch(obs_repo.get(d, u, o.observation_id), [], [a]))
    assert [s.segment_id for s in seg_repo.on_day(d, u, date(2026, 11, 10))] == [b.segment_id]


def test_rows_without_local_day_column_value_are_still_found(env):
    """加 local_day 列之前写的行（回填前为空）：按开始时间在这一天可能的全部时刻里找，再按各自时区精确筛。"""
    obs_repo, seg_repo, d, u, db = env
    if db is None:
        pytest.skip("内存实现没有这一列，直接按 Segment.local_day 算")
    o = observation(d, u)
    old = [segment(o, "2026-11-10T23:30:00-08:00"), segment(o, "2026-11-11T00:30:00+08:00")]
    commit(obs_repo, seg_repo, o, old)
    db.execute(f"UPDATE {db.table('segments')} SET local_day=NULL WHERE account_domain=%s", (d,))
    assert [s.title for s in seg_repo.on_day(d, u, date(2026, 11, 10))] == ["2026-11-10T23:30:00-08:00"]
    assert [s.title for s in seg_repo.on_day(d, u, date(2026, 11, 11))] == ["2026-11-11T00:30:00+08:00"]


def test_local_day_column_matches_segment(env):
    obs_repo, seg_repo, d, u, db = env
    if db is None:
        pytest.skip("只有 MySQL 存这一列")
    o = observation(d, u)
    s = segment(o, "2026-11-10T22:30:00-08:00")
    commit(obs_repo, seg_repo, o, [s])
    row = db.fetch_one(f"SELECT local_day FROM {db.table('segments')} WHERE segment_id=%s", (s.segment_id,))
    assert str(row["local_day"]) == "2026-11-10"


def test_latest_offset_is_users_current_zone(env):
    obs_repo, seg_repo, d, u, _ = env
    assert seg_repo.latest_offset(d, u, datetime.now(timeutil.SERVICE_TZ)) is None
    o = observation(d, u)
    commit(obs_repo, seg_repo, o, [segment(o, "2026-11-10T21:00:00+08:00"), segment(o, "2026-11-10T18:00:00-08:00")])
    now = timeutil.parse("2026-11-11T12:00:00+08:00")
    assert seg_repo.latest_offset(d, u, now) == "-08:00"   # 洛杉矶那段晚 8 小时，是最近的
    assert seg_repo.latest_offset(d, u, timeutil.parse("2026-11-10T22:00:00+08:00")) == "+08:00"  # 那之前还在北京


def test_tail_days_roundtrip_and_open_threads(env):
    obs_repo, seg_repo, d, u, db = env
    o = observation(d, u)
    obs_repo.upsert(o)
    assert obs_repo.get(d, u, o.observation_id).tail_days == []  # 新建：尾部为空
    o.pending, o.tail_days = [UnitRef("itm_x", 1, "{}")], ["2026-11-10", "2026-11-11"]
    seg_repo.commit(CommitBatch(o))
    got = obs_repo.get(d, u, o.observation_id)
    assert got.tail_days == ["2026-11-10", "2026-11-11"] and got.is_open_on(date(2026, 11, 11))
    closed = observation(d, u, "t2")
    obs_repo.upsert(closed)
    assert [x.observation_id for x in obs_repo.open_of_user(d, u)] == [o.observation_id]  # 尾部空的不算
    if db is not None:  # 加 tail_days 列之前写的行：不知道落在哪天
        db.execute(f"UPDATE {db.table('observations')} SET tail_days=NULL WHERE observation_id=%s", (o.observation_id,))
        assert obs_repo.get(d, u, o.observation_id).tail_days is None


def test_understanding_round_trip_and_backfill_in_place(env):
    """段的理解附加产出（话题清单）随段存取；存量回填只改这一列：不写 revision 日志，段的身份、标题、摘要不变。"""
    obs_repo, seg_repo, d, u, db = env
    o = observation(d, u)
    a = segment(o, "2026-11-10T09:00:00+08:00")
    a.understanding = {"scene": "周会", "topics": [{"what": "{{me}}定了方案", "mode": "happened", "whose": "me",
                                                   "span": "few", "domains": [], "quote": ""}], "mood": "笃定"}
    b = segment(o, "2026-11-10T10:00:00+08:00")
    commit(obs_repo, seg_repo, o, [a, b])
    got = {s.segment_id: s for s in seg_repo.on_day(d, u, date(2026, 11, 10))}
    assert got[a.segment_id].understanding == a.understanding and got[a.segment_id].topics[0]["what"] == "{{me}}定了方案"
    assert got[b.segment_id].understanding == {} and got[b.segment_id].topics == []
    if db is not None:  # MySQL 轻读不取这一列（话题清单可能很长）；内存实现不区分轻重
        assert seg_repo.get_many(d, u, [a.segment_id], light=True)[0].understanding == {}
    rev = seg_repo.latest_revision(d, u)
    extra = {"scene": "", "topics": [{"what": "补上的话题", "mode": "mentioned", "whose": "me", "span": "line",
                                      "domains": ["money"], "quote": ""}], "mood": ""}
    assert seg_repo.set_understanding(d, u, b.segment_id, extra)
    assert not seg_repo.set_understanding(d, "other", b.segment_id, extra)  # 用户隔离
    again = seg_repo.get_many(d, u, [b.segment_id])[0]
    assert again.understanding == extra and again.title == b.title and again.segment_key == b.segment_key
    assert seg_repo.latest_revision(d, u) == rev and len(seg_repo.log_after(d, u, 0, 100)) == 2  # 不产生新的变化
