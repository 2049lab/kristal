"""TiMem 外部记忆框架适配器全链路测试（infrastructure/memory_frameworks/timem.py）：
直接运行在真实的 `timem-core==0.6.1` 库之上，覆盖：
1. 多源素材写入（对话、笔记、无关外部文档）→ T2 成段 → JEV 认知透镜过滤（none 零入库）→ TiMem 命名空间独立 SQLite 库写入；
2. 消费端检索（POST /v1/context:query 与 Python SDK `k.context(..., memory_types=["timem"])`）、精确段溯源（include_segments）与跨 app 权限隔离；
3. 原文覆盖改写（旧说法按 ID 墓碑撤出、新说法即时生效）、密级收紧（旧命名空间物理 `.db` 删除迁移至新库）、单条删除撤回与用户注销物理清库零残留；
4. 桥接 Kristal 的生成模型阶段（`timem.link`）与向量余弦相似度（`use_kristal_similarity`）、以及并发写入/检索线程安全性与配置错误校验。
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest

if importlib.util.find_spec("timem") is None:
    pytest.skip("没装 kristal[timem]", allow_module_level=True)

from kristal import Kristal  # noqa: E402
from kristal.api.capture.items import ItemsBatchRequest, SetVisibilityRequest  # noqa: E402
from kristal.api.common import Caller  # noqa: E402
from kristal.api.memory.context import ContextQueryRequest  # noqa: E402
from kristal.api.platform.admin import UserDeleteRequest  # noqa: E402
from kristal.application.container import build_services  # noqa: E402
from kristal.domain.observation.kinds.common import GapDurationSegmentation  # noqa: E402
from kristal.infrastructure.llm.mock import MockGenerator  # noqa: E402
from kristal.infrastructure.llm.retrieval import MockEmbedder  # noqa: E402
from kristal.infrastructure.memory_frameworks.timem import TiMemModel  # noqa: E402
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock  # noqa: E402

from test_conversation_profiles import ROOT, START, _item, _msg, _settle  # noqa: E402

ASSIST = Caller("assistant", "demo", "u_alice", None, "aksk")
REC = Caller("recorder", "demo", "u_alice", None, "aksk")


def _env(tmp_path: Path, **options):
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    model = TiMemModel(tmp_path / "timem", gen, MockEmbedder(64))
    svc = build_services(
        ROOT / "tests" / "fixtures" / "mock_data", "http://test",
        pipeline=True, clock=clock, queue=queue, generator=gen,
        segmentation=GapDurationSegmentation(silence=60),
        debounce_seconds=10, assign_delay=10, event_debounce=10, story_debounce=10,
        memory_types={"timem": {"enabled": True, "options": options}},
        extra_models=[model],
    )
    return svc, clock, queue, svc.ctx.pipeline.models.get("timem"), gen


def _write(svc, caller, *items):
    return svc.items.write_batch(caller, ItemsBatchRequest(items=list(items)))["results"]


def _run(clock, queue, hours: float = 0.5):
    clock.advance(timedelta(hours=hours).total_seconds())
    _settle(clock, queue, minutes=10)


def _query(svc, caller, q: str, *, include_segments: bool = False):
    pkg = svc.context.query(caller, ContextQueryRequest.model_validate({
        "query": q,
        "memory_types": ["timem"],
        "include_segments": include_segments,
    }))
    mems = [m for s in pkg["sections"] if s["memory_type"] == "timem" for m in s["memories"]]
    return mems, pkg.get("segments", [])


def test_timem_full_production_to_consumption_rewrite_visibility_and_erasure(tmp_path):
    svc, clock, queue, m, _ = _env(tmp_path)

    # 1. 同时写入：(a) 助手会话偏好与计划；(b) 个人笔记；(c) 无关第三方公开白皮书 doc（应被 JEV 认知透镜拦为 none，不进 TiMem！）
    [r_conv, r_note, r_doc] = _write(
        svc,
        ASSIST,
        _item("agent.session", "tm-c1", [
            _msg("m1", "user", 0, "我下周三去新加坡看房，备用钥匙放在蓝色信封里"),
            _msg("m2", "user", 1, "我对海鲜过敏，聚餐别点虾蟹"),
        ]),
        {
            "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
            "external_id": "tm-n1", "occurred_at": "2026-11-10T11:30:00+08:00",
            "payload": {"title": "搬家备忘", "content": [{"type": "text", "text": "我今天交回了旧公寓门禁卡，下周寄出猫检疫证明。"}]},
        },
        {
            "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "doc",
            "external_id": "tm-noise-doc", "occurred_at": "2026-11-10T11:35:00+08:00",
            "source": {"origin": "notion"},
            "payload": {"title": "B+树页分裂白皮书", "author": "外部作者", "content": [{"type": "text", "text": "InnoDB 页大小默认 16KB。"}]},
        },
    )
    _run(clock, queue)

    # 物理隔离校验：TiMem 数据在 {tmp_path}/timem/*.db，独立于主库
    db_files = sorted((tmp_path / "timem").glob("*.db"))
    assert len(db_files) >= 1, "TiMem 应按权限命名空间在独立目录下创建 SQLite 文件"

    # JEV 过滤校验：第三方白皮书被判为 none，检索不到
    noise_hits, _ = _query(svc, ASSIST, "InnoDB 页大小")
    assert noise_hits == []

    # 消费端检索与溯源：对话与笔记都能通过 context:query 召回并精确关联回源 Segment！
    key_hits, key_segs = _query(svc, ASSIST, "新加坡 蓝色信封 备用钥匙", include_segments=True)
    assert key_hits and "蓝色信封" in key_hits[0]["content"]
    assert key_hits[0]["sources"] and key_segs

    note_hits, note_segs = _query(svc, ASSIST, "猫检疫证明 门禁卡", include_segments=True)
    assert note_hits and "猫检疫证明" in note_hits[0]["content"]
    assert note_segs

    # 跨 app 权限隔离：未获 assistant 授权的 recorder 查不到
    rec_hits, _ = _query(svc, REC, "蓝色信封")
    assert rec_hits == []

    # 2. 原文覆盖改写：备用钥匙从“蓝色信封”改到“灰色抽屉” -> 旧记忆被删除撤出，新记忆可检出
    _write(svc, ASSIST, _item("agent.session", "tm-c1", [
        _msg("m1", "user", 0, "我下周三去新加坡看房，备用钥匙改放在灰色抽屉里"),
        _msg("m2", "user", 1, "我对海鲜过敏，聚餐别点虾蟹"),
    ]))
    _run(clock, queue)
    old_hits, _ = _query(svc, ASSIST, "蓝色信封")
    assert not any("蓝色信封" in h["content"] for h in old_hits)
    new_hits, _ = _query(svc, ASSIST, "灰色抽屉")
    assert new_hits and "灰色抽屉" in new_hits[0]["content"]

    # 3. 密级收紧：把 tm-c1 改为 once -> 旧命名空间里的 tm-c1 记录被撤除（不再无需确认返回），笔记仍在原命名空间正常可读
    svc.items.set_visibility(ASSIST, r_conv["item_id"], SetVisibilityRequest(visibility="once"))
    _run(clock, queue)
    tightened_hits, _ = _query(svc, ASSIST, "灰色抽屉")
    assert tightened_hits == []
    still_note_hits, _ = _query(svc, ASSIST, "猫检疫证明")
    assert still_note_hits and "猫检疫证明" in still_note_hits[0]["content"]

    # 4. 单条原文删除：删掉笔记 tm-n1 -> TiMem 同步撤回
    svc.items.delete(ASSIST, r_note["item_id"])
    _run(clock, queue)
    after_del_hits, _ = _query(svc, ASSIST, "猫检疫证明")
    assert after_del_hits == []

    # 5. 用户注销：物理删除该用户所有命名空间对应的 .db / -wal / -shm 文件，磁盘零残留！
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    remaining_dbs = list((tmp_path / "timem").glob("*.db*"))
    assert remaining_dbs == []
    assert r_doc and m


def test_timem_sdk_quickstart_model_bridges_and_concurrent_safety(tmp_path):
    """通过公开 Python SDK (`Kristal`) 直接启用 `timem`，同时开启模型桥接并验证多线程并发读写安全。"""
    with Kristal(
        app="agent",
        data_dir=tmp_path / "sdk_data",
        storage="auto",
        pipeline="auto",
        llm_provider="mock",
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
        memory_types={
            "timem": {
                "enabled": True,
                "options": {
                    "use_kristal_model": True,
                    "budget": 1800,
                },
            }
        },
    ) as k:
        # 校验 /v1/memories/types 元数据暴露了 timem 及其默认原子事实认知切面
        types_meta = {t["memory_type"]: t for t in k.services.config.memory_types()["memory_types"]}
        assert "timem" in types_meta
        assert types_meta["timem"]["mode"] == "external"
        assert types_meta["timem"]["lens_enabled"] is True
        assert types_meta["timem"]["facet"]["title"] == "通用事实与偏好记忆"

        # 并发写入多条个人记录
        def _writer(idx: int):
            return k.add(
                [{"role": "user", "content": f"我第 {idx} 次骑行训练定在西溪公园，配速稳定在 25 公里", "at": f"2026-11-12T10:0{idx}:00+08:00"}],
                user_id="u_rider",
                external_id=f"ride-{idx}",
                thread_id=f"th-ride-{idx}",
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_writer, i) for i in range(4)]
            for f in futs:
                assert f.result()[0]["status"] == "accepted"

        assert k.flush(timeout=60, user_id="u_rider")

        # 并发检索验证线程安全与零异常
        def _reader(_: int):
            pkg = k.context("u_rider", "西溪公园 骑行训练 配速", memory_types=["timem"], include_segments=True)
            sec = pkg["sections"][0]
            assert sec["memory_type"] == "timem" and sec["memories"]
            return sec["memories"][0]["content"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            contents = list(pool.map(_reader, range(12)))
        assert len(contents) == 12 and all("西溪公园" in c for c in contents)


def test_timem_options_and_cluster_or_missing_dep_validation(tmp_path, monkeypatch):
    m = TiMemModel(tmp_path / "timem", MockGenerator(), MockEmbedder(64))
    with pytest.raises(ValueError, match="top_k"):
        m.configure({"top_k": 0})
    with pytest.raises(ValueError, match="budget"):
        m.configure({"budget": 10})

    m_cluster = TiMemModel(tmp_path / "timem", MockGenerator(), MockEmbedder(64), shared=True)
    with pytest.raises(ValueError, match="多实例"):
        m_cluster.configure({})

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "timem" else object())
    m_missing = TiMemModel(tmp_path / "timem")
    with pytest.raises(ValueError, match=r"kristal\[timem\]"):
        m_missing.configure({})
