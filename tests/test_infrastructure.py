"""基础设施层：签名算法、mock 数据加载、MySQL / Redis / S3 / Milvus 连接层（离线部分）。"""

import hashlib
from pathlib import Path

import pytest

from kristal.infrastructure import signing
from kristal.infrastructure.mock.seed import load_seed
from kristal.application.container import memory_context

ROOT = Path(__file__).resolve().parents[1]


def test_signing_roundtrip_and_encoding():
    params = [("keys", "github.username,github.email"), ("a", "x y")]
    assert signing.canonical_query(params) == "a=x%20y&keys=github.username%2Cgithub.email"
    canon = signing.canonical_string("get", "/v1/memories", params, "u1", "1700000000", "n1", b"")
    assert canon.split("\n")[0] == "GET" and canon.endswith(hashlib.sha256(b"").hexdigest())
    sig = signing.sign("sk", canon)
    assert signing.verify("sk", canon, sig) and not signing.verify("sk2", canon, sig)


def test_seed_loads_mock_data():
    ctx = memory_context("http://test")
    summary = load_seed(ctx, ROOT / "tests" / "fixtures" / "mock_data")
    assert {a.app_id for a in ctx.apps.list()} == {"recorder", "assistant", "wearable"} and summary.items == 6
    assert ctx.apps.get_key("ak_mock_assistant").app_id == "assistant"
    assert ctx.items.get("demo", "u_alice", "itm_201").kind == "conversation"
    assert ctx.items.get("demo", "u_alice", "itm_101").processing == {"segmenting": "skipped"}
    repo = ctx.people.repo
    assert repo.me("demo", "u_alice").person_id == "p_1" and repo.me("demo", "u_bob").person_id == "p_101"
    assert repo.attributions_of_items("demo", "u_alice", ["itm_101"]) and repo.samples_of("demo", "u_alice", ["p_3"])
    assert ctx.types.get("media/audio") is not None and ctx.types.get("media/recording.meeting") is None
    b = ctx.blobs.get("blob_101")
    assert hashlib.sha256(ctx.blob_storage.read(b)).hexdigest() == b.sha256
    load_seed(ctx, ROOT / "tests" / "fixtures" / "mock_data")  # 重复加载结果相同
    assert len(ctx.items.of_user("demo", "u_alice")) == 5


def test_seed_missing_dir_is_empty(tmp_path):
    ctx = memory_context("http://test")
    load_seed(ctx, tmp_path / "nope")
    assert not ctx.apps.list()


# ---------------- 连接层（全部离线：构造不触网，签名 URL 是本地计算） ----------------

def test_redis_key_prefix_and_escaping():
    from kristal.infrastructure.clients.redis import Redis, make_key
    assert make_key("kristal", "ticket", "tk_1") == "kristal:ticket:tk_1"
    # 段内的 : 和 % 被转义，不同的段组合拼不出同一个键
    assert make_key("k", "a:b", "c") != make_key("k", "a", "b:c")
    assert make_key("k", "50%:x") == "k:50%25%3Ax"
    r = Redis(url="redis://localhost:6379/0")
    assert r.key("x") == "kristal:x" and r._client is None  # 构造不触网
    assert Redis(url="redis://h", prefix="dev").key("x") == "dev:x"


def test_mysql_table_prefix_and_lazy():
    import pytest
    from kristal.infrastructure.clients.mysql import MySQL, blob_of, blob_param
    db = MySQL(host="h", port=1, user="u", password="p", database="d")
    assert db.table("items") == "`kristal_items`" and db._engine is None  # 构造不建连接池
    for bad in ("Items", "x;drop", "", "1a", "a-b"):
        with pytest.raises(ValueError):
            db.table(bad)
    assert blob_of(blob_param(b"\x00\xff")) == b"\x00\xff" and blob_param(None) is None


def test_s3_keys_and_presign_offline():
    """签名是本地计算：内网 / 外网两个域名、virtual 寻址、SigV4；key 统一加前缀，拒绝 ..。"""
    from kristal.infrastructure.clients.s3 import S3
    o = S3(access_key="ak", secret_key="sk", bucket="bkt", endpoint="s3.internal.example.com",
            public_endpoint="https://s3.example.com", region="us-east-1", prefix="pc/mem/test")
    assert o.prefix == "pc/mem/test/" and o.object_key("blobs", "/u1/", "b1") == "pc/mem/test/blobs/u1/b1"
    with pytest.raises(ValueError):
        o.object_key("blobs", "../x")
    url, headers = o.presign_put("pc/mem/test/blobs/b1", "audio/mp4", expires=10)
    assert headers == {"Content-Type": "audio/mp4"}
    assert url.startswith("https://bkt.s3.example.com/pc/mem/test/blobs/b1?")  # 签给调用方用外网域名
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "X-Amz-Expires=60" in url  # 有效期不低于 60 秒
    inner = o.presign_get_internal("k1")
    assert inner.startswith("https://bkt.s3.internal.example.com/k1?")
    path = S3(access_key="a", secret_key="b", bucket="bkt", endpoint="e.example.com", region="r", addressing="path")
    assert path.presign_get("k").startswith("https://e.example.com/bkt/k?") and path.public_endpoint == "https://e.example.com"
    with pytest.raises(ValueError):
        S3(access_key="a", secret_key="b", bucket="", endpoint="e", region="r")

def test_milvus_collection_naming():
    import pytest
    from kristal.infrastructure.clients.milvus import Milvus
    m = Milvus(uri="http://x:1")
    assert m.collection("memories") == "kristal_memories" and m._client is None
    with pytest.raises(ValueError):
        m.collection("Mem-1")


def test_build_infra_disabled_by_default_and_secrets_hidden():
    import redis as redis_lib
    from kristal.starter.config import Settings
    from kristal.starter.infra import build_infra
    off = build_infra(Settings(_env_file=None))
    assert off.enabled() == {"mysql": False, "redis": False, "s3": False, "milvus": False}
    s = Settings(_env_file=None, mysql_host="h", mysql_password="pw-xyz", redis_url="redis://h:6379/0", s3_bucket="b",
                 s3_endpoint="e", s3_access_key="ak", s3_secret_key="sk-xyz", milvus_uri="http://m:1",
                 milvus_password="mv-xyz", worker_concurrency_heavy_rt=32, worker_concurrency_heavy_bulk=16)
    on = build_infra(s)
    assert all(on.enabled().values())
    assert on.redis.max_connections == (4 + 2 + 32 + 16) * 3 + 64
    assert isinstance(on.redis.client.connection_pool, redis_lib.BlockingConnectionPool)
    assert not any(secret in repr(s) for secret in ("pw-xyz", "sk-xyz", "mv-xyz"))  # SecretStr 不泄露
    on.close()


def _fake_redis(prefix="t"):
    import fakeredis
    from kristal.infrastructure.clients.redis import Redis
    r = Redis(url="redis://fake", prefix=prefix)
    r._client = fakeredis.FakeRedis()
    return r


def test_redis_queue_routes_by_pool_and_delays():
    """池 × 车道四个队列：T4（heavy 池）进 heavy-rt / heavy-bulk；延迟任务先进有序集合，到期才搬进 stream，只搬一次。"""
    import time
    from kristal.domain.models import Lane, Pool
    from kristal.domain.ports import Task
    from kristal.infrastructure.tasks.redis import RedisTaskQueue
    r = _fake_redis()
    q = RedisTaskQueue(r)
    assert q.stream("rt") == "t:queue:{rt}" and q.delayed("heavy-rt") == "t:queue:{heavy-rt}:delayed"
    t1 = Task("item.process", {}, "i", Lane.RT)
    t4 = Task("memory.build", {}, "b", Lane.RT, pool=Pool.HEAVY)
    t4b = Task("memory.build", {}, "b2", Lane.BULK, pool=Pool.HEAVY)
    q.send_many([t1, t4, t4b])
    q.send(t4, 30)
    c = r.client
    assert [c.xlen(q.stream(x)) for x in ("rt", "bulk", "heavy-rt", "heavy-bulk")] == [1, 0, 1, 1]
    assert c.zcard(q.delayed("heavy-rt")) == 1 and q.pending("heavy-rt") == 2
    now = int(time.time() * 1000)
    assert q.move_due("heavy-rt", now) == 0  # 还没到期
    assert q.move_due("heavy-rt", now + 31_000) == 1 and q.move_due("heavy-rt", now + 31_000) == 0
    assert c.xlen(q.stream("heavy-rt")) == 2 and c.zcard(q.delayed("heavy-rt")) == 0
    # 旧消息体没有 pool：按 main 读；新消息体往返不丢 pool
    body = t1.to_body()
    body.pop("pool")
    assert Task.from_body(body).pool is Pool.MAIN and Task.from_body(t4.to_body()).queue == "heavy-rt"


def test_redis_queue_consumes_retries_and_acks(monkeypatch):
    """消费线程逐条处理并确认（确认后删除，stream 里只留在途的）；失败的确认掉、延迟重投一张 attempt + 1 的。"""
    import threading
    from kristal.domain.models import Lane
    from kristal.domain.ports import Task
    from kristal.infrastructure.tasks import redis as rq
    monkeypatch.setattr(rq, "RETRY_DELAY_SECONDS", 0.01)
    r = _fake_redis()
    q = rq.RedisTaskQueue(r, block_ms=20, move_interval_seconds=0.02)
    seen, done = [], threading.Event()

    def handler(task):
        seen.append((task.dedup, task.attempt))
        if task.dedup == "bad" and task.attempt == 0:
            raise RuntimeError("boom")
        if len(seen) == 3:
            done.set()

    q.send_many([Task("item.process", {}, "ok", Lane.RT), Task("item.process", {}, "bad", Lane.RT)])
    q.consume("rt", handler, 2)
    try:
        assert done.wait(5), seen
    finally:
        q.close()
    assert sorted(seen) == [("bad", 0), ("bad", 1), ("ok", 0)]
    assert q.pending("rt") == 0  # 都确认并删掉了


def test_redis_queue_reclaims_unacked_messages():
    """处理它的进程没了（拉走后一直没确认）：超过 claim_idle 由别的实例认领、重新入队一份，旧的确认掉。"""
    from kristal.domain.models import Lane
    from kristal.domain.ports import Task
    from kristal.infrastructure.tasks.redis import GROUP, RedisTaskQueue
    r = _fake_redis()
    q = RedisTaskQueue(r, claim_idle_seconds=0)
    q.send(Task("item.process", {}, "x", Lane.RT))
    stream = q.stream("rt")
    got = r.client.xreadgroup(GROUP, "dead-consumer", {stream: ">"}, count=10)
    assert len(got[0][1]) == 1 and r.client.xpending(stream, GROUP)["pending"] == 1
    assert q.reclaim("rt") == 1
    assert r.client.xpending(stream, GROUP)["pending"] == 0 and r.client.xlen(stream) == 1  # 新的一份等着被消费
    fresh = r.client.xreadgroup(GROUP, "alive", {stream: ">"}, count=10)
    assert Task.from_body(__import__("json").loads(fresh[0][1][0][1][b"b"])).dedup == "x"


def test_extract_json_takes_first_object():
    from kristal.infrastructure.llm.openai_compat import extract_json
    assert extract_json('说明：\n```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('{"a": 1}\n{"b": 2}') == {"a": 1}
    with pytest.raises(ValueError):
        extract_json("没有对象")


def _llm_file(tmp_path, cfg):
    import json as _json
    p = tmp_path / "llm.json"
    p.write_text(_json.dumps(cfg), encoding="utf-8")
    return p


class _FakeClient:
    """代替 OpenAICompatClient：记下请求体，按顺序返回预设的输出。"""
    made: list = []

    def __init__(self, ep):
        self.ep, self.bodies, self.replies = ep, [], ['{"ok": 1}']
        _FakeClient.made.append(self)

    def complete(self, body, *, task, stage, entry, trace, timeout=None, max_retries=None, fix_round=0):
        self.bodies.append(body)
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


_EP = {"base_url": "http://x", "api_key_env": "K1", "auth_header": "api-key"}
_SPEC_KW = dict(system="s", render=lambda p: "u", parse=lambda o, p: o, mock=lambda p: {"mock": True},
                temperature=0.3, max_tokens=10)


def test_router_picks_model_by_exact_stage_and_layers_params(tmp_path):
    """阶段精确匹配选模型；优先级 阶段 > 模型 > 提示词；extra_body 逐层合并；base 继承；同连接同模型共用客户端。"""
    from kristal.domain.ports import PromptSpec
    from kristal.infrastructure.llm.router import ModelRouter
    _FakeClient.made = []
    path = _llm_file(tmp_path, {
        "models": {
            "big": {**_EP, "model": "big-1", "temperature": 1, "max_tokens": 500, "extra_body": {"thinking": "on"}},
            "big-fast": {"base": "big", "extra_body": {"thinking": "off"}},
            "small": {**_EP, "api_key_env": "K2", "model": "small-1"},
            "fake": {"provider": "mock"}},
        "stages": {
            "a.write": {"model": "big", "extra_body": {"effort": "low"}, "max_tokens": 900},
            "a.fast": {"model": "big-fast"},
            "b.read": {"model": "small", "temperature": 0.2},
            "c.mock": {"model": "fake"}}})
    r = ModelRouter.from_file(path, {"K1": "k1", "K2": "k2"}.get, client_factory=_FakeClient)
    spec = lambda stage: PromptSpec(name="t", stage=stage, **_SPEC_KW)  # noqa: E731
    w, f, s = (r.request_body(spec(x), {}) for x in ("a.write", "a.fast", "b.read"))
    assert (w["model"], w["temperature"], w["max_tokens"], w["thinking"], w["effort"]) == ("big-1", 1, 900, "on", "low")
    assert (f["model"], f["max_tokens"], f["thinking"]) == ("big-1", 500, "off")  # 继承 big，只改思考
    assert (s["model"], s["temperature"], s["max_tokens"]) == ("small-1", 0.2, 10)  # 没配 max_tokens：用提示词的
    assert len(_FakeClient.made) == 2 and r._clients["big"] is r._clients["big-fast"]  # 同连接同模型：共用并发上限
    assert {c.ep.api_key for c in _FakeClient.made} == {"k1", "k2"}
    assert r.run(spec("a.write"), {}) == {"ok": 1} and r.run(spec("c.mock"), {}) == {"mock": True}
    from kristal.infrastructure.llm.openai_compat import Rejected
    with pytest.raises(Rejected):
        r.run(spec("没配的阶段"), {})


def test_router_feeds_back_invalid_output(tmp_path):
    from kristal.domain.ports import GenerationError, PromptSpec
    from kristal.infrastructure.llm.router import ModelRouter
    _FakeClient.made = []
    path = _llm_file(tmp_path, {"models": {"m": {**_EP, "model": "m"}}, "stages": {"x": {"model": "m"}}})
    r = ModelRouter.from_file(path, {"K1": "k"}.get, client_factory=_FakeClient)
    c = _FakeClient.made[0]
    c.replies = ["不是 JSON", '{"ok": 2}']
    assert r.run(PromptSpec(name="t", stage="x", **_SPEC_KW), {}) == {"ok": 2}
    assert c.bodies[1]["messages"][2] == {"role": "assistant", "content": "不是 JSON"}  # 把不合格的输出反馈给模型
    c.replies = ["还是不对"]
    with pytest.raises(GenerationError):
        r.run(PromptSpec(name="t", stage="x", **_SPEC_KW), {})


@pytest.mark.parametrize("cfg, msg", [
    ({"models": {"m": {**_EP, "model": "m", "tempreature": 1}}, "stages": {}}, "不认识的字段"),
    ({"models": {"m": {**_EP, "model": "m"}}, "stages": {"x": {"model": "m", "effort": "low"}}}, "不认识的字段"),
    ({"models": {"m": {**_EP, "model": "m"}}, "stages": {"x": {"model": "nope"}}}, "不存在的模型"),
    ({"models": {"a": {"base": "b"}, "b": {"base": "a"}}, "stages": {}}, "成环"),
    ({"models": {"a": {"base": "zzz"}}, "stages": {}}, "不存在的模型"),
    ({"models": {"m": {"model": "m"}}, "stages": {}}, "base_url"),
    ({"models": {"m": {"provider": "gemini", "model": "gemini-2.5-flash"}}, "stages": {}}, "api_key_env"),
    ({"models": {"m": {**_EP, "auth_header": "basic", "model": "m"}}, "stages": {}}, "auth_header"),
    ({"models": {"m": {**_EP, "model": "m", "provider": "x"}}, "stages": {}}, "provider"),
    ({"models": {"m": {**_EP, "api_key_env": "EMPTY", "model": "m"}}, "stages": {"x": {"model": "m"}}}, "密钥"),
    ({"models": {}, "stages": {}, "extra": 1}, "只能有"),
])
def test_router_rejects_bad_config(tmp_path, cfg, msg):
    from kristal.infrastructure.llm.router import LlmConfigError, ModelRouter
    with pytest.raises(LlmConfigError, match=msg):
        ModelRouter.from_file(_llm_file(tmp_path, cfg), {"K1": "k"}.get, client_factory=_FakeClient)


def test_router_unused_model_needs_no_key_and_declared_stages_must_be_configured(tmp_path):
    from kristal.infrastructure.llm.router import LlmConfigError, ModelRouter
    path = _llm_file(tmp_path, {"models": {"m": {**_EP, "model": "m"}, "spare": {**_EP, "api_key_env": "NONE",
                                                                                 "model": "s"}},
                                "stages": {"x": {"model": "m"}, "old": {"model": "m"}}})
    r = ModelRouter.from_file(path, {"K1": "k"}.get, client_factory=_FakeClient)  # spare 没被用到：不查密钥
    r.require({"x"})  # old 没人声明：只告警
    with pytest.raises(LlmConfigError, match="y"):
        r.require({"x", "y"})


def test_router_default_stage_and_extra_headers(tmp_path):
    """stages.default 兜底：只配一个模型时所有阶段都用它，单独配了的阶段照旧；服务商要求的请求头写在 extra_headers。"""
    from kristal.domain.ports import PromptSpec
    from kristal.infrastructure.llm.openai_compat import auth_headers
    from kristal.infrastructure.llm.router import LlmConfigError, ModelRouter
    _FakeClient.made = []
    path = _llm_file(tmp_path, {
        "models": {"one": {**_EP, "model": "one-1", "extra_headers": {"x-app": "demo"}},
                   "two": {**_EP, "model": "two-1"}},
        "stages": {"default": {"model": "one"}, "b.read": {"model": "two"}}})
    r = ModelRouter.from_file(path, {"K1": "k"}.get, client_factory=_FakeClient)
    r.require({"a.write", "b.read", "c.any"})  # 没单独配的都由 default 兜底
    spec = lambda stage: PromptSpec(name="t", stage=stage, **_SPEC_KW)  # noqa: E731
    assert r.request_body(spec("a.write"), {})["model"] == "one-1" and r.request_body(spec("b.read"), {})["model"] == "two-1"
    h = auth_headers(r._clients["one"].ep)
    assert h["x-app"] == "demo" and h["api-key"] == "k" and "x-app" not in auth_headers(r._clients["two"].ep)
    bad = _llm_file(tmp_path, {"models": {"m": {**_EP, "model": "m", "extra_headers": {"x": 1}}}, "stages": {}})
    with pytest.raises(LlmConfigError, match="extra_headers"):
        ModelRouter.from_file(bad, {"K1": "k"}.get, client_factory=_FakeClient)


def test_router_dispatches_gemini_and_openai_providers_and_repairs_json(tmp_path):
    """provider='gemini' 默认走官方 v1beta 与 x-goog-api-key，支持 base 继承、连接池复用及 JSON 纠错多轮重问。"""
    import httpx
    import json as _json
    from kristal.domain.ports import PromptSpec
    from kristal.infrastructure.llm.gemini import GEMINI_DEFAULT_BASE_URL, GeminiClient
    from kristal.infrastructure.llm.openai_compat import OpenAICompatClient
    from kristal.infrastructure.llm.router import ModelRouter

    path = _llm_file(tmp_path, {
        "models": {
            "oa": {"base_url": "http://oa/v1", "api_key_env": "KO", "model": "gpt-4o-mini"},
            "gm": {"provider": "gemini", "api_key_env": "KG", "model": "gemini-2.5-flash",
                   "extra_body": {"reasoning_effort": "low"}},
            "gm-no-think": {"base": "gm", "extra_body": {"thinking": {"type": "disabled"}}},
        },
        "stages": {"default": {"model": "oa"}, "s.gm": {"model": "gm"}, "s.gm2": {"model": "gm-no-think"}},
    })
    r = ModelRouter.from_file(path, {"KO": "ko", "KG": "kg"}.get)
    assert isinstance(r._clients["oa"], OpenAICompatClient)
    assert isinstance(r._clients["gm"], GeminiClient)
    assert r._clients["gm"] is r._clients["gm-no-think"]  # 同协议同连接同模型共用并发信号量
    assert r._clients["gm"].ep.base_url == GEMINI_DEFAULT_BASE_URL
    assert r._clients["gm"].ep.auth_header == "x-goog-api-key"

    wire_reqs = []
    replies = ["不是合法 JSON", '{"ok": 7}']

    def handler(req):
        wire_reqs.append(_json.loads(req.content))
        out = replies.pop(0)
        return httpx.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": out}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 3, "totalTokenCount": 7},
        })

    r._clients["gm"]._client = httpx.Client(transport=httpx.MockTransport(handler))
    res = r.run(PromptSpec(name="gm_task", stage="s.gm", **_SPEC_KW), {})
    assert res == {"ok": 7} and len(wire_reqs) == 2
    assert wire_reqs[0]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert [c["role"] for c in wire_reqs[1]["contents"]] == ["user", "model", "user"]
    assert wire_reqs[1]["contents"][1]["parts"] == [{"text": "不是合法 JSON"}]


def test_reranker_document_formats():
    """精排的请求体：strings（多数服务商：文档是字符串数组）/ objects（文档是 {id, text}）；返回按 index 对回分数。"""
    import httpx
    from kristal.infrastructure.llm.retrieval import RetrievalConfigError, build_reranker, HttpReranker
    from kristal.infrastructure.llm.openai_compat import Endpoint
    sent = []

    def handler(request):
        import json as _json
        sent.append(_json.loads(request.content))
        return httpx.Response(200, json={"results": [{"index": 1, "relevance_score": 0.9},
                                                     {"index": 0, "relevance_score": 0.2}]})

    ep = Endpoint(base_url="http://x", api_key="k")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert HttpReranker(ep, "r", client=client).score("q", ["a", "b"]) == [0.2, 0.9]
    HttpReranker(ep, "r", instruct="find", client=client, format="objects").score("q", ["a", "b"])
    assert sent[0] == {"model": "r", "query": "q", "top_n": 2, "documents": ["a", "b"]}
    assert sent[1]["documents"] == [{"id": "0", "text": "a"}, {"id": "1", "text": "b"}]
    assert sent[1]["return_documents"] is False and sent[1]["instruct"] == "find"
    cfg = {"rerank": {"base_url": "http://x", "api_key_env": "K", "model": "r", "format": "xml"}}
    with pytest.raises(RetrievalConfigError, match="format"):
        build_reranker(cfg, {"K": "k"}.get)


def _declared():
    from kristal.application.container import default_registries
    from kristal.infrastructure.llm.mock import MockGenerator
    profiles, models = default_registries(MockGenerator())
    return profiles.stages() | models.stages()


def test_declared_stages_are_known():
    from kristal.domain.memory.types.life_timeline.prompts import DAY, MONTH, REVISE, STYLE_DAY, STYLE_YEAR
    from kristal.application.container import default_registries
    from kristal.infrastructure.llm.mock import MockGenerator
    # 观察规则包已注册全部 8 种第一期公开标准类型：audio / transcript / agent_session / note / doc / image / video / file
    assert _declared() == {"observation.understand.audio", "observation.understand.transcript",
                           "observation.understand.agent_session", "observation.understand.note",
                           "observation.understand.doc", "observation.understand.image",
                           "observation.understand.video", "observation.understand.file",
                           "life_timeline.style",
                           "life_timeline.write", "life_timeline.revise", "life_timeline.plan", "life_timeline.assign",
                           "life_timeline.event", "life_timeline.story", "life_timeline.tidy",
                           "social_graph.extract", "social_graph.write", "social_graph.tidy", "social_graph.plan"}
    models = default_registries(MockGenerator())[1]
    assert {s.stage for s in (STYLE_DAY, STYLE_YEAR, DAY, MONTH, REVISE)} <= models.stages()  # 用到的阶段都声明了


@pytest.mark.parametrize("name", ["openai", "deepseek", "gemini", "qwen", "ollama", "template"])
def test_example_configs_cover_every_declared_stage(name, monkeypatch):
    """kristal.toml.template 与 examples/config/ 的每份示例均通过全部 6 大 [* 必填] 模型模块启动预检。"""
    from kristal.starter.config import Settings
    from kristal.starter.runtime import Plan, build_llm_preflight, build_retrieval, memory_type_overrides
    from kristal.infrastructure.clients.connections import Infra
    path = ROOT / "kristal.toml.template" if name == "template" else ROOT / "examples" / "config" / f"{name}.toml"
    monkeypatch.setenv("KRISTAL_CONFIG", str(path))
    monkeypatch.delenv("KRISTAL_LLM_PROVIDER")   # conftest 设的 mock 会盖过文件
    for k in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "JINA_API_KEY", "GEMINI_API_KEY", "DASHSCOPE_API_KEY", "OLLAMA_API_KEY"):
        monkeypatch.setenv(k, "k")
    s = Settings(_env_file=None)
    assert s.llm_provider == "config"  # 主配置文件的顶层键就是 Settings 的字段
    memory_type_overrides(s)
    bundle = build_llm_preflight(s, _declared() | {"person.profile.user"})
    assert bundle.generator.stage("person.profile.user") is not None
    assert bundle.media_analyzer.enabled_for("image") and bundle.media_analyzer.enabled_for("video")
    assert bundle.media_analyzer.enabled_for("audio")
    if name == "gemini":
        from kristal.infrastructure.llm.gemini import GeminiClient
        assert isinstance(bundle.media_describer.clients["multimodal"], GeminiClient)
    assert bundle.decision is not None and bundle.reranker is not None
    r = build_retrieval(Plan("memory", "off", "memory"), s, Infra(), bundle.generator,
                        embedder=bundle.embedder, reranker=bundle.reranker)
    assert r.embedder is not None and r.embedder.dim > 0 and r.reranker is not None


def test_jev_decision_model_protocol_and_required_config():
    """快速决策模型 [jev]：作为必需配置段校验；支持 OpenAI 兼容 /chat/completions 的 questions（noul/choice/score）与离线 mock。"""
    import httpx
    import json as _json
    from kristal.domain.ports import QuestionSpec
    from kristal.infrastructure.llm.jev import JevConfigError, MockDecisionModel, build_decision_model

    # 1. 缺失 [jev] 或缺必要字段启动报错
    with pytest.raises(JevConfigError, match=r"\[jev\]"):
        build_decision_model({"models": {}, "stages": {}}, {"K": "k"}.get)
    with pytest.raises(JevConfigError, match="base_url"):
        build_decision_model({"jev": {"model": "jev"}}, {"K": "k"}.get)
    with pytest.raises(JevConfigError, match="密钥"):
        build_decision_model({"jev": {"base_url": "http://x", "api_key_env": "MISSING", "model": "jev"}}, {}.get)

    # 2. HTTP 契约校验：发送标准 /chat/completions + response_format.type = "questions"
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.example.com/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-secret"
        captured.append(_json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": _json.dumps({
                "satisfied": {"type": "noul", "noul": 0.96},
                "sentiment": {"type": "choice", "choice": "positive", "confidence": 0.99,
                              "probabilities": {"positive": 0.99, "neutral": 0.01, "negative": 0.0}},
                "rating": {"type": "score", "score": 1.95, "confidence": 0.95,
                           "legend": {"0": "Very dissatisfied", "1": "Neutral", "2": "Very satisfied"}},
            })}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
        })

    client = httpx.Client(transport=httpx.MockTransport(handler))
    jev = build_decision_model(
        {"jev": {"base_url": "https://api.example.com/v1", "api_key_env": "JEV_KEY", "model": "jev", "timeout_seconds": 5}},
        {"JEV_KEY": "test-secret"}.get,
        client=client,
    )
    questions = {
        "satisfied": QuestionSpec("noul", "The customer is satisfied with the purchase."),
        "sentiment": QuestionSpec("choice", "What is the sentiment?", {
            "positive": "Happy.", "neutral": "No clear opinion.", "negative": "Unhappy."
        }),
        "rating": QuestionSpec("score", "How satisfied?", ["Very dissatisfied", "Neutral", "Very satisfied"]),
    }
    res = jev.ask("Delivery was fast and exceeded my expectations.", questions)
    assert res["satisfied"] == {"type": "noul", "noul": 0.96}
    assert res["sentiment"]["choice"] == "positive"
    assert res["rating"]["score"] == 1.95
    assert captured[0] == {
        "model": "jev",
        "stream": False,
        "messages": [{"role": "user", "content": "Delivery was fast and exceeded my expectations."}],
        "response_format": {
            "type": "questions",
            "questions": {
                "satisfied": {"type": "noul", "instructions": "The customer is satisfied with the purchase."},
                "sentiment": {
                    "type": "choice",
                    "instructions": "What is the sentiment?",
                    "criteria": {"positive": "Happy.", "neutral": "No clear opinion.", "negative": "Unhappy."},
                },
                "rating": {
                    "type": "score",
                    "instructions": "How satisfied?",
                    "criteria": ["Very dissatisfied", "Neutral", "Very satisfied"],
                },
            },
        },
    }

    # 3. MockDecisionModel 离线输出同样校验协议约束并对齐真实响应结构
    mock = build_decision_model({"jev": {"provider": "mock"}}, {}.get)
    assert isinstance(mock, MockDecisionModel)
    mock_out = mock.ask("text", questions)
    assert mock_out["satisfied"] == {"type": "noul", "noul": 1.0}
    assert mock_out["sentiment"]["choice"] == "positive"
    assert mock_out["rating"]["score"] == 1.0
    with pytest.raises(ValueError, match="criteria"):
        mock.ask("text", {"bad": {"type": "noul", "instructions": "ok", "criteria": ["nope"]}})


def test_multimodal_describer_optional_config_stage_override_and_sse_streaming():
    """验证通用多模态底座：
    1) 未配 [multimodal] 时自动返回 NoopMediaDescriber（返回 None）；
    2) 一处配置 [multimodal]（支持 stream=True SSE 分片聚合 + extra_body）对 image / audio / video 全部生效；
    3) [stages] 单独配置某模态（如 observation.describe.image）时优先覆盖 [multimodal]。
    """
    import httpx
    import json as _json
    from kristal.domain.ports import MediaDescribeInput, NoopMediaDescriber
    from kristal.infrastructure.llm.multimodal import LlmMediaDescriber, build_media_describer
    from kristal.infrastructure.llm.openai_compat import OpenAICompatClient

    # 1. 未配置 [multimodal]：优雅返回 NoopMediaDescriber，不报错
    noop = build_media_describer({"models": {}, "stages": {}}, {}.get)
    assert isinstance(noop, NoopMediaDescriber)
    assert noop.describe(MediaDescribeInput("image", "image/png", data=b"\x89PNG\r\n\x1a\nx")) is None

    # 2. stream=True SSE 响应聚合 + image / audio 请求格式校验
    requests_seen = []

    def sse_handler(req: httpx.Request) -> httpx.Response:
        body = _json.loads(req.content)
        requests_seen.append((str(req.url), body))
        sse_lines = [
            'data: {"choices": [{"delta": {"role": "assistant", "content": "第1片："}}]}\n\n',
            'data: {"choices": [{"delta": {"content": "检测到连接池满 100/100"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 80, "completion_tokens": 12, "total_tokens": 92}}\n\n',
            "data: [DONE]\n\n",
        ]
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="".join(sse_lines).encode("utf-8"))

    transport = httpx.MockTransport(sse_handler)
    raw_cfg = {
        "models": {
            "vision_hi": {
                "base_url": "https://vision.example.com/v1",
                "api_key_env": "MM_KEY",
                "model": "vision-pro",
                "stream": True,
            },
        },
        "stages": {
            "observation.describe.image": {"model": "vision_hi", "max_tokens": 512},
        },
        "multimodal": {
            "base_url": "https://omni.example.com/v1",
            "api_key_env": "MM_KEY",
            "model": "qwen3.8-omni-flash",
            "stream": True,
            "max_tokens": 1024,
            "extra_body": {"enable_thinking": False, "modalities": ["text"]},
        },
    }
    describer = build_media_describer(
        raw_cfg,
        {"MM_KEY": "mm-secret"}.get,
        client_factory=lambda ep: OpenAICompatClient(ep, client=httpx.Client(transport=transport)),
    )
    assert isinstance(describer, LlmMediaDescriber)

    # image 走 stages.observation.describe.image 覆盖的 vision-pro
    img_desc = describer.describe(MediaDescribeInput(
        media_type="image", mime_type="image/png", data=b"\x89PNG\r\n\x1a\ntest",
        context="[当前消息·user] 帮我看下监控毛刺", name="spike.png",
    ))
    assert img_desc == "第1片：检测到连接池满 100/100"
    assert requests_seen[0][0] == "https://vision.example.com/v1/chat/completions"
    assert requests_seen[0][1]["model"] == "vision-pro" and requests_seen[0][1]["stream"] is True
    img_part = requests_seen[0][1]["messages"][0]["content"][0]
    assert img_part["type"] == "image_url" and img_part["image_url"]["url"].startswith("data:image/png;base64,")
    assert "帮我看下监控毛刺" in requests_seen[0][1]["messages"][0]["content"][1]["text"]

    # audio 默认走 [multimodal] 的 qwen3.8-omni-flash，且组装为 input_audio + format=wav + modalities=["text"]
    aud_desc = describer.describe(MediaDescribeInput(
        media_type="audio", mime_type="audio/wav", data=b"RIFF\x00\x00\x00\x00WAVEfmt ",
    ))
    assert aud_desc == "第1片：检测到连接池满 100/100"
    assert requests_seen[1][0] == "https://omni.example.com/v1/chat/completions"
    aud_body = requests_seen[1][1]
    assert aud_body["model"] == "qwen3.8-omni-flash"
    assert aud_body["enable_thinking"] is False and aud_body["modalities"] == ["text"]
    aud_part = aud_body["messages"][0]["content"][0]
    assert aud_part["type"] == "input_audio"
    assert aud_part["input_audio"]["format"] == "wav"
    assert aud_part["input_audio"]["data"].startswith("data:audio/wav;base64,")

    # 3. SimpleMultimodalAnalyzer：时间段 JSON 解析容错（```json 包裹、MM:SS 换算、越界裁剪、短片段纯文本兜底）与三模态输出
    from kristal.domain.ports import MediaAnalyzeInput, NoopMediaAnalyzer
    from kristal.infrastructure.llm.multimodal import (SimpleMultimodalAnalyzer, SimpleMultimodalDescriber,
                                                       build_multimodal_suite, parse_timed_media_response)

    assert isinstance(describer, SimpleMultimodalDescriber)
    noop_d, noop_a = build_multimodal_suite({"models": {}, "stages": {}}, {}.get)
    assert isinstance(noop_d, NoopMediaDescriber) and isinstance(noop_a, NoopMediaAnalyzer)
    assert noop_a.enabled_for("video") is False

    parsed_json = parse_timed_media_response(
        '```json\n{"segments": [{"time_ms": ["00:02", "00:15.5"], "speaker": "spk_1", "text": "第一句"}, '
        '{"time_ms": [16000, 99000], "speaker": "spk_2", "text": "第二句"}]}\n```',
        duration_ms=30000,
        offset_ms=10000,
    )
    assert parsed_json == [
        ((12000, 25500), "第一句", "spk_1"),
        ((26000, 40000), "第二句", "spk_2"),
    ]
    assert parse_timed_media_response("短语音直接回纯文本", duration_ms=5000) == [((0, 5000), "短语音直接回纯文本", "")]
    assert parse_timed_media_response('{"segments": []}', duration_ms=5000) == []

    def analyze_handler(req: httpx.Request) -> httpx.Response:
        body = _json.loads(req.content)
        p0 = body["messages"][0]["content"][0]["type"]
        if p0 == "input_audio":
            content = '{"segments": [{"time_ms": [0, 12000], "speaker": "spk_1", "text": "先看主库延迟"}, {"time_ms": [12000, 24000], "speaker": "spk_2", "text": "已降到 6ms"}]}'
        elif p0 == "video_url":
            content = '{"segments": [{"time_ms": [0, 18000], "text": "打开监控看板查看 QPS 曲线"}, {"time_ms": [18000, 35000], "text": "切换终端执行回滚检查"}]}'
        else:
            content = "Grafana 监控面板：QPS 28,000，P99 7.8ms"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    _, analyzer = build_multimodal_suite(
        {
            "multimodal": {
                "base_url": "https://omni.example.com/v1",
                "api_key_env": "MM_KEY",
                "model": "qwen3.8-omni-flash",
                "stream": False,
            }
        },
        {"MM_KEY": "mm-secret"}.get,
        client_factory=lambda ep: OpenAICompatClient(ep, client=httpx.Client(transport=httpx.MockTransport(analyze_handler))),
    )
    assert isinstance(analyzer, SimpleMultimodalAnalyzer)
    assert analyzer.enabled_for("image") and analyzer.enabled_for("video")
    assert analyzer.enabled_for("audio") is False, "独立音频单一职责归 [asr] 处理，SimpleMultimodalAnalyzer 不承接"

    img_clips = analyzer.analyze(MediaAnalyzeInput("image", "image/png", {"blob_id": "blob_i"}, data=b"\x89PNG\r\n\x1a\nx", width=800, height=600))
    assert len(img_clips) == 1 and img_clips[0].blocks[0]["description"] == "Grafana 监控面板：QPS 28,000，P99 7.8ms"

    assert analyzer.analyze(MediaAnalyzeInput("audio", "audio/wav", {"blob_id": "blob_a"}, data=b"RIFF\x00\x00\x00\x00WAVE", duration_ms=24000)) == []

    vid_clips = analyzer.analyze(MediaAnalyzeInput("video", "video/mp4", {"blob_id": "blob_v"}, data=b"\x00\x00\x00\x18ftypmp42", duration_ms=35000))
    assert [(c.time_ms, c.blocks[0]["description"]) for c in vid_clips] == [
        ((0, 18000), "打开监控看板查看 QPS 曲线"),
        ((18000, 35000), "切换终端执行回滚检查"),
    ]


def test_dashscope_asr_diarization_word_grouping_and_strict_six_module_preflight(tmp_path):
    """验证：
    1) DashScopeAsrAnalyzer 词级 speaker_id -> spk1/spk2 聚合、停顿切分与 speaker_diarization_enabled 请求参数；
    2) preflight 在服务端启动（create_app）与 Python SDK 初始化（Kristal）时严格一次性检查全部 6 大 [* 必填] 模型模块并汇总报错。"""
    import httpx
    import json as _json
    from kristal import Kristal
    from kristal.domain.ports import MediaAnalyzeInput
    from kristal.infrastructure.llm.asr import build_asr_analyzer, parse_dashscope_asr_response
    from kristal.starter.config import Settings
    from kristal.starter.runtime import ConfigError
    from kristal.starter.web.app import create_app

    # 1. DashScope 原生词级说话人分离响应解析与 HTTP 契约校验
    seen_bodies = []

    def asr_mock_handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://asr.example.com/api/v1/services/aigc/multimodal-generation/generation"
        assert req.headers["Authorization"] == "Bearer asr-secret"
        body = _json.loads(req.content)
        seen_bodies.append(body)
        return httpx.Response(200, json={
            "output": {
                "output": {
                    "request_id": "req_1",
                    "sentence": {
                        "begin_time": 0,
                        "end_time": 9800,
                        "speaker_id": 1,
                        "text": "订单网关超时了。Got it, switching now.",
                        "words": [
                            {"begin_time": 0, "end_time": 900, "text": "订单网关", "punctuation": "", "speaker_id": 0},
                            {"begin_time": 900, "end_time": 2100, "text": "超时了", "punctuation": "。", "speaker_id": 0},
                            {"begin_time": 3400, "end_time": 4200, "text": "Got", "punctuation": "", "speaker_id": 1},
                            {"begin_time": 4200, "end_time": 5000, "text": "it", "punctuation": ",", "speaker_id": 1},
                            {"begin_time": 5100, "end_time": 7500, "text": "switching", "punctuation": "", "speaker_id": 1},
                            {"begin_time": 7500, "end_time": 9800, "text": "now", "punctuation": ".", "speaker_id": 1},
                        ],
                    },
                }
            }
        })

    asr_analyzer = build_asr_analyzer(
        {
            "asr": {
                "protocol": "dashscope_asr",
                "base_url": "https://asr.example.com/api/v1",
                "api_key_env": "ASR_KEY",
                "model": "qwen-audio-3.1-asr-flash",
            }
        },
        {"ASR_KEY": "asr-secret"}.get,
        client=httpx.Client(transport=httpx.MockTransport(asr_mock_handler)),
        use_ffmpeg=False,
    )
    assert asr_analyzer.enabled_for("audio") and not asr_analyzer.enabled_for("video")
    clips = asr_analyzer.analyze(MediaAnalyzeInput(
        media_type="audio", mime_type="audio/wav", ref={"blob_id": "blob_aud_1"},
        data=b"RIFF\x00\x00\x00\x00WAVE", duration_ms=9800, name="call.wav",
    ))
    assert seen_bodies[0]["parameters"]["speaker_diarization_enabled"] is True
    assert seen_bodies[0]["parameters"]["sample_rate"] == "16000"
    assert [(c.time_ms, c.speaker, c.role, c.blocks[0]["description"]) for c in clips] == [
        ((0, 2100), "spk1", "participant", "订单网关超时了。"),
        ((3400, 9800), "spk2", "participant", "Got it, switching now."),
    ]
    assert parse_dashscope_asr_response({"output": {"text": "单句无词表"}}, duration_ms=3000) == [
        ((0, 3000), "单句无词表", "spk1")
    ]

    # 2. 服务端启动（create_app）与 Python SDK 初始化（Kristal）缺失多项 [* 必填] 模块时一次性汇总报错
    incomplete_cfg = {
        "models": {"m": {"provider": "mock"}},
        "stages": {"default": {"model": "m"}},
        # 故意漏配 multimodal、asr、jev、embedding、rerank 共 5 项
    }
    with pytest.raises(ConfigError) as exc_srv:
        create_app(Settings(
            _env_file=None, data_dir=tmp_path / "bad_srv", storage="memory", pipeline="off",
            llm_provider="config", models_config=incomplete_cfg,
        ))
    err_msg = str(exc_srv.value)
    for marker in ("[* multimodal]", "[* asr]", "[* jev]", "[* embedding]", "[* rerank]"):
        assert marker in err_msg, err_msg

    with pytest.raises(ConfigError) as exc_sdk:
        Kristal(incomplete_cfg, data_dir=tmp_path / "bad_sdk", storage="memory", pipeline="off", llm_provider="config")
    for marker in ("[* multimodal]", "[* asr]", "[* jev]", "[* embedding]", "[* rerank]"):
        assert marker in str(exc_sdk.value)


def test_simple_multimodal_analyzer_ffmpeg_window_transcode_and_offset_stitching(tmp_path, monkeypatch):
    """当视频超过窗口阈值且本机装有 ffmpeg 时，验证零内存直读 local_path 按时间窗降采样转码、并发调模型并拼接毫秒偏移。"""
    import httpx
    import json as _json
    import shutil
    import subprocess
    from kristal.domain.ports import MediaAnalyzeInput
    import kristal.infrastructure.llm.multimodal as mm_mod
    from kristal.infrastructure.llm.openai_compat import OpenAICompatClient

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("ffmpeg not installed")

    mp4_path = tmp_path / "screen_4s.mp4"
    subprocess.run(
        [ffmpeg_bin, "-nostdin", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=c=navy:s=640x360:d=4",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
         "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(mp4_path)],
        check=True,
    )
    monkeypatch.setattr(mm_mod, "VIDEO_WINDOW_MS", 2000)

    seen_prompts: list[str] = []

    def win_handler(req: httpx.Request) -> httpx.Response:
        body = _json.loads(req.content)
        prompt_txt = body["messages"][0]["content"][1]["text"]
        seen_prompts.append(prompt_txt)
        part_label = "第1窗分镜" if "#part1" in prompt_txt else "第2窗分镜"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": _json.dumps({
                "segments": [{"time_ms": [0, 1800], "text": part_label}]
            }, ensure_ascii=False)}, "finish_reason": "stop"}]
        })

    _, analyzer = mm_mod.build_multimodal_suite(
        {"multimodal": {"base_url": "https://omni.example.com/v1", "api_key_env": "MM_KEY", "model": "omni"}},
        {"MM_KEY": "k"}.get,
        client_factory=lambda ep: OpenAICompatClient(ep, client=httpx.Client(transport=httpx.MockTransport(win_handler))),
    )
    clips = analyzer.analyze(MediaAnalyzeInput(
        media_type="video", mime_type="video/mp4", ref={"blob_id": "blob_big_vid"},
        local_path=str(mp4_path), size_bytes=mp4_path.stat().st_size, duration_ms=4000, name="screen_4s.mp4",
    ))
    assert len(seen_prompts) == 2
    assert [(c.time_ms, c.blocks[0]["description"]) for c in clips] == [
        ((0, 1800), "第1窗分镜"),
        ((2000, 3800), "第2窗分镜"),
    ]


def test_config_precedence_and_model_tables(tmp_path, monkeypatch):
    """构造参数 > 环境变量 > kristal.toml > 默认值；模型配置写在同一个文件的表里；指定的文件不存在就报错。"""
    from kristal.starter.config import Settings
    from kristal.starter.runtime import ConfigError, build_generator
    cfg = tmp_path / "kristal.toml"
    cfg.write_text('port = 9001\nlog_level = "DEBUG"\nllm_provider = "config"\n'
                   '[models.m]\nbase_url = "http://x"\napi_key_env = "K_TEST"\nmodel = "m-1"\n'
                   '[stages]\ndefault = { model = "m" }\n', encoding="utf-8")
    monkeypatch.setenv("KRISTAL_CONFIG", str(cfg))
    monkeypatch.setenv("KRISTAL_LLM_PROVIDER", "config")
    monkeypatch.setenv("K_TEST", "k")
    monkeypatch.setenv("KRISTAL_LOG_LEVEL", "WARNING")
    s = Settings(_env_file=None)
    assert (s.port, s.log_level) == (9001, "WARNING")   # 文件给了 port；环境变量盖过文件的 log_level
    assert Settings(_env_file=None, port=1).port == 1    # 构造参数最优先
    g = build_generator(s, _declared())
    assert g.describe() == {"default": "m"}
    monkeypatch.setenv("KRISTAL_CONFIG", str(tmp_path / "missing.toml"))
    with pytest.raises(FileNotFoundError):
        Settings(_env_file=None)
    empty = tmp_path / "empty.toml"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("KRISTAL_CONFIG", str(empty))
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):   # 没有任何模型配置：说清楚怎么配
        build_generator(Settings(_env_file=None))
    monkeypatch.setenv("KRISTAL_LLM_PROVIDER", "nope")
    with pytest.raises(ConfigError):
        build_generator(Settings(_env_file=None))


def test_openai_key_alone_is_enough(monkeypatch):
    """只设置 OPENAI_API_KEY：所有阶段一个模型，向量用 OpenAI 的 embedding；OPENAI_BASE_URL 可换地址。"""
    from kristal.starter.config import Settings
    from kristal.starter.runtime import Plan, build_generator, build_retrieval
    from kristal.infrastructure.clients.connections import Infra
    monkeypatch.setenv("KRISTAL_LLM_PROVIDER", "config")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://compat.example/v1")
    s = Settings(_env_file=None, openai_model="m-small")
    g = build_generator(s, _declared())
    assert g.stage("life_timeline.write").model == "openai"
    assert g.models["openai"].model == "m-small" and g._clients["openai"].ep.base_url == "http://compat.example/v1"
    r = build_retrieval(Plan("memory", "off", "memory"), s, Infra(), g)
    assert r.embedder.dim == 1536 and r.reranker is None


def test_worker_lanes_from_config():
    import pytest as _pytest
    from kristal.starter.config import Settings
    from kristal.starter.runtime import ConfigError
    from kristal.starter.worker import worker_lanes
    # 留空 = 四个队列都消费（只部署一组实例也不漏 T4）
    assert worker_lanes(Settings(_env_file=None)) == {"rt": 4, "bulk": 2, "heavy-rt": 16, "heavy-bulk": 4}
    assert worker_lanes(Settings(_env_file=None, worker_lanes="bulk", worker_concurrency_bulk=8)) == {"bulk": 8}
    assert worker_lanes(Settings(_env_file=None, worker_lanes="heavy-rt,heavy-bulk", worker_concurrency_heavy_rt=32)) == {
        "heavy-rt": 32, "heavy-bulk": 4}
    for bad in ("fast", "rt,slow", "heavy"):
        with _pytest.raises(ConfigError):
            worker_lanes(Settings(_env_file=None, worker_lanes=bad))


def test_ffmpeg_clipper_audio_image_video(tmp_path):
    """真实 ffmpeg：音频截段转 16k 单声道 wav、图片按相对坐标裁框、视频截段；坏文件抛错（上层转成 422）。"""
    import shutil
    import subprocess
    import wave
    import pytest as _pytest
    from kristal.infrastructure.graph.media import FfmpegClipper
    if not shutil.which("ffmpeg"):
        _pytest.skip("没有 ffmpeg")
    run = lambda *a: subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *a], check=True)  # noqa: E731
    run("-f", "lavfi", "-i", "sine=frequency=440:duration=6", str(tmp_path / "a.mp3"))
    run("-f", "lavfi", "-i", "color=c=red:s=320x240:d=1", "-frames:v", "1", str(tmp_path / "p.png"))
    run("-f", "lavfi", "-i", "testsrc=s=320x240:d=4", "-f", "lavfi", "-i", "sine=d=4", "-shortest",
        str(tmp_path / "v.mp4"))
    c = FfmpegClipper()
    data, mime, dur = c.clip((tmp_path / "a.mp3").read_bytes(), "audio", [1000, 4000], None)
    (tmp_path / "out.wav").write_bytes(data)
    with wave.open(str(tmp_path / "out.wav")) as w:
        assert mime == "audio/wav" and dur == 3000 and w.getframerate() == 16000 and w.getnchannels() == 1
        assert abs(w.getnframes() / 16000 - 3.0) < 0.1
    img, mime, _ = c.clip(str(tmp_path / "p.png"), "image", None, {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5})
    assert mime == "image/jpeg" and img[:2] == b"\xff\xd8"
    vid, mime, dur = c.clip(str(tmp_path / "v.mp4"), "video", [500, 2500], None)
    assert mime == "video/mp4" and dur == 2000 and len(vid) > 1000
    frame, mime, _ = c.clip(str(tmp_path / "v.mp4"), "image", None, None)  # 视频没给区间：抽一帧
    assert mime == "image/jpeg"
    with _pytest.raises(RuntimeError):
        c.clip(b"not a media file", "audio", [0, 1000], None)


def test_s3_external_size_treats_403_and_404_as_unreadable():
    """登记外部对象：不存在（404）、没权限（403，没有列目录权限时不存在的对象也是 403）都算读不到；其他错误照常抛。"""
    from botocore.exceptions import ClientError
    from kristal.infrastructure.clients.s3 import S3
    from kristal.infrastructure.storage.s3_blobs import S3BlobStorage
    ros = S3(access_key="a", secret_key="b", bucket="bkt", endpoint="e", region="r", prefix="p")

    class Fake:
        def __init__(self, code): self.code = code
        def head_object(self, **kw):
            if self.code == 200:
                return {"ContentLength": 7}
            raise ClientError({"Error": {"Code": str(self.code)}, "ResponseMetadata": {"HTTPStatusCode": self.code}}, "HeadObject")
    store = S3BlobStorage(ros)
    for code, want in ((200, 7), (404, None), (403, None)):
        ros._clients[ros.endpoint] = Fake(code)
        assert store.external_size("recordings/x.m4a") == want, code
    ros._clients[ros.endpoint] = Fake(500)
    with pytest.raises(ClientError):
        store.external_size("recordings/x.m4a")
    assert store.protected("p/blobs/1") is True and store.protected("recordings/x") is False


def test_s3_sha256_streams_and_complete_rejects_mismatch():
    """S3 上 :complete 要真的校验哈希（流式分块算，不整文件读进内存）；对象不存在为 None。"""
    import hashlib
    from botocore.exceptions import ClientError
    from kristal.infrastructure.clients.s3 import S3
    from kristal.infrastructure.storage.s3_blobs import S3BlobStorage
    from kristal.domain.models import BlobRecord
    ros = S3(access_key="a", secret_key="b", bucket="bkt", endpoint="e", region="r", prefix="p")
    data = b"x" * (3 * (1 << 20) + 5)

    class Body:
        def iter_chunks(self, n):
            for i in range(0, len(data), n):
                yield data[i:i + n]

    class Fake:
        def get_object(self, Key, **kw):
            if Key.endswith("missing"):
                raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
            return {"Body": Body()}
    ros._clients[ros.endpoint] = Fake()
    assert ros.sha256("p/blobs/x") == hashlib.sha256(data).hexdigest() and ros.sha256("p/missing") is None
    blob = BlobRecord("b1", "d", "u", "a", "0" * 64, len(data), "audio/mp4", "pending", None, "")
    assert S3BlobStorage(ros).sha256_of(blob) == hashlib.sha256(data).hexdigest()
