"""社交图谱记忆 social_graph 全链路与契约测试（concepts §6.4.2、internals/social-graph.md）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import sqlite_db
from kristal import Kristal
from kristal.api.access.authorization import ApproveRequest, TicketGrant, TicketReadRequest
from kristal.api.capture.items import ItemsBatchRequest
from kristal.api.common import Caller
from kristal.api.graph.persons import MergeRequest, PersonCreateRequest, PersonPatchRequest, ResolveRequest, SampleInput
from kristal.api.memory.context import ContextQueryRequest
from kristal.api.memory.types.social_graph import (
    SocialGraphGetRequest,
    SocialGraphListRequest,
    SocialGraphViewRequest,
)
from kristal.application.container import build_services
from kristal.domain.memory.types.social_graph.clues import (
    SocialClue,
    clean_call_name,
    match_existing_person,
    meets_three_elements,
)
from kristal.domain.models import ClueMode
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.memory.types.social_graph import MemorySocialGraphRepo
from kristal.infrastructure.storage.mysql.types.social_graph import MySQLSocialGraphRepo
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock
from kristal.starter.config import Settings
from kristal.starter.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
SGT = timezone(timedelta(hours=8))
START = datetime(2026, 11, 20, 2, 0, tzinfo=timezone.utc)
AS = Caller("assistant", "demo", "u_alice", None, "aksk")
REC = Caller("recorder", "demo", "u_alice", None, "aksk")


def chat_item(ext: str, text: str, day_offset: int = 0, minute: int = 0, visibility: str = "domain",
              subtype: str = "agent.session") -> dict:
    at = (START + timedelta(days=day_offset, minutes=minute)).astimezone(SGT).isoformat()
    return {
        "schema_version": "1.0",
        "kind": "conversation",
        "kind_version": "1",
        "subtype": subtype,
        "external_id": ext,
        "thread_id": f"th-{ext}",
        "occurred_at": at,
        "visibility": visibility,
        "payload": {
            "messages": [
                {"id": "m1", "role": "user", "at": at, "content": [{"type": "text", "text": text}]},
                {"id": "m2", "role": "assistant", "at": at, "content": [{"type": "text", "text": "好的，我记下了。"}]},
            ]
        },
    }


@pytest.fixture()
def env():
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(
        ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True,
        clock=clock, queue=queue, generator=gen,
        segmentation=GapDurationSegmentation(gap=60, max_duration=300, silence=60),
        debounce_seconds=5, assign_delay=5, event_debounce=5, story_debounce=30, social_delay=2,
    )
    return svc, clock, queue, gen


# ---------------- 1. 仓储契约（内存 vs SQLite SQL） ----------------

@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_social_graph_repo_contract(kind):
    repo = MemorySocialGraphRepo() if kind == "memory" else MySQLSocialGraphRepo(sqlite_db())
    d, u = "demo", "u1"
    assert repo.state(d, u).extracted_rev == 0
    c1 = SocialClue("seg_1", "p_a", d, u, date(2026, 11, 20), 1000, ClueMode.MENTIONED,
                    "{{p_a}}是{{me}}的老板", {"relation_signal": "紧张", "quotes": ["原话1"]}, 0.8, True, "lbl_1",
                    created_ms=100)
    c2 = SocialClue("seg_1", "p_b", d, u, date(2026, 11, 20), 1000, ClueMode.TOGETHER,
                    "{{p_b}}和{{me}}一起吃饭", {"relation_signal": "融洽", "quotes": ["原话2"]}, 0.6, False, "lbl_1",
                    created_ms=110)
    c3 = SocialClue("seg_2", "p_b", d, u, date(2026, 11, 21), 2000, ClueMode.DIRECT,
                    "{{p_b}}来参加生日", {"relation_signal": "亲密"}, 0.9, True, "lbl_2", created_ms=200)
    repo.apply_extract(d, u, [], [c1, c2, c3], extracted_rev=5, now_ms=250)
    assert repo.state(d, u).extracted_rev == 5
    assert len(repo.clues_of(d, u, ["p_b"])) == 2
    assert repo.count_clues_since(d, u, 105) == 2

    # 合并人物 p_b -> p_a：seg_1 上的两条线索合并成一条，seg_2 改挂到 p_a
    moved = repo.merge_person(d, u, "p_b", "p_a")
    assert set(moved) == {"seg_1", "seg_2"}
    assert repo.clues_of(d, u, ["p_b"]) == []
    pa_clues = repo.clues_of(d, u, ["p_a"])
    assert [x.segment_id for x in pa_clues] == ["seg_1", "seg_2"]
    assert "原话1" in pa_clues[0].quotes and "原话2" in pa_clues[0].quotes

    # 作废段 seg_1 删除
    repo.apply_extract(d, u, ["seg_1"], [], extracted_rev=6, now_ms=300)
    assert [x.segment_id for x in repo.clues_of_user(d, u)] == ["seg_2"]

    repo.mark_tidied(d, u, "batch_1", 400)
    st = repo.state(d, u)
    assert st.extracted_rev == 6 and st.tidied_ms == 400 and st.tidy_batch == "batch_1"

    assert repo.delete_person(d, u, "p_a") == 1
    assert repo.clues_of_user(d, u) == []
    repo.delete_user(d, u)
    assert repo.state(d, u).extracted_rev == 0


# ---------------- 2. 三要素准入与消歧纯规则 ----------------

def test_three_elements_gate_and_disambiguation_rules():
    assert clean_call_name("傻逼老板") is None
    assert clean_call_name("那个朋友") is None
    assert clean_call_name("说话人 2") is None
    assert clean_call_name("小美") == "小美"
    assert clean_call_name("妈妈") == "妈妈"

    assert meets_three_elements("小美", "好朋友", "做插画师的朋友") is True
    assert meets_three_elements("傻逼老板", "老板", "部门主管") is False
    assert meets_three_elements("小美", "", "插画师") is False
    assert meets_three_elements("小美", "路人", "打车遇到的司机") is False

    from kristal.domain.graph.persons import PersonRecord
    boss = PersonRecord("p_boss", "demo", "u1", "human", "memory", "t", "t",
                        name="王凯", relation_to_user="直属老板", description="部门负责人")
    friend = PersonRecord("p_xm", "demo", "u1", "human", "memory", "t", "t",
                          name="小美", relation_to_user="好朋友", description="插画师")
    # 同音字对齐（王楷 → 王凯）
    assert match_existing_person("王楷", "老板", None, [boss, friend]) == boss
    # 唯一关系槽位对齐（“傻逼老板” → 唯一的直属老板 p_boss）
    assert match_existing_person("傻逼老板", "老板", "傻逼老板", [boss, friend]) == boss
    # 互斥关系不误合（同音但一个是妈妈、一个是直属老板）
    assert match_existing_person("王楷", "妈妈", None, [boss, friend]) is None


# ---------------- 3. 端到端：防重消歧、关系演变、与人生叙事联动 ----------------

def test_typos_and_boss_reference_resolve_to_single_person_and_user_source_wins(env):
    """老板王凯 → 同音错字王楷 → 代称傻逼老板：归入同一个角色节点，不误建多个；用户手动改名后永不被覆盖。"""
    svc, clock, queue, _ = env
    svc.items.write_batch(AS, ItemsBatchRequest(items=[
        chat_item("c1", "我直属老板王凯今天让我重写方案，真是服了。", day_offset=0, minute=0),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    humans_1 = [p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "王凯"]
    assert len(humans_1) == 1
    boss_id = humans_1[0].person_id
    assert humans_1[0].source == "memory"

    # 第二次写成同音错字“王楷”，第三次直接骂“傻逼老板”
    svc.items.write_batch(AS, ItemsBatchRequest(items=[
        chat_item("c2", "我老板王楷又在群里催进度。", day_offset=0, minute=20, subtype="transcript.ambient"),
        chat_item("c3", "那个傻逼老板居然让我周末加班。", day_offset=0, minute=40),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    # 验证没有新建“王楷”或“傻逼老板”节点，全部归在 boss_id 名下
    names = {p.name for p in svc.ctx.people.visible_humans("demo", "u_alice")}
    assert "王楷" not in names and "傻逼老板" not in names
    boss = svc.ctx.people.lookup("demo", "u_alice", [boss_id])[boss_id]
    assert "王楷" in boss.spoken_names
    clues = svc.ctx.pipeline.social_graph.clues_of("demo", "u_alice", [boss_id])
    assert len(clues) == 3

    # 用户手动把名字改成“王总”后（source=user），后续记忆更新不覆盖名字
    svc.persons.patch(AS, boss_id, PersonPatchRequest(name="王总"))
    svc.items.write_batch(AS, ItemsBatchRequest(items=[
        chat_item("c4", "我老板王凯今天批准了预算。", day_offset=1, minute=10),
    ]))
    clock.advance(700)
    queue.run_until_idle()
    boss_after = svc.ctx.people.lookup("demo", "u_alice", [boss_id])[boss_id]
    assert boss_after.name == "王总" and boss_after.source == "user"


def test_xiaomei_evolution_and_joint_consumption_with_life_timeline(env):
    """Day1 小美闹别扭 → Day3 过生日小美来参加缓和：社交记忆与人生叙事协同生成，context:query 同时返回两类记忆。"""
    svc, clock, queue, _ = env
    svc.items.write_batch(REC, ItemsBatchRequest(items=[
        chat_item("d1", "我和我好朋友小美最近关系不好，上周因为一点小事吵架了。", day_offset=0, subtype="transcript.ambient"),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    xm = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "小美")
    mem_d1 = svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[xm.person_id], include_clues=True))["memories"][0]
    assert mem_d1["data"]["relation_to_user"] == "好朋友"
    assert "紧张" in mem_d1["data"]["relation_status"]
    assert len(mem_d1["data"]["clues"]) == 1

    # Day3 过生日，小美来参加，关系缓和
    clock.advance(2 * 86400)
    svc.items.write_batch(REC, ItemsBatchRequest(items=[
        chat_item("d3", "今天我过生日，好朋友小美也来了，我们彻底和好了。", day_offset=2, subtype="transcript.ambient"),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    mem_d3 = svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[xm.person_id], include_clues=True))["memories"][0]
    assert mem_d3["version"] > mem_d1["version"]
    assert "缓和" in mem_d3["data"]["relation_status"]
    assert len(mem_d3["data"]["shared_experiences"]) >= 2

    # context:query 联合消费：同时拿到 life_timeline（日叙事）和 social_graph（小美的角色记忆）
    pkg = svc.context.query(AS, ContextQueryRequest(query="我和小美的关系怎么样，生日那天发生了什么"))
    by_type = {s["memory_type"]: s["memories"] for s in pkg["sections"]}
    assert "life_timeline" in by_type and "social_graph" in by_type
    assert any("小美" in m["content"] for m in by_type["social_graph"])
    assert any("小美" in m["content"] for m in by_type["life_timeline"])


# ---------------- 4. 覆写回退、权限 withheld、图结构与 SDK ----------------

def test_item_overwrite_retracts_orphan_memory_person_and_deletes_memory(env):
    """唯一提到某 memory 角色的原文被覆盖改写（不再提该人）→ 线索清空 → 该角色自动软删除、记忆删除。"""
    svc, clock, queue, _ = env
    svc.items.write_batch(AS, ItemsBatchRequest(items=[
        chat_item("ow1", "我大学室友阿杰下周来上海出差。", day_offset=0),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    ajie = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "阿杰")
    assert svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[ajie.person_id]))["memories"]

    # 用同一个 external_id 覆盖这条会话的消息内容（改成完全无关的话）
    overwritten = chat_item("ow1", "今天自己在家里看了一下午书。", day_offset=0)
    overwritten["payload"]["messages"][0]["content"] = [{"type": "text", "text": "今天自己在家里看了一下午书。"}]
    svc.items.write_batch(AS, ItemsBatchRequest(items=[overwritten]))
    clock.advance(700)
    queue.run_until_idle()

    raw_person = svc.ctx.people.repo.get_many("demo", "u_alice", [ajie.person_id])[ajie.person_id]
    assert raw_person.deleted is True
    assert svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[ajie.person_id]))["memories"] == []


def test_social_graph_permission_withheld_ticket_and_graph_view(env):
    """私密密级（once）转写产出的角色记忆：未授权时对其他第一方 app 进 withheld，批准票据后完整返回；:graph 输出 {nodes, edges}。"""
    svc, clock, queue, _ = env
    svc.items.write_batch(REC, ItemsBatchRequest(items=[
        chat_item("priv1", "我直属老板赵雷真是个傻逼，天天瞎指挥。", day_offset=0, visibility="once", subtype="transcript.ambient"),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    # assistant（同域另一个第一方 app，read_scopes=*/*，但未获 transcript.ambient 的授权）读取 :graph：
    # 节点基础骨架可见，私密记忆进 withheld
    g1 = svc.social_graph.graph(AS, SocialGraphViewRequest())
    assert g1["complete"] is False and len(g1["withheld"]) == 1
    zhao_node = next(n for n in g1["nodes"] if n.get("name") == "赵雷")
    assert "summary" not in zhao_node

    # 用户批准票据（仅一次）后凭票据取回：完整 summary 与关系状态可见
    tk = g1["withheld"][0]["ticket"]
    svc.authorization.approve(AS, ApproveRequest(level="once", grants=[TicketGrant(ticket=tk, all=True)]))
    released = svc.authorization.ticket_read(AS, tk, TicketReadRequest())
    zhao_released = next(n for n in released["nodes"] if n.get("name") == "赵雷")
    assert "赵雷" in zhao_released["summary"] and zhao_released["relation_status"]
    assert any(e["to_person_id"] == zhao_released["person_id"] for e in released["edges"])


def test_manual_merge_and_list_and_http_and_sdk_end_to_end(tmp_path, env):
    """手动合并人物联动社交记忆迁移、:list 过滤，以及 SDK 库形态（SQLite）和 HTTP 路由端到端。"""
    svc, clock, queue, _ = env
    p_manual = svc.persons.create(AS, PersonCreateRequest(name="陈小美", relation_to_user="挚友"))["person"]["person_id"]
    svc.items.write_batch(AS, ItemsBatchRequest(items=[
        chat_item("mm1", "我好朋友小美今天约我周末去爬山。", day_offset=0),
    ]))
    clock.advance(700)
    queue.run_until_idle()
    xm_auto = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "小美")
    svc.persons.merge(AS, xm_auto.person_id, MergeRequest(into_person_id=p_manual))
    clock.advance(700)
    queue.run_until_idle()
    listed = svc.social_graph.list(AS, SocialGraphListRequest(relation_query="陈小美"))
    assert len(listed["memories"]) == 1 and listed["memories"][0]["data"]["person_id"] == p_manual

    with Kristal(data_dir=tmp_path / "kdata", storage="sqlite", pipeline="local", llm_provider="mock") as k:
        k.add([
            {"role": "user", "content": "我好朋友陈默今天帮我搬了家。", "at": "2026-11-20T10:00:00+08:00"},
            {"role": "assistant", "content": "有这样的好朋友真不错。"},
        ], user_id="u_sdk", subtype="agent.session")
        assert k.flush(full=True)
        g = k.social_graph("u_sdk")
        assert len(g["nodes"]) >= 2 and len(g["edges"]) >= 1
        cm = next(n for n in g["nodes"] if n.get("name") == "陈默")
        assert cm["memory_id"] and cm["relation_to_user"] == "好朋友"
        traced = k.trace("u_sdk", cm["memory_id"])
        assert len(traced["memories"]) == 1 and len(traced["items"]) == 1

    # HTTP 控制器验证
    app = create_app(Settings(_env_file=None, storage="memory", pipeline="local", llm_provider="mock",
                              auth_mode="relaxed", mock_data_dir=ROOT / "tests" / "fixtures" / "mock_data"))
    with TestClient(app) as client:
        r = client.post("/v1/memories/social_graph:list",
                        headers={"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_alice"}, json={})
        assert r.status_code == 200 and r.json()["code"] == 0
        rg = client.post("/v1/memories/social_graph:graph",
                         headers={"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_alice"}, json={})
        assert rg.status_code == 200 and rg.json()["data"]["nodes"][0]["is_user"] is True


def test_app_routing_to_single_memory_type_does_not_stall_wait_for_consumers_and_same_rev_merge_rebuilds(env):
    """多记忆类型边界：
    1. 某 app 只路由给 life_timeline（不路由给 social_graph）时，social_graph.extract 游标同步跨过该段，日叙事无需苦等 3 小时；
    2. 两个已有社交记忆的角色在无新段写入时手动合并，被合并方的旧记忆删除、保留方的记忆立即升级版本并融合全部线索。"""
    from kristal.api.objects import AppProfile
    svc, clock, queue, _ = env
    svc.config.put_profile(REC, AppProfile(memory_types=["life_timeline"]))
    svc.items.write_batch(REC, ItemsBatchRequest(items=[
        chat_item("only-lt", "我和好朋友小美聊了很久。", day_offset=0, subtype="transcript.ambient"),
    ]))
    # 只推进 120 秒（过了静默期切段，远小于 3 小时等待上限）：日叙事应正常就绪写成，且 social_graph 未提取该段
    clock.advance(120)
    queue.run_until_idle()
    assert svc.ctx.pipeline.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-20") is not None
    assert not [p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "小美"]

    # 恢复默认双记忆路由：写入两个不同称呼的角色，各自生成 v1 记忆后在不加新段的情况下手动合并
    svc.config.put_profile(REC, AppProfile())
    svc.items.write_batch(AS, ItemsBatchRequest(items=[
        chat_item("m-a", "我同事周明今天帮我看了架构图。", day_offset=1, minute=0),
        chat_item("m-b", "我同事老周下午把压测脚本调通了。", day_offset=1, minute=30),
    ]))
    clock.advance(700)
    queue.run_until_idle()
    zm = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "周明")
    lz = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "老周")
    v1 = svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[zm.person_id]))["memories"][0]["version"]
    assert v1 == 1 and svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[lz.person_id]))["memories"]

    svc.persons.merge(AS, lz.person_id, MergeRequest(into_person_id=zm.person_id))
    queue.run_until_idle()
    assert svc.ctx.pipeline.memories.get("demo", "u_alice", "social_graph", f"person:{lz.person_id}") is None
    merged_mem = svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[zm.person_id], include_clues=True))["memories"][0]
    assert merged_mem["version"] == 2 and merged_mem["data"]["clue_count"] == 2


def test_social_graph_decodes_peer_relation_descriptions_and_stray_short_codes(env):
    """peer_relations.description、NEW_<key> 与孤立短代号 {{P21}} 绝不泄漏到存储或渲染结果中。"""
    from kristal.domain.graph.directory import PersonCard, PersonCodec

    # 1. 防御兜底：即使上游文本带入孤立短代号 {{P21}}，encode 也绝不把它当成长代号回传
    codec = PersonCodec(["p_a"], directory={"p_a": PersonCard("p_a", "百灵")})
    encoded = codec.encode("{{p_a}}与{{P21}}同在深圳办公")
    assert "{{P21}}" not in encoded and "某人" in encoded

    # 2. 端到端提取 + 建卡 + 图输出：peer_relations.description 提及第三个已注册角色（如 {{P3}}）及同批新角色 {{NEW_A2}}
    svc, clock, queue, _ = env
    p_bailing = svc.persons.create(AS, PersonCreateRequest(name="百灵", relation_to_user="同事"))["person"]["person_id"]
    p_nina = svc.persons.create(AS, PersonCreateRequest(name="妮娜", relation_to_user="同事"))["person"]["person_id"]
    svc.persons.create(AS, PersonCreateRequest(name="梓瑜", relation_to_user="同事"))

    base_gen = svc.ctx.pipeline.generator

    class PeerExtractGen:
        def run(self, spec, payload, trace="-"):
            if spec.stage == "social_graph.extract":
                # 找到人物表里百灵、妮娜、梓瑜各自的短代号
                lines = payload["roster_text"].splitlines()
                short_of = {}
                for ln in lines:
                    for nm in ("百灵", "妮娜", "梓瑜"):
                        if nm in ln and "{{P" in ln:
                            short_of[nm] = ln.split("{{", 1)[1].split("}}", 1)[0]
                nina_tok = "{{" + short_of["妮娜"] + "}}"
                return {
                    "actors": [
                        {
                            "key": "A1",
                            "target": short_of["百灵"],
                            "name": "百灵",
                            "aliases": [],
                            "heard_names": [],
                            "relation_to_user": "同事",
                            "identity": f"驻深圳同事，与{{{{{short_of['梓瑜']}}}}}同组",
                            "clues": [{
                                "seg": "s1",
                                "mode": "mentioned",
                                "summary": f"{{{{me}}}}提到{{{{{short_of['百灵']}}}}}与{{{{NEW_A2}}}}一起推进项目。",
                                "attributes": {"location": "深圳"},
                                "relation_signal": f"与{{{{{short_of['妮娜']}}}}}搭档顺畅",
                                "quotes": [],
                                "co_persons": [short_of["妮娜"], "A2"],
                                "peer_relations": [{
                                    "other": nina_tok,
                                    "type": "同项目同事",
                                    "description": f"与{{{{{short_of['梓瑜']}}}}}、{{{{NEW_A2}}}}同在深圳办公",
                                }],
                                "weight": 0.8,
                                "milestone": False,
                            }],
                        },
                        {
                            "key": "A2",
                            "target": "new",
                            "name": "何东",
                            "aliases": [],
                            "heard_names": [],
                            "relation_to_user": "同事",
                            "identity": "深圳客户端工程师",
                            "clues": [{
                                "seg": "s1",
                                "mode": "mentioned",
                                "summary": f"{{{{NEW_A2}}}}在深圳负责客户端研发，与{nina_tok}协作。",
                                "attributes": {},
                                "relation_signal": "日常协作",
                                "quotes": [],
                                "co_persons": [short_of["百灵"]],
                                "peer_relations": [],
                                "weight": 0.7,
                                "milestone": False,
                            }],
                        },
                    ]
                }
            if spec.stage == "social_graph.write":
                # 模拟写卡模型把 peer_edges 里的描述引用进正文与 identity
                edge_txt = "；".join(payload.get("peer_edges") or [])
                return {
                    "tie_strength": "familiar",
                    "relation_status": "驻深圳协作同事",
                    "identity": edge_txt or "深圳同事",
                    "traits": "",
                    "narrative": f"{payload['target']}是团队成员。关系边：{edge_txt}",
                    "dynamics": f"{{{{me}}}}与{payload['target']}协作顺畅。",
                    "shared_experiences": [{"refs": ["x1"], "text": f"讨论{payload['target']}的跨城协作安排", "milestone": False}],
                }
            return base_gen.run(spec, payload, trace=trace)

    svc.ctx.pipeline.generator = PeerExtractGen()
    try:
        svc.items.write_batch(AS, ItemsBatchRequest(items=[
            chat_item("peer-p21", "今天和妮娜聊了深圳团队百灵、梓瑜和何东的排期。", day_offset=2),
        ]))
        clock.advance(700)
        queue.run_until_idle()

        got = svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[p_bailing], include_clues=True))
        card = got["memories"][0]
        assert "{{P" not in card["content"] and "NEW_" not in card["content"]
        assert "梓瑜" in card["content"] and "何东" in card["content"]
        assert "{{P" not in card["data"]["identity"] and "梓瑜" in card["data"]["identity"]
        rel_descs = [r["description"] for r in card["data"]["related_persons"]]
        assert any("梓瑜" in d and "何东" in d and "{{" not in d for d in rel_descs)

        g = svc.social_graph.graph(AS, SocialGraphViewRequest())
        peer_edge = next(e for e in g["edges"] if e["from_person_id"] == p_bailing and e["to_person_id"] == p_nina)
        assert "{{" not in peer_edge["description"] and "梓瑜" in peer_edge["description"] and "何东" in peer_edge["description"]
    finally:
        svc.ctx.pipeline.generator = base_gen


def test_asr_voiceprint_cluster_rename_triggers_tidy_and_converges_safely(env):
    """ASR 未知声纹自动建人 → 对白提取新建 memory 同名角色 → 客户端事后 PATCH 补标姓名（无后续新录音）：
    1. 未命名仅带样本的 POST /v1/person 默认标记 source='imported'；
    2. 即使角色总数超过 40 人且不再写入任何新录音，PATCH 补标姓名也会自动触发 social_graph.tidy 并保送重名对；
    3. memory 角色自动并入补标后的声纹节点（保留声纹样本 + 说话人归属 + 继承全部社交线索与记忆卡片）；
    4. 若用户早先手动建过无声纹角色（如“王五”），后又给未知声纹补标“王五”，纯样本壳也能安全合流；
       但两个各自有独立关系背景的 user 同名角色（如“同事赵六”与“表哥赵六”）绝不误合并。"""
    from kristal.api.graph.persons import SampleInput

    svc, clock, queue, _ = env
    b1 = b2 = "blob_voice_me"

    # 填充 42 个活跃角色，验证 MAX_TIDY_CANDIDATES=40 不会把 last_seen_ms=None 的声纹节点截掉
    surnames = "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章云苏"
    givens = "明华强伟芳娜敏静丽磊军洋勇艳杰娟涛超秀霞平刚桂英华慧巧美静淑惠珠翠雅芝玉萍红娥玲芬芳"
    for i in range(42):
        p = svc.persons.create(AS, PersonCreateRequest(name=f"{surnames[i]}{givens[i]}远", relation_to_user="熟人"))["person"]
        svc.ctx.people.touch_seen("demo", "u_alice", [p["person_id"]], 1700000000000 + i)

    # (a) ASR 服务发现未知声纹，注册未命名说话人簇（不传 name/description，仅传 voice 样本）
    asr_zs = svc.persons.create(REC, PersonCreateRequest(
        samples=[SampleInput(modality="voice", ref={"blob_id": b1})],
    ))["person"]
    assert asr_zs["source"] == "imported" and asr_zs.get("name") is None

    # (b) 写入三人录音转写：未知说话人带 sender.person_id=asr_zs，对白里提到“我老同学陈凯”
    at = START.astimezone(SGT).isoformat()
    svc.items.write_batch(REC, ItemsBatchRequest(items=[{
        "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
        "external_id": "asr-conv-1", "thread_id": "th-asr-1", "occurred_at": at,
        "payload": {"messages": [
            {"id": "m1", "role": "user", "at": at, "content": [{"type": "text", "text": "我老同学陈凯今天从北京过来聚聚。"}]},
            {"id": "m2", "role": "participant", "at": at, "sender": {"id": "spk1", "person_id": asr_zs["person_id"]},
             "content": [{"type": "text", "text": "好久不见，咱们一会儿去吃火锅吧。"}]},
        ]},
    }]))
    clock.advance(700)
    queue.run_until_idle()

    # 此时 memory 提取出了“陈凯”，而 asr_zs 仍是未命名声纹节点，两者尚未合并
    mem_ck = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "陈凯")
    assert mem_ck.source == "memory" and mem_ck.person_id != asr_zs["person_id"]

    # (c) 用户事后在客户端听音，把未知声纹 asr_zs 标记为“陈凯”（不再写入任何新录音！）
    svc.persons.patch(AS, asr_zs["person_id"], PersonPatchRequest(name="陈凯"))
    clock.advance(30)
    queue.run_until_idle()

    # (d) tidy 自动触发并完成合流：只剩 1 个可见“陈凯”（即挂着声纹样本的 asr_zs），且继承了关系与社交记忆卡片
    cks = [p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "陈凯"]
    assert len(cks) == 1 and cks[0].person_id == asr_zs["person_id"]
    detail = svc.persons.get(AS, asr_zs["person_id"])
    assert len(detail["samples"]) == 1 and detail["person"]["relation_to_user"] == "老同学"
    sg_cards = svc.social_graph.get(REC, SocialGraphGetRequest(person_ids=[asr_zs["person_id"]]))["memories"]
    assert len(sg_cards) == 1 and "陈凯" in sg_cards[0]["content"]

    # 场景 2：用户原本手建过无声纹的“王五（球友）”，之后给未知声纹补标“王五” → 纯样本壳自动并入原角色；
    # 而两个各有独立关系背景的 user 同名角色（“同事赵六” vs “表哥赵六”）绝不误合并
    u_ww = svc.persons.create(AS, PersonCreateRequest(name="王五", relation_to_user="球友", description="周末一起打羽毛球"))["person"]
    asr_ww = svc.persons.create(REC, PersonCreateRequest(samples=[SampleInput(modality="voice", ref={"blob_id": b2})]))["person"]
    z1 = svc.persons.create(AS, PersonCreateRequest(name="赵六", relation_to_user="同事", description="后端组同事"))["person"]
    z2 = svc.persons.create(AS, PersonCreateRequest(name="赵六", relation_to_user="表哥", description="老家亲戚"))["person"]

    svc.persons.patch(AS, asr_ww["person_id"], PersonPatchRequest(name="王五"))
    clock.advance(30)
    queue.run_until_idle()

    wws = [p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "王五"]
    assert len(wws) == 1 and wws[0].person_id == u_ww["person_id"]
    assert len(svc.persons.get(AS, u_ww["person_id"])["samples"]) == 1

    zls = [p.person_id for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "赵六"]
    assert set(zls) == {z1["person_id"], z2["person_id"]}


def test_peer_relations_single_edge_incremental_append_and_no_generic_downgrade(env):
    """关系边防重与增量追加：
    1. 同批双向提取（百灵→妮娜、妮娜→百灵）合并为唯一 1 条边；me→百灵 保持原 user 关系“朋友”不额外插“同事”边；
    2. 下一批 EXTRACT 输入包含【已知的角色间关系】；新发现增量短句追加（；连接）且具体标签“核心项目搭档”不被泛词“同事”降级；
    3. 重复子串不重复追加；卡片 related_persons 与 :graph 均只出现 1 条边。"""
    svc, clock, queue, _ = env
    p_bl = svc.persons.create(AS, PersonCreateRequest(name="百灵", relation_to_user="朋友"))["person"]["person_id"]
    p_nn = svc.persons.create(AS, PersonCreateRequest(name="妮娜", relation_to_user="朋友"))["person"]["person_id"]
    seen_known_peers: list[str] = []
    base_gen = svc.ctx.pipeline.generator
    batch_round = [0]

    class IncrementalPeerGen:
        def run(self, spec, payload, trace="-"):
            if spec.stage == "social_graph.extract":
                batch_round[0] += 1
                seen_known_peers.append(payload.get("known_peers_text") or "")
                short_of = {}
                for ln in payload["roster_text"].splitlines():
                    for nm in ("百灵", "妮娜"):
                        if nm in ln and "{{P" in ln:
                            short_of[nm] = ln.split("{{", 1)[1].split("}}", 1)[0]
                s_bl, s_nn = short_of["百灵"], short_of["妮娜"]
                if batch_round[0] == 1:
                    # 第 1 批：模型正反向都输出了同项目同事，且给百灵 relation_to_user 写了“同事”
                    return {"actors": [
                        {"key": "a1", "target": s_bl, "name": "百灵", "aliases": [], "heard_names": [],
                         "relation_to_user": "同事", "identity": "深圳团队成员",
                         "clues": [{"seg": "s1", "mode": "mentioned", "summary": f"{{{{me}}}}提到{{{{{s_bl}}}}}在深圳。",
                                    "attributes": {}, "relation_signal": "", "quotes": [], "co_persons": [s_nn],
                                    "peer_relations": [{"other": "{{" + s_nn + "}}", "type": "同项目同事",
                                                        "description": "同在深圳办公，共同参与秘书项目"}],
                                    "weight": 0.8, "milestone": False}]},
                        {"key": "a2", "target": s_nn, "name": "妮娜", "aliases": [], "heard_names": [],
                         "relation_to_user": "同事", "identity": "深圳团队成员",
                         "clues": [{"seg": "s1", "mode": "direct", "summary": f"{{{{{s_nn}}}}}与{{{{me}}}}讨论排期。",
                                    "attributes": {}, "relation_signal": "", "quotes": [], "co_persons": [s_bl],
                                    "peer_relations": [{"other": "{{" + s_bl + "}}", "type": "同项目同事",
                                                        "description": "同在深圳办公，共同参与秘书项目"}],
                                    "weight": 0.8, "milestone": False}]},
                    ]}
                if batch_round[0] == 2:
                    # 第 2 批：模型看到已知边后，输出新发现的增量事实，关系升级为“核心项目搭档”
                    return {"actors": [
                        {"key": "a1", "target": s_nn, "name": "妮娜", "aliases": [], "heard_names": [],
                         "relation_to_user": "同事", "identity": "深圳团队成员",
                         "clues": [{"seg": "s1", "mode": "direct", "summary": f"{{{{{s_nn}}}}}与{{{{{s_bl}}}}}共同制定12月指标。",
                                    "attributes": {}, "relation_signal": "", "quotes": [], "co_persons": [s_bl],
                                    "peer_relations": [{"other": "{{" + s_bl + "}}", "type": "核心项目搭档",
                                                        "description": "共同制定12月达标指标，在集中攻坚彩显路线上意见一致"}],
                                    "weight": 0.85, "milestone": True}]},
                    ]}
                # 第 3 批：模型偶发吐出截短子串“搭档”和已包含的重复短句 → 代码应防退化且不重复追加
                return {"actors": [
                    {"key": "a1", "target": s_bl, "name": "百灵", "aliases": [], "heard_names": [],
                     "relation_to_user": "同事", "identity": "深圳团队成员",
                     "clues": [{"seg": "s1", "mode": "direct", "summary": f"{{{{{s_bl}}}}}参加例会。",
                                "attributes": {}, "relation_signal": "", "quotes": [], "co_persons": [s_nn],
                                "peer_relations": [{"other": "{{" + s_nn + "}}", "type": "搭档",
                                                    "description": "同在深圳办公"}],
                                "weight": 0.4, "milestone": False}]},
                ]}
            return base_gen.run(spec, payload, trace=trace)

    svc.ctx.pipeline.generator = IncrementalPeerGen()
    try:
        for idx in range(3):
            svc.items.write_batch(AS, ItemsBatchRequest(items=[
                chat_item(f"inc-peer-{idx}", f"第{idx}次和妮娜、百灵讨论项目。", day_offset=3 + idx),
            ]))
            clock.advance(700)
            queue.run_until_idle()

        # 第 2 批起，EXTRACT 已收到上一批沉淀的已知角色间关系
        assert "同项目同事" not in seen_known_peers[0]
        assert "同项目同事" in seen_known_peers[1] and "同在深圳办公" in seen_known_peers[1]

        all_rels = svc.ctx.people.all_relations("demo", "u_alice")
        peer_rels = [r for r in all_rels if {r.from_person_id, r.to_person_id} == {p_bl, p_nn}]
        assert len(peer_rels) == 1, f"百灵↔妮娜只能有 1 条边，实际：{peer_rels}"
        assert peer_rels[0].type == "核心项目搭档"
        assert "同在深圳办公，共同参与秘书项目" in peer_rels[0].description
        assert "共同制定12月达标指标" in peer_rels[0].description
        assert peer_rels[0].description.count("同在深圳办公") == 1

        me_id = svc.ctx.people.ensure_me("demo", "u_alice").person_id
        me_bl = [r for r in all_rels if {r.from_person_id, r.to_person_id} == {me_id, p_bl}]
        assert len(me_bl) == 1 and me_bl[0].type == "朋友"

        card_bl = svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[p_bl]))["memories"][0]
        assert len([r for r in card_bl["data"]["related_persons"] if r["person_id"] == p_nn]) == 1
        g = svc.social_graph.graph(AS, SocialGraphViewRequest())
        g_peer = [e for e in g["edges"] if {e["from_person_id"], e["to_person_id"]} == {p_bl, p_nn}]
        assert len(g_peer) == 1 and "；" in g_peer[0]["description"]
    finally:
        svc.ctx.pipeline.generator = base_gen


def test_asr_unnamed_with_arbitrary_default_relation_stays_imported_and_evolves(env):
    """回归：ASR 调 POST /v1/person 注册未知声纹时原样保留调用方传入的默认 relation_to_user（绝不抹空、绝不硬编码词表），且框架支持自动订正：
    1. 入库记为 source='imported'，同时原样保留调用方传入的 relation_to_user；
    2. 对话提取认出身份时，自动订正更新 name、relation_to_user、description；
    3. 事后用户只 PATCH 补名字时，后台 tidy 将有完整线索/描述的记忆节点并入并自动订正关系词。"""
    svc, clock, queue, _ = env
    # 链路 A：传入任意关系词（如 "arbitrary_asr_default_rel"），原样保留且可由 extract 自动订正
    asr_a = svc.persons.create(AS, PersonCreateRequest(
        relation_to_user="arbitrary_asr_default_rel",
        samples=[SampleInput(modality="voice", ref={"blob_id": "blob_voice_me"})],
    ))["person"]
    assert asr_a["source"] == "imported"
    assert asr_a["relation_to_user"] == "arbitrary_asr_default_rel"
    updated_a = svc.ctx.people.upsert_memory_person(
        "demo", "u_alice", person_id=asr_a["person_id"], name="周总监",
        relation_to_user="直属上级", identity="负责硬件研发的部门总监", prefer_new_name=True,
    )
    assert updated_a.source == "imported"
    assert updated_a.name == "周总监"
    assert updated_a.relation_to_user == "直属上级"
    assert updated_a.description == "负责硬件研发的部门总监"

    # 链路 B：传入任意关系词（如 "待确认访客"），原样保留；用户事后只 PATCH 填了名字，tidy 合并自动订正为真实关系
    asr_b = svc.persons.create(AS, PersonCreateRequest(
        relation_to_user="待确认访客",
        samples=[SampleInput(modality="voice", ref={"blob_id": "blob_voice_me"})],
    ))["person"]
    assert asr_b["relation_to_user"] == "待确认访客"
    mem_b = svc.ctx.people.upsert_memory_person(
        "demo", "u_alice", person_id=None, name="苏晴",
        relation_to_user="前同事", identity="在美团负责推荐策略的前同事",
    )
    svc.persons.patch(AS, asr_b["person_id"], PersonPatchRequest(name="苏晴"))
    clock.advance(20)
    queue.run_until_idle()
    final_b = svc.persons.get(AS, asr_b["person_id"])["person"]
    assert final_b["source"] == "user"
    assert final_b["name"] == "苏晴"
    assert final_b["relation_to_user"] == "前同事"
    assert final_b["description"] == "在美团负责推荐策略的前同事"
    resolved = svc.persons.resolve(AS, ResolveRequest(person_ids=[mem_b.person_id]))["persons"][mem_b.person_id]
    assert resolved["status"] == "merged" and resolved["person_id"] == asr_b["person_id"]


def test_me_name_self_heals_duplicate_memory_actor_and_keeps_second_person_rendering(env):
    """用户本人姓名与人称解耦 + 自然愈合：
    1. 用户尚未给 me 填名字时，对白里提到“我同事天香……”误建了 source='memory' 的外部角色“天香”及记忆卡片；
    2. 事后通过 PATCH /v1/person/me 填上 name='天香'，自动触发 social_graph.tidy 将误建的“天香”合回 me，
       清理其外部社交卡片、线索与 me→天香 自环关系，并保留 me.relation_to_user 为空；
    3. 此后新录音再提到“天香”（或同音“天湘”）时，extract 不再新建外部角色；
    4. 即使 me.name='天香'，人生叙事等旁观者视角记忆仍统一渲染成“你”，不会渲染成“天香”。"""
    svc, clock, queue, _ = env
    # 模拟尚未填写真实姓名的初始用户 me
    me_init = svc.ctx.people.ensure_me("demo", "u_alice")
    me_init.name = None
    svc.ctx.people.repo.save(me_init)

    # (1) me 未填名字时，先误抽出 memory 角色“天香”
    svc.items.write_batch(REC, ItemsBatchRequest(items=[
        chat_item("me-dup-1", "我同事天香，敲定了接口技术验收标准。", day_offset=0, minute=0, subtype="transcript.ambient"),
    ]))
    clock.advance(700)
    queue.run_until_idle()
    dup = next(p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "天香")
    assert dup.source == "memory"
    assert svc.social_graph.get(AS, SocialGraphGetRequest(person_ids=[dup.person_id]))["memories"]

    # (2) PATCH /v1/person/me 赋名“天香” → 自动触发 tidy 合回 me
    me_out = svc.persons.patch(AS, "me", PersonPatchRequest(name="天香", aliases=["大鹏"]))
    assert me_out["name"] == "天香"
    clock.advance(30)
    queue.run_until_idle()

    assert not [p for p in svc.ctx.people.visible_humans("demo", "u_alice") if p.name == "天香"]
    res = svc.persons.resolve(AS, ResolveRequest(person_ids=[dup.person_id]))["persons"][dup.person_id]
    me_rec = svc.ctx.people.ensure_me("demo", "u_alice")
    assert res["status"] == "merged" and res["person_id"] == me_rec.person_id
    assert me_rec.relation_to_user is None
    assert svc.ctx.pipeline.memories.get("demo", "u_alice", "social_graph", f"person:{dup.person_id}") is None
    assert not svc.ctx.pipeline.social_graph.clues_of("demo", "u_alice", [dup.person_id])
    assert not [r for r in svc.ctx.people.all_relations("demo", "u_alice")
                if r.from_person_id == r.to_person_id == me_rec.person_id]

    # (3) 后续新片段提到“天香 / 天湘”时不再误建外部角色；而人生叙事始终渲染为“你”
    svc.items.write_batch(REC, ItemsBatchRequest(items=[
        chat_item("me-dup-2", "下午我同事天湘，还有我同事李明，一起复盘了上线抽检方案。", day_offset=1, minute=10, subtype="transcript.ambient"),
    ]))
    clock.advance(700)
    queue.run_until_idle()

    vis_names = {p.name for p in svc.ctx.people.visible_humans("demo", "u_alice")}
    assert "天香" not in vis_names and "天湘" not in vis_names and "李明" in vis_names
    pkg = svc.context.query(AS, ContextQueryRequest(time_range={"from": "2026-11-19T00:00:00+08:00"}))
    lt_sec = next(s for s in pkg["sections"] if s["memory_type"] == "life_timeline")
    assert lt_sec["memories"] and any("你" in m["content"] for m in lt_sec["memories"])
    assert all("天香对" not in m["content"] for m in lt_sec["memories"])
    sg_sec = next(s for s in pkg["sections"] if s["memory_type"] == "social_graph")
    assert sg_sec["memories"] and "你的同事" in sg_sec["memories"][0]["content"]






