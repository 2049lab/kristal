"""社交图谱仓储的契约用例：内存和 MySQL 两个实现跑同一套（decisions/0011）。

MySQL 的只在 KRISTAL_TEST_MYSQL=1 时跑（连 SIT，读 .env 的连接信息）；每个用例用随机账号域，
结束时 delete_user 清理并核对零残留。用户隔离、并发创建本人、用户订正不被写入覆盖都在这里验证。
"""

from __future__ import annotations

import os
import secrets
import threading
from pathlib import Path

from conftest import sqlite_db

import pytest

from kristal.domain.graph.persons import (AttributionRecord, PersonRecord, RelationRecord, SampleRecord, me_key,
                                             stable_id)
from kristal.domain.graph.repositories import ProfileSnapshot, SegmentPerson
from kristal.infrastructure.memory.graph import MemoryPersonRepo

ROOT = Path(__file__).resolve().parents[1]
TS = "2026-11-12T10:00:00+08:00"


def _mysql_repo():
    from dotenv import dotenv_values
    from kristal.infrastructure.clients.mysql import MySQL
    from kristal.infrastructure.storage.mysql.graph import MySQLPersonRepo
    env = dotenv_values(ROOT / ".env")
    db = MySQL(host=env["KRISTAL_MYSQL_HOST"], port=int(env.get("KRISTAL_MYSQL_PORT") or 3306),
               user=env["KRISTAL_MYSQL_USER"], password=env["KRISTAL_MYSQL_PASSWORD"],
               database=env["KRISTAL_MYSQL_DATABASE"], pool_size=4, max_overflow=4)
    return MySQLPersonRepo(db), db


REPOS = ["memory", "sqlite"] + (["mysql"] if os.environ.get("KRISTAL_TEST_MYSQL") == "1" else [])


@pytest.fixture(params=REPOS)
def env(request):
    domain = "t" + secrets.token_hex(4)
    users = ("ua", "ub")
    if request.param == "memory":
        yield MemoryPersonRepo(), domain, users
        return
    if request.param == "sqlite":
        from kristal.infrastructure.storage.mysql.graph import MySQLPersonRepo
        db = sqlite_db()
        repo = MySQLPersonRepo(db)
    else:
        repo, db = _mysql_repo()
    try:
        yield repo, domain, users
    finally:
        for u in users:
            repo.delete_user(domain, u)
        left = {t: db.fetch_one(f"SELECT COUNT(*) n FROM {db.table(t)} WHERE account_domain=%s", (domain,))["n"]
                for t in ("persons", "person_profiles", "person_samples", "person_relations", "attributions",
                          "segment_persons", "speaker_bindings")}
        db.close()
        assert not any(left.values()), f"有残留：{left}"


def person(d, u, pid, ptype="human", name=None, **kw):
    return PersonRecord(pid, d, u, ptype, kw.pop("source", "user"), TS, TS, name, **kw)


def me(d, u):
    return PersonRecord(stable_id("p", d, u, "me"), d, u, "user", "user", TS, TS)


def attr(d, u, item, loc, pid, source="imported", role="speaker", cluster=None, version=1):
    a = AttributionRecord("", item, loc, role, pid, source, cluster, None, d, u, version, TS)
    a.attribution_id = stable_id("attr", a.where_key)
    return a


def test_me_unique_under_concurrency(env):
    """多个实例同时给同一个用户建本人：只有一个，代号由 (账号域, 用户) 确定。"""
    repo, d, (ua, _) = env
    results = []

    def go():
        results.append(repo.insert(me(d, ua)))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1
    got = repo.me(d, ua)
    assert got.person_id == stable_id("p", d, ua, "me") and got.me_key == me_key(d, ua)
    # 换个代号也插不进第二个本人（本人唯一键）
    assert not repo.insert(PersonRecord("p_other_me", d, ua, "user", "user", TS, TS))
    assert len([p for p in repo.list(d, ua) if p.person_type == "user"]) == 1


def test_user_isolation(env):
    """同名、同代号顺序的两个用户互不影响；按别人的代号、样本、关系、归属一律取不到。"""
    repo, d, (ua, ub) = env
    repo.insert(person(d, ua, "p_a1", name="张三"))
    repo.insert(person(d, ub, "p_b1", name="张三"))
    assert set(repo.get_many(d, ua, ["p_a1", "p_b1"])) == {"p_a1"}
    assert [p.person_id for p in repo.list(d, ub)] == ["p_b1"]
    repo.add_samples([SampleRecord("smp_b", "p_b1", "voice", 0.9, TS, account_domain=d, user_id=ub)])
    assert repo.get_sample(d, ua, "smp_b") is None and repo.samples_of(d, ua, ["p_b1"]) == []
    r = repo.put_relation(RelationRecord("rel_b", d, ub, "p_b1", "p_b1x", "同事", "user", TS))
    assert repo.get_relation(d, ua, r.relation_id) is None and repo.relations_of(d, ua) == []
    repo.upsert_attributions([attr(d, ub, "itm_b", {"time_ms": [0, 1000]}, "p_b1")])
    assert repo.attributions_of_items(d, ua, ["itm_b"]) == [] and repo.appearance_counts(d, ua, ["p_b1"]) == {"p_b1": 0}
    repo.index_segments(d, ub, [SegmentPerson("seg_b", "p_b1", 1)])
    assert repo.segments_of_persons(d, ua, ["p_b1"]) == []
    repo.put_snapshot(ProfileSnapshot("p_b1", "2026-11-10", d, ub, {"core": {"value": "x"}}))
    assert repo.snapshots_at(d, ua, ["p_b1"], "2026-11-30") == {}
    # 别的用户的写操作碰不到这个用户的数据
    repo.save(person(d, ua, "p_b1", name="被改了"))
    repo.redirect(d, ua, "p_b1", "p_a1")
    repo.delete_samples(d, ua, ["smp_b"])
    repo.delete_user(d, ua)
    assert repo.get_many(d, ub, ["p_b1"])["p_b1"].name == "张三"
    assert repo.get_many(d, ub, ["p_b1"])["p_b1"].merged_into is None
    assert repo.get_sample(d, ub, "smp_b") is not None
    assert len(repo.attributions_of_items(d, ub, ["itm_b"])) == 1


def test_save_and_list_hidden(env):
    repo, d, (ua, _) = env
    p = person(d, ua, "p_1", name="张三", aliases=["三哥"], description="同事", appearance="短发",
               appearance_source="user")
    assert repo.insert(p) and not repo.insert(p)
    p.name, p.aliases, p.voice_traits, p.voice_traits_source = "张三丰", ["三哥", "老张"], "语速快", "inferred"
    repo.save(p)
    got = repo.get_many(d, ua, ["p_1"])["p_1"]
    assert (got.name, got.aliases, got.appearance, got.voice_traits) == ("张三丰", ["三哥", "老张"], "短发", "语速快")
    p.deleted = True
    repo.save(p)
    assert repo.list(d, ua) == [] and [x.person_id for x in repo.list(d, ua, include_hidden=True)] == ["p_1"]


def test_spoken_names_round_trip_or_skipped_before_the_column_exists(env):
    """名字的读音写法（spoken_names）：有这列时存取一致；MySQL 还没加列（DMS 改表之前）时读写都跳过它，不报错。"""
    repo, d, (ua, _) = env
    p = person(d, ua, "p_1", name="格兰", spoken_names=["Gran", "葛兰"])
    assert repo.insert(p)
    supported = getattr(repo, "spoken", True)
    got = repo.get_many(d, ua, ["p_1"])["p_1"]
    assert got.spoken_names == (["Gran", "葛兰"] if supported else [])
    p.spoken_names = ["Gran"]
    repo.save(p)
    assert repo.get_many(d, ua, ["p_1"])["p_1"].spoken_names == (["Gran"] if supported else [])
    if hasattr(repo, "_spoken"):          # MySQL：假装没有这列，同一行照样能写能读
        repo._spoken = False
        p.name = "格兰二"
        repo.save(p)
        assert repo.get_many(d, ua, ["p_1"])["p_1"].name == "格兰二"
        repo._spoken = None


def test_redirect_is_one_hop_and_revive(env):
    """A → B 之后 B → C：A 直接指向 C（永远一跳）；复活只清掉自己的重定向。"""
    repo, d, (ua, _) = env
    for pid in ("p_a", "p_b", "p_c"):
        repo.insert(person(d, ua, pid))
    repo.redirect(d, ua, "p_a", "p_b")
    repo.redirect(d, ua, "p_b", "p_c")
    got = repo.get_many(d, ua, ["p_a", "p_b", "p_c"])
    assert got["p_a"].merged_into == "p_c" and got["p_b"].merged_into == "p_c" and got["p_c"].merged_into is None
    assert sorted(repo.merged_into(d, ua, ["p_c"])["p_c"]) == ["p_a", "p_b"]
    repo.revive(d, ua, "p_b")
    got = repo.get_many(d, ua, ["p_a", "p_b"])
    assert got["p_b"].merged_into is None and got["p_a"].merged_into == "p_c"
    assert [p.person_id for p in repo.list(d, ua)] == ["p_b", "p_c"]


def test_attribution_user_correction_never_overwritten(env):
    """写入时的归属按 where_key 幂等写；用户订正过的行，之后的写入改不了它的人物和来源。"""
    repo, d, (ua, _) = env
    loc1, loc2 = {"time_ms": [0, 4000]}, {"time_ms": [5000, 9000]}
    repo.upsert_attributions([attr(d, ua, "itm_1", loc1, "p_x", cluster="itm_1:spk1"),
                              attr(d, ua, "itm_1", loc2, "p_y", cluster="itm_1:spk2")])
    repo.upsert_attributions([attr(d, ua, "itm_1", loc1, "p_x", cluster="itm_1:spk1")])  # 重复写：不多行
    assert len(repo.attributions_of_items(d, ua, ["itm_1"])) == 2
    repo.assign_attributions(d, ua, [attr(d, ua, "itm_1", loc1, "p_x")], "p_z")
    # 再次写入（如原文被覆盖后重算）：loc1 是用户订正的，保持 p_z；loc2 正常更新
    repo.upsert_attributions([attr(d, ua, "itm_1", loc1, "p_x", cluster="itm_1:spk1", version=2),
                              attr(d, ua, "itm_1", loc2, "p_w", cluster="itm_1:spk2", version=2)])
    rows = {a.locator["time_ms"][0]: a for a in repo.attributions_of_items(d, ua, ["itm_1"])}
    assert (rows[0].person_id, rows[0].source, rows[0].item_version) == ("p_z", "user", 2)
    assert (rows[5000].person_id, rows[5000].source) == ("p_w", "imported")
    # 订正一处还没有归属的位置：新建
    repo.assign_attributions(d, ua, [attr(d, ua, "itm_1", {"time_ms": [10000, 12000]}, "p_q")], "p_q")
    assert len(repo.attributions_of_items(d, ua, ["itm_1"])) == 3
    assert {a.person_id for a in repo.attributions_of_clusters(d, ua, ["itm_1:spk2"])} == {"p_w"}
    assert len(repo.attributions_of_persons(d, ua, ["p_z", "p_q"])) == 2
    assert repo.appearance_counts(d, ua, ["p_z", "p_w", "p_none"]) == {"p_z": 1, "p_w": 1, "p_none": 0}
    repo.delete_attributions(d, ua, [rows[5000].attribution_id])
    assert len(repo.attributions_of_items(d, ua, ["itm_1"])) == 2
    repo.delete_attributions_of_items(d, ua, ["itm_1"])
    assert repo.attributions_of_items(d, ua, ["itm_1"]) == []


def test_samples_and_relations(env):
    repo, d, (ua, _) = env
    repo.add_samples([SampleRecord("smp_1", "p_a", "voice", 0.9, TS, from_={"item_id": "itm_1", "locator": {"time_ms": [0, 5000]}},
                                   account_domain=d, user_id=ua, kind="observed", duration_ms=5000, origin="identify:x"),
                      SampleRecord("smp_2", "p_a", "face", 0.8, TS, ref={"blob_id": "b"}, account_domain=d, user_id=ua,
                                   media="image")])
    got = {s.sample_id: s for s in repo.samples_of(d, ua, ["p_a"])}
    assert got["smp_1"].from_ == {"item_id": "itm_1", "locator": {"time_ms": [0, 5000]}} and got["smp_1"].kind == "observed"
    assert got["smp_2"].ref == {"blob_id": "b"} and got["smp_2"].media == "image" and got["smp_2"].usable
    got["smp_1"].person_id, got["smp_1"].kind = "p_b", "anchor"
    repo.update_samples(d, ua, [got["smp_1"]])
    assert [s.sample_id for s in repo.samples_of(d, ua, ["p_b"])] == ["smp_1"]
    repo.delete_samples(d, ua, ["smp_2"])
    assert repo.samples_of(d, ua, ["p_a"]) == []
    # 关系：同一对、同一类型只有一条；删掉后再 put 是复活这一条
    r1 = repo.put_relation(RelationRecord("rel_1", d, ua, "p_me", "p_a", "同事", "inferred", TS, confidence=0.7))
    r2 = repo.put_relation(RelationRecord("rel_2", d, ua, "p_me", "p_a", "同事", "user", TS, "一个组"))
    assert r1.relation_id == r2.relation_id == "rel_1" and r2.source == "user" and r2.description == "一个组"
    r2.deleted = True
    repo.save_relation(r2)
    assert repo.relations_of(d, ua) == [] and len(repo.relations_of(d, ua, include_deleted=True)) == 1
    repo.put_relation(RelationRecord("rel_3", d, ua, "p_a", "p_b", "朋友", "user", TS))
    assert [r.relation_id for r in repo.relations_of(d, ua, ["p_b"])] == ["rel_3"]
    repo.delete_relations(d, ua, ["rel_3"])
    assert repo.relations_of(d, ua, ["p_b"]) == []


def test_segment_index_and_snapshots(env):
    repo, d, (ua, _) = env
    repo.index_segments(d, ua, [SegmentPerson("seg_1", "p_a", 100), SegmentPerson("seg_1", "p_b", 100),
                                SegmentPerson("seg_2", "p_a", 200)])
    repo.index_segments(d, ua, [SegmentPerson("seg_1", "p_a", 100)])  # 重复不报错
    assert [(s.segment_id, s.person_id) for s in repo.segments_of_persons(d, ua, ["p_a", "p_b"])] == \
        [("seg_1", "p_a"), ("seg_1", "p_b"), ("seg_2", "p_a")]
    assert [s.segment_id for s in repo.segments_of_persons(d, ua, ["p_a"], lo_ms=150)] == ["seg_2"]
    repo.supersede_segments(d, ua, ["seg_1"])
    assert [s.segment_id for s in repo.segments_of_persons(d, ua, ["p_a", "p_b"])] == ["seg_2"]
    # 快照：按日期取不晚于它的最新一份；同一天覆盖
    for day, core in (("2026-11-03", "a"), ("2026-11-05", "b"), ("2026-11-10", "c")):
        repo.put_snapshot(ProfileSnapshot("p_a", day, d, ua, {"core": {"value": core}}, note=f"n{day}"))
    repo.put_snapshot(ProfileSnapshot("p_a", "2026-11-05", d, ua, {"core": {"value": "b2"}}, mode="calibrate"))
    at = repo.snapshots_at(d, ua, ["p_a", "p_none"], "2026-11-08")
    assert list(at) == ["p_a"] and at["p_a"].as_of == "2026-11-05" and at["p_a"].profile["core"]["value"] == "b2"
    assert at["p_a"].mode == "calibrate"
    assert repo.snapshots_at(d, ua, ["p_a"], "2026-11-01") == {}
    assert [s.as_of for s in repo.snapshots_of(d, ua, "p_a", lo="2026-11-04")] == ["2026-11-05", "2026-11-10"]
    repo.delete_snapshots(d, ua, "p_a", ["2026-11-03"])
    assert [s.as_of for s in repo.snapshots_of(d, ua, "p_a")] == ["2026-11-05", "2026-11-10"]
    # 人生快照的批量查询：按 (person_id, as_of) 排、按人和日期筛、游标、用户隔离
    repo.put_snapshot(ProfileSnapshot("p_b", "2026-11-06", d, ua, {"core": {"value": "pb"}}))
    page = repo.snapshots_page(d, ua, None, None, None, None, 10)
    assert [(s.person_id, s.as_of) for s in page] == [("p_a", "2026-11-05"), ("p_a", "2026-11-10"), ("p_b", "2026-11-06")]
    assert [(s.person_id, s.as_of) for s in repo.snapshots_page(d, ua, None, None, None, ("p_a", "2026-11-05"), 1)] == \
        [("p_a", "2026-11-10")]
    assert [s.as_of for s in repo.snapshots_page(d, ua, ["p_a"], "2026-11-06", "2026-11-30", None, 10)] == ["2026-11-10"]
    assert repo.snapshots_page(d, ua, [], None, None, None, 10) == []
    assert repo.snapshots_page(d, "nobody", None, None, None, None, 10) == []


def test_profile_optimistic_lock_and_since(env):
    repo, d, (ua, _) = env
    repo.insert(person(d, ua, "p_a"))
    assert repo.update_profile(d, ua, "p_a", {"core": {"value": "x"}}, 0)
    assert not repo.update_profile(d, ua, "p_a", {"core": {"value": "y"}}, 0)  # 版本已经变了
    got = repo.get_many(d, ua, ["p_a"])["p_a"]
    assert got.profile == {"core": {"value": "x"}} and got.profile_version == 1
    repo.mark_profile_since(d, ua, ["p_a"], "2026-11-05")
    repo.mark_profile_since(d, ua, ["p_a"], "2026-11-08")   # 取较早的
    assert repo.get_many(d, ua, ["p_a"])["p_a"].profile_since == "2026-11-05"
    assert repo.update_profile(d, ua, "p_a", {"core": {"value": "z"}}, 1, clear_since=True)
    assert repo.get_many(d, ua, ["p_a"])["p_a"].profile_since is None
    repo.touch_seen(d, ua, ["p_a"], 500)
    repo.touch_seen(d, ua, ["p_a"], 100)   # 只前进
    assert repo.get_many(d, ua, ["p_a"])["p_a"].last_seen_ms == 500
    # save 不会改掉画像
    p = repo.get_many(d, ua, ["p_a"])["p_a"]
    p.name, p.profile = "张三", {}
    repo.save(p)
    assert repo.get_many(d, ua, ["p_a"])["p_a"].profile == {"core": {"value": "z"}}


@pytest.mark.parametrize("kind", REPOS)
def test_dirty_clear_is_compare_and_delete_on_stamp(kind):
    """脏标记（不属于人物表，但链路验收时暴露的竞态，同样内存 / MySQL 两份实现）：
    月在生成期间，某一天重写完又给月标脏——revision 不变（素材没变），只有戳变。月生成完按读到的戳清除：戳对不上不删，
    下一次 T4 还会重建，新写的那天不会漏进不了月的目录。"""
    from kristal.infrastructure.memory.pipeline import MemoryDirtyRepo
    d, u = "t" + secrets.token_hex(4), "ua"
    if kind == "memory":
        repo, db = MemoryDirtyRepo(), None
    else:
        from kristal.infrastructure.storage.mysql.pipeline import MySQLDirtyRepo
        db = sqlite_db() if kind == "sqlite" else _mysql_repo()[1]
        repo = MySQLDirtyRepo(db)
    try:
        repo.mark(d, u, "life_timeline", {"month:2026-11": 7})
        rev, stamp = repo.stamped(d, u, "life_timeline", "month:2026-11")
        repo.mark(d, u, "life_timeline", {"month:2026-11": 7})          # 生成期间又被标脏，revision 相同
        assert repo.stamped(d, u, "life_timeline", "month:2026-11")[1] > stamp
        assert not repo.clear(d, u, "life_timeline", "month:2026-11", rev, stamp)
        assert repo.get(d, u, "life_timeline", "month:2026-11") == 7      # 留给下一次
        rev2, stamp2 = repo.stamped(d, u, "life_timeline", "month:2026-11")
        assert repo.clear(d, u, "life_timeline", "month:2026-11", rev2, stamp2)
        assert repo.stamped(d, u, "life_timeline", "month:2026-11") is None
        repo.mark(d, u, "life_timeline", {"day:2026-11-10": 3})
        assert repo.clear(d, u, "life_timeline", "day:2026-11-10", 3)    # 不带戳：老语义，只比 revision
    finally:
        repo.delete_user(d, u)
        if db is not None:
            db.close()


def test_redirect_is_an_atomic_claim(env):
    """重定向是原子认领：已经被合并走的、对方正指向自己的（两个方向同时合并）认领失败、什么都不改；
    同时认领 A→B、B→A 只有一个成功，不会成环。"""
    repo, d, (u, _) = env
    for pid in ("p_a", "p_b", "p_c"):
        repo.insert(person(d, u, pid, name=pid))
    results = []
    gate = threading.Barrier(2)

    def claim(s, t):
        gate.wait(timeout=10)
        results.append((s, repo.redirect(d, u, s, t)))
    ts = [threading.Thread(target=claim, args=x) for x in (("p_a", "p_b"), ("p_b", "p_a"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(ok for _, ok in results) == [False, True]
    won = next(s for s, ok in results if ok)
    raw = repo.get_many(d, u, ["p_a", "p_b"])
    other = "p_b" if won == "p_a" else "p_a"
    assert raw[won].merged_into == other and raw[other].merged_into is None
    assert not repo.redirect(d, u, won, "p_c"), "已经被合并走的不能再认领"
    assert repo.redirect(d, u, other, "p_c")      # 链压成一跳：并进 other 的也跟着指向 p_c
    raw = repo.get_many(d, u, ["p_a", "p_b"])
    assert raw["p_a"].merged_into == raw["p_b"].merged_into == "p_c"


def test_speaker_bindings_round_trip_overwrite_and_isolation(env):
    """说话人映射：按素材线读、按 binding_key 覆盖（version、person_id 可改回 NULL）、用户隔离、注销清理。"""
    from kristal.domain.graph.bindings import SpeakerBinding, binding_key
    repo, d, (ua, ub) = env

    def b(u, thread, cluster, pid, declared=True, version=1):
        return SpeakerBinding(binding_key(d, u, "wearable", thread, cluster), d, u, "wearable", thread, cluster, pid,
                              declared, "itm_1", version, 1000, 1000 + version, 5000 + version, 7000 + version)

    repo.put_bindings([b(ua, "rec-1", "spk1", "p_1"), b(ua, "rec-1", "spk2", None, False), b(ua, "rec-2", "spk1", "p_9"),
                       b(ub, "rec-1", "spk1", "p_5")])
    got = repo.bindings_of_thread(d, ua, "wearable", "rec-1")
    assert {c: (x.person_id, x.declared, x.version) for c, x in got.items()} == \
        {"spk1": ("p_1", True, 1), "spk2": (None, False, 1)}
    repo.put_bindings([b(ua, "rec-1", "spk1", None, version=2), b(ua, "rec-1", "spk2", "p_2", version=2)])
    got = repo.bindings_of_thread(d, ua, "wearable", "rec-1")
    assert {c: (x.person_id, x.declared, x.version) for c, x in got.items()} == \
        {"spk1": (None, True, 2), "spk2": ("p_2", True, 2)}
    assert got["spk1"].created_ms == 1000 and got["spk1"].updated_ms == 1002
    assert (got["spk1"].declared_ms, got["spk1"].written_ms) == (5002, 7002)
    assert repo.bindings_of_thread(d, ub, "wearable", "rec-1")["spk1"].person_id == "p_5"
    assert repo.bindings_of_thread(d, ua, "other-app", "rec-1") == {}
    repo.delete_user(d, ua)
    assert repo.bindings_of_thread(d, ua, "wearable", "rec-1") == {}
    assert repo.bindings_of_thread(d, ub, "wearable", "rec-1")

