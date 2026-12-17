"""记忆强制追平刷新接口测试（POST /v1/memories:flush、GET /v1/memories/flushes/{flush_id}）。

覆盖：
1. 长静默/防抖窗口（10m 切段、30m 归事件）下写入新对话后立即调 :flush，按类型精准催熟 social_graph 与 life_timeline；
2. 无新素材时再次调用秒回 status='done', already_up_to_date=True（0 次重复生产）；
3. 心理画像 person.profile 不在 flush 内同步阻塞，保持原 10m 延迟；
4. 队列中残留的旧延迟任务稍后到期醒来时安全幂等退出，不重复调模型、不改版本号；
5. SQL 持久化仓储（MySQLItemRepo.unsettled_of_user / MySQLDirtyRepo.of_user）、非法 memory_types 400 与跨用户 404 隔离。
"""

from __future__ import annotations

import time

from conftest import sqlite_db
from kristal.api.capture.items import ItemsBatchRequest
from kristal.api.common import Caller
from kristal.api.memory.flush import MemoryFlushRequest
from kristal.starter.runtime import build_runtime
from kristal.starter.config import Settings
from kristal.infrastructure.clients.connections import Infra
from tests.test_api_e2e import make
from tests.test_social_graph import env as _sg_env

sg_env = _sg_env


def test_http_memory_flush_by_type_idempotent_and_isolation(tmp_path):
    # 保持生产真实长窗口：10 分钟切段静默 + 30 分钟归事件延迟 + 10 分钟画像延迟
    with make(
        tmp_path,
        pipeline="local",
        pipeline_silence_seconds=600,
        pipeline_assign_delay_seconds=1800,
        pipeline_debounce_seconds=60,
        pipeline_profile_delay_seconds=600,
    ) as c:
        hdr = {"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_flush_1"}
        other_hdr = {"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_flush_2"}

        # 非法 memory_type 返回 400
        bad = c.post("/v1/memories:flush", headers=hdr, json={"memory_types": ["nonexistent_type"]})
        assert bad.status_code == 400

        # 尚无任何素材时调用：立即返回 done + already_up_to_date=True
        empty_f = c.post("/v1/memories:flush", headers=hdr, json={}).json()
        assert empty_f["status"] == "done" and empty_f["already_up_to_date"] is True

        # 写入一条刚发生的对话（距今 0 秒，按正常窗口需等 10m 静默 + 30m 归事件才会产出记忆）
        item = {
            "schema_version": "1.0",
            "kind": "conversation",
            "kind_version": "1",
            "subtype": "transcript.ambient",
            "external_id": "fls-item-1",
            "thread_id": "fls-th-1",
            "occurred_at": "2026-12-04T14:00:00+08:00",
            "payload": {
                "messages": [
                    {
                        "id": "m1",
                        "role": "user",
                        "at": "2026-12-04T14:00:00+08:00",
                        "content": [{"type": "text", "text": "我好朋友周凯在字节跳动做推荐架构，今天我们约了周末打球。"}],
                    },
                    {
                        "id": "m2",
                        "role": "participant",
                        "at": "2026-12-04T14:00:08+08:00",
                        "content": [{"type": "text", "text": "好呀，周六下午球馆见！"}],
                    },
                ]
            },
        }
        w = c.post("/v1/items:batch", headers=hdr, json={"items": [item]}).json()
        assert w["results"][0]["status"] == "accepted"

        # 未 flush 前，因处于 10 分钟尾部静默期内，social_graph 和 life_timeline 均未产出
        time.sleep(0.2)
        assert c.post("/v1/memories/social_graph:list", headers=hdr, json={}).json()["memories"] == []
        assert c.post("/v1/memories/life_timeline:get", headers=hdr, json={"periods": ["2026-12-04"]}).json()["memories"] == []

        # 1) 仅强制刷新 social_graph
        f_sg = c.post("/v1/memories:flush", headers=hdr, json={"memory_types": ["social_graph"]})
        assert f_sg.status_code == 202
        fid_sg = f_sg.json()["flush_id"]
        assert f_sg.json()["memory_types"] == ["social_graph"]

        # 跨用户查询该 flush_id 必须返回 404
        assert c.get(f"/v1/memories/flushes/{fid_sg}", headers=other_hdr).status_code == 404

        deadline = time.time() + 10.0
        st_sg = None
        while time.time() < deadline:
            st_sg = c.get(f"/v1/memories/flushes/{fid_sg}", headers=hdr).json()
            if st_sg["status"] == "done":
                break
            time.sleep(0.1)
        assert st_sg and st_sg["status"] == "done" and st_sg["already_up_to_date"] is False
        assert st_sg["progress"]["closed_segments"] >= 1
        assert len(st_sg["progress"]["built_units"]["social_graph"]) >= 1

        # 此时 social_graph 已立即可读，而 life_timeline 尚未被刷新（日叙事仍为空）
        sg_mems = c.post("/v1/memories/social_graph:list", headers=hdr, json={}).json()["memories"]
        assert len(sg_mems) == 1 and "周凯" in sg_mems[0]["content"]
        assert c.post("/v1/memories/life_timeline:get", headers=hdr, json={"periods": ["2026-12-04"]}).json()["memories"] == []

        # 再次对 social_graph 调用 flush：因为已经追平最新进度，必须秒回 already_up_to_date=True
        f_sg_again = c.post("/v1/memories:flush", headers=hdr, json={"memory_types": ["social_graph"]}).json()
        assert f_sg_again["status"] == "done" and f_sg_again["already_up_to_date"] is True

        # 2) 再强制刷新 life_timeline：应冲开 30m assign 窗口，立即产出 2026-12-04 日叙事与月叙事，但心理画像仍保持原延迟为空
        f_lt = c.post("/v1/memories:flush", headers=hdr, json={"memory_types": ["life_timeline"]}).json()
        fid_lt = f_lt["flush_id"]
        deadline = time.time() + 10.0
        st_lt = None
        while time.time() < deadline:
            st_lt = c.get(f"/v1/memories/flushes/{fid_lt}", headers=hdr).json()
            if st_lt["status"] == "done":
                break
            time.sleep(0.1)
        assert st_lt and st_lt["status"] == "done"
        assert "day:2026-12-04" in st_lt["progress"]["built_units"]["life_timeline"]
        assert "month:2026-12" in st_lt["progress"]["built_units"]["life_timeline"]

        lt_mems = c.post("/v1/memories/life_timeline:get", headers=hdr, json={"periods": ["2026-12-04"]}).json()["memories"]
        assert len(lt_mems) == 1
        me_prof = c.get("/v1/person/me", headers=hdr).json()["person"].get("profile") or {}
        assert not me_prof  # 心理画像未随 flush 同步阻塞执行


def test_flush_residual_delayed_tasks_are_harmless_noops(sg_env):
    """验证强制刷新提前跑完后，原先排在队列里的延迟任务（10m T2 / 30m assign / debounce build）到期醒来时 0 副作用、不重跑。"""
    svc, clock, queue, _ = sg_env
    caller = Caller("assistant", "demo", "u_alice", None, "aksk")
    at = "2026-11-28T16:00:00+08:00"
    svc.items.write_batch(caller, ItemsBatchRequest(items=[{
        "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
        "external_id": "fls-res-1", "thread_id": "th-fls-res", "occurred_at": at,
        "payload": {"messages": [
            {"id": "m1", "role": "user", "at": at, "content": [{"type": "text", "text": "我高中同学林浩在腾讯做游戏服务器开发。"}]},
            {"id": "m2", "role": "participant", "at": at, "content": [{"type": "text", "text": "下个月一起聚餐。"}]},
        ]},
    }]))
    # 只推进 1 秒：T1 已挂入素材线并排了 10m 后的延迟切段任务，尚未闭合
    clock.advance(1)
    queue.drain()
    assert svc.ctx.pipeline.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-28") is None

    res = svc.memory_flush.flush(caller, MemoryFlushRequest())
    fid = res["flush_id"]
    queue.drain()
    done = svc.memory_flush.get_flush(caller, fid)
    assert done["status"] == "done" and not done["already_up_to_date"]

    # 即使该用户名下存在 segmenting=skipped 的非观察层条目，再次 flush 也必须立即判定为已是最新
    again = svc.memory_flush.flush(caller, MemoryFlushRequest())
    assert again["status"] == "done" and again["already_up_to_date"] is True

    day_mem_v1 = svc.ctx.pipeline.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-28")
    assert day_mem_v1 is not None and day_mem_v1.version == 1

    # 时钟大幅快进 1 小时，让队列中所有残留的旧延迟任务（10m T2、30m assign、debounce build）全部到期执行
    clock.advance(3600)
    queue.run_until_idle()

    day_mem_after = svc.ctx.pipeline.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-28")
    assert day_mem_after.version == 1  # 版本号保持 1，没有被残留任务重复重写！


def test_sql_repos_support_memory_flush(tmp_path):
    """验证 SQL 存储模式下 MySQLItemRepo.unsettled_of_user、MySQLDirtyRepo.of_user 与 MySQLDeletionRepo 完整跑通 flush。"""
    db = sqlite_db()
    s = Settings(
        storage="mysql",
        pipeline="local",
        llm_provider="mock",
        data_dir=tmp_path,
        db_auto_schema=True,
        seed_mock_data=True,
        pipeline_silence_seconds=600,
        pipeline_assign_delay_seconds=1800,
    )
    rt_bundle = build_runtime(s, Infra(mysql=db), "http://testserver")
    try:
        svc = rt_bundle.services
        caller = Caller("assistant", "demo", "u_sql_flush", None, "aksk")
        svc.items.write_batch(caller, ItemsBatchRequest(items=[{
            "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": "sql-fls-1", "thread_id": "th-sql-fls", "occurred_at": "2026-12-03T11:00:00+08:00",
            "payload": {"messages": [
                {"id": "m1", "role": "user", "at": "2026-12-03T11:00:00+08:00",
                 "content": [{"type": "text", "text": "我好朋友唐薇在阿里云负责存储架构。"}]},
            ]},
        }]))
        out = svc.memory_flush.flush(caller, MemoryFlushRequest(memory_types=["social_graph", "life_timeline"]))
        fid = out["flush_id"]
        deadline = time.time() + 10.0
        while time.time() < deadline:
            cur = svc.memory_flush.get_flush(caller, fid)
            if cur["status"] == "done":
                break
            time.sleep(0.1)
        assert cur["status"] == "done"
        assert "day:2026-12-03" in cur["progress"]["built_units"]["life_timeline"]
        assert len(cur["progress"]["built_units"]["social_graph"]) >= 1
    finally:
        rt_bundle.stop()
        db.close()


def test_flush_waits_for_long_running_concurrent_build_lock(sg_env):
    """验证当另一个 worker 已率先持有某单元的 build 锁执行长耗时大模型调用时，flush 会耐心等待该单元完成后无损收拢结果，不误报 failed。"""
    import threading
    svc, _, queue, _ = sg_env
    caller = Caller("assistant", "demo", "u_lock_wait", None, "aksk")
    at = "2026-12-01T15:00:00+08:00"
    svc.items.write_batch(caller, ItemsBatchRequest(items=[{
        "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
        "external_id": "lock-wait-1", "thread_id": "th-lock-wait", "occurred_at": at,
        "payload": {"messages": [
            {"id": "m1", "role": "user", "at": at, "content": [{"type": "text", "text": "我好朋友陈默在腾讯负责云原生网络。"}]},
        ]},
    }]))
    rt = svc.ctx.pipeline
    held = rt.dispatcher.locker.acquire("build:demo:u_lock_wait:life_timeline:day:2026-12-01", 30)
    assert held is not None

    def release_later():
        time.sleep(1.2)
        held.release()

    t = threading.Thread(target=release_later, daemon=True)
    t.start()
    res = svc.memory_flush.flush(caller, MemoryFlushRequest(memory_types=["life_timeline"]))
    queue.run_until_idle()
    t.join()
    done = svc.memory_flush.get_flush(caller, res["flush_id"])
    assert done["status"] == "done"
    assert "day:2026-12-01" in done["progress"]["built_units"]["life_timeline"]

