"""基础设施层：签名算法、mock 数据加载、MySQL / Redis / ROS / Milvus 连接层（离线部分）。"""

import hashlib
from pathlib import Path

import pytest

from mem_server.infrastructure import signing
from mem_server.infrastructure.mock.seed import load_seed
from mem_server.application.container import memory_context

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
    summary = load_seed(ctx, ROOT / "mock_data")
    assert {a.app_id for a in ctx.apps.list()} == {"recorder", "assistant", "sayver"} and summary.items == 6
    assert ctx.apps.get_key("ak_mock_assistant").app_id == "assistant"
    assert ctx.items.get("demo", "u_alice", "itm_201").kind == "conversation"
    assert ctx.items.get("demo", "u_alice", "itm_101").processing == {"segmenting": "skipped"}
    repo = ctx.people.repo
    assert repo.me("demo", "u_alice").person_id == "p_1" and repo.me("demo", "u_bob").person_id == "p_101"
    assert repo.attributions_of_items("demo", "u_alice", ["itm_101"]) and repo.samples_of("demo", "u_alice", ["p_3"])
    assert ctx.types.get("media/recording.meeting") is not None
    b = ctx.blobs.get("blob_101")
    assert hashlib.sha256(ctx.blob_storage.read(b)).hexdigest() == b.sha256
    load_seed(ctx, ROOT / "mock_data")  # 重复加载结果相同
    assert len(ctx.items.of_user("demo", "u_alice")) == 5


def test_seed_missing_dir_is_empty(tmp_path):
    ctx = memory_context("http://test")
    load_seed(ctx, tmp_path / "nope")
    assert not ctx.apps.list()


# ---------------- 连接层（全部离线：构造不触网，签名 URL 是本地计算） ----------------

def test_redis_key_prefix_and_escaping(monkeypatch):
    from mem_server.infrastructure.clients.redis import Redis, make_key
    assert make_key("sit", "ticket", "tk_1") == "sit:mem:ticket:tk_1"
    # 段内的 : 和 % 被转义，不同的段组合拼不出同一个键
    assert make_key("sit", "a:b", "c") != make_key("sit", "a", "b:c")
    assert make_key("sit", "50%:x") == "sit:mem:50%25%3Ax"
    r = Redis(cluster="c")
    monkeypatch.delenv("XHS_ENV", raising=False)
    assert r.key("x") == "local:mem:x"
    monkeypatch.setenv("XHS_ENV", "sit")
    assert r.key("x") == "sit:mem:x"


def test_mysql_table_prefix_and_lazy():
    import pytest
    from mem_server.infrastructure.clients.mysql import MySQL, blob_of, blob_param
    db = MySQL(host="h", port=1, user="u", password="p", database="d")
    assert db.table("items") == "`mem_items`" and db._engine is None  # 构造不建连接池
    for bad in ("Items", "x;drop", "", "1a", "a-b"):
        with pytest.raises(ValueError):
            db.table(bad)
    assert blob_of(blob_param(b"\x00\xff")) == b"\x00\xff" and blob_param(None) is None


def test_ros_keys_and_presign_offline():
    """签名是本地计算：内网 / 外网两个域名、virtual 寻址、SigV4；key 统一加前缀，拒绝 ..。"""
    from mem_server.infrastructure.clients.ros import ROS
    o = ROS(access_key="ak", secret_key="sk", bucket="bkt", endpoint="ros-cn-sh-prod.devops.xiaohongshu.com",
            public_endpoint="https://ros-cn-sh.xhscloud.com", region="ros-cn-sh", prefix="pc/mem/test")
    assert o.prefix == "pc/mem/test/" and o.object_key("blobs", "/u1/", "b1") == "pc/mem/test/blobs/u1/b1"
    with pytest.raises(ValueError):
        o.object_key("blobs", "../x")
    url, headers = o.presign_put("pc/mem/test/blobs/b1", "audio/mp4", expires=10)
    assert headers == {"Content-Type": "audio/mp4"}
    assert url.startswith("https://bkt.ros-cn-sh.xhscloud.com/pc/mem/test/blobs/b1?")  # 签给调用方用外网域名
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "X-Amz-Expires=60" in url  # 有效期不低于 60 秒
    inner = o.presign_get_internal("k1")
    assert inner.startswith("https://bkt.ros-cn-sh-prod.devops.xiaohongshu.com/k1?")
    path = ROS(access_key="a", secret_key="b", bucket="bkt", endpoint="e.example.com", region="r", addressing="path")
    assert path.presign_get("k").startswith("https://e.example.com/bkt/k?") and path.public_endpoint == "https://e.example.com"
    with pytest.raises(ValueError):
        ROS(access_key="a", secret_key="b", bucket="", endpoint="e", region="r")

def test_milvus_collection_naming():
    import pytest
    from mem_server.infrastructure.clients.milvus import Milvus
    m = Milvus(uri="http://x:1")
    assert m.collection("memories") == "mem_memories" and m._client is None
    with pytest.raises(ValueError):
        m.collection("Mem-1")


def test_build_infra_disabled_by_default_and_secrets_hidden():
    from mem_server.starter.config import Settings
    from mem_server.starter.infra import build_infra
    off = build_infra(Settings(_env_file=None))
    assert off.enabled() == {"mysql": False, "redis": False, "ros": False, "milvus": False, "mq": False}
    s = Settings(_env_file=None, mysql_host="h", mysql_password="pw-xyz", redis_cluster="c", ros_bucket="b",
                 ros_endpoint="e", ros_access_key="ak", ros_secret_key="sk-xyz", milvus_uri="http://m:1", milvus_password="mv-xyz",
                 mq_topic_rt="t-rt", mq_topic_bulk="t-bulk", mq_group_rt="g-rt", mq_group_bulk="g-bulk")
    on = build_infra(s)
    assert all(on.enabled().values())
    assert not any(secret in repr(s) for secret in ("pw-xyz", "sk-xyz", "mv-xyz"))  # SecretStr 不泄露
    on.close()


def test_export_platform_env_only_platform_keys(tmp_path, monkeypatch):
    import os
    from mem_server.starter.infra import export_platform_env
    env = tmp_path / ".env"
    env.write_text("XHS_SERVICE=mem\nEDS_HTTP_HOST=1.2.3.4:1\nXHS_ENV=sit\nMEM_SERVER_PORT=9\n", encoding="utf-8")
    monkeypatch.delenv("XHS_SERVICE", raising=False)
    monkeypatch.delenv("EDS_HTTP_HOST", raising=False)
    monkeypatch.setenv("XHS_ENV", "prod")  # 平台已注入的不覆盖
    monkeypatch.delenv("MEM_SERVER_PORT", raising=False)
    assert sorted(export_platform_env(env)) == ["EDS_HTTP_HOST", "XHS_SERVICE"]
    assert os.environ["XHS_ENV"] == "prod" and "MEM_SERVER_PORT" not in os.environ


def test_mq_lanes_and_lazy():
    import pytest
    from mem_server.infrastructure.clients.mq import MQ
    topics = {"rt": "t-rt", "bulk": "t-bulk"}
    groups = {"rt": "g-rt", "bulk": "g-bulk"}
    mq = MQ(topics=topics, groups=groups)
    assert mq._producers == {} and mq._topic("bulk") == "t-bulk"  # 构造不触网
    with pytest.raises(ValueError):
        mq._topic("slow")
    with pytest.raises(ValueError):
        MQ(topics={"rt": "t"}, groups=groups)
    # 耗时任务池的两个队列可选；配了就要成对（topic + group），名字只能是四个之一
    assert not mq.has("heavy-rt")
    heavy = MQ(topics={**topics, "heavy-rt": "t-hrt", "heavy-bulk": ""},
               groups={**groups, "heavy-rt": "g-hrt", "heavy-bulk": ""})
    assert heavy.has("heavy-rt") and not heavy.has("heavy-bulk") and heavy._topic("heavy-rt") == "t-hrt"
    with pytest.raises(ValueError):
        heavy._topic("heavy-bulk")
    with pytest.raises(ValueError):
        MQ(topics={**topics, "heavy-rt": "t-hrt"}, groups=groups)
    with pytest.raises(ValueError):
        MQ(topics={**topics, "slow": "t"}, groups={**groups, "slow": "g"})


def test_mq_task_queue_routes_by_pool_with_fallback():
    """T4（heavy 池）进 heavy-rt / heavy-bulk；没配置 heavy 的 topic 时退回同车道的 rt / bulk，行为和不分池一样。"""
    from mem_server.domain.models import Lane, Pool
    from mem_server.domain.ports import Task
    from mem_server.infrastructure.tasks.mq import MQTaskQueue

    class FakeMQ:
        def __init__(self, queues):
            self.queues, self.sent, self.consumed = set(queues), [], []

        def has(self, q):
            return q in self.queues

        def send(self, q, body, key=None):
            self.sent.append((q, body["name"], body.get("pool")))
            return "m"

        send_delayed = lambda self, q, body, delay, key=None: self.send(q, body, key)  # noqa: E731

        def send_batch(self, q, bodies):
            self.sent += [(q, b["name"], b.get("pool")) for b, _ in bodies]

        def consume(self, q, handler, concurrency, max_batch_size=None):
            self.consumed.append((q, concurrency, max_batch_size))

    t1 = Task("item.process", {}, "i", Lane.RT)
    t4 = Task("memory.build", {}, "b", Lane.RT, pool=Pool.HEAVY)
    t4b = Task("memory.build", {}, "b2", Lane.BULK, pool=Pool.HEAVY)
    full = FakeMQ(["rt", "bulk", "heavy-rt", "heavy-bulk"])
    q = MQTaskQueue(full)
    q.send_many([t1, t4, t4b])
    q.send(t4, 30)
    assert full.sent == [("rt", "item.process", "main"), ("heavy-rt", "memory.build", "heavy"),
                         ("heavy-bulk", "memory.build", "heavy"), ("heavy-rt", "memory.build", "heavy")]
    q.consume("heavy-rt", lambda t: None, 16)
    q.consume("rt", lambda t: None, 4)
    assert full.consumed == [("heavy-rt", 16, 1), ("rt", 4, None)]  # 耗时队列一次只拉 1 条
    old = FakeMQ(["rt", "bulk"])
    MQTaskQueue(old).send_many([t1, t4, t4b])
    assert [s[0] for s in old.sent] == ["rt", "rt", "bulk"]
    # 旧消息体没有 pool：按 main 读；新消息体往返不丢 pool
    body = t1.to_body()
    body.pop("pool")
    assert Task.from_body(body).pool is Pool.MAIN and Task.from_body(t4.to_body()).queue == "heavy-rt"


def test_stdlib_logging_survives_bad_calls_under_redinfra():
    """redinfra 把 root 设成 level=0 + 不吞异常的 InterceptHandler；Events SDK 里有
    `logging.debug(type(x), x)` 这种写错的调用，不加防护时异常会冒到发送链路，producer 启动失败。"""
    import logging
    from mem_server.starter import log_setup

    class Raising(logging.Handler):
        def emit(self, record):
            record.getMessage()

    root = logging.getLogger()
    saved = (root.level, root.handlers[:], root.filters[:])
    try:
        logging.basicConfig(handlers=[Raising()], level=0, force=True)  # 等同 redinfra.init_logger
        log_setup.harden_stdlib_logging("INFO")
        logging.debug(type(1), 1)
        logging.warning(type(1), 1)
        assert root.level == logging.INFO
    finally:
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
        root.filters[:] = saved[2]


def test_mq_resets_state_in_forked_child():
    """SDK 在 fork 的子进程里跑 handler：子进程不能沿用父进程复制来的 producer / runner。"""
    import multiprocessing
    from mem_server.infrastructure.clients.mq import MQ
    mq = MQ(topics={"rt": "t-rt", "bulk": "t-bulk"}, groups={"rt": "g-rt", "bulk": "g-bulk"})
    mq._producers["rt"] = object()
    mq._runners.append(object())
    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()
    p = ctx.Process(target=lambda: q.put((mq._producers, len(mq._runners))))
    p.start()
    p.join(10)
    assert q.get(timeout=5) == ({}, 0)
    assert "rt" in mq._producers and len(mq._runners) == 1  # 父进程不受影响


def test_extract_json_takes_first_object():
    from mem_server.infrastructure.llm.openai_compat import extract_json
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
    from mem_server.domain.ports import PromptSpec
    from mem_server.infrastructure.llm.router import ModelRouter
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
    from mem_server.infrastructure.llm.openai_compat import Rejected
    with pytest.raises(Rejected):
        r.run(spec("没配的阶段"), {})


def test_router_feeds_back_invalid_output(tmp_path):
    from mem_server.domain.ports import GenerationError, PromptSpec
    from mem_server.infrastructure.llm.router import ModelRouter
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
    ({"models": {"m": {**_EP, "model": "m", "provider": "x"}}, "stages": {}}, "provider"),
    ({"models": {"m": {**_EP, "api_key_env": "EMPTY", "model": "m"}}, "stages": {"x": {"model": "m"}}}, "密钥"),
    ({"models": {}, "stages": {}, "extra": 1}, "只能有"),
])
def test_router_rejects_bad_config(tmp_path, cfg, msg):
    from mem_server.infrastructure.llm.router import LlmConfigError, ModelRouter
    with pytest.raises(LlmConfigError, match=msg):
        ModelRouter.from_file(_llm_file(tmp_path, cfg), {"K1": "k"}.get, client_factory=_FakeClient)


def test_router_unused_model_needs_no_key_and_declared_stages_must_be_configured(tmp_path):
    from mem_server.infrastructure.llm.router import LlmConfigError, ModelRouter
    path = _llm_file(tmp_path, {"models": {"m": {**_EP, "model": "m"}, "spare": {**_EP, "api_key_env": "NONE",
                                                                                 "model": "s"}},
                                "stages": {"x": {"model": "m"}, "old": {"model": "m"}}})
    r = ModelRouter.from_file(path, {"K1": "k"}.get, client_factory=_FakeClient)  # spare 没被用到：不查密钥
    r.require({"x"})  # old 没人声明：只告警
    with pytest.raises(LlmConfigError, match="y"):
        r.require({"x", "y"})


def test_default_llm_config_covers_every_declared_stage(monkeypatch):
    """随代码提交的 llm.json 覆盖所有规则包、记忆类型声明的阶段；启动时按这些阶段校验，缺了起不来。"""
    from mem_server.application.container import default_registries
    from mem_server.domain.memory.types.life_timeline_prompts import DAY, MONTH, REVISE, STYLE_DAY, STYLE_YEAR
    from mem_server.infrastructure.llm.mock import MockGenerator
    from mem_server.starter.config import Settings
    from mem_server.starter.runtime import ConfigError, build_generator
    profiles, models = default_registries(MockGenerator())
    declared = profiles.stages() | models.stages()
    # 段内认人的两个阶段（observation.identify.*）不再声明：规则包不配这个策略了（decisions/0016）
    assert declared == {"observation.understand.audio", "observation.understand.transcript", "life_timeline.style",
                        "life_timeline.write", "life_timeline.revise", "life_timeline.plan", "life_timeline.assign",
                        "life_timeline.event", "life_timeline.story", "life_timeline.tidy"}
    assert {s.stage for s in (STYLE_DAY, STYLE_YEAR, DAY, MONTH, REVISE)} <= models.stages()  # 用到的阶段都声明了
    monkeypatch.setenv("MEM_SERVER_LLM_PROVIDER", "config")
    monkeypatch.setenv("MEM_SERVER_LLM_API_KEY", "k")   # 所有模型共用一把密钥（gemini 走另一个网关，密钥也是这一把）
    monkeypatch.delenv("MEM_SERVER_LLM_API_KEY_DEEPSEEK", raising=False)
    g = build_generator(Settings(), declared)
    assert g.describe()["observation.understand.audio"] == "gemini-4-neon"   # 链路源头用强模型（2026-11-21 kimi-k3，2026-11-24 换成 gemini-4-neon）
    assert g.describe()["life_timeline.write"] == "gemini-4-argon" and g.describe()["life_timeline.style"] == "kimi-k3"
    plan = g.stages["life_timeline.plan"]  # 读取时的规划：快速失败，不重试
    assert (plan.model, plan.timeout_seconds, plan.max_retries) == ("deepseek-v4.1-flash", 6, 0)
    body = g.request_body(REVISE, {"period": "p", "persons": "", "segments": [], "style": {
        "template": "work", "topics": [], "storylines": [], "plan": [], "custom": {
            "theme": "t", "conflict": "", "keep": [], "cut": [], "terms": [], "people": [], "tone": "", "length": 300,
            "notes": []}}, "draft": {"title": "t", "narrative": "n"}})
    assert (body["model"], body["temperature"], body["max_tokens"], body["reasoning_effort"]) == ("gemini-4-argon", 1, 24000, "high")
    assert "thinking" not in body   # kimi 的思考开关不带给 gemini
    with pytest.raises(ConfigError, match="new_type.extract"):
        build_generator(Settings(), declared | {"new_type.extract"})
    monkeypatch.setenv("MEM_SERVER_LLM_PROVIDER", "maas")
    with pytest.raises(ConfigError):
        build_generator(Settings())


def test_worker_lanes_from_config():
    import pytest as _pytest
    from mem_server.starter.config import Settings
    from mem_server.starter.runtime import ConfigError
    from mem_server.starter.worker import worker_lanes
    two = dict(_env_file=None, mq_topic_rt="t-rt", mq_topic_bulk="t-bulk")
    four = dict(two, mq_topic_heavy_rt="t-hrt", mq_topic_heavy_bulk="t-hbulk")
    # 留空 = 已配置 topic 的全部：没配 heavy 时和以前一样，配了就四个都消费（只部署一组 worker 也不漏 T4）
    assert worker_lanes(Settings(**two)) == {"rt": 4, "bulk": 2}
    assert worker_lanes(Settings(**four)) == {"rt": 4, "bulk": 2, "heavy-rt": 16, "heavy-bulk": 4}
    assert worker_lanes(Settings(**two, worker_lanes="bulk", worker_concurrency_bulk=8)) == {"bulk": 8}
    assert worker_lanes(Settings(**four, worker_lanes="heavy-rt,heavy-bulk", worker_concurrency_heavy_rt=32)) == {
        "heavy-rt": 32, "heavy-bulk": 4}
    for bad in ("fast", "rt,slow", "heavy"):
        with _pytest.raises(ConfigError):
            worker_lanes(Settings(**four, worker_lanes=bad))
    with _pytest.raises(ConfigError):  # 点名了没配置 topic 的队列
        worker_lanes(Settings(**two, worker_lanes="heavy-rt"))
    with _pytest.raises(ConfigError):  # 一个 topic 都没配
        worker_lanes(Settings(_env_file=None))


def test_ffmpeg_clipper_audio_image_video(tmp_path):
    """真实 ffmpeg：音频截段转 16k 单声道 wav、图片按相对坐标裁框、视频截段；坏文件抛错（上层转成 422）。"""
    import shutil
    import subprocess
    import wave
    import pytest as _pytest
    from mem_server.infrastructure.graph.media import FfmpegClipper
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


def test_secret_plain_first_then_kms(monkeypatch):
    """密钥：明文优先，不碰 KMS；没有明文按 KMS 引用读（redkms）；读失败报错但不带明文；ROS 两个 KMS 引用要成对。"""
    import sys
    import types
    from mem_server.starter import secrets
    calls = []
    fake = types.ModuleType("redkms")
    fake.get_secret_value = lambda k: calls.append(k) or {"kms/ak": "AK-FROM-KMS"}.get(k, "")
    monkeypatch.setitem(sys.modules, "redkms", fake)
    secrets.kms_secret.cache_clear()
    assert secrets.secret("X", "plain", "kms/ak") == "plain" and calls == []
    assert secrets.secret("X", "", "kms/ak") == "AK-FROM-KMS" and calls == ["kms/ak"]
    assert secrets.secret("X", "", "") == ""
    with pytest.raises(RuntimeError, match="kms/missing"):
        secrets.secret("X", "", "kms/missing")
    from mem_server.starter.config import Settings
    from mem_server.starter.infra import build_infra
    with pytest.raises(ValueError, match="KMS"):
        build_infra(Settings(_env_file=None, ros_bucket="b", ros_endpoint="e", ros_access_key_kms_key_id="kms/ak"))
    # HCMP 托管的别名：一个 JSON 值里有 AK 和 SK
    vals = {"hcmp/ak": '{"accessKeyId": "AK1", "accessKeySecret": "SK1"}', "hcmp/bad": "plain", "hcmp/half": '{"ak": "x"}'}
    fake.get_secret_value = lambda k: vals.get(k, "")
    secrets.kms_secret.cache_clear()
    assert secrets.key_pair("R", "hcmp/ak") == ("AK1", "SK1")
    for alias, msg in (("hcmp/bad", "不是 JSON"), ("hcmp/half", "找不到")):
        with pytest.raises(RuntimeError, match=msg) as e:
            secrets.key_pair("R", alias)
        assert "plain" not in str(e.value) and '"x"' not in str(e.value), "错误里不带密钥内容"
    ros = build_infra(Settings(_env_file=None, ros_bucket="b", ros_endpoint="e", ros_credentials_kms_alias="hcmp/ak")).ros
    assert ros._keys == ("AK1", "SK1")


def test_ros_external_size_treats_403_and_404_as_unreadable():
    """登记外部对象：不存在（404）、没权限（403，没有列目录权限时不存在的对象也是 403）都算读不到；其他错误照常抛。"""
    from botocore.exceptions import ClientError
    from mem_server.infrastructure.clients.ros import ROS
    from mem_server.infrastructure.storage.ros_blobs import RosBlobStorage
    ros = ROS(access_key="a", secret_key="b", bucket="bkt", endpoint="e", region="r", prefix="p")

    class Fake:
        def __init__(self, code): self.code = code
        def head_object(self, **kw):
            if self.code == 200:
                return {"ContentLength": 7}
            raise ClientError({"Error": {"Code": str(self.code)}, "ResponseMetadata": {"HTTPStatusCode": self.code}}, "HeadObject")
    store = RosBlobStorage(ros)
    for code, want in ((200, 7), (404, None), (403, None)):
        ros._clients[ros.endpoint] = Fake(code)
        assert store.external_size("recordings/x.m4a") == want, code
    ros._clients[ros.endpoint] = Fake(500)
    with pytest.raises(ClientError):
        store.external_size("recordings/x.m4a")
    assert store.protected("p/blobs/1") is True and store.protected("recordings/x") is False


def test_ros_sha256_streams_and_complete_rejects_mismatch():
    """ROS 上 :complete 要真的校验哈希（流式分块算，不整文件读进内存）；对象不存在为 None。"""
    import hashlib
    from botocore.exceptions import ClientError
    from mem_server.infrastructure.clients.ros import ROS
    from mem_server.infrastructure.storage.ros_blobs import RosBlobStorage
    from mem_server.domain.models import BlobRecord
    ros = ROS(access_key="a", secret_key="b", bucket="bkt", endpoint="e", region="r", prefix="p")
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
    assert RosBlobStorage(ros).sha256_of(blob) == hashlib.sha256(data).hexdigest()
