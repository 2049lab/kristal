"""适配层的单测：OpenAI 兼容客户端（重试、限速、拒绝、请求头）、Redis 上的短期状态（令牌、票据、nonce、去重、锁、计数、
说话人缓存、比对单）。Redis 用 KRISTAL_TEST_REDIS_URL 指向的真实实例（锁要 Lua），没设时用 fakeredis 跑不需要 Lua 的部分。"""

from __future__ import annotations

import json
import os
import time
import uuid

import httpx
import pytest

from kristal.domain.ports import GenerationError, RateLimited
from kristal.infrastructure.llm.gemini import (GEMINI_DEFAULT_BASE_URL, GeminiClient, gemini_generate_url,
                                               parse_gemini_response, to_gemini_payload)
from kristal.infrastructure.llm.openai_compat import Endpoint, OpenAICompatClient, Rejected


# ---------------------------------------------------------------- OpenAI 兼容客户端

def _client(handler, **ep):
    e = Endpoint(base_url="http://llm/v1", api_key="k", max_retries=2, timeout_seconds=5, **ep)
    c = OpenAICompatClient(e, client=httpx.Client(transport=httpx.MockTransport(handler)))
    return c


def _ok(text='{"a": 1}'):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 3, "completion_tokens": 2}})


BODY = {"model": "m", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]}
KW = dict(task="t", stage="s", entry="e", trace="-")


def test_llm_client_sends_auth_and_extra_headers_and_returns_text():
    seen = []

    def handler(req):
        seen.append(req)
        return _ok()

    c = _client(handler, auth_header="api-key", extra_headers=(("x-app", "demo"),))
    assert c.complete(BODY, **KW) == '{"a": 1}'
    req = seen[0]
    assert req.url.path == "/v1/chat/completions" and req.headers["api-key"] == "k" and req.headers["x-app"] == "demo"
    assert "authorization" not in req.headers and json.loads(req.content)["model"] == "m"
    bearer = []
    _client(lambda r: bearer.append(r) or _ok()).complete(BODY, **KW)
    assert bearer[0].headers["authorization"] == "Bearer k"


def test_llm_client_retries_server_errors_then_succeeds(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503, text="busy") if len(calls) < 3 else _ok()

    assert _client(handler).complete(BODY, **KW) == '{"a": 1}' and len(calls) == 3


def test_llm_client_gives_up_on_persistent_errors_and_does_not_retry_rejections(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = []
    with pytest.raises(GenerationError):
        _client(lambda r: calls.append(1) or httpx.Response(500)).complete(BODY, **KW)
    assert len(calls) == 3                                   # 1 次 + 2 次重试
    calls.clear()
    with pytest.raises(Rejected):
        _client(lambda r: calls.append(1) or httpx.Response(400, json={"error": "bad"})).complete(BODY, **KW)
    assert len(calls) == 1                                   # 4xx 不重试
    with pytest.raises(RateLimited):                         # 一直 429：交给任务延迟重投
        _client(lambda r: httpx.Response(429)).complete(BODY, **KW)

    def boom(req):
        raise httpx.ConnectError("down")

    with pytest.raises(GenerationError):
        _client(boom).complete(BODY, **KW)


def test_llm_client_rejects_bad_endpoints():
    with pytest.raises(ValueError):
        OpenAICompatClient(Endpoint(base_url="", api_key="k"))
    with pytest.raises(ValueError):
        OpenAICompatClient(Endpoint(base_url="http://x", api_key="k", auth_header="basic"))
    with pytest.raises(ValueError):
        GeminiClient(Endpoint(base_url="", api_key="k"))
    with pytest.raises(ValueError):
        GeminiClient(Endpoint(base_url="http://x", api_key="k", auth_header="basic"))


# ---------------------------------------------------------------- Google GenAI 原生客户端

def _gemini_client(handler, base_url=GEMINI_DEFAULT_BASE_URL, auth_header="x-goog-api-key", **ep):
    e = Endpoint(base_url=base_url, api_key="gk", auth_header=auth_header, max_retries=2, timeout_seconds=5, **ep)
    return GeminiClient(e, client=httpx.Client(transport=httpx.MockTransport(handler)))


def _gemini_ok(text='{"a": 1}', thought=None, finish="STOP", cand_tokens=4, thought_tokens=None):
    parts = ([] if thought is None else [{"text": thought, "thought": True}]) + [
        {"text": text, "thoughtSignature": "sig-1"}
    ]
    usage = {"promptTokenCount": 5, "totalTokenCount": 5 + (cand_tokens or 0) + (thought_tokens or 0)}
    if cand_tokens is not None:
        usage["candidatesTokenCount"] = cand_tokens
    if thought_tokens is not None:
        usage["thoughtsTokenCount"] = thought_tokens
    return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": parts},
                                                     "finishReason": finish}],
                                     "usageMetadata": usage})


def test_gemini_url_and_payload_conversion_align_with_official_spec():
    assert gemini_generate_url(GEMINI_DEFAULT_BASE_URL, "gemini-2.5-flash") == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )
    assert gemini_generate_url("https://gateway.example.com/genai/v1beta/", "models/gemini-2.5-pro") == (
        "https://gateway.example.com/genai/v1beta/models/gemini-2.5-pro:generateContent"
    )
    assert gemini_generate_url("https://aiplatform.googleapis.com/v1beta1/publishers/google/models", "gemini-2.5-pro") == (
        "https://aiplatform.googleapis.com/v1beta1/publishers/google/models/gemini-2.5-pro:generateContent"
    )
    with pytest.raises(ValueError):
        gemini_generate_url("", "gemini-2.5-flash")

    payload = to_gemini_payload({
        "model": "gemini-2.5-flash",
        "stream": False,
        "temperature": 0.4,
        "max_tokens": 4096,
        "top_p": 0.9,
        "response_mime_type": "application/json",
        "reasoning_effort": "low",
        "include_thoughts": True,
        "safety_settings": [{"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_ONLY_HIGH"}],
        "cached_content": "cachedContents/abc",
        "messages": [
            {"role": "system", "content": "只输出 JSON"},
            {"role": "user", "content": [
                {"type": "text", "text": "第一段"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
                {"type": "image_url", "image_url": {"url": "https://storage.example.com/pic.webp?sig=1"}},
                {"type": "video_url", "video_url": {"url": "https://storage.example.com/clip.mp4?sig=2"}},
                {"type": "input_audio", "input_audio": {"data": "https://storage.example.com/voice.m4a?sig=3", "format": "m4a"}},
                {"type": "input_audio", "input_audio": {"data": b"wavbytes", "format": "wav"}},
            ]},
            {"role": "user", "content": "补充一句"},
            {"role": "assistant", "content": '{"bad": 1}'},
            {"role": "user", "content": "请修正"},
        ],
    })
    assert set(payload) == {"contents", "systemInstruction", "generationConfig", "safetySettings", "cachedContent"}
    assert payload["systemInstruction"] == {"parts": [{"text": "只输出 JSON"}]}
    assert [c["role"] for c in payload["contents"]] == ["user", "model", "user"]  # 连续 user 自动合并，保持严格交替
    u0 = payload["contents"][0]["parts"]
    assert u0[0] == {"text": "第一段"} and u0[-1] == {"text": "补充一句"}
    assert u0[1] == {"inlineData": {"mimeType": "image/png", "data": "QUJD"}}
    assert u0[2] == {"fileData": {"mimeType": "image/webp", "fileUri": "https://storage.example.com/pic.webp?sig=1"}}
    assert u0[3] == {"fileData": {"mimeType": "video/mp4", "fileUri": "https://storage.example.com/clip.mp4?sig=2"}}
    assert u0[4] == {"fileData": {"mimeType": "audio/mp4", "fileUri": "https://storage.example.com/voice.m4a?sig=3"}}
    assert u0[5]["inlineData"]["mimeType"] == "audio/wav"
    assert payload["generationConfig"] == {
        "temperature": 0.4,
        "maxOutputTokens": 4096,
        "topP": 0.9,
        "responseMimeType": "application/json",
        "thinkingConfig": {"thinkingLevel": "LOW", "includeThoughts": True},
    }
    assert payload["cachedContent"] == "cachedContents/abc"

    # 显式 thinkingConfig 优先于简写；thinking disabled / reasoning_effort=none 映射为 thinkingBudget=0
    p_explicit = to_gemini_payload({
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "high",
        "thinking_config": {"thinking_budget": 1024, "include_thoughts": False},
    })
    assert p_explicit["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 1024, "includeThoughts": False}
    for off_cfg in ({"reasoning_effort": "none"}, {"thinking": {"type": "disabled"}}):
        p_off = to_gemini_payload({"messages": [{"role": "user", "content": "hi"}], **off_cfg})
        assert p_off["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_gemini_client_auth_thoughts_retries_and_safety_blocks(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    seen = []

    def ok_handler(req):
        seen.append(req)
        return _gemini_ok('{"x": 42}', thought="先想一下", thought_tokens=9)

    body = {"model": "gemini-2.5-flash", "temperature": 0.2, "max_tokens": 512, "messages": BODY["messages"]}
    assert _gemini_client(ok_handler, extra_headers=(("x-app", "demo"),)).complete(body, **KW) == '{"x": 42}'
    req = seen[0]
    assert str(req.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    assert req.headers["x-goog-api-key"] == "gk" and req.headers["x-app"] == "demo"
    assert "authorization" not in req.headers and "model" not in json.loads(req.content)

    # 网关要求 Bearer 认证头时可显式切换
    bearer_seen = []
    _gemini_client(lambda r: bearer_seen.append(r) or _gemini_ok(), auth_header="bearer").complete(body, **KW)
    assert bearer_seen[0].headers["authorization"] == "Bearer gk" and "x-goog-api-key" not in bearer_seen[0].headers

    # 思考中途耗尽 maxOutputTokens（无 candidatesTokenCount）仍能准确核算 completion_tokens 与 length
    txt, reason, finish, usage, thought_tok = parse_gemini_response(
        _gemini_ok("", thought="思考未完", finish="MAX_TOKENS", cand_tokens=None, thought_tokens=512).json()
    )
    assert (txt, reason, finish, usage["completion_tokens"], thought_tok) == ("", "思考未完", "length", 512, 512)

    # 503 与空 candidates 退避重试后成功；429 抛 RateLimited；400 与安全策略阻断抛 Rejected 不重试
    calls = []
    flaky = _gemini_client(lambda r: calls.append(1) or (
        httpx.Response(503) if len(calls) == 1 else
        httpx.Response(200, json={"candidates": []}) if len(calls) == 2 else _gemini_ok()
    ))
    assert flaky.complete(body, **KW) == '{"a": 1}' and len(calls) == 3

    with pytest.raises(RateLimited):
        _gemini_client(lambda r: httpx.Response(429)).complete(body, **KW)

    for bad_resp in (
        httpx.Response(400, json={"error": {"message": "bad"}}),
        httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
        httpx.Response(200, json={"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}]}),
    ):
        attempts = []
        with pytest.raises(Rejected):
            _gemini_client(lambda r, resp=bad_resp: attempts.append(1) or resp).complete(body, **KW)
        assert len(attempts) == 1


# ---------------------------------------------------------------- Redis 上的短期状态

@pytest.fixture()
def redis():
    from kristal.infrastructure.clients.redis import Redis
    url = os.environ.get("KRISTAL_TEST_REDIS_URL")
    r = Redis(url=url or "redis://fake", prefix="kt" + uuid.uuid4().hex[:6])
    if not url:
        import fakeredis
        r._client = fakeredis.FakeRedis()
    r.real = bool(url)
    yield r
    if url:
        for k in r.client.scan_iter(r.prefix + ":*"):
            r.client.delete(k)
    r.close()


def test_redis_tokens_tickets_nonces(redis):
    from kristal.domain.models import Ticket, TokenRecord
    from kristal.infrastructure.storage.redis_kv import RedisNonceRepo, RedisTicketRepo, RedisTokenRepo
    tokens = RedisTokenRepo(redis)
    tokens.save(TokenRecord("tok_1", "app", "d", "u", ["items:read"], time.time() + 60, "x"))
    assert tokens.get("tok_1").scopes == ["items:read"] and tokens.get("tok_x") is None
    tokens.delete_user("d", "u")
    assert tokens.get("tok_1") is None
    nonces = RedisNonceRepo(redis)
    assert nonces.claim("ak:n1", 60) and not nonces.claim("ak:n1", 60) and nonces.claim("ak:n2", 60)
    tickets = RedisTicketRepo(redis)
    for i in range(2):
        tickets.save(Ticket(f"tk_{i}", "rd_1", "d", "u", "reader", "owner", "media", "recording.meeting", ["itm_1"],
                            "memory", time.time() + 60))
    assert tickets.get("tk_0").read_id == "rd_1" and [t.ticket_id for t in tickets.group("rd_1")] == ["tk_0", "tk_1"]
    tickets.delete_user("d", "u")
    assert tickets.get("tk_0") is None


def test_redis_dedup_counter_and_lock(redis):
    from kristal.infrastructure.storage.redis_kv import RedisCounter, RedisDedup, RedisLocker
    dd = RedisDedup(redis)
    assert dd.claim("k", 60, "trace-1") and not dd.claim("k", 60, "trace-2") and dd.holder("k") == "trace-1"
    dd.release("k")
    assert dd.claim("k", 60) and not dd.done("k")
    dd.mark_done("k", 60)
    assert dd.done("k")
    cnt = RedisCounter(redis)
    assert [cnt.incr("c", 60) for _ in range(3)] == [1, 2, 3] and cnt.incr("c", 60, 5) == 8
    cnt.reset("c")
    assert cnt.incr("c", 60) == 1
    if not redis.real:
        pytest.skip("锁用 Lua 脚本：要真实 Redis（KRISTAL_TEST_REDIS_URL）")
    locker = RedisLocker(redis)
    lock = locker.acquire("obj", 30)
    assert lock is not None and locker.acquire("obj", 30) is None     # 同一对象互斥
    assert lock.renew()
    lock.release()
    other = locker.acquire("obj", 30)
    assert other is not None
    lock.release()                                                    # 旧锁的持有者放不掉别人的锁
    assert locker.acquire("obj", 30) is None
    other.release()


def test_redis_binding_cache_and_identifications(redis):
    from kristal.domain.graph.bindings import SpeakerBinding, binding_key
    from kristal.infrastructure.storage.redis_kv import RedisBindingCache, RedisIdentificationRepo
    cache = RedisBindingCache(redis)
    assert cache.get("d", "u", "app", "th") is None
    b = SpeakerBinding(binding_key("d", "u", "app", "th", "spk1"), "d", "u", "app", "th", "spk1", "p_1", True,
                       "itm_1", 1, 1, 1)
    cache.put("d", "u", "app", "th", {"spk1": b})
    got = cache.get("d", "u", "app", "th")
    assert got is not None and got["spk1"].person_id == "p_1"
    ids = RedisIdentificationRepo(redis)
    ids.scene_put("d", "u", "th", {"a:spk1": {"person_id": "p_1"}}, 60)
    assert ids.scene_get("d", "u", "th")["a:spk1"]["person_id"] == "p_1"
    ids.delete_user("d", "u")
    assert ids.scene_get("d", "u", "th") == {}


def test_redis_queue_reclaims_on_a_real_redis(redis):
    """真实 Redis：一个消费者拉走消息后进程没了（不确认），超过认领时间后另一个实例的搬运线程认领、重新入队，被处理一次。"""
    if not redis.real:
        pytest.skip("要真实 Redis（KRISTAL_TEST_REDIS_URL）")
    import threading

    from kristal.domain.models import Lane
    from kristal.domain.ports import Task
    from kristal.infrastructure.tasks.redis import GROUP, RedisTaskQueue
    dead = RedisTaskQueue(redis, claim_idle_seconds=1)
    dead.send(Task("item.process", {}, "lost", Lane.RT))
    got = redis.client.xreadgroup(GROUP, "dead-consumer", {dead.stream("rt"): ">"}, count=10)
    assert len(got[0][1]) == 1                                         # 被拉走了，但永远不会确认
    seen, ev = [], threading.Event()
    alive = RedisTaskQueue(redis, claim_idle_seconds=1, block_ms=200, move_interval_seconds=0.2)
    alive.consume("rt", lambda t: (seen.append(t.dedup), ev.set()), 1)
    try:
        assert ev.wait(15), "超时没被认领"
    finally:
        alive.close()
    assert seen == ["lost"] and alive.pending("rt") == 0


def test_deadlock_retry_redoes_only_deadlocks(monkeypatch):
    from kristal.infrastructure.storage.mysql.common import deadlock_retry
    monkeypatch.setattr(time, "sleep", lambda s: None)

    class Deadlock(Exception):
        def __init__(self, code):
            super().__init__(code, "Deadlock found")

    calls = []

    @deadlock_retry
    def flaky(n):
        calls.append(1)
        if len(calls) < n:
            raise Deadlock(1213)
        return "ok"

    assert flaky(3) == "ok" and len(calls) == 3
    calls.clear()
    with pytest.raises(Deadlock):
        flaky(10)                                   # 最多 4 次
    assert len(calls) == 4

    @deadlock_retry
    def other():
        calls.append(1)
        raise Deadlock(1062)

    calls.clear()
    with pytest.raises(Deadlock):
        other()
    assert len(calls) == 1                          # 别的错误不重试


# ---------------------------------------------------------------- 向量、精排的 HTTP 客户端

def _ep():
    return Endpoint(base_url="http://emb/v1", api_key="k", max_retries=1, timeout_seconds=5)


def test_embedder_batches_orders_and_checks_dimensions(monkeypatch):
    from kristal.infrastructure.llm.retrieval import OpenAIEmbedder
    monkeypatch.setattr(time, "sleep", lambda s: None)
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        rows = [{"index": i, "embedding": [float(i)] * 4} for i in range(len(body["input"]))][::-1]  # 乱序返回
        return httpx.Response(200, json={"data": rows})

    e = OpenAIEmbedder(_ep(), "m", 4, query_instruct="find memories", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = e.embed([f"t{i}" for i in range(20)])
    assert len(out) == 20 and [len(b["input"]) for b in seen] == [16, 4]          # 每批最多 16 段
    assert out[0] == [0.0] * 4 and out[1] == [1.0] * 4                             # 按 index 排回原顺序
    assert seen[0]["dimensions"] == 4 and seen[0]["model"] == "m"
    e.embed(["我妈身体怎么样"], query=True)
    assert seen[-1]["input"][0].startswith("Instruct: find memories\nQuery: ")      # 问题带任务说明
    bad = OpenAIEmbedder(_ep(), "m", 8, client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(GenerationError):
        bad.embed(["x"])                                                            # 维度不对


def test_reranker_formats_and_clamps_scores():
    from kristal.infrastructure.llm.retrieval import HttpReranker
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(200, json={"results": [{"index": 1, "relevance_score": 1.7},
                                                     {"index": 0, "relevance_score": -0.2}]})

    cli = httpx.Client(transport=httpx.MockTransport(handler))
    assert HttpReranker(_ep(), "r", client=cli).score("q", ["a", "b"]) == [0.0, 1.0]
    assert seen[-1]["documents"] == ["a", "b"] and seen[-1]["top_n"] == 2
    HttpReranker(_ep(), "r", instruct="judge", client=cli, format="objects").score("q", ["a", "b"])
    assert seen[-1]["documents"] == [{"id": "0", "text": "a"}, {"id": "1", "text": "b"}]
    assert seen[-1]["instruct"] == "judge" and seen[-1]["return_documents"] is False
    assert HttpReranker(_ep(), "r", client=cli).score("q", []) == []


def test_build_retrieval_clients_from_config():
    from kristal.infrastructure.llm.retrieval import RetrievalConfigError, build_embedder, build_reranker
    secret = {"KEY": "sk"}.get
    raw = {"embedding": {"base_url": "http://x/v1", "api_key_env": "KEY", "model": "text-embedding-3-small",
                         "dimensions": 512},
           "rerank": {"base_url": "http://x/v1", "api_key_env": "KEY", "model": "rerank-v1", "format": "objects"}}
    emb, rr = build_embedder(raw, secret), build_reranker(raw, secret)
    assert emb.dim == 512 and emb.model == "text-embedding-3-small" and rr.format == "objects"
    assert build_embedder({}, secret) is None and build_reranker({}, secret) is None      # 没配：不走语义检索 / 精排
    with pytest.raises(RetrievalConfigError):
        build_embedder({"embedding": {**raw["embedding"], "dim": 8}}, secret)              # 写错字段名：启动即报错
    with pytest.raises((RetrievalConfigError, ValueError)):
        build_embedder({"embedding": {**raw["embedding"], "api_key_env": "MISSING"}}, secret)   # 密钥没配
