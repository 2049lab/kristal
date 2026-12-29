"""认知透镜（Cognitive Lens，decisions/0002）全链路与高并发回归测试。

覆盖：
1. 切面声明与元数据发现（GET /v1/memories/types、部署配置覆盖、零侵入挂载第 3 种自定义记忆切面）；
2. JEV 客户端双标准协议（官方原生 TypeSafe /systemone + OpenAI 兼容仅 user 消息）、重试（502/超时/残缺响应）与 429 限速传递；
3. 按需三档路由（none / index / full）、index 原文剥离、同素材线连续 index 折叠、多条 Observation 分组不交织、跳段同线前情补齐与密级隔离；
4. JEV 持续故障时任务级重试 -> 第 3 次自动降级为 index (degraded=1) 保活；原文删除时 REMOVE 无视 none 彻底撤回；注销彻底清理；
5. 外部记忆框架（ExternalMemoryModel）默认接入原子事实切面：none 拦截、index 消费 points、full 消费轮次及删除回撤；
6. 多线程 worker 池下多用户 × 多素材类型 × 并发写入/flush/删除/读取的并发安全与游标一致性。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Sequence

import httpx
import pytest
from pydantic import BaseModel

from kristal.api.access.tokens import Caller
from kristal.api.capture.items import ItemsBatchRequest
from kristal.api.graph.persons import PersonCreateRequest
from kristal.api.memory.context import ContextQueryRequest
from kristal.api.memory.flush import MemoryFlushRequest
from kristal.api.platform.admin import UserDeleteRequest
from kristal.application.container import build_services, sql_context, sql_repos, memory_pipeline, assemble
from kristal.domain.memory.base import MemoryModel, MemoryQuery, MemoryReader, RecallQuery, RecallRoute, RecallScope
from kristal.domain.memory.external import ExternalChange, ExternalHit, ExternalMemoryModel, Ledger
from kristal.domain.memory.lens import ASSESS_CONSUMER, AttentionLevel, FacetFocus, FacetSpec
from kristal.domain.memory.model import BuildInput, Candidate, InputSegment, MemoryDraft, UserKey
from kristal.domain.observation.model import SegmentChange
from kristal.domain.ports import GenerationError, QuestionSpec, RateLimited
from kristal.infrastructure.clients.sqlite import SQLite
from kristal.infrastructure.llm.jev import MockDecisionModel, build_decision_model
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.storage.catalog import bootstrap_catalog
from kristal.infrastructure.storage.schema import ensure_schema
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

BEIJING = timezone(timedelta(hours=8))
BASE_TIME = datetime(2026, 12, 20, 14, 0, tzinfo=BEIJING)
CALLER = Caller(app_id="assistant", account_domain="demo", user_id="u_lens", scopes=None, auth="aksk")


def _ts(minutes: float) -> str:
    return (BASE_TIME + timedelta(minutes=minutes)).isoformat()


def _conv_item(subtype: str, ext_id: str, msgs: list[dict[str, Any]], *, thread: str | None = None,
               title: str | None = None, ctx_info: dict[str, Any] | None = None, visibility: str = "app",
               origin: str = "claude_code") -> dict[str, Any]:
    payload: dict[str, Any] = {"messages": msgs}
    if title:
        payload["title"] = title
    if ctx_info:
        payload["context_info"] = ctx_info
    return {
        "schema_version": "1.0",
        "kind": "conversation",
        "kind_version": "1",
        "subtype": subtype,
        "external_id": ext_id,
        "thread_id": thread or ext_id,
        "occurred_at": msgs[0]["at"],
        "visibility": visibility,
        "source": {"origin": origin},
        "payload": payload,
    }


def _doc_item(subtype: str, ext_id: str, title: str, text: str, *, minutes: float = 0,
              author: str | None = None, visibility: str = "app") -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": title,
        "content": [{"type": "text", "format": "markdown", "text": text}],
    }
    if author:
        payload["author"] = author
    return {
        "schema_version": "1.0",
        "kind": "document",
        "kind_version": "1",
        "subtype": subtype,
        "external_id": ext_id,
        "occurred_at": _ts(minutes),
        "visibility": visibility,
        "source": {"origin": "obsidian" if subtype == "note" else "web_clip"},
        "payload": payload,
    }


def _settle(clock: ManualClock, queue: LocalTaskQueue, rounds: int = 8, step_seconds: float = 1800) -> None:
    queue.run_until_idle()
    for _ in range(rounds):
        clock.advance(step_seconds)
        queue.run_until_idle()


# ==============================================================================
# 1. JEV 客户端双协议（TypeSafe 原生 /systemone + OpenAI 仅 user 消息）与退避重试
# ==============================================================================

def test_jev_typesafe_native_and_openai_user_only_with_retries(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)

    # A. TypeSafe 官方原生 /v1/systemone 协议 + 502 / 残缺响应自动重试恢复
    ts_calls: list[dict[str, Any]] = []
    attempt = {"n": 0}

    def ts_handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://api.typesafe.ai/v1/systemone"
        assert req.headers["Authorization"] == "Bearer ts-key-123"
        body = json.loads(req.content)
        ts_calls.append(body)
        attempt["n"] += 1
        if attempt["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        if attempt["n"] == 2:
            # 模拟残缺响应（缺少 q_flag），客户端必须识别并继续重试
            return httpx.Response(200, json={"model": "jev-latest", "answers": {}})
        return httpx.Response(200, json={
            "model": "jev-latest",
            "answers": {
                "q_level": {
                    "type": "choice",
                    "choice": "index",
                    "confidence": 0.94,
                    "probabilities": {"full": 0.04, "index": 0.94, "none": 0.02},
                },
                "q_flag": {"type": "noul", "noul": 0.88},
            },
            "usage": {"input_tokens": 120, "output_tokens": 18},
        })

    ts_model = build_decision_model(
        {
            "jev": {
                "provider": "typesafe",
                "base_url": "https://api.typesafe.ai/v1",
                "api_key_env": "TS_KEY",
                "model": "jev-latest",
                "max_retries": 2,
            }
        },
        {"TS_KEY": "ts-key-123"}.get,
        client=httpx.Client(transport=httpx.MockTransport(ts_handler)),
    )
    qs = {
        "q_level": QuestionSpec("choice", "Pick level", {"full": "A", "index": "B", "none": "C"}),
        "q_flag": QuestionSpec("noul", "Has goal", {"true": "yes", "false": "no"}),
    }
    ans = ts_model.ask("Segment summary", qs, system="Global context")
    assert attempt["n"] == 3
    assert ans["q_level"]["choice"] == "index"
    assert ans["q_flag"]["noul"] == 0.88
    assert ts_calls[0]["state"] == "Global context\n\nSegment summary"

    # B. OpenAI 兼容协议：传入 system 时严禁发 role="system"，必须合并进唯一一条 user 消息；429 转抛 RateLimited
    oa_bodies: list[dict[str, Any]] = []

    def oa_handler(req: httpx.Request) -> httpx.Response:
        oa_bodies.append(json.loads(req.content))
        if len(oa_bodies) == 1:
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                    "q_flag": {"type": "noul", "noul": 0.42},
                })}}],
            })
        return httpx.Response(429, text="rate limited")

    oa_model = build_decision_model(
        {"jev": {"provider": "openai", "base_url": "https://gw.example.com/v1", "api_key_env": "K", "model": "jev", "max_retries": 0}},
        {"K": "sec"}.get,
        client=httpx.Client(transport=httpx.MockTransport(oa_handler)),
    )
    res = oa_model.ask("Body text", {"q_flag": QuestionSpec("noul", "Check")}, system="Prefix")
    assert res["q_flag"]["noul"] == 0.42
    assert oa_bodies[0]["messages"] == [{"role": "user", "content": "Prefix\n\nBody text"}]
    with pytest.raises(RateLimited):
        oa_model.ask("Body text", {"q_flag": QuestionSpec("noul", "Check")})


# ==============================================================================
# 2. 切面声明发现、自定义第 3 切面零侵入挂载、多素材线分组与连续 index 折叠、密级前情隔离
# ==============================================================================

class _EmptyParams(BaseModel):
    pass


class _WorkDigestRoute(RecallRoute):
    name = "all"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        recs = store.by_time(q.key, q.memory_type, scope.label_ids, q.time_lo, q.time_hi, ["day"], q.limit, scope.exclude)
        return [Candidate(r.memory_id, i + 1, 1.0) for i, r in enumerate(recs)]


class _CustomWorkMemory(MemoryModel):
    """测试零侵入扩展第 3 种记忆切面：只关注技术与架构细节，完全不改公共编排。"""

    memory_type = "work_digest"
    params_model = _EmptyParams
    debounce_seconds = 10
    facet = FacetSpec(
        title="工程技术日志",
        what="用户的工程研发、架构设计方案与代码演进记录",
        purpose="沉淀技术决策、性能指标与工程规范",
        focus=(FacetFocus("tech", "架构设计与性能指标", "这段切片包含架构设计方案、压测指标或代码工程规矩"),),
        ignore=("纯私人餐饮聚会、探亲看病等生活琐事",),
        criteria_full="包含关键技术方案设计、代码排查细节或架构指标，需要保留完整技术原文",
        criteria_index="简要提及项目进度但无具体技术方案细节",
        criteria_none="纯个人生活与情感闲聊，无任何工程技术信息",
    )

    def routes(self) -> list[RecallRoute]:
        return [_WorkDigestRoute()]

    def affected_units(self, changes: Sequence[SegmentChange]) -> set[str]:
        from kristal.domain import timeutil
        return {f"work:{timeutil.local_day(c.start_at, c.utc_offset).isoformat()}" for c in changes}

    def gather(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        day_str = unit.split(":", 1)[1]
        from datetime import date as _date
        proj = reader.projected_on_day(key, self, _date.fromisoformat(day_str))
        groups = reader.group_observations(key, proj)
        ordered = [ps for g in groups for ps in g.segments]
        primary = [
            InputSegment.of(f"w{i}", ps.segment, reader.material(ps.segment), ps.segment.text,
                            attention=str(ps.level), directive=ps.directive)
            for i, ps in enumerate(ordered, 1)
        ]
        return BuildInput(key, unit, primary=tuple(primary))

    def generate(self, inp: BuildInput, gen: Any, trace: str = "-") -> list[MemoryDraft]:
        if inp.empty:
            return []
        lines = [f"[{s.attention}] {s.title} | text_len={len(s.text)}" for s in inp.primary]
        return [MemoryDraft("\n".join(lines), {"count": len(inp.primary)}, min(s.start_at for s in inp.primary),
                            max(s.end_at for s in inp.primary), tuple((s.segment_id, 1.0) for s in inp.primary), level="day")]

    def order(self, records):
        return list(records)

    def present(self, record, render):
        return {"content": render(record.content_template), **dict(record.data or {})}


def test_multi_facet_attention_routing_observation_grouping_folding_and_privacy():
    clock = ManualClock(BASE_TIME)
    queue = LocalTaskQueue(clock)
    captured_payloads: list[tuple[str, dict[str, Any]]] = []

    class SpyGenerator(MockGenerator):
        def run(self, spec, payload, *, trace="-"):
            captured_payloads.append((spec.stage, payload))
            return super().run(spec, payload, trace=trace)

    # 自定义精准 JEV 决策器，验证同一份 Segment 在 3 种切面（life_timeline / social_graph / work_digest）上各取所需
    def custom_jev(state: str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        is_ext_doc = "素材类型：document/doc" in state
        is_agent = "素材类型：conversation/agent.session" in state
        has_colleague = ("林工" in state) or ("小苏" in state)

        levels = {
            "life_timeline": "none" if is_ext_doc else ("index" if is_agent else "full"),
            "social_graph": "none" if (is_ext_doc or (is_agent and not has_colleague)) else "full",
            "work_digest": "full" if (is_ext_doc or is_agent) else "none",
        }
        out: dict[str, Any] = {}
        for qk, q in questions.items():
            if q["type"] == "choice":
                mt = qk[: -len("__level")]
                lv = levels.get(mt, "index")
                opts = list(q["criteria"])
                out[qk] = {"type": "choice", "choice": lv, "confidence": 0.95,
                           "probabilities": {k: (1.0 if k == lv else 0.0) for k in opts}}
            else:
                mt = qk.split("__f__", 1)[0]
                out[qk] = {"type": "noul", "noul": 0.05 if levels.get(mt) == "none" else 0.9}
        return out

    gen = SpyGenerator()
    svc = build_services(
        mock_data_dir=None,
        public_base_url="http://test",
        pipeline=True,
        clock=clock,
        queue=queue,
        generator=gen,
        debounce_seconds=10,
        assign_delay=5,
        social_delay=5,
        extra_models=[_CustomWorkMemory()],
        memory_types={"life_timeline": {"title": "个人自传与事件"}},
    )
    from kristal.infrastructure.mock.seed import load_seed
    from pathlib import Path
    load_seed(svc.ctx, Path(__file__).parent / "fixtures" / "mock_data")
    # mock_data 里 assistant 的 AppProfile 显式锁死了 ["life_timeline", "social_graph"]；放开为全部启用切面以验证第 3 切面 work_digest
    prof_data = dict(svc.ctx.profiles.get("assistant"))
    prof_data.pop("memory_types", None)
    svc.ctx.profiles.put("assistant", prof_data)
    svc.ctx.routing.invalidate("assistant")
    svc.ctx.decision = MockDecisionModel(decider=custom_jev)

    # 1. GET /v1/memories/types 返回全部 3 个切面的声明与覆盖后的 title
    mt_meta = {x["memory_type"]: x for x in svc.config.memory_types()["memory_types"]}
    assert set(mt_meta) == {"life_timeline", "social_graph", "work_digest"}
    assert mt_meta["life_timeline"]["facet"]["title"] == "个人自传与事件"
    assert [f["key"] for f in mt_meta["life_timeline"]["facet"]["focus"]] == ["pursuit", "milestone", "scene", "inner"]
    assert [f["key"] for f in mt_meta["social_graph"]["facet"]["focus"]] == ["identity", "interaction", "traits", "rapport"]

    p_lin = svc.persons.create(CALLER, PersonCreateRequest(name="林工", relation_to_user="同事", description="负责眼镜端"))["person"]["person_id"]

    # 2. 并发交错写入 4 条不同素材线（验证按 Observation 分组而非按分钟错落交织！）：
    # - 线 A (transcript.ambient, 14:00 & 14:25 两段，跨过了中间插入的线 B)
    # - 线 B (agent.session, 14:05..14:20，共 64 条消息切成 seq=0, seq=1 两段连续 index，且 seq=0 密级 private、seq=1 密级 app 测试前情密级隔离)
    # - 线 C (document/doc, 14:12 外部技术白皮书 -> life_timeline & social_graph 全为 none，work_digest 为 full)
    # - 线 D (document/note, 14:30 个人搬家笔记 -> life_timeline & social_graph 为 full，work_digest 为 none)
    amb_msgs_1 = [
        {"id": "am1", "role": "user", "at": _ts(0), "content": [{"type": "text", "text": "今天终于把旧房钥匙退掉了。"}]},
        {"id": "am2", "role": "participant", "at": _ts(0.5), "sender": {"id": "spk_friend"}, "content": [{"type": "text", "text": "住五年确实舍不得，晚上去庆祝下。"}]},
    ]
    amb_msgs_2 = [
        {"id": "am3", "role": "user", "at": _ts(25), "content": [{"type": "text", "text": "下周三前还得寄出猫咪检疫材料。"}]},
    ]
    agent_msgs = []
    for i in range(30):
        # seq=0 消息标为 once（比 seq=1 的 app 更严！验证 social_graph 消费 seq=1 时绝不泄露 once 的 seq=0 前情）
        agent_msgs.append({"id": f"ag_u_{i}", "role": "user", "at": _ts(5 + i * 0.2), "visibility": "once",
                           "content": [{"type": "text", "text": f"排查第 {i} 组 PDF 图片过滤阈值 SECRET_PRIVATE_CODE_{i}"}]})
        agent_msgs.append({"id": f"ag_a_{i}", "role": "assistant", "at": _ts(5.1 + i * 0.2), "visibility": "once",
                           "content": [{"type": "text", "text": f"已通过第 {i} 组断言"}]})
    # seq=1（第 61..64 条，visibility="app"）提到同事林工
    agent_msgs.extend([
        {"id": "ag_u_30", "role": "user", "at": _ts(18), "visibility": "app",
         "content": [{"type": "text", "text": "代码全部跑通了，明天上午十点跟林工联调接口"}],
         "sender": {"id": "me"}},
        {"id": "ag_a_30", "role": "assistant", "at": _ts(18.2), "visibility": "app",
         "content": [{"type": "text", "text": "好的，已记下与林工联调。"}]},
    ])
    # 同时给林工挂一条显式对话确保名字解析，或让文本直接提到林工
    ext_doc = _doc_item("doc", "doc-raft", "Raft 多副本选主协议规范", "纯外部技术白皮书 HEARTBEAT_TIMEOUT=150ms", minutes=12, author="架构委员会")
    personal_note = _doc_item("note", "note-mom", "回家待办", "妈妈说膝盖又疼了，元旦回家带妈妈去医院复查膝盖。", minutes=30)

    svc.items.write_batch(CALLER, ItemsBatchRequest(items=[
        _conv_item("transcript.ambient", "amb-part1", amb_msgs_1, thread="th-ambient", origin="wearable"),
        _conv_item("agent.session", "ag-sess", agent_msgs, thread="th-claude", title="解包器开发",
                   ctx_info={"cwd": "/repo/kristal", "git_branch": "feat/lens"}),
        ext_doc,
        _conv_item("transcript.ambient", "amb-part2", amb_msgs_2, thread="th-ambient", origin="wearable"),
        personal_note,
    ]))
    _settle(clock, queue, rounds=6, step_seconds=600)

    rt = svc.ctx.pipeline
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) == rt.segments.latest_revision("demo", "u_lens")

    # 3. 核验中间产物：日叙事 life_timeline.write 收到的 payload
    write_payloads = [p for stg, p in captured_payloads if stg == "life_timeline.write" and "segments" in p]
    assert write_payloads, "应已生成日叙事"
    day_pl = write_payloads[-1]

    # (a) 外部白皮书 doc-raft 被判为 none，彻底不进入日叙事输入与配料表
    all_titles = [s["title"] for s in day_pl["segments"]]
    assert not any("Raft" in t for t in all_titles)

    # (b) 多条 Observation 按素材线分组依次排列（L1 完整两段紧挨着，不把 L2 插在 L1 两段中间！）
    line_seq = [s["line"] for s in day_pl["segments"]]
    seen_lines: list[str] = []
    for ln in line_seq:
        if not seen_lines or seen_lines[-1] != ln:
            assert ln not in seen_lines, f"同一条素材线的段必须连续分组，实际出现了错落交织：{line_seq}"
            seen_lines.append(ln)

    # (c) agent.session 的两段都是 index：text 全部被清空为 ""，且渲染产物折叠为「连续事项概览」
    ag_segs_in_day = [s for s in day_pl["segments"] if s["attention"] == "index"]
    assert len(ag_segs_in_day) == 2
    assert all(s["text"] == "" for s in ag_segs_in_day)
    from kristal.domain.memory.types.life_timeline.prompts import _material_day
    rendered_day_prompt = _material_day({**day_pl, "persons": "—"})
    assert "连续事项概览" in rendered_day_prompt
    assert "SECRET_PRIVATE_CODE_" not in rendered_day_prompt

    # (d) social_graph.extract：跳过了 private 的 seq=0 (none)，只消费了 app 的 seq=1 (full)，且严守密级未把 private 的 seq=0 拼入前情！
    sg_payloads = [p for stg, p in captured_payloads if stg == "social_graph.extract"]
    assert sg_payloads
    for sp in sg_payloads:
        for seg_item in sp["segments"]:
            assert "SECRET_PRIVATE_CODE_" not in (seg_item.get("thread_context") or "")

    # (e) 第 3 种切面 work_digest：只收了 agent.session + document/doc（full 保留完整原文），剔除了生活闲聊与个人笔记！
    work_mem = rt.memories.get("demo", "u_lens", "work_digest", "work:2026-12-20")
    assert work_mem is not None
    assert work_mem.data["count"] == 3  # 2 段 agent.session + 1 段外部 Raft 文档
    assert "text_len=0" not in work_mem.content_template

    # (f) Workbench 总览与段列表完整展示 memory.assess 游标及每段在 3 个切面上的关注档位
    wb_ov = svc.workbench.overview("demo", "u_lens")
    assert any(c.consumer == ASSESS_CONSUMER and c.cursor == wb_ov.pipeline.latest_revision for c in wb_ov.pipeline.consumers)
    wb_segs = svc.workbench.segments("demo", "u_lens", 20, None).items
    doc_wb = next(x for x in wb_segs if x.meta["item_kind"] == "document/doc")
    assert doc_wb.meta["attentions"]["life_timeline"]["level"] == "none"
    assert doc_wb.meta["attentions"]["work_digest"]["level"] == "full"
    assert p_lin  # keep reference


# ==============================================================================
# 3. 同素材线非更严前情自动补齐 + 原文删除撤回 + JEV 连续失败第 3 次降级保活 + 注销清理
# ==============================================================================

def test_thread_context_lineage_jev_degradation_and_deletion_retraction():
    clock = ManualClock(BASE_TIME)
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(
        mock_data_dir=None, public_base_url="http://test", pipeline=True,
        clock=clock, queue=queue, generator=gen, debounce_seconds=5, assign_delay=2, social_delay=2,
    )
    from kristal.infrastructure.mock.seed import load_seed
    from pathlib import Path
    load_seed(svc.ctx, Path(__file__).parent / "fixtures" / "mock_data")

    # Part A: JEV 前 2 次抛 GenerationError（游标卡住等待重试），第 3 次自动降级为 level=index, degraded=True 推进下游！
    jev_calls = {"n": 0}

    def flaky_jev(state: str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        jev_calls["n"] += 1
        if jev_calls["n"] <= 2:
            raise GenerationError("JEV gateway 503")
        return None  # 第 3 次之后走正常判别（但测一次纯失败直达第 3 次降级）

    def always_down_jev(state: str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        jev_calls["n"] += 1
        raise GenerationError("JEV cluster down")

    svc.ctx.decision = MockDecisionModel(decider=always_down_jev)
    [r_note] = svc.items.write_batch(
        CALLER,
        ItemsBatchRequest(items=[_doc_item("note", "deg-note-1", "年度总结", "今年终于完成了系统重构，决定明年去新加坡发展。")]),
    )["results"]
    rt = svc.ctx.pipeline

    # 队列推进完 T1/T2 切段后，拦截 T2.5 AssessSegments：前 2 次抛异常重试，游标仍为 0；第 3 次触发降级写入 index + degraded=1！
    from kristal.application.pipeline.tasks import TaskName
    from kristal.domain.models import Lane
    from kristal.domain.ports import Task
    # 先把 T1 和 T2 推进完，生成待评估段（此时 JEV 持续报错，queue.run_until_idle 会在 AssessSegments 处抛错）
    clock.advance(5)
    for _ in range(10):
        heap = queue._heaps["*"]
        if not heap:
            break
        _, _, nxt = heap[0]
        if nxt.name == TaskName.ASSESS:
            break
        import heapq as _hq
        _hq.heappop(heap)
        rt.dispatcher.handle(nxt)
    queue._heaps["*"].clear()
    assess_task = Task(TaskName.ASSESS, {"account_domain": "demo", "user_id": "u_lens"}, "assess:demo:u_lens", Lane.RT, "-")
    with pytest.raises(GenerationError):
        rt.dispatcher.handle(assess_task)
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) == 0
    with pytest.raises(GenerationError):
        rt.dispatcher.handle(assess_task)
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) == 0

    # 第 3 次执行：不再抛异常，自动降级为 index (degraded=True) 并唤醒 T3！
    rt.dispatcher.handle(assess_task)
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) >= 1
    _settle(clock, queue, rounds=4, step_seconds=60)

    [seg_deg] = rt.segments.using_items("demo", "u_lens", [r_note["item_id"]])
    att_row = rt.attentions.get_for_type("demo", "u_lens", "life_timeline", [seg_deg.segment_id])[seg_deg.segment_id]
    assert att_row.level is AttentionLevel.INDEX and att_row.degraded is True
    assert rt.memories.get("demo", "u_lens", "life_timeline", "day:2026-12-20") is not None

    # Part B: 同会话跳段前情血缘（seq=0 app 判 none，seq=1 app 判 full -> seq=1 带上 seq=0 前情，删除后彻底撤回）
    def skip_first_seg_jev(state: str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        is_first = "第一段背景铺垫" in state
        out: dict[str, Any] = {}
        for qk, q in questions.items():
            if q["type"] == "choice":
                lv = "none" if is_first else "full"
                opts = list(q["criteria"])
                out[qk] = {"type": "choice", "choice": lv, "confidence": 1.0,
                           "probabilities": {k: (1.0 if k == lv else 0.0) for k in opts}}
            else:
                out[qk] = {"type": "noul", "noul": 0.1 if is_first else 0.9}
        return out

    svc.ctx.decision = MockDecisionModel(decider=skip_first_seg_jev)
    [r1, r2] = svc.items.write_batch(CALLER, ItemsBatchRequest(items=[
        _conv_item("transcript.ambient", "ctx-p1", [
            {"id": "c1", "role": "user", "at": _ts(60), "content": [{"type": "text", "text": "第一段背景铺垫：林工负责智能眼镜固件。"}]},
        ], thread="th-ctx-1", origin="wearable"),
        # 间隔 20 分钟触发切成第 2 段 seq=1
        _conv_item("transcript.ambient", "ctx-p2", [
            {"id": "c2", "role": "user", "at": _ts(80), "content": [{"type": "text", "text": "刚才说的那个人明天来联调。"}]},
        ], thread="th-ctx-1", origin="wearable"),
    ]))["results"]
    _settle(clock, queue, rounds=5, step_seconds=600)

    day_mem = rt.memories.get("demo", "u_lens", "life_timeline", "day:2026-12-20")
    assert day_mem is not None
    [s_first] = rt.segments.using_items("demo", "u_lens", [r1["item_id"]])
    # 虽然 s_first 被判为 none 未作为主段，但因作为同线前情参与了 s_second，必须以权重 0.0 记入 day_mem.sources 保住溯源血缘！
    src_dict = dict(day_mem.sources)
    assert s_first.segment_id in src_dict and src_dict[s_first.segment_id] == 0.0

    # 删除全部 3 条原文：REMOVE 不受 none 阻拦，日叙事记忆被彻底撤回删除！
    for iid in (r_note["item_id"], r1["item_id"], r2["item_id"]):
        svc.items.delete(CALLER, iid)
    _settle(clock, queue, rounds=5, step_seconds=600)
    assert rt.memories.get("demo", "u_lens", "life_timeline", "day:2026-12-20") is None

    # 注销用户：kristal_segment_attention 表记录被彻底清空
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_lens"))
    assert rt.attentions.get_for_segments("demo", "u_lens", [seg_deg.segment_id, s_first.segment_id]) == {}


# ==============================================================================
# 4. 外部记忆框架（ExternalMemoryModel）默认接入原子事实切面（none 拦截 / index 喂 points / full 喂轮次）
# ==============================================================================

class _FakeExternalAdapter(ExternalMemoryModel):
    memory_type = "mem0"
    rewrite_replaces = True

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[str, dict[str, str]] = {}
        self.applied_batches: list[list[str]] = []

    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        ns = self.store.setdefault(namespace, {})
        batch_texts: list[str] = []
        ids: dict[str, list[str]] = {}
        for i, c in enumerate(changes):
            assert c.new is not None
            mid = f"ext_{c.ref}_{len(self.applied_batches)}_{i}"
            ns[mid] = c.new.text
            batch_texts.append(c.new.text)
            ids[c.ref] = [mid]
        self.applied_batches.append(batch_texts)
        return ids

    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool:
        ns = self.store.get(namespace, {})
        for i in ids:
            ns.pop(i, None)
        return True

    def search(self, namespace: str, query: str, limit: int, *, time_range=(None, None)) -> list[ExternalHit]:
        ns = self.store.get(namespace, {})
        return [ExternalHit(k, v, 0.9) for k, v in list(ns.items())[:limit] if not query or query in v]

    def drop(self, namespace: str) -> None:
        self.store.pop(namespace, None)


def test_external_memory_framework_uses_default_atomic_fact_lens():
    clock = ManualClock(BASE_TIME)
    queue = LocalTaskQueue(clock)
    fake_ext = _FakeExternalAdapter()
    svc = build_services(
        mock_data_dir=None, public_base_url="http://test", pipeline=True,
        clock=clock, queue=queue, generator=MockGenerator(), debounce_seconds=5,
        extra_models=[fake_ext],
        memory_types={"mem0": {"enabled": True}},  # 不手写 sources / lens_enabled，验证默认开启原子事实切面与全品类准入
    )
    from kristal.infrastructure.mock.seed import load_seed
    from pathlib import Path
    load_seed(svc.ctx, Path(__file__).parent / "fixtures" / "mock_data")

    # 写入 4 种内容：
    # 1) 纯外部白皮书 doc -> JEV 判 none -> 0 条进入 mem0
    # 2) 用户参与的技术文档（设置 JEV 判为 index） -> 静态长文在 index 下只把精炼 `- 要点`（pts:<seg_id>）送进 mem0
    # 3) agent.session -> 保留逐条 msg:<id> 幂等增量账本
    # 4) 个人搬家笔记 note -> JEV 判 full -> 完整送入 mem0
    orig_decider = svc.ctx.decision.ask

    def ext_jev(state: str, questions: dict[str, dict[str, Any]], **kw: Any) -> dict[str, Any]:
        res = orig_decider(state, questions, **kw)
        if "长篇复盘纪要" in state and "mem0__level" in res:
            res["mem0__level"]["choice"] = "index"
        return res

    svc.ctx.decision = MockDecisionModel(decider=ext_jev)
    [r_doc, r_idx_doc, r_ag, r_note] = svc.items.write_batch(CALLER, ItemsBatchRequest(items=[
        _doc_item("doc", "ext-whitepaper", "Kafka 零拷贝原理", "sendfile 系统调用细节", minutes=1),
        _doc_item("doc", "ext-idx-doc", "长篇复盘纪要", "\n".join(f"第{i}节结论：采用双写对账" for i in range(8)) + "\n附录原始堆栈：FULL_RAW_DUMP_999", minutes=3),
        _conv_item("agent.session", "ext-agent", [
            {"id": "m1", "role": "user", "at": _ts(5), "content": [{"type": "text", "text": "以后修改解包器先补单测再改实现"}]},
            {"id": "m2", "role": "assistant", "at": _ts(5.2), "content": [{"type": "text", "text": "好的，已记下"}]},
        ], thread="th-ext-ag"),
        _doc_item("note", "ext-note", "饮食偏好", "我对花生过敏，平时最喜欢喝冰美式。", minutes=20),
    ]))["results"]
    _settle(clock, queue, rounds=5, step_seconds=600)

    all_stored = [txt for ns in fake_ext.store.values() for txt in ns.values()]
    assert not any("sendfile" in t for t in all_stored), "none 档外部文档不应写入外部记忆框架"
    assert not any("FULL_RAW_DUMP_999" in t for t in all_stored), "index 档长文档不应把原始大段长文送进外部框架"
    assert any(t.startswith("- ") for t in all_stored), "index 档静态文档应以精炼要点（pts:）写入外部记忆框架"
    assert any("先补单测再改实现" in t for t in all_stored), "对话类保留逐条消息同步"
    assert any("花生过敏" in t for t in all_stored), "full 档个人笔记应写入外部记忆框架"

    # 删除 index 文档与 agent.session 原文：pts:<seg_id> 与 msg:<id> 单元均被精确按 ID 删除撤回！
    svc.items.delete(CALLER, r_idx_doc["item_id"])
    svc.items.delete(CALLER, r_ag["item_id"])
    _settle(clock, queue, rounds=4, step_seconds=600)
    remaining = [txt for ns in fake_ext.store.values() for txt in ns.values()]
    assert len(remaining) == 1 and "花生过敏" in remaining[0]
    assert r_doc and r_note


# ==============================================================================
# 5. 多线程 Worker + SQLite WAL 持久化下多用户多类型高并发写入、Flush、删除与查询压测
# ==============================================================================

def test_concurrent_multi_user_multi_kind_pipeline_and_flush_safety(tmp_path):
    db = SQLite(path=tmp_path / "concurrent_lens.sqlite3")
    ensure_schema(db)
    ctx = sql_context(db, "http://test")
    bootstrap_catalog(ctx)
    from kristal.infrastructure.mock.seed import load_seed
    from pathlib import Path
    load_seed(ctx, Path(__file__).parent / "fixtures" / "mock_data")

    from kristal.domain.ports import NoopMediaAnalyzer, NoopMediaDescriber
    from kristal.infrastructure.tasks.local import SystemClock
    from kristal.infrastructure.observation.file_unpacker import XbergFileUnpacker
    from kristal.application.container import memory_retrieval
    from kristal.application.graph.support import attach_profiles
    from kristal.infrastructure.storage.mysql.standalone import SqlVectorIndex

    gen = MockGenerator()
    ctx.decision = MockDecisionModel()
    ctx.media_describer = NoopMediaDescriber()
    ctx.media_analyzer = NoopMediaAnalyzer()
    ctx.file_unpacker = XbergFileUnpacker()
    ctx.retrieval = memory_retrieval(gen)
    ctx.retrieval.vectors = SqlVectorIndex(db)
    repos = sql_repos(db)
    ctx.derived = [repos.memories, repos.dirty, repos.cursors, repos.attentions, repos.labels,
                   repos.segments, repos.observations, repos.life_events, repos.social_graph]
    attach_profiles(ctx, gen, interpretation=False)

    clock = SystemClock()
    queue = LocalTaskQueue(clock, autostart=True, workers={"main": 6, "heavy": 6})
    try:
        from kristal.domain.observation.kinds.common import GapDurationSegmentation
        rt = memory_pipeline(
            ctx, clock, queue, gen, repos=repos,
            segmentation=GapDurationSegmentation(silence=0),
            debounce_seconds=0, assign_delay=0, social_delay=0,
        )
        svc = assemble(ctx, rt.models)

        users = [f"u_conc_{i}" for i in range(6)]

        def _drive_user(uid: str) -> dict[str, Any]:
            c = Caller(app_id="assistant", account_domain="demo", user_id=uid, scopes=None, auth="aksk")
            # 并发写入 4 种不同类型（含会被判 none 的外部 doc、判 index 的 agent.session、判 full 的 ambient 与 note）
            res = svc.items.write_batch(c, ItemsBatchRequest(items=[
                _conv_item("transcript.ambient", f"{uid}-amb", [
                    {"id": "m1", "role": "user", "at": _ts(0), "content": [{"type": "text", "text": f"{uid} 今天和小苏商量周六搬家。"}]},
                    {"id": "m2", "role": "participant", "at": _ts(0.2), "sender": {"id": "spk_su"}, "content": [{"type": "text", "text": "好的，那我约搬家公司。"}]},
                ], thread=f"{uid}-th-amb", origin="wearable"),
                _conv_item("agent.session", f"{uid}-ag", [
                    {"id": "a1", "role": "user", "at": _ts(3), "content": [{"type": "text", "text": f"{uid} 重构并发队列锁粒度"}]},
                    {"id": "a2", "role": "assistant", "at": _ts(3.1), "content": [{"type": "text", "text": "测试全部通过"}]},
                ], thread=f"{uid}-th-ag"),
                _doc_item("doc", f"{uid}-doc", "外部Linux内核文档", "epoll 红黑树实现原理", minutes=5, author="内核组"),
                _doc_item("note", f"{uid}-note", "生活备忘", f"{uid} 提醒自己元旦带妈妈检查膝盖。", minutes=8),
            ]))["results"]

            # 并发发起强制 flush，同时夹杂高频 context 查询与段查询
            fl = svc.memory_flush.flush(c, MemoryFlushRequest())
            for _ in range(150):
                _ = svc.context.query(c, ContextQueryRequest(query="搬家 膝盖"))
                st = svc.memory_flush.get_flush(c, fl["flush_id"])
                if st["status"] in ("done", "failed"):
                    break
                import time as _time
                _time.sleep(0.05)
            assert st["status"] == "done", st
            return {"uid": uid, "doc_item": res[2]["item_id"]}

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(_drive_user, users))

        # 核验全部 6 个并发用户的游标全部追平、外部文档被判 none 过滤、有效记忆全部生成且无串户！
        for item in outcomes:
            uid = item["uid"]
            latest_rev = rt.segments.latest_revision("demo", uid)
            assert latest_rev >= 4
            assert rt.cursors.get("demo", uid, ASSESS_CONSUMER) == latest_rev
            assert rt.cursors.get("demo", uid, "life_timeline") == latest_rev
            assert rt.cursors.get("demo", uid, "social_graph") == latest_rev
            day_mem = rt.memories.get("demo", uid, "life_timeline", "day:2026-12-20")
            assert day_mem is not None
            [doc_seg] = rt.segments.using_items("demo", uid, [item["doc_item"]])
            att = rt.attentions.get_for_type("demo", uid, "life_timeline", [doc_seg.segment_id])[doc_seg.segment_id]
            assert att.level is AttentionLevel.NONE
            assert doc_seg.segment_id not in dict(day_mem.sources)
    finally:
        queue.close()
        db.close()


# ==============================================================================
# 6. 认知水线硬隔离：T2 新提交尚未经 memory.assess 评估的段对所有下游切面（含裸调 segments_on_day）严格不可见
# ==============================================================================

def test_unassessed_segments_are_strictly_invisible_until_assess_watermark_advances():
    clock = ManualClock(BASE_TIME)
    queue = LocalTaskQueue(clock)
    svc = build_services(
        mock_data_dir=None, public_base_url="http://test", pipeline=True,
        clock=clock, queue=queue, generator=MockGenerator(), debounce_seconds=5,
        extra_models=[_CustomWorkMemory()],
    )
    from kristal.infrastructure.mock.seed import load_seed
    from pathlib import Path
    load_seed(svc.ctx, Path(__file__).parent / "fixtures" / "mock_data")
    prof_data = dict(svc.ctx.profiles.get("assistant"))
    prof_data.pop("memory_types", None)
    svc.ctx.profiles.put("assistant", prof_data)
    svc.ctx.routing.invalidate("assistant")

    # 先正常跑完第 1 条（rev=1，assess_cursor=1）
    svc.items.write_batch(CALLER, ItemsBatchRequest(items=[
        _doc_item("note", "wm-1", "第一条笔记", "已过认知评估水线的合法内容", minutes=1),
    ]))
    _settle(clock, queue, rounds=3, step_seconds=300)
    rt = svc.ctx.pipeline
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) == 1

    # 再写入第 2 条，只推进 T1 + T2（生成 rev=2），故意停在 T2.5 AssessSegments 执行之前！
    from kristal.application.pipeline.tasks import TaskName
    import heapq as _hq
    svc.items.write_batch(CALLER, ItemsBatchRequest(items=[
        _doc_item("note", "wm-2", "第二条未评笔记", "我写下的尚未经过 JEV 评估的新增内容 UNASSESSED_SECRET", minutes=10),
    ]))
    clock.advance(5)
    while queue._heaps["*"]:
        _, _, nxt = queue._heaps["*"][0]
        if nxt.name == TaskName.ASSESS:
            break
        _hq.heappop(queue._heaps["*"])
        rt.dispatcher.handle(nxt)

    # 此时底层段表已有 rev=2，但 memory.assess 水线仍在 1
    assert rt.segments.latest_revision("demo", "u_lens") == 2
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) == 1

    lt_model = rt.models.get("life_timeline")
    key = UserKey("demo", "u_lens")
    from datetime import date as _date

    # 1) 增量切面 projected_changes 严格停在 rev=1，看不到 rev=2
    pch = rt.reader.projected_changes(key, lt_model, 1, 100)
    assert pch.changes == () and pch.cursor_to == 1

    # 2) 按天切面 projected_on_day 与受限 ScopedMemoryReader.segments_on_day 同样只返回 rev=1，看不到 rev=2！
    scoped = rt.reader_for(lt_model)
    day_segs = scoped.segments_on_day(key, _date(2026, 12, 20))
    assert len(day_segs) == 1 and "UNASSESSED_SECRET" not in day_segs[0].text

    # 3) 一旦放行执行 T2.5 memory.assess，水线升至 2，下游立即可见！
    _settle(clock, queue, rounds=3, step_seconds=300)
    assert rt.cursors.get("demo", "u_lens", ASSESS_CONSUMER) == 2
    day_segs_after = scoped.segments_on_day(key, _date(2026, 12, 20))
    assert len(day_segs_after) == 2 and any("UNASSESSED_SECRET" in s.text for s in day_segs_after)


# ==============================================================================
# 7. Code Review 专项回归：spec_hash 变更自动重评、250+ 行批量 Upsert、零 N+1 查询与两阶段轻读性能护栏
# ==============================================================================

def test_spec_hash_reassessment_batch_upsert_no_n_plus_one_and_light_first_io(tmp_path):
    import time as _time
    from datetime import date as _date
    from kristal.domain.memory.lens import SegmentAttention

    db = SQLite(path=tmp_path / "perf_review.sqlite3")
    ensure_schema(db)
    try:
        clock = ManualClock(BASE_TIME)
        queue = LocalTaskQueue(clock)
        svc = build_services(
            mock_data_dir=None, public_base_url="http://test", pipeline=True,
            clock=clock, queue=queue, generator=MockGenerator(), db=db,
            debounce_seconds=5, assign_delay=2, social_delay=2,
        )
        from kristal.infrastructure.mock.seed import load_seed
        from pathlib import Path
        load_seed(svc.ctx, Path(__file__).parent / "fixtures" / "mock_data")
        rt = svc.ctx.pipeline

        # A. 验证 MySQLSegmentAttentionRepo.put_many > 250 行多值分批 Upsert 幂等与覆盖准确性
        bulk_rows = [
            SegmentAttention("demo", "u_bulk", "life_timeline", f"seg_{i:04d}",
                             AttentionLevel.INDEX if i % 2 == 0 else AttentionLevel.NONE,
                             ("pursuit",) if i % 2 == 0 else (), "hash_v1", False, 1000 + i)
            for i in range(260)
        ]
        t0 = _time.perf_counter()
        rt.attentions.put_many(bulk_rows)
        # 覆盖更新其中 50 条为 FULL + hash_v2
        rt.attentions.put_many([
            SegmentAttention("demo", "u_bulk", "life_timeline", f"seg_{i:04d}",
                             AttentionLevel.FULL, ("scene",), "hash_v2", False, 2000 + i)
            for i in range(50)
        ])
        upsert_ms = (_time.perf_counter() - t0) * 1000
        assert upsert_ms < 500, f"260+50 行批量 upsert 应远快于 500ms，实际 {upsert_ms:.1f}ms"
        got_bulk = rt.attentions.get_for_type("demo", "u_bulk", "life_timeline", [f"seg_{i:04d}" for i in range(260)])
        assert len(got_bulk) == 260
        assert got_bulk["seg_0010"].level is AttentionLevel.FULL and got_bulk["seg_0010"].spec_hash == "hash_v2"
        assert got_bulk["seg_0101"].level is AttentionLevel.NONE and got_bulk["seg_0101"].spec_hash == "hash_v1"

        # B. 验证两阶段轻读（none/index 段绝不拉取重字段）+ 多条跳段素材线合并为单次 SQL（零 N+1）+ spec_hash 变更自动重评
        # 构造 6 条不同 thread，每条 thread 各 2 段（seq=0 判 none，seq=1 判 index，另加 1 条 note 判 full）
        mode = {"note_level": "index"}

        def rev_jev(state: str, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
            is_seq0 = "前置铺垫段落" in state
            is_note = "素材类型：document/note" in state
            lv = mode["note_level"] if is_note else ("none" if is_seq0 else "index")
            out: dict[str, Any] = {}
            for qk, q in questions.items():
                if q["type"] == "choice":
                    opts = list(q["criteria"])
                    out[qk] = {"type": "choice", "choice": lv, "confidence": 1.0,
                               "probabilities": {k: (1.0 if k == lv else 0.0) for k in opts}}
                else:
                    out[qk] = {"type": "noul", "noul": 0.1 if lv == "none" else 0.85}
            return out

        svc.ctx.decision = MockDecisionModel(decider=rev_jev)
        batch_items = []
        for idx in range(5):
            batch_items.append(_conv_item("transcript.ambient", f"g0-{idx}", [
                {"id": "m1", "role": "user", "at": _ts(idx * 2), "content": [{"type": "text", "text": f"前置铺垫段落 {idx} " + ("背景" * 500)}]},
            ], thread=f"th-gap-{idx}", origin="wearable"))
            batch_items.append(_conv_item("transcript.ambient", f"g1-{idx}", [
                {"id": "m2", "role": "user", "at": _ts(40 + idx * 2), "content": [{"type": "text", "text": f"后续进展段落 {idx} " + ("正文" * 500)}]},
            ], thread=f"th-gap-{idx}", origin="wearable"))
        batch_items.append(_doc_item("note", "only-note", "关键随笔", "我记下的关键随笔正文 FULL_ONLY_TARGET", minutes=90))

        svc.items.write_batch(CALLER, ItemsBatchRequest(items=batch_items))
        _settle(clock, queue, rounds=5, step_seconds=600)

        lt_model = rt.models.get("life_timeline")
        key = UserKey("demo", "u_lens")

        # 拦截 segments.get_many(light=False) 与 segments.query_user 调用次数
        heavy_fetches: list[list[str]] = []
        query_user_calls: list[list[str]] = []
        orig_get_many = rt.segments.get_many
        orig_query_user = rt.segments.query_user

        def spy_get_many(d_arg, u_arg, sids, light=False):
            if not light:
                heavy_fetches.append(list(sids))
            return orig_get_many(d_arg, u_arg, sids, light=light)

        def spy_query_user(d_arg, u_arg, **kw):
            query_user_calls.append(list(kw.get("observation_ids") or ()))
            return orig_query_user(d_arg, u_arg, **kw)

        rt.segments.get_many = spy_get_many
        rt.segments.query_user = spy_query_user

        # 当前所有留存段均为 index（包括 note），projected_on_day 应 0 次触发 heavy get_many(light=False)！
        proj_day = rt.reader.projected_on_day(key, lt_model, _date(2026, 12, 20))
        assert len(proj_day) == 6  # 5 条 g1 (index) + 1 条 note (index)
        assert heavy_fetches == [], f"全为 index 段时不应触发任何重字段查询，实际：{heavy_fetches}"

        # 5 条存在 seq 跳段的素材线分组：必须合并为唯一 1 次 query_user 批量查询（消除 N+1）！
        groups = rt.reader.group_observations(key, proj_day, model=lt_model)
        assert len(groups) == 6
        assert len(query_user_calls) == 1 and len(query_user_calls[0]) == 5

        # C. 修改 lt_model.facet（模拟运维调整切面配置，spec_hash 变化），将 note 改判为 full：
        #    再次调用 projected_on_day 自动检测 spec_hash 过期重评，且仅对唯独 1 条 full 段拉取一次原文！
        mode["note_level"] = "full"
        lt_model.facet = lt_model.facet.with_overrides({"purpose": "调整后的自传用途说明以触发 spec_hash 刷新"})
        proj_day_v2 = rt.reader.projected_on_day(key, lt_model, _date(2026, 12, 20))
        assert len(heavy_fetches) == 1 and len(heavy_fetches[0]) == 1, f"应仅对 1 条 full 段补拉原文：{heavy_fetches}"
        full_segs = [ps.segment for ps in proj_day_v2 if ps.level is AttentionLevel.FULL]
        assert len(full_segs) == 1 and "FULL_ONLY_TARGET" in full_segs[0].text
    finally:
        db.close()


# ==============================================================================
# 8. 基建交互、流式远程对象存储（S3 模拟）、异常数值鲁棒性与 Flush 同层并发加速验证
# ==============================================================================

def test_s3_stream_only_blob_unpack_jev_numeric_robustness_and_parallel_tier_flush(tmp_path):
    import io
    import threading
    import time as _time
    from kristal.domain.access.labels import Label, PermissionGroup
    from kristal.domain.memory.lens import FacetFocus, FacetSpec, parse_assessment_answers
    from kristal.domain.memory.types.social_graph.clues import SocialClue
    from kristal.domain.models import ClueMode
    from tests.test_phase1_acceptance import _build_two_page_illustrated_pdf

    # A. JEV 数值边界鲁棒性：防御 bool 伪装 int、NaN、Inf 与越界概率
    spec = FacetSpec(
        title="鲁棒性测试切面", what="测试", purpose="测试",
        focus=(
            FacetFocus("b_true", "布尔干扰", "bool true"),
            FacetFocus("nan_v", "NaN干扰", "nan"),
            FacetFocus("inf_v", "Inf干扰", "inf"),
            FacetFocus("high_v", "超界高分", "clamp high"),
            FacetFocus("neg_v", "负数低分", "clamp low"),
        ),
        ignore=(), criteria_full="F", criteria_index="I", criteria_none="N",
    )
    from kristal.domain.observation.model import Segment
    dummy_seg = Segment(
        "seg_rob", "k", "demo", "u", "obs_1", "app", "document", "note",
        BASE_TIME, BASE_TIME, "+08:00", [], "txt", "t", "s", [], [], [],
        "lbl", Label(()), [], {},
    )
    parsed = parse_assessment_answers(
        dummy_seg,
        [("test_mt", spec)],
        {
            "test_mt__level": {"type": "choice", "choice": "none"},
            "test_mt__f__b_true": {"type": "noul", "noul": True},           # bool 绝不能当作 1.0 触发 rescue！
            "test_mt__f__nan_v": {"type": "noul", "noul": float("nan")},
            "test_mt__f__inf_v": {"type": "noul", "noul": float("inf")},
            "test_mt__f__high_v": {"type": "noul", "noul": 0.4},
            "test_mt__f__neg_v": {"type": "noul", "noul": -3.0},
        },
        1000,
    )
    assert parsed[0].level is AttentionLevel.NONE and parsed[0].aspects == ()

    # 当合法 float 超出 1.0 时安全裁剪为 1.0 并触发防漏抬升为 index
    parsed2 = parse_assessment_answers(
        dummy_seg,
        [("test_mt", spec)],
        {
            "test_mt__level": {"type": "choice", "choice": "none"},
            "test_mt__f__high_v": {"type": "noul", "noul": 1.5},
        },
        1000,
    )
    assert parsed2[0].level is AttentionLevel.INDEX and parsed2[0].aspects == ("high_v",)

    # B. 模拟真实 S3 远程对象存储（read() 恒返回 None、local_path() 恒返回 None，仅提供 open_read() 流）
    class _TrackedStream(io.BytesIO):
        def __init__(self, raw: bytes, tracker: list[bool]):
            super().__init__(raw)
            self._tracker = tracker
            self._idx = len(tracker)
            tracker.append(False)

        def close(self) -> None:
            self._tracker[self._idx] = True
            super().close()

    class _RemoteStreamOnlyBlobStorage:
        def __init__(self) -> None:
            self._objects: dict[str, bytes] = {}
            self.closed_flags: list[bool] = []

        def local_path(self, blob) -> None:
            return None

        def read(self, blob) -> None:
            return None

        def write(self, blob, data: bytes) -> None:
            self._objects[blob.blob_id] = bytes(data)

        def open_read(self, blob):
            raw = self._objects.get(blob.blob_id)
            return _TrackedStream(raw, self.closed_flags) if raw is not None else None

        def download_url(self, blob) -> str:
            return f"https://s3.example.invalid/{blob.blob_id}"

        def remove(self, blob) -> None:
            self._objects.pop(blob.blob_id, None)

        def size_of(self, blob) -> int | None:
            raw = self._objects.get(blob.blob_id)
            return len(raw) if raw is not None else None

        def sha256_of(self, blob) -> str | None:
            import hashlib as _hl
            raw = self._objects.get(blob.blob_id)
            return _hl.sha256(raw).hexdigest() if raw is not None else None

    db = SQLite(path=tmp_path / "infra_rob.sqlite3")
    ensure_schema(db)
    remote_store = _RemoteStreamOnlyBlobStorage()
    from kristal.infrastructure.tasks.local import SystemClock
    clock = SystemClock()
    queue = LocalTaskQueue(clock, autostart=True, workers={"main": 4, "heavy": 4})
    try:
        ctx = sql_context(db, "http://test", blob_storage=remote_store)
        bootstrap_catalog(ctx)
        from kristal.infrastructure.mock.seed import load_seed
        from pathlib import Path
        load_seed(ctx, Path(__file__).parent / "fixtures" / "mock_data")
        from kristal.domain.ports import NoopMediaAnalyzer, NoopMediaDescriber
        from kristal.infrastructure.observation.file_unpacker import XbergFileUnpacker
        from kristal.application.container import memory_retrieval
        from kristal.application.graph.support import attach_profiles
        from kristal.infrastructure.storage.mysql.standalone import SqlVectorIndex
        from kristal.domain.observation.kinds.common import GapDurationSegmentation

        class SlowSocialGenerator(MockGenerator):
            def __init__(self) -> None:
                super().__init__()
                self._lock = threading.Lock()
                self.active_social = 0
                self.max_concurrent_social = 0

            def run(self, spec, payload, *, trace="-"):
                if spec.stage == "social_graph.write":
                    with self._lock:
                        self.active_social += 1
                        self.max_concurrent_social = max(self.max_concurrent_social, self.active_social)
                    try:
                        _time.sleep(0.12)
                        return super().run(spec, payload, trace=trace)
                    finally:
                        with self._lock:
                            self.active_social -= 1
                return super().run(spec, payload, trace=trace)

        gen = SlowSocialGenerator()
        ctx.decision = MockDecisionModel()
        ctx.media_describer = NoopMediaDescriber()
        ctx.media_analyzer = NoopMediaAnalyzer()
        ctx.file_unpacker = XbergFileUnpacker()
        ctx.retrieval = memory_retrieval(gen)
        ctx.retrieval.vectors = SqlVectorIndex(db)
        repos = sql_repos(db)
        ctx.derived = [repos.memories, repos.dirty, repos.cursors, repos.attentions, repos.labels,
                       repos.segments, repos.observations, repos.life_events, repos.social_graph]
        attach_profiles(ctx, gen, interpretation=False)
        rt = memory_pipeline(
            ctx, clock, queue, gen, repos=repos,
            segmentation=GapDurationSegmentation(silence=0),
            debounce_seconds=9999, assign_delay=9999, social_delay=9999,
        )
        svc = assemble(ctx, rt.models)

        # 1) 验证多值批量 SQL（labels.ensure / dirty.mark / social_graph.apply_extract）在 SQLite/MySQL 方言下完全正确
        labs = [Label.of([PermissionGroup("assistant", "document", f"x.assistant.t{i}", "app")]) for i in range(25)]
        assert len(repos.labels.ensure("demo", "u_batch_sql", labs)) == 25
        repos.dirty.mark("demo", "u_batch_sql", "life_timeline", {f"day:2026-11-{i:02d}": i for i in range(1, 26)})
        assert len(repos.dirty.of_user("demo", "u_batch_sql", "life_timeline")) == 25
        from datetime import date as _date
        clues_batch = [
            SocialClue(f"seg_{i}", f"p_{i % 5}", "demo", "u_batch_sql", _date(2026, 12, 20), 1000 + i,
                       ClueMode.MENTIONED, f"线索{i}", {}, 0.6, False, "lbl", None, 2000 + i)
            for i in range(25)
        ]
        repos.social_graph.apply_extract("demo", "u_batch_sql", [], clues_batch, 15, 3000)
        assert repos.social_graph.state("demo", "u_batch_sql").extracted_rev == 15
        # 乱序写更小的 extracted_rev=8：GREATEST 保证状态单调不回退！
        repos.social_graph.apply_extract("demo", "u_batch_sql", [], [], 8, 3001)
        assert repos.social_graph.state("demo", "u_batch_sql").extracted_rev == 15

        # 2) 验证 S3 流式存储下双页图文 PDF 正常经 open_read() 解包成段且所有流句柄 100% 关闭零泄漏！
        import base64 as _b64
        pdf_b64 = _b64.b64encode(_build_two_page_illustrated_pdf()).decode("ascii")
        [r_pdf] = svc.items.write_batch(CALLER, ItemsBatchRequest(items=[{
            "schema_version": "1.0",
            "kind": "media",
            "kind_version": "1",
            "subtype": "file",
            "external_id": "s3-pdf-01",
            "occurred_at": _ts(2),
            "payload": {"media_type": "file", "mime_type": "application/pdf", "name": "s3_doc.pdf", "data": pdf_b64},
        }]))["results"]
        assert r_pdf["status"] == "accepted"

        # 3) 同时预置 4 个待重建社交人物卡，验证 FlushMemories 同层级有界并行加速（max_concurrent_social >= 2）
        p_ids = [
            svc.persons.create(CALLER, PersonCreateRequest(name=f"好友{i}", relation_to_user="朋友", description=f"同窗{i}"))["person"]["person_id"]
            for i in range(4)
        ]
        fl_pre = svc.memory_flush.flush(CALLER, MemoryFlushRequest())
        for _ in range(100):
            if svc.memory_flush.get_flush(CALLER, fl_pre["flush_id"])["status"] == "done":
                break
            _time.sleep(0.05)

        got_pdf_item = svc.items.get(CALLER, r_pdf["item_id"], None)["item"]
        assert got_pdf_item["processing"]["segmenting"] == "done"
        assert remote_store.closed_flags and all(remote_store.closed_flags), "S3 流句柄必须 100% 关闭无泄漏"
        [pdf_seg] = repos.segments.using_items("demo", "u_lens", [r_pdf["item_id"]])
        assert pdf_seg.sources[0]["locator"]["pages"] == [1, 2]

        # 为 4 位好友挂上线索并标脏，触发并行 flush
        repos.social_graph.apply_extract(
            "demo", "u_lens", [],
            [SocialClue(pdf_seg.segment_id, pid, "demo", "u_lens", _date(2026, 12, 20), 5000,
                        ClueMode.DIRECT, "一起聚餐", {}, 0.8, False, pdf_seg.label_id, None, 6000)
             for pid in p_ids],
            99, 6000,
        )
        svc.ctx.decision = MockDecisionModel(decider=lambda st, qs: {
            k: ({"type": "choice", "choice": "full", "confidence": 1.0, "probabilities": {"full": 1.0, "index": 0.0, "none": 0.0}}
                if v["type"] == "choice" else {"type": "noul", "noul": 0.9})
            for k, v in qs.items()
        })
        repos.attentions.delete_user("demo", "u_lens")
        rev_now = repos.segments.latest_revision("demo", "u_lens") + 1
        repos.dirty.mark("demo", "u_lens", "social_graph", {f"person:{pid}": rev_now for pid in p_ids})

        fl2 = svc.memory_flush.flush(CALLER, MemoryFlushRequest(memory_types=["social_graph"]))
        for _ in range(100):
            st2 = svc.memory_flush.get_flush(CALLER, fl2["flush_id"])
            if st2["status"] in ("done", "failed"):
                break
            _time.sleep(0.05)
        assert st2["status"] == "done"
        assert gen.max_concurrent_social >= 2, f"同层 4 张人物卡应并行构建，实际最大并发={gen.max_concurrent_social}"
    finally:
        queue.close()
        db.close()


def test_legacy_v0_1_user_upgrade_cursor_alignment_regenerate_continue_and_readonly_safety(tmp_path):
    """全场景模拟从 v0.1.20 存量数据库平滑升级至 v0.2.0（Wearable conversation/transcript.ambient 真实形态）：
    1. PIPELINE=off 只读实例查 :status / :get(include_segments=True) / workbench 零报错、零写库、零 JEV 调用；
    2. 存量已追平老用户首次调 :status、:flush、Sweeper 巡检：memory.assess 自动对齐至既有消费水位，0 次历史冗余 JEV 风暴；
    3. 升级后第 0 秒（memory.assess 尚为 0 时）直接对历史日期调 :regenerate 与画像更新：自动懒对齐并按需单日补评，绝不误删历史日叙事；
    4. 升级半途滞后态（T3 已到 N 并标脏新一天，但 assign 仍在 N-1）：对齐到 max(下游游标)=N，新一天段不丢失、正常等待 assign 后产出日叙事；
    5. 同一条历史 conversation/transcript.ambient 素材线跨版本追加新消息：旧段哈希幂等不重切，仅对新闭合段调 1 次 JEV；
    6. 全新用户（下游游标全 0）依然严格受 cap=0 水线保护；已下线旧规则包素材线删原文墓碑安全收尾不崩。
    """
    import json as _json
    import time as _time
    from datetime import date as _date
    from pathlib import Path
    from kristal.api.capture.items import ItemsBatchRequest
    from kristal.api.common import Caller
    from kristal.api.memory.flush import MemoryFlushRequest
    from kristal.api.memory.types.life_timeline import (
        LifeTimelineGetRequest,
        LifeTimelineStatusRequest,
    )
    from kristal.application.container import assemble, memory_pipeline, memory_retrieval, sql_context, sql_repos
    from kristal.application.graph.support import attach_profiles
    from kristal.application.pipeline.sweeper import SweepConfig, Sweeper
    from kristal.application.pipeline.tasks import TaskName
    from kristal.domain.memory.lens import ASSESS_CONSUMER
    from kristal.domain.models import Lane
    from kristal.domain.observation.kinds.common import GapDurationSegmentation
    from kristal.domain.ports import NoopMediaAnalyzer, NoopMediaDescriber, Task
    from kristal.infrastructure.clients.connections import Infra
    from kristal.infrastructure.clients.sqlite import SQLite
    from kristal.infrastructure.llm.jev import MockDecisionModel
    from kristal.infrastructure.llm.mock import MockGenerator
    from kristal.infrastructure.memory.pipeline import MemoryLocker
    from kristal.infrastructure.mock.seed import load_seed
    from kristal.infrastructure.observation.file_unpacker import XbergFileUnpacker
    from kristal.infrastructure.storage.catalog import bootstrap_catalog
    from kristal.infrastructure.storage.mysql.standalone import SqlVectorIndex
    from kristal.infrastructure.storage.mysql.sweep import MySQLSweepSource
    from kristal.infrastructure.storage.schema import ensure_schema
    from kristal.infrastructure.tasks.local import LocalTaskQueue, SystemClock
    from kristal.starter.config import Settings as KristalSettings
    from kristal.starter.runtime import build_runtime

    db_file = tmp_path / "legacy_upgrade.sqlite3"
    db = SQLite(path=db_file)
    ensure_schema(db)

    caller = Caller("assistant", "demo", "u_legacy_wearable", None, "aksk")

    class CountingJev(MockDecisionModel):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[str] = []

        def ask(self, content, questions, *, system="", trace="-"):
            s = content if isinstance(content, str) else _json.dumps(content, ensure_ascii=False)
            self.calls.append(s)
            return super().ask(content, questions, system=system, trace=trace)

    # ---------- 阶段 0：先造出真实的“v0.1.20 存量状态” ----------
    clock0 = SystemClock()
    q0 = LocalTaskQueue(clock0, autostart=True, workers={"main": 2, "heavy": 2})
    try:
        ctx0 = sql_context(db, "http://test")
        bootstrap_catalog(ctx0)
        load_seed(ctx0, Path(__file__).parent / "fixtures" / "mock_data")
        gen0 = MockGenerator()
        ctx0.decision = MockDecisionModel()
        ctx0.media_describer = NoopMediaDescriber()
        ctx0.media_analyzer = NoopMediaAnalyzer()
        ctx0.file_unpacker = XbergFileUnpacker()
        ctx0.retrieval = memory_retrieval(gen0)
        ctx0.retrieval.vectors = SqlVectorIndex(db)
        repos0 = sql_repos(db)
        ctx0.derived = [repos0.memories, repos0.dirty, repos0.cursors, repos0.attentions, repos0.labels,
                        repos0.segments, repos0.observations, repos0.life_events, repos0.social_graph]
        attach_profiles(ctx0, gen0, interpretation=False)
        rt0 = memory_pipeline(
            ctx0, clock0, q0, gen0, repos=repos0,
            segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=0),
            debounce_seconds=9999, assign_delay=9999, social_delay=9999,
        )
        svc0 = assemble(ctx0, rt0.models)

        # 写入两天（2026-12-19 与 2026-12-20）的 Wearable 环境转写
        svc0.items.write_batch(caller, ItemsBatchRequest(items=[
            {
                "schema_version": "1.0",
                "kind": "conversation",
                "kind_version": "1",
                "subtype": "transcript.ambient",
                "external_id": "wearable-rec-d1",
                "thread_id": "wearable-th-d1",
                "occurred_at": "2026-12-19T10:00:00+08:00",
                "source": {"origin": "wearable"},
                "payload": {
                    "messages": [
                        {"id": "m1", "role": "user", "at": "2026-12-19T10:00:00+08:00",
                         "content": [{"type": "text", "text": "今天上午我和同事张明敲定了四季度架构升级的时间表。"}]},
                        {"id": "m2", "role": "participant", "at": "2026-12-19T10:01:00+08:00",
                         "content": [{"type": "text", "text": "我是张明，下周二我先把压测脚本跑完。"}]},
                    ],
                },
            },
            {
                "schema_version": "1.0",
                "kind": "conversation",
                "kind_version": "1",
                "subtype": "transcript.ambient",
                "external_id": "wearable-rec-d2",
                "thread_id": "wearable-th-d2",
                "occurred_at": "2026-12-20T20:00:00+08:00",
                "source": {"origin": "wearable"},
                "payload": {
                    "messages": [
                        {"id": "m1", "role": "user", "at": "2026-12-20T20:00:00+08:00",
                         "content": [{"type": "text", "text": "晚上和妈妈通电话，商量元旦一起去海边度假。"}]},
                        {"id": "m1_other", "role": "participant", "at": "2026-12-20T20:00:30+08:00",
                         "content": [{"type": "text", "text": "三亚那边的酒店我来帮你看。"}]},
                    ],
                },
            },
        ]))
        fl0 = svc0.memory_flush.flush(caller, MemoryFlushRequest())
        for _ in range(100):
            if svc0.memory_flush.get_flush(caller, fl0["flush_id"])["status"] == "done":
                break
            _time.sleep(0.05)

        legacy_rev = repos0.segments.latest_revision("demo", "u_legacy_wearable")
        assert legacy_rev == 2
        d1_before = repos0.memories.get("demo", "u_legacy_wearable", "life_timeline", "day:2026-12-19")
        d2_before = repos0.memories.get("demo", "u_legacy_wearable", "life_timeline", "day:2026-12-20")
        assert d1_before is not None and d1_before.version == 1
        assert d2_before is not None and d2_before.version == 1

        # 将数据库严格回退成 v0.1.20 存量形态：
        # 1) 删除 memory.assess 游标与全部 segment_attention 行；
        # 2) 将 segments.data 改回 "{}"，并在 understanding 列写入 v0.1.20 的 topics JSON（其中第 2 段故意设为空 topics 测原文兜底）！
        segs_all = sorted(
            repos0.segments.query_user("demo", "u_legacy_wearable", light=False),
            key=lambda s: s.start_at,
        )
        assert len(segs_all) == 2
        db.execute(
            f"DELETE FROM {db.table('consumer_cursors')} WHERE account_domain=%s AND user_id=%s AND consumer=%s",
            ("demo", "u_legacy_wearable", ASSESS_CONSUMER),
        )
        repos0.attentions.delete_user("demo", "u_legacy_wearable")
        db.execute(
            f"UPDATE {db.table('segments')} SET data=%s, understanding=%s WHERE segment_id=%s",
            ("{}", _json.dumps({"scene": "会议", "topics": [{"what": "{{me}}与同事敲定架构升级时间表"}], "mood": ""}),
             segs_all[0].segment_id),
        )
        db.execute(
            f"UPDATE {db.table('segments')} SET data=%s, understanding=%s WHERE segment_id=%s",
            ("{}", _json.dumps({"scene": "电话", "topics": [], "mood": ""}),
             segs_all[1].segment_id),
        )
        assert repos0.cursors.get("demo", "u_legacy_wearable", ASSESS_CONSUMER) == 0
    finally:
        q0.close()
        db.close()

    # ---------- 场景 1：PIPELINE=off 只读实例访问存量老用户（零报错、零写库、零 JEV） ----------
    ro_rt = build_runtime(
        KristalSettings(
            _env_file=None,
            storage="sqlite",
            sqlite_path=str(db_file),
            pipeline="off",
            llm_provider="mock",
            db_auto_schema=False,
        ),
        Infra(),
        "http://test",
    )
    try:
        ro_jev = CountingJev()
        ro_rt.services.ctx.decision = ro_jev
        st_ro = ro_rt.services.life_timeline.status(
            caller, LifeTimelineStatusRequest(periods=["2026-12-19", "2026-12-20"])
        )
        assert [u["state"] for u in st_ro["units"]] == ["ready", "ready"]
        assert [u["waiting_events"] for u in st_ro["units"]] == [False, False]
        assert len(ro_jev.calls) == 0, "PIPELINE=off 只读查询绝不可触发 JEV"

        # include_segments=True 读取存量旧段：data="{}" 自动从 understanding.topics 回退提取 points
        got_d1 = ro_rt.services.life_timeline.get(
            caller, LifeTimelineGetRequest(periods=["2026-12-19"], include_segments=True)
        )
        assert len(got_d1["memories"]) == 1
        assert got_d1["segments"][0]["points"] == ["我与同事敲定架构升级时间表"]

        # 工作台只读视图也能准确展示对齐后的有效游标，且数据库里依然未写死（纯只读无副作用）
        ov_ro = ro_rt.services.workbench.overview("demo", "u_legacy_wearable")
        cur_map = {c.consumer: c.cursor for c in ov_ro.pipeline.consumers}
        assert cur_map[ASSESS_CONSUMER] == legacy_rev
        assert ro_rt.services.ctx.derived_view.cursors.get("demo", "u_legacy_wearable", ASSESS_CONSUMER) == 0

        # PIPELINE=off（rt=None）下基于已有 signs 纯蒸馏画像同样安全无错
        me_pid = ro_rt.services.ctx.people.ensure_me("demo", "u_legacy_wearable").person_id
        assert ro_rt.services.ctx.person_profiles.run("demo", "u_legacy_wearable", me_pid, "", "", "tr-ro-distill") in (True, False)
    finally:
        ro_rt.stop()

    # ---------- 场景 2~8：启动 v0.2.0 生产链路验证老用户各项升级行为 ----------
    db = SQLite(path=db_file)
    clock = SystemClock()
    queue = LocalTaskQueue(clock, autostart=True, workers={"main": 2, "heavy": 2})
    try:
        ctx = sql_context(db, "http://test")
        gen = MockGenerator()
        jev = CountingJev()
        ctx.decision = jev
        ctx.media_describer = NoopMediaDescriber()
        ctx.media_analyzer = NoopMediaAnalyzer()
        ctx.file_unpacker = XbergFileUnpacker()
        ctx.retrieval = memory_retrieval(gen)
        ctx.retrieval.vectors = SqlVectorIndex(db)
        repos = sql_repos(db)
        ctx.derived = [repos.memories, repos.dirty, repos.cursors, repos.attentions, repos.labels,
                       repos.segments, repos.observations, repos.life_events, repos.social_graph]
        attach_profiles(ctx, gen, interpretation=False)
        rt = memory_pipeline(
            ctx, clock, queue, gen, repos=repos,
            segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=0),
            debounce_seconds=9999, assign_delay=9999, social_delay=9999,
        )
        svc = assemble(ctx, rt.models)

        def _wait_quiet(timeout: float = 5.0) -> None:
            deadline = _time.time() + timeout
            while _time.time() < deadline:
                if queue.quiet(1.0):
                    return
                _time.sleep(0.03)
            raise AssertionError("队列未在时限内静默")

        # 场景 2A：在线同步调 life_timeline:status（纯只读，0 次 JEV、0 次写库）
        st_live = svc.life_timeline.status(
            caller, LifeTimelineStatusRequest(periods=["2026-12-19", "2026-12-20"])
        )
        assert [u["waiting_events"] for u in st_live["units"]] == [False, False]
        assert len(jev.calls) == 0
        assert repos.cursors.get("demo", "u_legacy_wearable", ASSESS_CONSUMER) == 0

        # 场景 2B：升级第 0 秒（memory.assess 仍为 0）直接对存量历史日 2026-12-19 调 rt.regenerate -> 绝不误删历史记忆！
        submitted = rt.regenerate("demo", "u_legacy_wearable", "life_timeline", ["day:2026-12-19"], "tr-regen")
        assert submitted == 1
        _wait_quiet()
        assert repos.cursors.get("demo", "u_legacy_wearable", ASSESS_CONSUMER) == legacy_rev
        d1_after_regen = repos.memories.get("demo", "u_legacy_wearable", "life_timeline", "day:2026-12-19")
        assert d1_after_regen is not None, "升级后重生成历史日期绝不能因水线过滤误删历史日叙事！"
        assert len(jev.calls) == 1, "只按需补评了被重生成的 2026-12-19 当天那 1 段，未触发另一天 2026-12-20 的 JEV"
        assert ctx.person_profiles.run("demo", "u_legacy_wearable", ctx.people.ensure_me("demo", "u_legacy_wearable").person_id,
                                       "life_timeline", "day:2026-12-19", "tr-prof-legacy") in (True, False)

        # 场景 3：模拟另一位老用户（或把游标重置为 0）被后台 Sweeper 扫到 -> 一步对齐游标、0 次历史 JEV 风暴！
        jev.calls.clear()
        db.execute(
            f"DELETE FROM {db.table('consumer_cursors')} WHERE account_domain=%s AND user_id=%s AND consumer=%s",
            ("demo", "u_legacy_wearable", ASSESS_CONSUMER),
        )
        sweeper = Sweeper(rt, MySQLSweepSource(db), MemoryLocker(), SweepConfig(900, 900, 1))
        sweeper.sweep_all()
        _wait_quiet()
        assert repos.cursors.get("demo", "u_legacy_wearable", ASSESS_CONSUMER) == legacy_rev
        assert len(jev.calls) == 0, "Sweeper 触发 AssessSegments 对齐已消费老用户时必须 0 次 JEV 调用"
        # 第二轮巡检已完全追平，不再命中落后游标
        sweep2 = Sweeper(rt, MySQLSweepSource(db), MemoryLocker(), SweepConfig(900, 900, 1)).sweep_all()
        assert sweep2["lagging"] == 0

        # 场景 4：已追平老用户调 POST /v1/memories:flush -> 直接返回 already_up_to_date=True，0 次 JEV
        db.execute(
            f"DELETE FROM {db.table('consumer_cursors')} WHERE account_domain=%s AND user_id=%s AND consumer=%s",
            ("demo", "u_legacy_wearable", ASSESS_CONSUMER),
        )
        fl_noop = svc.memory_flush.flush(caller, MemoryFlushRequest())
        assert fl_noop["already_up_to_date"] is True and fl_noop["status"] == "done"
        assert repos.cursors.get("demo", "u_legacy_wearable", ASSESS_CONSUMER) == legacy_rev
        assert len(jev.calls) == 0

        # 场景 5：滚动升级半途滞后态（模拟 revision=2 的那一段在 v0.1.20 里已被 life_timeline 消费标脏到 rev=2，
        # 但延迟的 life_timeline.assign 还停在 rev=1，且 memory.assess 为 0）
        later_seg = max(segs_all, key=lambda s: s.revision)
        assert later_seg.revision == 2
        later_unit = f"day:{later_seg.local_day.isoformat()}"
        db.execute(
            f"DELETE FROM {db.table('consumer_cursors')} WHERE account_domain=%s AND user_id=%s AND consumer=%s",
            ("demo", "u_legacy_wearable", ASSESS_CONSUMER),
        )
        db.execute(
            f"DELETE FROM {db.table('segment_attention')} WHERE account_domain=%s AND user_id=%s AND segment_id=%s",
            ("demo", "u_legacy_wearable", later_seg.segment_id),
        )
        db.execute(
            f"UPDATE {db.table('consumer_cursors')} SET revision=1 WHERE account_domain=%s AND user_id=%s AND consumer=%s",
            ("demo", "u_legacy_wearable", "life_timeline.assign"),
        )
        db.execute(
            f"DELETE FROM {db.table('life_event_entries')} WHERE segment_id=%s",
            (later_seg.segment_id,),
        )
        db.execute(
            f"DELETE FROM {db.table('life_event_loose')} WHERE segment_id=%s",
            (later_seg.segment_id,),
        )
        db.execute(
            f"DELETE FROM {db.table('memories')} WHERE account_domain=%s AND user_id=%s AND unit=%s",
            ("demo", "u_legacy_wearable", later_unit),
        )
        repos.dirty.mark("demo", "u_legacy_wearable", "life_timeline", {later_unit: 2})

        # 先跑 BuildUnit(later_unit)：因 memory.assess 对齐到 max(下游)=2，rev=2 的段可见，BuildUnit 识别到需等 assign 而不丢弃！
        rt.dispatcher.run_inline(Task(
            TaskName.BUILD,
            {"account_domain": "demo", "user_id": "u_legacy_wearable", "memory_type": "life_timeline", "unit": later_unit},
            "midflight-build-1", lane=Lane.RT,
        ))
        assert repos.dirty.get("demo", "u_legacy_wearable", "life_timeline", later_unit) == 2, \
            "半途滞后态下 BuildUnit 必须看到 rev=2 的段并保留脏标记等待 assign，绝不能误判为空段清除脏标记！"

        # 再跑 AssignEvents（自动对缺失 attention 的段按需补评并推进到 2）-> BuildUnit 顺利生成该日叙事！
        rt.dispatcher.run_inline(Task(
            TaskName.ASSIGN,
            {"account_domain": "demo", "user_id": "u_legacy_wearable"},
            "midflight-assign", lane=Lane.RT,
        ))
        assert repos.cursors.get("demo", "u_legacy_wearable", "life_timeline.assign") == 2
        rt.dispatcher.run_inline(Task(
            TaskName.BUILD,
            {"account_domain": "demo", "user_id": "u_legacy_wearable", "memory_type": "life_timeline", "unit": later_unit},
            "midflight-build-2", lane=Lane.RT,
        ))
        assert repos.memories.get("demo", "u_legacy_wearable", "life_timeline", later_unit) is not None
        assert repos.dirty.get("demo", "u_legacy_wearable", "life_timeline", later_unit) is None

        # 场景 6：同一条历史 Wearable 素材线（wearable-th-d2）跨版本续写新消息（间隔 > 5 分钟切出新段，旧段哈希完全一致不重切）
        jev.calls.clear()
        old_d2_seg_id = segs_all[1].segment_id
        svc.items.write_batch(caller, ItemsBatchRequest(items=[{
            "schema_version": "1.0",
            "kind": "conversation",
            "kind_version": "1",
            "subtype": "transcript.ambient",
            "external_id": "wearable-rec-d2",
            "thread_id": "wearable-th-d2",
            "occurred_at": "2026-12-20T20:00:00+08:00",
            "source": {"origin": "wearable"},
            "payload": {
                "messages": [
                    {"id": "m2", "role": "user", "at": "2026-12-20T20:20:00+08:00",
                     "content": [{"type": "text", "text": "刚订好了元旦去三亚的机票和海景民宿。"}]},
                ],
            },
        }]))
        fl_cont = svc.memory_flush.flush(caller, MemoryFlushRequest())
        for _ in range(100):
            if svc.memory_flush.get_flush(caller, fl_cont["flush_id"])["status"] == "done":
                break
            _time.sleep(0.05)

        live_d2_segs = [s for s in repos.segments.on_day("demo", "u_legacy_wearable", _date(2026, 12, 20)) if not s.superseded]
        assert len(live_d2_segs) == 2
        assert live_d2_segs[0].segment_id == old_d2_seg_id, "跨版本续写同一素材线时，已闭合历史旧段必须幂等保留不作废！"
        assert 1 <= len(jev.calls) <= 2  # 新段评估 1 次 + 若当天历史旧段尚未懒评过则 BuildUnit 按需补 1 次

        # 再次续写第 3 段：此时当天历史段均已在 segment_attention 缓存就绪，严格只调 1 次 JEV！
        jev.calls.clear()
        svc.items.write_batch(caller, ItemsBatchRequest(items=[{
            "schema_version": "1.0",
            "kind": "conversation",
            "kind_version": "1",
            "subtype": "transcript.ambient",
            "external_id": "wearable-rec-d2",
            "thread_id": "wearable-th-d2",
            "occurred_at": "2026-12-20T20:00:00+08:00",
            "source": {"origin": "wearable"},
            "payload": {
                "messages": [
                    {"id": "m3", "role": "user", "at": "2026-12-20T20:40:00+08:00",
                     "content": [{"type": "text", "text": "顺便给妈妈买了防晒帽和沙滩鞋。"}]},
                ],
            },
        }]))
        fl_cont2 = svc.memory_flush.flush(caller, MemoryFlushRequest())
        for _ in range(100):
            if svc.memory_flush.get_flush(caller, fl_cont2["flush_id"])["status"] == "done":
                break
            _time.sleep(0.05)
        assert len(jev.calls) == 1, f"历史段缓存就绪后再次续写必须严格只调 1 次 JEV，实际调用={len(jev.calls)}"

        # 场景 7：全新用户（所有游标全为 0）写入新段但尚未跑 AssessSegments 时，水线严格保持为 0，绝不放水！
        new_caller = Caller("assistant", "demo", "u_brand_new", None, "aksk")
        from kristal.domain.memory.model import UserKey
        assert rt.reader._assess_watermark(UserKey("demo", "u_brand_new"), rt.models.get("life_timeline")) == 0
        svc.items.write_batch(new_caller, ItemsBatchRequest(items=[{
            "schema_version": "1.0",
            "kind": "conversation",
            "kind_version": "1",
            "subtype": "transcript.ambient",
            "external_id": "new-u-1",
            "occurred_at": "2026-12-22T09:00:00+08:00",
            "payload": {
                "messages": [{"id": "m1", "role": "user", "at": "2026-12-22T09:00:00+08:00",
                              "content": [{"type": "text", "text": "新用户的第一句话。"}]}],
            },
        }]))
        _wait_quiet()
        assert repos.cursors.get("demo", "u_brand_new", ASSESS_CONSUMER) == 1

        # 场景 8：16 线程高并发同时触发存量老用户游标对齐（验证 CAS 幂等单调、零死锁、零回退）
        import concurrent.futures as _cf
        from kristal.application.memory.assess import align_legacy_assess_cursor
        db.execute(
            f"INSERT INTO {db.table('user_revisions')} (account_domain, user_id, revision, shard) VALUES (%s,%s,88,0)",
            ("demo", "u_race_legacy"),
        )
        repos.cursors.advance("demo", "u_race_legacy", "life_timeline", 0, 88)
        repos.cursors.advance("demo", "u_race_legacy", "social_graph", 0, 85)
        with _cf.ThreadPoolExecutor(max_workers=16) as pool:
            aligned_vals = list(pool.map(
                lambda i: align_legacy_assess_cursor(rt, "demo", "u_race_legacy", persist=(i % 3 != 0)),
                range(32),
            ))
        assert all(v == 88 for v in aligned_vals), f"并发对齐结果必须全部为 88：{set(aligned_vals)}"
        assert repos.cursors.get("demo", "u_race_legacy", ASSESS_CONSUMER) == 88

        # 场景 8B：模拟“提前执行了 DML（memory.assess=50 > 0），但代码上线前空窗期旧版又消费到了 88” -> 自动从 50 追平到 88！
        db.execute(
            f"UPDATE {db.table('consumer_cursors')} SET revision=50 WHERE account_domain=%s AND user_id=%s AND consumer=%s",
            ("demo", "u_race_legacy", ASSESS_CONSUMER),
        )
        assert align_legacy_assess_cursor(rt, "demo", "u_race_legacy", persist=False) == 88
        assert align_legacy_assess_cursor(rt, "demo", "u_race_legacy", persist=True) == 88
        assert repos.cursors.get("demo", "u_race_legacy", ASSESS_CONSUMER) == 88

        # 场景 9：删除存量 v0.1.20 原文（wearable-rec-d1）-> 纯 REMOVE 事件自动推进水线并级联撤回旧段与单日记忆
        d1_item = svc.items.lookup(caller, "conversation", "wearable-rec-d1")
        svc.items.delete(caller, d1_item["item_id"], "tr-del-legacy")
        fl_del = svc.memory_flush.flush(caller, MemoryFlushRequest())
        for _ in range(100):
            if svc.memory_flush.get_flush(caller, fl_del["flush_id"])["status"] == "done":
                break
            _time.sleep(0.05)
        assert repos.memories.get("demo", "u_legacy_wearable", "life_timeline", "day:2026-12-19") is None, \
            "删除存量 v0.1.20 唯一原文后，对应的历史日叙事必须干净撤回！"
        assert repos.memories.get("demo", "u_legacy_wearable", "life_timeline", "day:2026-12-20") is not None, \
            "其他日期的叙事不受影响！"

        # 场景 10：对存量 v0.1.20 转写消息事后订正说话人身份（Wearable 多人录音认领合流）-> 自动重切旧段、过透镜并更新叙事与社交图谱
        from kristal.api.graph.persons import AssignRequest, PersonCreateRequest
        d2_item_id = svc.items.lookup(caller, "conversation", "wearable-rec-d2")["item_id"]
        asg = svc.persons.assign(
            caller,
            AssignRequest(
                item_id=d2_item_id,
                locator={"message_id": "m1_other"},
                new_person=PersonCreateRequest(name="陈舅舅", relation_to_user="舅舅"),
            ),
        )
        assert asg["person"]["name"] == "陈舅舅"
        # 人物订正回刷默认带防抖延迟，催熟后调用 flush 一步追平
        queue.promote_due()
        _wait_quiet()
        fl_corr = svc.memory_flush.flush(caller, MemoryFlushRequest())
        for _ in range(100):
            if svc.memory_flush.get_flush(caller, fl_corr["flush_id"])["status"] == "done":
                break
            _time.sleep(0.05)
        got_d2_after_corr = svc.life_timeline.get(
            caller, LifeTimelineGetRequest(periods=["2026-12-20"], include_segments=True)
        )
        assert any("陈舅舅" in (s.get("text") or "") for s in got_d2_after_corr["segments"]), \
            "事后订正存量转写说话人后，重切的新观察段必须正确渲染出真实姓名！"

        # 场景 11：库中若残留已下线旧规则包（如 profile='chat'）的历史 Observation，T2 安全清理不崩溃
        db.execute(
            f"INSERT INTO {db.table('observations')} (observation_id, account_domain, user_id, owner_app_id, kind, subtype, "
            f"thread_id, profile, state, pending, tail_days, version, shard, created_ms, updated_ms) "
            f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,0,1000,1000)",
            ("obs_retired_chat", "demo", "u_legacy_wearable", "assistant", "conversation", "chat.im",
             "retired-th", "chat", "{}", '[{"item_id":"itm_ret","item_version":1,"locator":{}}]', '["2026-12-01"]'),
        )
        rt.dispatcher.run_inline(Task(
            TaskName.SEGMENT,
            {"account_domain": "demo", "user_id": "u_legacy_wearable", "observation_id": "obs_retired_chat"},
            "retired-seg-clean", lane=Lane.BULK,
        ))
        assert repos.observations.get("demo", "u_legacy_wearable", "obs_retired_chat").pending == []
    finally:
        queue.close()
        db.close()
