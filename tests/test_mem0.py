"""mem0 适配器（infrastructure/memory_frameworks/mem0.py）：真实的 mem0 库（本地 qdrant 文件、SQLite 历史库），
模型和向量走 Kristal 的 mock。没装 kristal[mem0] 时跳过。

infer=False：不调模型，每条消息原样存成一条记忆，测完整链路；infer=True：抽取走 Kristal 的模型阶段 mem0.extract
（mock 把新消息逐条抽成事实），测抽取路径和模型桥接。"""

from __future__ import annotations

from datetime import timedelta

import importlib.util

import pytest

if importlib.util.find_spec("mem0") is None:
    pytest.skip("没装 kristal[mem0]", allow_module_level=True)

from kristal.infrastructure.memory_frameworks.mem0 import Mem0Model  # noqa: E402  先于 mem0 导入：关掉它的上报
from kristal.api.capture.items import ItemsBatchRequest, SetVisibilityRequest  # noqa: E402
from kristal.api.common import Caller  # noqa: E402
from kristal.api.platform.admin import UserDeleteRequest  # noqa: E402
from kristal.application.container import build_services  # noqa: E402
from kristal.domain.observation.kinds.common import GapDurationSegmentation  # noqa: E402
from kristal.infrastructure.llm.mock import MockGenerator  # noqa: E402
from kristal.infrastructure.llm.retrieval import MockEmbedder  # noqa: E402
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock  # noqa: E402

from test_conversation_profiles import ROOT, START, _item, _msg, _settle  # noqa: E402

ASSIST = Caller("assistant", "demo", "u_alice", None, "aksk")
REC = Caller("recorder", "demo", "u_alice", None, "aksk")


def _env(tmp_path, **options):
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    model = Mem0Model(tmp_path / "mem0", gen, MockEmbedder(64))
    opts = {"search_threshold": 0.0, **options}
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=gen, segmentation=GapDurationSegmentation(silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
                         memory_types={"mem0": {"enabled": True, "options": opts}}, extra_models=[model])
    return svc, clock, queue, svc.ctx.pipeline.models.get("mem0"), gen


def _write(svc, caller, *items):
    return svc.items.write_batch(caller, ItemsBatchRequest(items=list(items)))["results"]


def _run(clock, queue, hours: float = 1):
    clock.advance(timedelta(hours=hours).total_seconds())
    _settle(clock, queue, minutes=10)


def _all(m):
    """mem0 里全部记忆（所有命名空间）：命名空间 → 记忆文字。"""
    out = {}
    for rec in m.memory.vector_store.list(top_k=10_000)[0]:
        p = rec.payload or {}
        out.setdefault(p.get("user_id"), []).append(p.get("data"))
    return out


def _query(svc, caller, q):
    from kristal.api.memory.context import ContextQueryRequest
    pkg = svc.context.query(caller, ContextQueryRequest.model_validate({"query": q, "recipe": "default"}))
    return [m for s in pkg["sections"] if s["memory_type"] == "mem0" for m in s["memories"]]


def test_full_chain_with_raw_messages(tmp_path):
    svc, clock, queue, m, gen = _env(tmp_path, infer=False)
    msgs = [_msg("a", "user", 0, "我喜欢吃香菜"), _msg("b", "user", 1, "我住在杭州")]
    [r] = _write(svc, ASSIST, _item("chat.im", "c1", msgs))
    _run(clock, queue)
    [(ns, texts)] = _all(m).items()
    assert len(texts) == 2 and all(t.startswith("[2026-11-10 ") for t in texts)    # 时间写进文本
    stored = m.memory.vector_store.list(top_k=10)[0][0].payload
    assert stored["kristal_refs"] and stored["created_at"].startswith("2026-11-10")   # 溯源和时间进 metadata

    # 读取：写入方能检索到，命中能溯源到段；没有授权的 app 查不到
    [hit] = _query(svc, ASSIST, "杭州")[:1]
    assert "杭州" in hit["content"] and hit["sources"]
    assert _query(svc, REC, "杭州") == []

    # 覆盖：先删旧版，同批没变的单元补写回来
    _write(svc, ASSIST, _item("chat.im", "c1", [_msg("a", "user", 0, "我不喜欢吃香菜"), msgs[1]]))
    _run(clock, queue)
    texts = _all(m)[ns]
    assert len(texts) == 2 and any("我不喜欢吃香菜" in t for t in texts) and any("杭州" in t for t in texts)
    assert not any("我喜欢吃香菜" in t for t in texts)
    with m.memory.db._lock:                                       # 历史库里也不留旧原文
        rows = m.memory.db.connection.execute("SELECT old_memory, new_memory FROM history").fetchall()
    assert not any("我喜欢吃香菜" in (a or "") + (b or "") for a, b in rows)

    # 密级收紧：从旧命名空间里删掉，移到新的
    svc.items.set_visibility(ASSIST, r["item_id"], SetVisibilityRequest(visibility="once"))
    _run(clock, queue)
    now = _all(m)
    assert not now.get(ns) and sum(len(v) for v in now.values()) == 2

    # 注销：命名空间清空，mem0 的最近消息也删掉
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    assert not any(_all(m).values())
    with m.memory.db._lock:
        left = m.memory.db.connection.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert left == 0


def test_extraction_goes_through_the_kristal_model_stage(tmp_path):
    svc, clock, queue, m, gen = _env(tmp_path, infer=True)
    _write(svc, ASSIST, _item("chat.im", "c1", [_msg("a", "user", 0, "我下周三去杭州出差")]))
    _run(clock, queue)
    assert "mem0.extract" in gen.calls                                # 抽取走 Kristal 的模型阶段
    [(ns, texts)] = _all(m).items()
    assert texts and "杭州" in texts[0]
    assert _query(svc, ASSIST, "杭州")


def test_options_and_missing_dependency_errors(tmp_path, monkeypatch):
    from kristal.application.container import default_registries
    with pytest.raises(ValueError, match="options 不对"):
        default_registries(None, memory_types={"mem0": {"enabled": True, "options": {"nope": 1}}},
                           extra_models=[Mem0Model(tmp_path)])
    with pytest.raises(ValueError, match="共享的向量库"):
        default_registries(None, memory_types={"mem0": {"enabled": True}},
                           extra_models=[Mem0Model(tmp_path, shared=True)])
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "mem0" else real(name, *a))
    with pytest.raises(ValueError, match=r'pip install "kristal\[mem0\]"'):
        default_registries(None, memory_types={"mem0": {"enabled": True}}, extra_models=[Mem0Model(tmp_path)])


def test_library_with_mem0_enabled_in_configuration(tmp_path):
    """库形态按配置启用 mem0：组合根把适配器加进注册表，模型、向量用 Kristal 的（这里是 mock）。"""
    from kristal import Kristal
    cfg = {"mem0": {"enabled": True, "options": {"infer": False, "search_threshold": 0.0}}}
    with Kristal(data_dir=tmp_path / "data", storage="auto", pipeline="auto", llm_provider="mock",
                 memory_types=cfg) as k:
        assert "mem0" in k.runtime.pipeline.models.types()
        k.add([{"role": "user", "content": "我下周三去杭州出差", "at": "2026-11-20T09:00:00+08:00"}], user_id="alice",
              subtype="chat.im")
        assert k.flush(120)                                                # 默认 flush 也等 mem0 同步完
        sections = {s["memory_type"]: s for s in k.context("alice", "杭州")["sections"]}
        assert sections["mem0"]["memories"] and "杭州" in sections["mem0"]["memories"][0]["content"]
        only = k.context("alice", "杭州", memory_types=["mem0"])["sections"]          # 按类型名点名外部记忆类型
        assert [s["memory_type"] for s in only] == ["mem0"] and only[0]["memories"]
    assert (tmp_path / "data" / "mem0" / "qdrant").exists()                # 默认存在本地数据目录下


def test_search_embedding_retries_once_on_a_transient_failure():
    """检索问题的向量化偶尔超时（实测 546 次里 1 次超过 2 秒）：mem0 没有退路，再试一次；两次都失败才报错。"""
    from kristal.domain.ports import GenerationError
    from kristal.infrastructure.memory_frameworks.mem0 import _KristalEmbedder

    class Flaky:
        dim = 4

        def __init__(self, fails):
            self.fails, self.calls = fails, []

        def embed(self, texts, *, query=False, instruct=""):
            self.calls.append(query)
            if self.fails:
                self.fails -= 1
                raise GenerationError("向量化 调用失败：ReadTimeout")
            return [[1.0, 0, 0, 0] for _ in texts]

    ok = Flaky(1)
    assert _KristalEmbedder(ok).embed("问题", "search") == [1.0, 0, 0, 0] and ok.calls == [True, True]
    with pytest.raises(GenerationError):
        _KristalEmbedder(Flaky(2)).embed("问题", "search")
    doc = Flaky(0)
    _KristalEmbedder(doc).embed("记忆", "add")
    assert doc.calls == [False]                                          # 写入用文档模式（它自己有重试）


def test_each_add_tells_mem0_the_message_date_and_language(tmp_path):
    """mem0 按“今天”换算相对时间、默认用英文记：每次写入都附说明——这批消息发生在哪天、按消息的语言记录。"""
    svc, clock, queue, m, gen = _env(tmp_path, infer=True, custom_instructions="只记事实")
    seen = []
    run = gen.run

    def spy(spec, payload, *, trace="-"):
        if spec.stage == "mem0.extract":
            seen.append(payload["user"])
        return run(spec, payload, trace=trace)

    gen.run = spy
    _write(svc, ASSIST, _item("chat.im", "c1", [_msg("a", "user", 0, "我下周三去杭州")]))
    _run(clock, queue)
    [prompt] = seen
    assert "These messages were sent on 2026-11-10 (Tuesday)" in prompt
    assert "same language as the messages" in prompt and "只记事实" in prompt
