"""库形态（starter/sdk.Kristal）：不起 HTTP 服务，直接在进程里写入、等生成、读取，数据在 SQLite 里，重启还在。"""

from __future__ import annotations

import pytest

from kristal import Kristal, KristalError
from kristal.api.common import Access
from kristal.starter.runtime import ConfigError

MSGS = [{"role": "user", "content": "今天把新版本的发布计划定下来了。", "at": "2026-11-20T09:00:00+08:00"},
        {"role": "assistant", "content": "测试那边还剩两个问题？", "at": "2026-11-20T09:01:00+08:00"},
        {"role": "user", "content": "对，周五下午发布，我来写发布说明。", "at": "2026-11-20T09:02:00+08:00"}]


def _open(tmp_path, **kw) -> Kristal:
    return Kristal(data_dir=tmp_path / "data", storage="auto", pipeline="auto", llm_provider="mock",
                   pipeline_story_debounce_seconds=3, **kw)


def test_add_flush_read_trace_and_reopen(tmp_path):
    with _open(tmp_path) as k:
        [r] = k.add(MSGS, user_id="alice", external_id="chat-1")
        assert r["status"] == "accepted"
        assert k.flush(120)
        days = k.memories("alice")["memories"]
        assert days and days[0]["data"]["period"] == "2026-11-20"            # 默认 flush：当天叙事已经读得到
        assert k.flush(120, full=True)                                       # full：月、年汇总也写完
        assert {m["data"]["level"] for m in k.memories("alice", levels=["month", "year"])["memories"]} == {"month", "year"}
        ctx = k.context("alice", "发布计划定了吗")
        assert [s["memory_type"] for s in ctx["sections"]] == ["life_timeline", "social_graph"]
        assert ctx["sections"][0]["memories"]
        tr = k.trace("alice", days[0]["memory_id"])
        assert tr["items"] and tr["items"][0]["external_id"] == "chat-1"
        assert any(p["person_type"] == "user" for p in k.persons("alice")["persons"])
        assert k.audit("alice")["records"]
        with pytest.raises(ConfigError, match="另一个 Kristal 进程"):   # 同一个数据目录只能开一个
            _open(tmp_path)
        with pytest.raises(KristalError):
            k.memories("alice", levels=["week"])
    with _open(tmp_path) as k:                     # 重开：数据还在
        assert k.memories("alice")["memories"][0]["memory_id"] == days[0]["memory_id"]


def test_apps_share_one_user_and_errors_are_domain_errors(tmp_path):
    with _open(tmp_path) as k:
        glasses = k.app("glasses")
        glasses.add([{"role": "user", "content": "下午去了趟医院复查。", "at": "2026-11-21T15:00:00+08:00"}],
                    user_id="alice", visibility="domain")      # 账号域内的 app 都能读
        glasses.add([{"role": "user", "content": "晚上一个人散步，想了很多。", "at": "2026-11-22T21:00:00+08:00"}],
                    user_id="alice")                           # 默认 app 密级：只有写入它的 app 能读
        k.add(MSGS, user_id="alice")
        assert k.flush(120)
        mine = k.memories("alice", limit=10)
        assert {m["data"]["period"] for m in mine["memories"]} == {"2026-11-20", "2026-11-21"}   # 汇到同一个人的叙事里
        assert mine["withheld"] or not mine["complete"]       # 只有眼镜能读的那天：需要确认，不直接给
        g = glasses.memories("alice", limit=10)   # 眼镜自己：能读到它写的那天，或者因为叙事还用到了别人的数据要确认
        assert "2026-11-22" in {m["data"]["period"] for m in g["memories"]} or g["withheld"]
        with pytest.raises(ValueError):
            k.add(user_id="alice")
        # 批量写入是逐条的：不合格的那条在结果里标 rejected（和 HTTP 一样），不抛异常
        [bad] = k.add([{"role": "user", "content": "x", "at": "2026-11-21T15:00:00Z"}], user_id="alice")  # 不能用 Z
        assert bad["status"] == "rejected" and bad["error"]["code"] == 42201
        with pytest.raises(KristalError) as e:     # 读取的参数不对：抛 KristalError，错误码和 HTTP 一致
            k.context("alice", recipe="nope")
        assert e.value.http_status == 400


def test_milvus_vectors_when_configured(tmp_path):
    """配了 Milvus（这里用 Milvus Lite 的本地文件）：记忆向量写进 Milvus，带问题读取走语义召回。"""
    pytest.importorskip("milvus_lite")
    from kristal.infrastructure.storage.milvus_index import MilvusVectorIndex
    with _open(tmp_path, milvus_uri=str(tmp_path / "milvus.db")) as k:
        assert isinstance(k.services.ctx.retrieval.vectors, MilvusVectorIndex)
        k.add(MSGS, user_id="alice")
        assert k.flush(120)
        m = k.context("alice", "发布计划定了吗")["sections"][0]["memories"]
        assert m and m[0].get("score") is not None
        cols = k.infra.milvus.client.list_collections()
        assert cols and any(k.infra.milvus.client.get_collection_stats(c)["row_count"] for c in cols)


def test_http_client_has_the_same_methods_against_a_strict_server(tmp_path):
    """KristalClient：同名方法走 HTTP，每个请求 AK/SK 签名（strict 模式也能用），出错抛同样的 KristalError。"""
    from fastapi.testclient import TestClient

    from kristal import KristalClient
    from kristal.starter.config import Settings
    from kristal.starter.web.app import create_app
    s = Settings(_env_file=None, storage="auto", pipeline="auto", data_dir=tmp_path / "data", log_dir=tmp_path / "logs",
                 auth_mode="strict", admin_token="adm", mock_data_dir=None, pipeline_silence_seconds=1,
                 pipeline_debounce_seconds=0.5, pipeline_assign_delay_seconds=1, pipeline_story_debounce_seconds=2)
    with TestClient(create_app(s)) as tc:
        app = tc.post("/admin/v1/apps", headers={"X-Admin-Token": "adm"}, json={
            "app_id": "notes", "name": "Notes", "owner": "me", "account_domain": "home", "trust": "first_party"}).json()
        c = KristalClient("http://testserver", app["data"]["ak"], app["data"]["sk"], client=tc)
        assert c.add(MSGS, user_id="alice", external_id="chat-1")[0]["status"] == "accepted"
        import time
        deadline = time.time() + 60
        while time.time() < deadline and not c.memories("alice")["memories"]:
            time.sleep(0.5)
        day = c.memories("alice")["memories"][0]
        assert c.context("alice", "发布")["sections"][0]["memories"]
        assert c.trace("alice", day["memory_id"])["items"][0]["external_id"] == "chat-1"
        assert c.persons("alice")["persons"] and c.audit("alice")["records"]
        with pytest.raises(KristalError) as e:
            c.context("alice", recipe="nope")
        assert e.value.http_status == 400
        bad = KristalClient("http://testserver", app["data"]["ak"], "wrong-sk", client=tc)
        with pytest.raises(KristalError) as e:
            bad.memories("alice")
        assert e.value.http_status == 401


def test_library_pacing_defaults_yield_to_explicit_configuration(tmp_path, monkeypatch):
    """库形态的默认节奏（静默期 2 秒等）只替代内置默认值：环境变量、配置文件、构造参数给了的照用。"""
    from kristal.starter.sdk import LIBRARY_DEFAULTS
    with _open(tmp_path / "a") as k:
        assert k.settings.pipeline_silence_seconds == LIBRARY_DEFAULTS["pipeline_silence_seconds"]
    monkeypatch.setenv("KRISTAL_PIPELINE_SILENCE_SECONDS", "120")
    with _open(tmp_path / "b") as k:
        assert k.settings.pipeline_silence_seconds == 120                     # 环境变量
    with _open(tmp_path / "c", pipeline_silence_seconds=30) as k:
        assert k.settings.pipeline_silence_seconds == 30                      # 构造参数最优先
    cfg = tmp_path / "kristal.toml"
    cfg.write_text("pipeline_silence_seconds = 45\nllm_provider = \"mock\"\n", encoding="utf-8")
    monkeypatch.delenv("KRISTAL_PIPELINE_SILENCE_SECONDS")
    with Kristal(cfg, data_dir=tmp_path / "d", storage="auto", pipeline="auto") as k:
        assert k.settings.pipeline_silence_seconds == 45                      # 配置文件


@pytest.mark.parametrize("subtype", ["chat.im", "agent.session"])
def test_add_conversation_types(tmp_path, subtype):
    """库的 add 选素材类型：聊天、助手会话都进观察层成段；助手的话保留 assistant，不算在用户头上。"""
    msgs = [{"role": "user", "content": "帮我记一下：周五下午发布新版本", "at": "2026-11-20T09:00:00+08:00"},
            {"role": "assistant", "content": "好的，已记下周五下午发布。", "at": "2026-11-20T09:00:05+08:00"}]
    with _open(tmp_path) as k:
        [r] = k.add(msgs, user_id="alice", subtype=subtype)
        assert r["status"] == "accepted" and k.flush(120)
        item = k.services.items.get(k._caller("alice", None), r["item_id"], Access())["item"]
        assert [m["role"] for m in item["payload"]["messages"]] == ["user", "assistant"]
        assert item["processing"]["segmenting"] == "done"
