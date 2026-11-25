"""日志中心与大模型调用日志（docs/internals/observability.md）：脱敏、不截断（拆行）、链路 ID 在上下文和线程池里的传递、
patcher 写 xrayTraceId、langfuse 的 trace ID 和空操作、一次写入引发的整条生产链路沿用同一个 xrayTraceId。"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from loguru import logger
from pydantic import SecretStr

from mem_server.api.capture.items import ItemsBatchRequest
from mem_server.application.container import build_services
from mem_server.domain.models import Visibility
from mem_server.domain.observation.kinds.common import GapDurationSegmentation
from mem_server.infrastructure.llm.mock import MockGenerator
from mem_server.infrastructure.tasks.local import LocalTaskQueue, ManualClock
from mem_server.infrastructure.telemetry import langfuse, logs, trace
from mem_server.starter import log_setup

from test_pipeline import REC, ROOT, START, recording


@pytest.fixture()
def records():
    """抓日志记录（经过全局 patcher）。"""
    out: list[dict] = []
    logger.configure(patcher=log_setup._patch)
    hid = logger.add(lambda m: out.append(m.record), level="DEBUG", format="{message}")
    yield out
    logger.remove(hid)


@dataclass
class _Row:
    item_id: str
    at: datetime
    tags: set
    secret_key: str


def test_clean_masks_secrets_signed_urls_and_binaries_but_keeps_content():
    data = {
        "headers": {"Authorization": "Bearer t-1", "X-Signature": "sig", "x-admin-token": "adm", "X-App-Key": "ak_1"},
        "token": "tok", "sk": "s3cret", "prompt_tokens": 12, "password": SecretStr("pw"), "empty_token": "",
        "url": "https://ros.example.com/b/k.wav?X-Amz-Credential=AK%2F1&X-Amz-Expires=900&X-Amz-Signature=abc&x=1",
        "file": b"\x00\x01binary", "visibility": Visibility.ONCE,
        "row": _Row("itm_1", datetime(2026, 11, 19, 8, tzinfo=timezone.utc), {"b", "a"}, "k"),
        "text": "今天和老周聊了换工作的事" * 50,
    }
    c = logs.clean(data)
    assert c["headers"] == {"Authorization": "***", "X-Signature": "***", "x-admin-token": "***", "X-App-Key": "ak_1"}
    assert (c["token"], c["sk"], c["password"], c["prompt_tokens"]) == ("***", "***", "***", 12)
    assert c["url"] == "https://ros.example.com/b/k.wav?X-Amz-Credential=***&X-Amz-Expires=900&X-Amz-Signature=***&x=1"
    assert c["file"]["bytes"] == 8 and len(c["file"]["sha256"]) == 64
    assert c["visibility"] == "once"
    assert c["row"] == {"item_id": "itm_1", "at": "2026-11-19T08:00:00+00:00", "tags": ["a", "b"], "secret_key": "***"}
    assert c["text"] == data["text"]  # 正文原样，不截断
    json.dumps(c)


def test_step_splits_long_data_into_lines_without_losing_anything(records, monkeypatch):
    monkeypatch.setattr(logs, "LINE_MAX_CHARS", 1000)
    text = "".join(f"第{i}句话。" for i in range(800))
    with trace.bind(trace_id="t-split", flow="T2 切段"):
        logs.step("6 理解", "第 1/1 段理解完成", segment={"text": text})
    mine = [r for r in records if "第 1/1 段理解完成" in r["message"]]
    assert len(mine) > 3
    assert all(r["message"].startswith("[T2 切段 · 6 理解] 第 1/1 段理解完成（数据较长分") for r in mine)
    assert len({r["message"].split("log=")[1][:6] for r in mine}) == 1
    joined = "".join(r["message"].split("）| ", 1)[1] for r in mine)
    assert json.loads(joined) == {"segment": {"text": text}}
    assert all(r["extra"]["xrayTraceId"] == "t-split" for r in mine)


def test_trace_bind_carry_and_patcher(records):
    """上下文里的链路 ID 进每条日志的 extra.xrayTraceId；线程池不自动带，carry 包一层就带上；退出范围后恢复。"""
    assert trace.adopt("sayver-1.a:b") == "sayver-1.a:b"
    assert len(trace.adopt("bad id\n")) == 32 and len(trace.adopt(None)) == 32
    with trace.bind(trace_id="t-ctx", flow="接口", user="demo:u1"):
        logger.info("in-request")
        with ThreadPoolExecutor(2) as ex:
            ex.submit(trace.carry(lambda: logger.info("carried"))).result()
            ex.submit(lambda: logger.info("not-carried")).result()
        t = threading.Thread(target=trace.carry(lambda: logger.info("thread-carried")))
        t.start()
        t.join()
    logger.info("outside")
    got = {r["message"]: (r["extra"]["xrayTraceId"], r["extra"].get("userId")) for r in records}
    assert got["in-request"] == ("t-ctx", "demo:u1") and got["carried"] == ("t-ctx", "demo:u1")
    assert got["thread-carried"][0] == "t-ctx"
    assert got["not-carried"][0] == "" and got["outside"][0] == ""


class _FakeObs:
    def __init__(self, sink, kw):
        self.sink, self.kw = sink, kw
        self.id = f"span{len([1 for k, _ in sink if k == 'start'])}"
        sink.append(("start", kw))

    def update_trace(self, **kw):
        self.sink.append(("trace", kw))

    def update(self, **kw):
        self.sink.append(("update", kw))

    def end(self):
        self.sink.append(("end", {"name": self.kw["name"]}))


class _FakeLangfuse:
    def __init__(self):
        self.calls: list = []

    def start_observation(self, **kw):
        return _FakeObs(self.calls, kw)

    def flush(self):
        self.calls.append(("flush", {}))


@pytest.fixture()
def fake_langfuse():
    fake = _FakeLangfuse()
    langfuse.configure(public_key="", secret_key="", host="", environment="", client=fake)
    yield fake
    langfuse.configure(public_key="", secret_key="", host="", environment="")


def test_langfuse_off_by_default_is_noop():
    assert not langfuse.enabled()
    with langfuse.observe("x", input={"a": 1}) as o:
        o.update(output="y", usage={"input": 1})


def test_langfuse_trace_id_follows_xray_trace_id(fake_langfuse):
    hexid = "4f1c2a9d8e7b46a0b3c5d6e7f8091a2b"
    assert langfuse.trace_id_of(hexid) == hexid
    other = langfuse.trace_id_of("sayver-1")
    assert other == langfuse.trace_id_of("sayver-1") and len(other) == 32 and other != hexid
    assert langfuse.environment_name("SIT") == "sit" and langfuse.environment_name("langfuse") == "env-langfuse"
    with trace.bind(trace_id=hexid, flow="T4 生成记忆", user="demo:u1", task={"name": "memory.build"}):
        with langfuse.observe("life_timeline.day.write", model="m", input=[
                {"role": "user", "content": "听 https://x/a.wav?X-Amz-Signature=zz"}], metadata={"stage": "s"}) as o:
            o.update(output="写好了", usage={"input": 10, "output": 5, "reasoning": None})
        with pytest.raises(RuntimeError):
            with langfuse.observe("fails"):
                raise RuntimeError("boom")
    start = fake_langfuse.calls[0][1]
    assert start["trace_context"] == {"trace_id": hexid} and start["name"] == "life_timeline.day.write"
    assert start["input"][0]["content"] == "听 https://x/a.wav?X-Amz-Signature=***"
    assert start["metadata"]["service"] == "mem-server" and start["metadata"]["flow"] == "T4 生成记忆"
    assert ("trace", {"user_id": "demo:u1", "tags": ["mem-server"],
                      "metadata": {"service": "mem-server", "xrayTraceId": hexid}}) in fake_langfuse.calls
    assert ("update", {"output": "写好了", "usage_details": {"input": 10, "output": 5}}) in fake_langfuse.calls
    assert any(k == "update" and v.get("level") == "ERROR" for k, v in fake_langfuse.calls)
    assert sum(k == "end" for k, _ in fake_langfuse.calls) == 2


def test_whole_pipeline_keeps_the_request_trace_id(records):
    """一次写入（带 xrayTraceId）引发的 T1 → T2 → T3 → T4 和后续任务，日志都带同一个 ID；每个任务的流程名是中文名。"""
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    svc = build_services(ROOT / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue,
                         generator=MockGenerator(), segmentation=GapDurationSegmentation(gap=300, max_duration=900,
                                                                                         silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    tid = "4f1c2a9d8e7b46a0b3c5d6e7f8091a2b"
    with trace.bind(trace_id=tid, flow="写入（POST /v1/items:batch）"):
        svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("r1", 0), recording("r2", 2)]), trace=tid)
    queue.run_until_idle()
    clock.advance(30 * 60)
    queue.run_until_idle()
    flows = {r["message"].split("]")[0].split(" · ")[0].lstrip("[") for r in records if r["extra"]["xrayTraceId"] == tid}
    assert {"写入（POST /v1/items:batch）", "T1 原文处理", "T2 切段", "T3 消费变化", "T4 生成记忆"} <= flows
    starts = [r for r in records if "· 任务] 开始执行" in r["message"]]
    assert starts and all(r["extra"]["xrayTraceId"] == tid for r in starts)
    understood = [r for r in records if "· 6 理解]" in r["message"]]
    assert understood and "这周把检索方案定下来" in understood[0]["message"]  # 环节日志带完整内容


def test_merged_signal_says_which_trace_it_joined(records):
    """补法 1（observability.md §1）：同一对象已有一张在途时，后来的请求合并进去；按后来请求的 ID 查，日志写明合并进了哪个 ID。"""
    from mem_server.application.pipeline.tasks import Dispatcher
    from mem_server.domain.ports import Task
    from mem_server.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker
    dedup = MemoryDedup()
    d = Dispatcher(LocalTaskQueue(ManualClock(START)), dedup, MemoryLocker(), MemoryCounter())
    a, b = "a" * 32, "b" * 32
    with trace.bind(trace_id=a):
        assert d.submit(Task("observation.segment", {}, "obs:x", "rt", a))
    with trace.bind(trace_id=b):
        assert not d.submit(Task("observation.segment", {}, "obs:x", "rt", b))
        assert d.submit_many([Task("memory.consume", {}, "obs:x", "rt", b), Task("memory.consume", {}, "c:1", "rt", b)]) == 1
    mine = [r for r in records if r["extra"]["xrayTraceId"] == b and "合并进去" in r["message"]]
    assert len(mine) == 2 and all(f"xrayTraceId={a}" in r["message"] or f"['{a}']" in r["message"] for r in mine)
    assert all(f'"merged_into_trace":"{a}"' in r["message"] for r in mine)
    assert dedup.holder("obs:x") == a and dedup.holder("c:1") == b
    dedup.release("obs:x")
    assert dedup.holder("obs:x") is None


def test_redis_dedup_holder_reads_old_marker_as_unknown():
    """升级前写的去重标记值是 "1"：读成未知，不当成链路 ID。"""
    from mem_server.infrastructure.storage.redis_kv import RedisDedup

    class FakeClient:
        def __init__(self):
            self.kv = {}

        def set(self, k, v, nx=False, ex=None):
            if nx and k in self.kv:
                return None
            self.kv[k] = v.encode()
            return True

        def get(self, k):
            return self.kv.get(k)

        def delete(self, k):
            self.kv.pop(k, None)

    class FakeRedis:
        client = FakeClient()

        def key(self, *parts):
            return ":".join(parts)

    dd = RedisDedup(FakeRedis())
    assert dd.claim("k", 60, "t-1") and not dd.claim("k", 60, "t-2") and dd.holder("k") == "t-1"
    FakeRedis.client.kv["task:old"] = b"1"
    assert dd.holder("old") is None and dd.holder("missing") is None


def test_container_initializes_redinfra_logging_at_startup(monkeypatch, tmp_path):
    """容器里（XHS_K8S）启动时就初始化 redinfra 的 stdout sink：不等第一次用 Redis（往往在某个请求中间），
    否则那之前的日志（第一个请求的“收到请求”）只进了 stderr、日志中心采不到。之后建池时不重复补文件 sink。"""
    import sys
    import types
    calls: list[str] = []
    seen: list[dict] = []
    logger_mod = types.ModuleType("redinfra.log.logger")
    logger_mod._initialized = False

    def init_logger(level="INFO", *a, **k):
        if logger_mod._initialized:
            return
        calls.append(level)
        logger.remove()
        logger.add(lambda m: seen.append(m.record), format="{message}")  # 代替 redinfra 的 stdout JSON sink
        logger_mod._initialized = True

    log_mod = types.ModuleType("redinfra.log")
    log_mod.init_logger = init_logger
    monkeypatch.setitem(sys.modules, "redinfra", types.ModuleType("redinfra"))
    monkeypatch.setitem(sys.modules, "redinfra.log", log_mod)
    monkeypatch.setitem(sys.modules, "redinfra.log.logger", logger_mod)
    monkeypatch.setenv("XHS_K8S", "1")
    monkeypatch.setattr(log_setup, "_restored", False)
    log_setup.setup_logging(tmp_path, "INFO")
    with trace.bind(trace_id="t-first", flow="接口"):
        logs.step("收到请求", "第一个请求")
    log_setup.restore_after_redinfra(tmp_path, "INFO")  # 建池时：redinfra 已初始化，不再补文件 sink
    logger.complete()
    assert calls == ["INFO"]
    assert any(r["extra"]["xrayTraceId"] == "t-first" and "收到请求" in r["message"] for r in seen)
    assert (tmp_path / "mem-server.log").read_text(encoding="utf-8").count("第一个请求") == 1
    logger.remove()


def test_langfuse_groups_calls_by_task_and_skips_empty_groups(fake_langfuse):
    """一个任务里的模型调用归到同一个 span 下（名字带处理的对象）；第一次调模型才建 span，没调模型的任务不留空组；
    线程池里并行的调用（trace.carry）共用这一组。"""
    from mem_server.application.pipeline.tasks import Dispatcher, TaskHandler
    from mem_server.domain.ports import Task
    from mem_server.infrastructure.memory.pipeline import MemoryCounter, MemoryDedup, MemoryLocker

    class Build(TaskHandler):
        name = "memory.build"

        def run(self, task):
            with langfuse.observe("life_timeline.style"):
                pass
            with ThreadPoolExecutor(2) as ex:
                list(ex.map(trace.carry(lambda n: langfuse.observe(n).__enter__()), ["a", "b"]))

    class Quiet(TaskHandler):
        name = "memory.consume"

        def run(self, task):
            pass

    d = Dispatcher(LocalTaskQueue(ManualClock(START)), MemoryDedup(), MemoryLocker(), MemoryCounter())
    d.register(Build())
    d.register(Quiet())
    tid = "c" * 32
    d.handle(Task("memory.build", {"account_domain": "d", "user_id": "u", "unit": "day:2026-11-11"}, "b:1", "rt", tid))
    d.handle(Task("memory.consume", {"account_domain": "d", "user_id": "u"}, "c:1", "rt", tid))
    starts = [kw for k, kw in fake_langfuse.calls if k == "start"]
    groups = [kw for kw in starts if kw["as_type"] == "span"]
    assert [g["name"] for g in groups] == ["T4 生成记忆 · day:2026-11-11"]  # 只有调了模型的任务有组
    gens = [kw for kw in starts if kw["as_type"] != "span"]
    assert len(gens) == 3 and all(g["trace_context"] == {"trace_id": tid, "parent_span_id": "span0"} for g in gens)
    assert ("end", {"name": "T4 生成记忆 · day:2026-11-11"}) in fake_langfuse.calls
    # 组是 trace 的根节点：用户、标签要设在它上面（langfuse 取根节点上的 trace 属性），紧跟在组建好之后
    i = next(n for n, (k, kw) in enumerate(fake_langfuse.calls) if k == "start" and kw["as_type"] == "span")
    assert fake_langfuse.calls[i + 1] == ("trace", {"user_id": "d:u", "tags": ["mem-server"],
                                                    "metadata": {"service": "mem-server", "xrayTraceId": tid}})


def test_every_route_logs_full_request_and_response(tmp_path):
    """所有接口都经同一个切面记完整入参出参：业务接口、healthz、文档页（非 JSON 的响应只记大小和 sha256）。"""
    from fastapi.testclient import TestClient
    from mem_server.starter.config import Settings
    from mem_server.starter.web.app import create_app
    s = Settings(log_dir=tmp_path, mock_data_dir=ROOT / "mock_data", _env_file=None)
    c = TestClient(create_app(s), base_url="http://testserver" + s.base_path)  # 会重设 sink，抓日志的 sink 之后再挂
    records: list[dict] = []
    hid = logger.add(lambda m: records.append(m.record), format="{message}")
    try:
        for path in ("/healthz", "/docs", "/v1/person/me"):
            c.get(path, headers={"xrayTraceId": "route-" + path.strip("/").replace("/", "-"),
                                 "X-App-Key": "ak_mock_assistant", "X-User-Id": "u_alice"})
    finally:
        logger.remove(hid)
    for path in ("/healthz", "/docs", "/v1/person/me"):
        tid = "route-" + path.strip("/").replace("/", "-")
        mine = [r["message"] for r in records if r["extra"]["xrayTraceId"] == tid]
        assert any("· 收到请求]" in m for m in mine) and any("· 返回响应]" in m for m in mine), path
    docs = next(r["message"] for r in records if r["extra"]["xrayTraceId"] == "route-docs" and "返回响应" in r["message"])
    assert '"sha256"' in docs and "<html" not in docs.lower()
    health = next(r["message"] for r in records if r["extra"]["xrayTraceId"] == "route-healthz" and "返回响应" in r["message"])
    assert '"status":"ok"' in health


def test_xray_stdout_format_keeps_tag_like_content():
    """redinfra 的 xray 格式把整行 JSON 当格式模板返回，正文里的 “<要素名>”、HTML 会被 loguru 当颜色标签解析而丢日志（SIT 2026-11-19）。"""
    import io
    import json

    import pytest
    formatter = pytest.importorskip("redinfra.log.formatter")
    from loguru import logger

    from mem_server.starter.log_setup import xray_safe

    buf = io.StringIO()
    hid = logger.add(buf, format=xray_safe(formatter.xray_log_format), colorize=False)
    try:
        logger.bind(xrayTraceId="t1").info("请求 | {}", '{"elements": {"<要素名>": "…"}, "html": "<b>x</b>"}')
    finally:
        logger.remove(hid)
    line = [x for x in buf.getvalue().splitlines() if "要素名" in x][0]
    d = json.loads(line)
    assert "<要素名>" in d["msg"] and "<b>x</b>" in d["msg"]
