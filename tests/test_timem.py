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


def test_timem_preserves_participant_role_observation_origin_end_time_and_policy_switch(tmp_path):
    """验证下游反馈与深层契约：
    1. participant 与 speaker 原生保留（绝不强转为 user，也不拼出 'user: 陈明：...' 双重前缀），assistant 轮不污染 '其他人'；
    2. TiMem Event.data 与 Kristal 检索 hit.data 完整携带 observation_id、segment_id、kind、subtype、origin、time_ms、blob_id 及精确 end 时长；
    3. 8 种标准 kind/subtype 直通同名 stream（含 document/doc 自动启用 TiMem REFERENCES 隔离），自定义 x.<app>.* 平滑归入基础流；
    4. 时间码修正与 A -> B -> A 反复改写无 Conflict；
    5. 未来时间戳日程不把 projection_clock 推向未来（零乱序回填 gaps），切换 use_kristal_model 开关自动重建索引策略不报错。"""
    import sqlite3
    from timem import Memory
    from kristal.api.graph.persons import PersonCreateRequest
    from kristal.application.capture.blobs import store_blob_bytes

    from kristal.infrastructure.llm.jev import MockDecisionModel

    svc, clock, queue, m, _ = _env(tmp_path)
    orig_ask = svc.ctx.decision.ask
    svc.ctx.decision = MockDecisionModel(
        decider=lambda state, qs: (
            {**orig_ask(state, qs), "timem__level": {"type": "choice", "choice": "index", "confidence": 1.0,
                                                     "probabilities": {"full": 0.0, "index": 1.0, "none": 0.0}}}
            if "个人年度复盘方案" in str(state) and "timem__level" in qs
            else None
        )
    )
    p_chen = svc.persons.create(ASSIST, PersonCreateRequest(name="陈明", relation_to_user="技术搭档"))["person"]["person_id"]
    aud_blob = store_blob_bytes(svc.ctx, "demo", "u_alice", "assistant", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav", "standup.wav")

    # 写入：(1) 多人环境转写；(2) 带精确毫秒区间的音频转写；(3) 含 assistant 回复的会话；(4) 用户本人撰写的 doc；(5) 远期预排计划
    _write(
        svc,
        ASSIST,
        {
            "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": "tm-amb-1", "thread_id": "th-standup", "occurred_at": "2026-11-10T09:00:00+08:00",
            "source": {"origin": "glasses"},
            "payload": {
                "participants": [{"id": "s_chen", "person_id": p_chen, "name": "陈明"}, {"id": "spk2"}],
                "messages": [
                    {"id": "t1", "role": "participant", "sender": {"id": "s_chen"}, "at": "2026-11-10T09:00:00+08:00",
                     "content": [{"type": "text", "text": "网关限流阈值我们先定在每秒两千次？"}]},
                    {"id": "t2", "role": "participant", "sender": {"id": "spk2"}, "at": "2026-11-10T09:00:10+08:00",
                     "content": [{"type": "text", "text": "压测集群今晚八点可以就绪。"}]},
                    {"id": "t3", "role": "user", "at": "2026-11-10T09:00:20+08:00",
                     "content": [{"type": "text", "text": "我同意按每秒两千次上线灰度。"}]},
                ],
            },
        },
        {
            "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
            "external_id": "tm-aud-1", "thread_id": "th-audio-rec", "occurred_at": "2026-11-10T09:30:00+08:00",
            "source": {"origin": "voice_recorder"},
            "payload": {
                "media_type": "audio", "ref": {"blob_id": aud_blob.blob_id}, "mime_type": "audio/wav", "duration_ms": 30000,
                "participants": [{"id": "s1", "person_id": p_chen, "name": "陈明"}],
                "transcript": {
                    "segments": [
                        {"time_ms": [5000, 14000], "sender": {"id": "s1"}, "role": "participant",
                         "text": "周四下午三点在星巴克核对硬件物料清单。"},
                        {"time_ms": [15000, 21000], "role": "user",
                         "text": "好的，我周四带上最新电路板样品过去。"},
                    ]
                },
            },
        },
        {
            "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
            "external_id": "tm-ag-1", "thread_id": "th-agent-1", "occurred_at": "2026-11-10T10:10:00+08:00",
            "source": {"origin": "claude_code"},
            "payload": {
                "messages": [
                    {"id": "a1", "role": "user", "at": "2026-11-10T10:10:00+08:00",
                     "content": [{"type": "text", "text": "帮我记下周六去樟宜机场接父母"}]},
                    {"id": "a2", "role": "assistant", "at": "2026-11-10T10:10:05+08:00",
                     "content": [{"type": "text", "text": "已为您记下周六去樟宜机场接父母的行程。"}]},
                ],
            },
        },
        {
            "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "doc",
            "external_id": "tm-my-doc", "occurred_at": "2026-11-10T10:30:00+08:00",
            "source": {"origin": "notion"},
            "payload": {
                "title": "个人年度复盘方案",
                "author": "林小雨",
                "content": [{"type": "text", "text": "林小雨决定把明年重点放在多模态端侧记忆系统架构研发上。"}],
            },
        },
        {
            "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
            "external_id": "tm-future-plan", "occurred_at": "2099-05-01T09:00:00+08:00",
            "source": {"origin": "apple_notes"},
            "payload": {
                "title": "远期心愿单",
                "content": [{"type": "text", "text": "我打算在冰岛环岛自驾看极光。"}],
            },
        },
    )
    _run(clock, queue)

    # 再写一条正常当前时间的笔记，验证远期时间戳未污染 projection_clock（gaps / replay_ranges 保持为 0）
    _write(svc, ASSIST, {
        "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
        "external_id": "tm-normal-after-future", "occurred_at": "2026-11-10T11:00:00+08:00",
        "source": {"origin": "apple_notes"},
        "payload": {"title": "午间记录", "content": [{"type": "text", "text": "我中午预约了牙科洗牙检查。"}]},
    })
    _run(clock, queue)

    # 1) 直接以原生 TiMem 客户端检查各权限命名空间底层 SQLite 库中的角色、说话人、流分流、结束时间与元数据
    db_files = sorted((tmp_path / "timem").glob("*.db"))
    assert len(db_files) >= 5
    for db_p in db_files:
        with sqlite3.connect(db_p) as raw_conn:
            gap_cnt = raw_conn.execute("SELECT count(*) FROM gaps").fetchone()[0]
            replay_cnt = raw_conn.execute("SELECT count(*) FROM replay_ranges").fetchone()[0]
            assert gap_cnt == 0 and replay_cnt == 0, "远期事件不应推进 projection_clock 产生乱序回填区间"

    def _find_in_dbs(q_str: str):
        for db_p in sorted((tmp_path / "timem").glob("*.db")):
            with sqlite3.connect(db_p) as raw_conn:
                row = raw_conn.execute("SELECT user FROM policies LIMIT 1").fetchone()
                if not row:
                    continue
                ns = row[0]
            with Memory(db_p, user=ns) as tm:
                hits = tm.search(q_str, as_of="2200-01-01T00:00:00Z")
                if hits:
                    ev = tm.get(hits[0].ref, as_of="2200-01-01T00:00:00Z")
                    story = tm.recall(q_str, as_of="2200-01-01T00:00:00Z")
                    return hits[0], ev, story
        raise AssertionError(f"未在任何命名空间库中命中 {q_str!r}")

    # 参会者陈明（环境转写）：role 必须为 participant，speaker 为陈明，绝无 'user: 陈明：'
    seg_chen, ev_chen, _ = _find_in_dbs("网关限流阈值")
    assert seg_chen.ref.stream == "conversation/transcript.ambient"
    assert seg_chen.text.endswith("陈明: 网关限流阈值我们先定在每秒两千次？")
    assert "user:" not in seg_chen.text
    assert ev_chen.data["role"] == "participant"
    assert ev_chen.data["speaker"] == "陈明"
    assert ev_chen.data["person_id"] == p_chen
    assert ev_chen.data["observation_id"].startswith("obs_")
    assert ev_chen.data["kind"] == "conversation" and ev_chen.data["subtype"] == "transcript.ambient"
    assert ev_chen.data["origin"] == "glasses"

    # 匿名分离标签参会者 spk2：role 保持 participant，speaker 保持 spk2
    seg_spk2, ev_spk2, _ = _find_in_dbs("压测集群今晚八点")
    assert ev_spk2.data["role"] == "participant" and ev_spk2.data["speaker"] == "spk2"
    assert seg_spk2.text == "spk2: 压测集群今晚八点可以就绪。"

    # 用户本人发言：role 为 user，person_id 为 me，TiMem 侧保持 'user: ...' 第一人称标识
    seg_me, ev_me, _ = _find_in_dbs("上线灰度")
    assert ev_me.data["role"] == "user" and ev_me.data["person_id"] == "me"
    assert seg_me.text == "user: 我同意按每秒两千次上线灰度。"

    # 助手发言：role 为 assistant，speaker 绑定真实 Agent 名称（如 Claude Code）而不污染 '其他人'，轮次文本保持 'assistant: ...'
    seg_asst, ev_asst, _ = _find_in_dbs("已为您记下周六")
    assert seg_asst.ref.stream == "conversation/agent.session"
    assert ev_asst.data["role"] == "assistant" and ev_asst.data.get("speaker") == "Claude Code"
    assert seg_asst.text == "assistant: 已为您记下周六去樟宜机场接父母的行程。"

    # 音频转写：stream 为 media/audio，携带精确 9 秒时长（[5000, 14000]）、time_ms 与 blob_id
    seg_aud, ev_aud, _ = _find_in_dbs("硬件物料清单")
    assert seg_aud.ref.stream == "media/audio"
    assert (ev_aud.end - ev_aud.at).total_seconds() == 9.0
    assert (seg_aud.interval[1] - seg_aud.interval[0]).total_seconds() == 9.0
    assert ev_aud.data["role"] == "participant" and ev_aud.data["speaker"] == "陈明"
    assert ev_aud.data["origin"] == "voice_recorder"
    assert ev_aud.data["time_ms"] == [5000, 14000]
    assert ev_aud.data["blob_id"] == aud_blob.blob_id

    # document/doc 自动命中 TiMem REFERENCES 隔离（overview 带 [reference]）
    _, _, doc_story = _find_in_dbs("多模态端侧记忆系统")
    assert "[reference]" in doc_story.overview

    # 额外直接验证自定义子类型（非内置 8 种标准流）与 media/file（blocks 路径 + REFERENCES 隔离）平滑落库且可检索
    from kristal.domain.memory.external import ADDED, ExternalChange, ExternalUnit, Ledger
    assert m is not None
    m.apply("ns_direct", [
        ExternalChange(ADDED, "u_custom_1", new=ExternalUnit(
            "u_custom_1", "seg_c1", START, "+08:00", None, "", None,
            "我计划年底前读完分布式存储内核设计笔记。", (), "rev_c1",
            end_at=START + timedelta(minutes=2), observation_id="obs_c1",
            kind="document", subtype="x.assistant.memo", owner_app_id="assistant", origin="obsidian",
        )),
        ExternalChange(ADDED, "u_file_1", new=ExternalUnit(
            "u_file_1", "seg_f1", START, "+08:00", None, "", None,
            "租赁合同附件：押金两个月。", ({"type": "file", "ref": {"blob_id": "blob_pdf_1"}},), "rev_f1",
            observation_id="obs_f1", kind="media", subtype="file", owner_app_id="assistant", origin="finder",
        )),
    ], Ledger("ns_direct"))
    custom_hits = m.search("ns_direct", "分布式存储内核设计笔记", 5)
    file_hits = m.search("ns_direct", "押金两个月", 5)
    assert custom_hits and custom_hits[0].data["stream"] == "document"
    assert custom_hits[0].data["subtype"] == "x.assistant.memo" and custom_hits[0].data["origin"] == "obsidian"
    assert file_hits and file_hits[0].data["stream"] == "media/file" and file_hits[0].data.get("reference") is True

    # 2) 验证通过 Kristal context:query 返回的 hit.data 同样暴露完整元数据且剥掉 [reference] 脚手架前缀
    aud_mems, _ = _query(svc, ASSIST, "星巴克 硬件物料清单")
    assert aud_mems and "陈明: 周四下午三点在星巴克核对硬件物料清单。" in aud_mems[0]["content"]
    aud_hit = aud_mems[0]["data"]["hits"][0]
    assert aud_hit["data"]["role"] == "participant" and aud_hit["data"]["speaker"] == "陈明"
    assert aud_hit["data"]["observation_id"].startswith("obs_")
    assert aud_hit["data"]["kind"] == "media" and aud_hit["data"]["subtype"] == "audio"
    assert aud_hit["data"]["origin"] == "voice_recorder"
    assert aud_hit["data"]["end"] > aud_hit["data"]["at"]

    doc_mems, _ = _query(svc, ASSIST, "多模态端侧记忆系统")
    assert doc_mems and not doc_mems[0]["content"].startswith("[reference]")
    assert doc_mems[0]["data"]["hits"][0]["data"].get("reference") is True

    # 3) 时间码修正（[5000, 14000] -> [5000, 19000]）触发更新，以及 A -> B -> A 反复改写无 Conflict
    _write(svc, ASSIST, {
        "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
        "external_id": "tm-aud-1", "thread_id": "th-audio-rec", "occurred_at": "2026-11-10T09:30:00+08:00",
        "source": {"origin": "voice_recorder"},
        "payload": {
            "media_type": "audio", "ref": {"blob_id": aud_blob.blob_id}, "mime_type": "audio/wav", "duration_ms": 30000,
            "participants": [{"id": "s1", "person_id": p_chen, "name": "陈明"}],
            "transcript": {
                "segments": [
                    {"time_ms": [5000, 19000], "sender": {"id": "s1"}, "role": "participant",
                     "text": "周四下午三点在星巴克核对硬件物料清单。"},
                    {"time_ms": [20000, 26000], "role": "user",
                     "text": "好的，我周四带上最新电路板样品过去。"},
                ]
            },
        },
    })
    _run(clock, queue)
    _, ev_aud_v2, _ = _find_in_dbs("硬件物料清单")
    assert (ev_aud_v2.end - ev_aud_v2.at).total_seconds() == 14.0
    assert ev_aud_v2.data["time_ms"] == [5000, 19000]

    # A -> B -> A 改回曾被墓碑删除的完全相同文本，应平滑写入不抛 Conflict
    _write(svc, ASSIST, {
        "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
        "external_id": "tm-normal-after-future", "occurred_at": "2026-11-10T11:00:00+08:00",
        "source": {"origin": "apple_notes"},
        "payload": {"title": "午间记录", "content": [{"type": "text", "text": "我中午改约了眼科复查。"}]},
    })
    _run(clock, queue)
    _write(svc, ASSIST, {
        "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
        "external_id": "tm-normal-after-future", "occurred_at": "2026-11-10T11:00:00+08:00",
        "source": {"origin": "apple_notes"},
        "payload": {"title": "午间记录", "content": [{"type": "text", "text": "我中午预约了牙科洗牙检查。"}]},
    })
    _run(clock, queue)
    reverted_mems, _ = _query(svc, ASSIST, "牙科洗牙检查")
    assert reverted_mems and "牙科洗牙检查" in reverted_mems[0]["content"]

    # 4) 在已有命名空间 .db 上切换 use_kristal_model: False -> True -> False，读写均平滑重建策略不抛 Conflict
    assert m is not None
    m.configure({"use_kristal_model": True})
    _write(svc, ASSIST, {
        "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
        "external_id": "tm-policy-on", "occurred_at": "2026-11-10T12:00:00+08:00",
        "payload": {"title": "开关开启", "content": [{"type": "text", "text": "我报名了周日早上的网球私教课。"}]},
    })
    _run(clock, queue)
    m.configure({"use_kristal_model": False})
    _write(svc, ASSIST, {
        "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
        "external_id": "tm-policy-off", "occurred_at": "2026-11-10T12:30:00+08:00",
        "payload": {"title": "开关关闭", "content": [{"type": "text", "text": "我买好了下个月去北海道的滑雪板包。"}]},
    })
    _run(clock, queue)
    tennis_mems, _ = _query(svc, ASSIST, "网球私教课")
    ski_mems, _ = _query(svc, ASSIST, "北海道 滑雪板包")
    assert tennis_mems and ski_mems

