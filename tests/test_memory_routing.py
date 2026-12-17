"""记忆类型的路由（concepts · 记忆类型的路由）：部署级（[memory_types.<名字>]：enabled、sources）和 app 级
（App Profile 的 memory_types）取交集，决定一段素材交给哪些记忆类型。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from kristal.api.capture.items import ItemsBatchRequest
from kristal.api.common import Caller
from kristal.api.objects import AppProfile
from kristal.application.container import default_registries
from kristal.application.memory.routing import AppProfileRouting
from kristal.domain.errors import DomainError
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.starter.config import Settings
from kristal.starter.runtime import ConfigError, memory_type_overrides

from test_conversation_profiles import _item, _msg, _settle, _write, pipeline_env

REC = Caller("recorder", "demo", "u_alice", None, "aksk")


@pytest.fixture()
def env():
    return pipeline_env()


def _models(overrides=None):
    return default_registries(MockGenerator(), memory_types=overrides)[1]


# ---------------- 部署级 ----------------

def test_deployment_level_overrides_sources_and_can_disable():
    assert _models().get("life_timeline").sources == ("conversation/transcript.ambient", "media/audio")
    m = _models({"life_timeline": {"sources": ["conversation/agent.session"]}}).get("life_timeline")
    assert m.sources == ("conversation/agent.session",) and m.consumes("conversation", "agent.session")
    assert not m.consumes("conversation", "transcript.ambient")
    with pytest.raises(ValueError, match="不认识"):
        _models({"nope": {"enabled": True}})
    assert _models({"life_timeline": {"enabled": False}}).types() == ["social_graph"]
    with pytest.raises(ValueError, match="至少启用一种"):
        _models({"life_timeline": {"enabled": False}, "social_graph": {"enabled": False}})


def test_settings_read_memory_types_from_toml_and_reject_bad_ones(tmp_path):
    cfg = tmp_path / "kristal.toml"
    cfg.write_text('[memory_types.life_timeline]\nsources = ["conversation/agent.session"]\n', encoding="utf-8")
    from kristal.starter.config import settings_from
    s = settings_from(cfg)
    assert s.memory_types["life_timeline"].sources == ["conversation/agent.session"]
    assert memory_type_overrides(s) == {"life_timeline": {"enabled": None, "sources": ["conversation/agent.session"], "options": {}}}
    with pytest.raises(ConfigError, match="不认识"):
        memory_type_overrides(Settings(_env_file=None, memory_types={"nope": {}}))
    with pytest.raises(Exception):
        Settings(_env_file=None, memory_types={"life_timeline": {"enable": False}})   # 字段写错直接报错


# ---------------- app 级 ----------------

class _Profiles:
    def __init__(self, data):
        self.data, self.reads = data, 0

    def get(self, app_id):
        self.reads += 1
        return self.data.get(app_id, {})


def test_consumes_combines_sources_and_the_app_policy():
    m = _models({"life_timeline": {"sources": ["conversation/agent.session"]}}).get("life_timeline")
    profiles = _Profiles({"b": {"memory_types": []}, "c": {"memory_types": ["life_timeline"]}})
    m.policy = AppProfileRouting(profiles)
    assert m.consumes("conversation", "agent.session", "a")             # 没写 memory_types：交给全部启用的类型
    assert not m.consumes("conversation", "agent.session", "b")         # []：都不交
    assert m.consumes("conversation", "agent.session", "c")
    assert not m.consumes("conversation", "transcript.ambient", "c")    # 部署级的 sources 不包含
    assert m.consumes("conversation", "agent.session", "")              # 旧数据不知道写入方：当作允许
    assert m.consumes("", "", "b") is False                             # 类型未知照旧当作读，但 app 不允许
    reads = profiles.reads
    m.consumes("conversation", "agent.session", "b")
    assert profiles.reads == reads                                # 短缓存：同一个 app 不重复读
    m.policy.invalidate("b")
    m.consumes("conversation", "agent.session", "b")
    assert profiles.reads == reads + 1


def test_app_profile_validates_memory_types(env):
    svc, clock, queue, gen = env
    with pytest.raises(DomainError) as e:
        svc.config.put_profile(REC, AppProfile(memory_types=["mem0"]))
    assert e.value.http_status == 422 and e.value.details["path"] == "$.memory_types[0]"
    assert svc.config.put_profile(REC, AppProfile(memory_types=[]))["memory_types"] == []


def test_app_level_routing_end_to_end(env):
    """同一个用户、两个 app 都写助手会话：assistant 没限制，recorder 的 App Profile 写了 memory_types = []。
    只有 assistant 那天写出叙事；recorder 的那天没有任何记忆类型消费。"""
    svc, clock, queue, gen = env
    model = svc.ctx.pipeline.models.get("life_timeline")
    model.sources = (*model.sources, "conversation/agent.session")
    svc.config.put_profile(REC, AppProfile(memory_types=[]))
    _write(svc, _item("agent.session", "a-chat", [_msg("a", "user", 0, "周五发布新版本")]))
    day2 = 24 * 60
    svc.items.write_batch(REC, ItemsBatchRequest(items=[_item("agent.session", "r-chat", [_msg("a", "user", day2, "周六去爬山")])]))
    clock.advance(timedelta(days=2).total_seconds())
    _settle(clock, queue, minutes=30)
    mem = svc.ctx.pipeline.memories
    assert svc.ctx.pipeline.segments.on_day("demo", "u_alice", date(2026, 11, 11))   # recorder 的聊天照常成段
    assert mem.get("demo", "u_alice", "life_timeline", "day:2026-11-10")
    assert mem.get("demo", "u_alice", "life_timeline", "day:2026-11-11") is None    # 但没有记忆类型消费它
