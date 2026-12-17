"""双模式外部记忆框架适配器单测：HTTP 传输底座、Hindsight（HTTP 服务形态）、Graphiti（库形态）、Mem0（HTTP 形态）及 min_score 按需过滤。"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from kristal.api.capture.items import ItemsBatchRequest, SetVisibilityRequest
from kristal.api.common import Caller
from kristal.api.memory.context import ContextQueryRequest
from kristal.api.objects import AppProfile
from kristal.api.platform.admin import UserDeleteRequest
from kristal.application.container import build_services, default_registries
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.domain.ports import RateLimited
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.memory_frameworks.graphiti import GraphitiModel
from kristal.infrastructure.memory_frameworks.hindsight import HindsightModel
from kristal.infrastructure.memory_frameworks.http import (
    ExternalServiceRejected,
    FrameworkHttpClient,
    HttpServiceEndpoint,
)
from kristal.infrastructure.memory_frameworks.mem0 import Mem0Model
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

from test_conversation_profiles import ROOT, START, _item, _msg, _settle

ASSIST = Caller("assistant", "demo", "u_alice", None, "aksk")
REC = Caller("recorder", "demo", "u_alice", None, "aksk")


def _write(svc, caller, *items):
    return svc.items.write_batch(caller, ItemsBatchRequest(items=list(items)))["results"]


def _run(clock, queue, hours: float = 1):
    clock.advance(timedelta(hours=hours).total_seconds())
    _settle(clock, queue, minutes=10)


# ---------------- 1. 通用 HTTP 客户端底座 ----------------

def test_framework_http_client_handles_auth_404_retry_and_rate_limit():
    calls: list[tuple[str, str, dict[str, str]]] = []
    seq = [502, 200, 404, 429, 429, 400]

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, dict(req.headers)))
        code = seq.pop(0)
        if code == 200:
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(code, text=f"err-{code}")

    ep = HttpServiceEndpoint(
        base_url="http://mem.local", api_key="secret-token", auth_header="bearer",
        extra_headers=(("x-tenant", "t1"),), max_retries=1)
    cli = FrameworkHttpClient(ep, httpx.Client(transport=httpx.MockTransport(handler)))

    # 第 1 次 502 自动重试后 200 成功，且携带鉴权头与自定义头
    assert cli.request("POST", "/items", json_body={"a": 1}) == {"ok": True}
    assert calls[0][2]["authorization"] == "Bearer secret-token"
    assert calls[0][2]["x-tenant"] == "t1"
    assert len(calls) == 2

    # allow_404=True 时返回 None
    assert cli.request("GET", "/missing", allow_404=True) is None

    # 连续 429 重试耗尽后抛 RateLimited
    with pytest.raises(RateLimited):
        cli.request("POST", "/busy")

    # 普通 400 不重试，直接抛 ExternalServiceRejected
    before = len(calls)
    with pytest.raises(ExternalServiceRejected):
        cli.request("POST", "/bad")
    assert len(calls) == before + 1


# ---------------- 2. Hindsight HTTP 服务形态适配器 ----------------

class MockHindsightServer:
    """模拟 Hindsight OpenAPI v1 服务端（按 bank_id + document_id 存储、检索、级联删除、删库）。"""

    def __init__(self) -> None:
        self.banks: dict[str, dict[str, dict[str, Any]]] = {}

    def transport(self) -> httpx.MockTransport:
        def handle(req: httpx.Request) -> httpx.Response:
            parts = [unquote(p) for p in req.url.path.strip("/").split("/")]
            # /v1/{tenant}/banks/{bank_id}[/...]
            bank = parts[3]
            rest = parts[4:]
            if req.method == "POST" and rest == ["memories"]:
                body = json.loads(req.content.decode())
                store = self.banks.setdefault(bank, {})
                for idx, item in enumerate(body["items"]):
                    doc_id = item.get("document_id") or f"auto_{idx}"
                    # Hindsight 按 document_id 幂等覆盖旧文档
                    store[doc_id] = item
                return httpx.Response(200, json={"success": True, "bank_id": bank, "items_count": len(body["items"])})
            if req.method == "POST" and rest == ["memories", "recall"]:
                if bank not in self.banks:
                    return httpx.Response(404, json={"detail": "Bank not found"})
                body = json.loads(req.content.decode())
                q_terms = body["query"].split()
                results = []
                for doc_id, item in self.banks[bank].items():
                    for line_idx, line in enumerate(str(item["content"]).splitlines()):
                        if any(t in line for t in q_terms):
                            results.append({
                                "id": f"{doc_id}_{line_idx}",
                                "text": line,
                                "type": "world",
                                "document_id": doc_id,
                                "occurred_start": item.get("timestamp"),
                                "metadata": item.get("metadata") or {},
                            })
                # 额外模拟一条不带 metadata 但带 document_id 的 consolidated observation，验证账本 document_id 溯源兜底
                if results:
                    results.append({
                        "id": "obs_1",
                        "text": f"[归纳观察] {results[0]['text']}",
                        "type": "observation",
                        "document_id": results[0]["document_id"],
                        "metadata": {},
                    })
                return httpx.Response(200, json={"results": results})
            if req.method == "DELETE" and len(rest) == 2 and rest[0] == "documents":
                doc_id = rest[1]
                if bank not in self.banks or doc_id not in self.banks[bank]:
                    return httpx.Response(404, json={"detail": "Not found"})
                self.banks[bank].pop(doc_id, None)
                return httpx.Response(200, json={"memory_units_deleted": 1})
            if req.method == "DELETE" and rest == []:
                self.banks.pop(bank, None)
                return httpx.Response(200, json={"deleted": True})
            return httpx.Response(404, text="unknown route")

        return httpx.MockTransport(handle)


def test_hindsight_http_full_lifecycle_and_min_score_on_demand():
    server = MockHindsightServer()
    http_cli = httpx.Client(transport=server.transport())
    model = HindsightModel(secret={"HS_KEY": "hs-token"}.get, http_client=http_cli)
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    svc = build_services(
        ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
        queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
        debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
        memory_types={"hindsight": {"enabled": True, "options": {
            "base_url": "http://hindsight.local:8888", "api_key_env": "HS_KEY"}}},
        extra_models=[model])

    # 1. 写入与溯源（含无 metadata 的 observation 凭账本 document_id 溯源到段）
    [r] = _write(svc, ASSIST, _item("agent.session", "c1", [
        _msg("a", "user", 0, "周五下午去新加坡参加架构评审"),
        _msg("b", "user", 1, "顺便订滨海湾酒店"),
    ]))
    _run(clock, queue)
    assert len(server.banks) == 1
    [old_bank] = list(server.banks)

    pkg = svc.context.query(ASSIST, ContextQueryRequest.model_validate({
        "query": "新加坡", "memory_types": ["hindsight"], "include_segments": True}))
    [m] = pkg["sections"][0]["memories"]
    hits = m["data"]["hits"]
    assert len(hits) == 2 and all(h["segments"] for h in hits)
    assert pkg["segments"] and "新加坡" in pkg["segments"][0]["text"]
    # 未授权 app 隔离
    other = svc.context.query(REC, ContextQueryRequest.model_validate({
        "query": "新加坡", "memory_types": ["hindsight"]}))
    assert other["sections"][0]["memories"] == []

    # 2. 按需过滤（min_score）：精排分低于阈值时整类返回空，不塞入无关记忆和段
    svc.config.put_profile(ASSIST, AppProfile.model_validate({"context_recipes": {
        "strict": {"memory_types": ["hindsight"], "include_segments": True,
                   "types": {"hindsight": {"limit": 5, "params": {"min_score": 0.99}}}}}}))
    filtered = svc.context.query(ASSIST, ContextQueryRequest.model_validate({
        "query": "新加坡 完全不相关的很多干扰词让二元组重合率低于0.99", "recipe": "strict"}))
    assert filtered["sections"][0]["memories"] == [] and filtered["segments"] == []

    # 3. 覆盖改写：旧内容从存储库中彻底删除并写入新版
    _write(svc, ASSIST, _item("agent.session", "c1", [
        _msg("a", "user", 0, "周六上午改去吉隆坡参加架构评审"),
        _msg("b", "user", 1, "顺便订双子塔酒店"),
    ]))
    _run(clock, queue)
    stored_docs = list(server.banks[old_bank].values())
    assert len(stored_docs) == 1 and "吉隆坡" in stored_docs[0]["content"] and "新加坡" not in stored_docs[0]["content"]

    # 4. 密级收紧：旧 bank 文档被清除，迁入新 bank
    svc.items.set_visibility(ASSIST, r["item_id"], SetVisibilityRequest(visibility="once"))
    _run(clock, queue)
    assert server.banks.get(old_bank) == {}
    assert sum(len(v) for v in server.banks.values()) == 1

    # 5. 用户注销：全部 bank 清空
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    assert server.banks == {}
    model.close()

    # 6. 未启用时不校验 base_url；启用但漏配 base_url 时明确报错
    _, reg = default_registries(None, memory_types={"hindsight": {"enabled": False}}, extra_models=[HindsightModel()])
    assert "hindsight" not in reg.types()
    with pytest.raises(ValueError, match="base_url"):
        default_registries(None, memory_types={"hindsight": {"enabled": True}}, extra_models=[HindsightModel()])


# ---------------- 3. Graphiti 库形态适配器（Mock Graphiti 引擎验证完整契约） ----------------

class FakeGraphitiEngine:
    """模拟 Graphiti 异步实例（验证双时态边格式、episode 溯源、remove_episode 与按 group_id 清理）。"""

    def __init__(self) -> None:
        self.episodes: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self.driver = self
        self.dropped_groups: list[str] = []

    async def add_episode(self, *, name: str, episode_body: str, source_description: str,
                          reference_time: datetime, group_id: str, **kw):
        self._seq += 1
        ep_uuid = f"ep_{self._seq}"
        self.episodes[ep_uuid] = {
            "name": name, "body": episode_body, "ref_time": reference_time, "group_id": group_id}
        return SimpleNamespace(episode=SimpleNamespace(uuid=ep_uuid))

    async def search(self, *, query: str, group_ids: list[str], num_results: int = 10):
        terms = query.split()
        out = []
        for ep_uuid, ep in self.episodes.items():
            if ep["group_id"] not in group_ids:
                continue
            for idx, line in enumerate(ep["body"].splitlines()):
                if any(t in line for t in terms):
                    superseded = "旧预算" in line
                    out.append(SimpleNamespace(
                        uuid=f"edge_{ep_uuid}_{idx}",
                        name="DECIDED",
                        fact=line,
                        episodes=[ep_uuid],
                        valid_at=ep["ref_time"],
                        invalid_at=(ep["ref_time"] + timedelta(days=1)) if superseded else None,
                        created_at=ep["ref_time"],
                    ))
        return out[:num_results]

    async def remove_episode(self, episode_uuid: str, group_id: str | None = None):
        ep = self.episodes.get(episode_uuid)
        if ep is None or (group_id and ep["group_id"] != group_id):
            raise RuntimeError("NodeNotFoundError: episode not found")
        self.episodes.pop(episode_uuid, None)

    def _resolve_request_scope(self, group_id: str):
        return group_id, self, None

    async def build_indices_and_constraints(self):
        return None

    async def execute_query(self, cypher: str, **params):
        gid = params.get("group_id")
        if gid and "DETACH DELETE" in cypher:
            self.dropped_groups.append(gid)
            for k in [u for u, v in self.episodes.items() if v["group_id"] == gid]:
                self.episodes.pop(k, None)


def test_graphiti_adapter_bitemporal_search_provenance_and_erasure():
    engine = FakeGraphitiEngine()
    model = GraphitiModel(graphiti_instance=engine)
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    svc = build_services(
        ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
        queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
        debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
        memory_types={"graphiti": {"enabled": True, "options": {"include_invalidated": True}}},
        extra_models=[model])

    [r] = _write(svc, ASSIST, _item("transcript.ambient", "m1", [
        _msg("a", "user", 0, "项目旧预算定在 50 万"),
        _msg("b", "participant", 1, "项目新预算调整为 80 万", sender={"id": "s1", "person_id": "p_3"}),
    ], thread="mtg"))
    _run(clock, queue)
    assert len(engine.episodes) == 1

    pkg = svc.context.query(ASSIST, ContextQueryRequest.model_validate({
        "query": "预算", "memory_types": ["graphiti"], "include_segments": True}))
    [m] = pkg["sections"][0]["memories"]
    hits = m["data"]["hits"]
    assert len(hits) == 2
    assert any("superseded" in h["text"] for h in hits)
    assert any("valid since 2026-11-10" in h["text"] for h in hits)
    assert all(h["segments"] for h in hits) and len(pkg["segments"]) == 1

    # 密级收紧：remove_episode 从旧 group_id 精确移除
    [old_ep] = list(engine.episodes)
    svc.items.set_visibility(ASSIST, r["item_id"], SetVisibilityRequest(visibility="once"))
    _run(clock, queue)
    assert old_ep not in engine.episodes and len(engine.episodes) == 1

    # 注销：按 group_id 清空
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    assert engine.episodes == {} and engine.dropped_groups
    model.close()


def test_graphiti_missing_dependency_and_option_validation(monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: None if name == "graphiti_core" else real(name, *a))
    with pytest.raises(ValueError, match=r'pip install "kristal\[graphiti\]"'):
        default_registries(None, memory_types={"graphiti": {"enabled": True}}, extra_models=[GraphitiModel()])


def test_graphiti_real_bridges_with_kristal_models():
    """安装了 kristal[graphiti] 时，校验真实的 graphiti_core 抽象基类桥接（LLM 阶段、向量化、精排）。"""
    pytest.importorskip("graphiti_core")
    import asyncio
    from pydantic import BaseModel
    from graphiti_core.prompts.models import Message
    from kristal.infrastructure.llm.retrieval import MockEmbedder, MockReranker
    from kristal.infrastructure.memory_frameworks.graphiti import _build_bridges

    class SampleSchema(BaseModel):
        summary: str
        count: int

    gen = MockGenerator()
    llm, emb, ce = _build_bridges(gen, MockEmbedder(64), MockReranker())

    async def check():
        res = await llm.generate_response(
            [Message(role="system", content="Extract JSON."), Message(role="user", content="hello")],
            response_model=SampleSchema,
        )
        assert res == {"summary": "", "count": 0}
        assert "graphiti.extract" in gen.calls
        vec = await emb.create("测试向量")
        batch = await emb.create_batch(["第一段", "第二段"])
        assert len(vec) == 64 and len(batch) == 2 and len(batch[0]) == 64
        ranked = await ce.rank("西湖酒店", ["无关内容", "预订西湖酒店"])
        assert ranked[0][0] == "预订西湖酒店" and ranked[0][1] >= ranked[1][1]

    asyncio.run(check())


# ---------------- 4. Mem0 HTTP 远端服务模式 ----------------

def test_mem0_http_mode_works_without_local_qdrant_and_supports_cluster(tmp_path):
    store: dict[str, dict[str, dict[str, Any]]] = {}
    seq = 0

    def handle(req: httpx.Request) -> httpx.Response:
        nonlocal seq
        path = req.url.path
        if req.method == "POST" and path == "/memories":
            body = json.loads(req.content.decode())
            uid = body["user_id"]
            ids = []
            for m in body["messages"]:
                seq += 1
                mid = f"hm_{seq}"
                store.setdefault(uid, {})[mid] = {"id": mid, "memory": m["content"],
                                                  "metadata": body.get("metadata") or {},
                                                  "created_at": datetime.now(timezone.utc).isoformat()}
                ids.append({"id": mid})
            return httpx.Response(200, json={"results": ids})
        if req.method == "POST" and path == "/search":
            body = json.loads(req.content.decode())
            uid = (body.get("filters") or {}).get("user_id") or body.get("user_id")
            q = body["query"]
            hits = [{**v, "score": 0.9} for v in store.get(uid, {}).values() if q in v["memory"]]
            return httpx.Response(200, json={"results": hits})
        if req.method == "DELETE" and path.startswith("/memories/"):
            mid = path.rsplit("/", 1)[-1]
            for ns_map in store.values():
                ns_map.pop(mid, None)
            return httpx.Response(200, json={"deleted": True})
        if req.method == "DELETE" and path == "/memories":
            uid = req.url.params.get("user_id")
            store.pop(uid, None)
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404)

    http_cli = httpx.Client(transport=httpx.MockTransport(handle))
    # shared=True（多实例集群模式）下 HTTP 模式无需本地 qdrant 即可直接通过校验并工作
    model = Mem0Model(tmp_path / "unused", shared=True, secret={"M0_KEY": "k"}.get, http_client=http_cli)
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    svc = build_services(
        ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
        queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
        debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
        memory_types={"mem0": {"enabled": True, "options": {
            "mode": "http", "base_url": "http://mem0.local:8080", "api_key_env": "M0_KEY"}}},
        extra_models=[model])
    assert model.stages == ()                                               # HTTP 模式不强制声明本地 mem0.extract 阶段
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "明天飞东京开会")]))
    _run(clock, queue)
    pkg = svc.context.query(ASSIST, ContextQueryRequest.model_validate({"query": "东京", "memory_types": ["mem0"]}))
    [m] = pkg["sections"][0]["memories"]
    assert "东京" in m["content"] and m["sources"]
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    assert store == {}
    model.close()
