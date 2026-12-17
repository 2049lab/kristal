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
    return Kristal(data_dir=tmp_path / "data", storage="auto", pipeline="auto", llm_provider="mock", **kw)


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
    """库形态与服务端统一采用 30 分钟（1800s）记忆级防抖与 10 分钟静默期；环境变量、配置文件、构造参数按优先级覆盖。"""
    cfg_mem0 = {"mem0": {"enabled": True, "options": {"infer": False, "search_threshold": 0.0}}}
    with Kristal(data_dir=tmp_path / "a", storage="auto", pipeline="auto", llm_provider="mock",
                 memory_types=cfg_mem0) as k:
        assert k.settings.pipeline_silence_seconds == 600
        assert k.settings.pipeline_debounce_seconds == 1800
        assert k.settings.pipeline_profile_delay_seconds == 600
        models = k.runtime.pipeline.models
        assert models.get("life_timeline").debounce_seconds == 1800
        assert models.get("social_graph").debounce_seconds == 1800
        assert models.get("mem0").debounce_seconds == 1800
    monkeypatch.setenv("KRISTAL_PIPELINE_DEBOUNCE_SECONDS", "3600")
    monkeypatch.setenv("KRISTAL_PIPELINE_SILENCE_SECONDS", "120")
    with _open(tmp_path / "b", memory_types=cfg_mem0) as k:
        assert k.settings.pipeline_debounce_seconds == 3600                   # 环境变量（含外部记忆框架同步遵循 1 小时窗口）
        assert k.settings.pipeline_silence_seconds == 120
        assert k.runtime.pipeline.models.get("mem0").debounce_seconds == 3600
    with _open(tmp_path / "c", pipeline_debounce_seconds=2400, pipeline_silence_seconds=30) as k:
        assert k.settings.pipeline_debounce_seconds == 2400                   # 构造参数最优先
        assert k.settings.pipeline_silence_seconds == 30
    cfg = tmp_path / "kristal.toml"
    cfg.write_text("pipeline_debounce_seconds = 2700\npipeline_silence_seconds = 45\nllm_provider = \"mock\"\n",
                   encoding="utf-8")
    monkeypatch.delenv("KRISTAL_PIPELINE_DEBOUNCE_SECONDS")
    monkeypatch.delenv("KRISTAL_PIPELINE_SILENCE_SECONDS")
    with Kristal(cfg, data_dir=tmp_path / "d", storage="auto", pipeline="auto") as k:
        assert k.settings.pipeline_debounce_seconds == 2700                   # 配置文件
        assert k.settings.pipeline_silence_seconds == 45


def test_library_coalesces_multi_source_updates_until_debounce_or_flush(tmp_path):
    """库模式默认不在 1–2 秒内抢跑重建记忆：多条素材线写入后在 30 分钟窗口内合并等待，显式调 flush 才立即追平。"""
    import time
    with Kristal(data_dir=tmp_path / "data", storage="auto", pipeline="auto", llm_provider="mock",
                 pipeline_silence_seconds=0) as k:
        r1 = k.add([
            {"role": "user", "content": "我好朋友周凯在字节跳动做推荐架构，今天我们约好周五下午发新版。", "at": "2026-11-20T09:00:00+08:00"},
            {"role": "participant", "content": "没问题，周五见。", "at": "2026-11-20T09:01:00+08:00"},
        ], user_id="alice", subtype="transcript.ambient", external_id="src-1")
        r2 = k.add([
            {"role": "user", "content": "帮我列一份周五发版检查清单。", "at": "2026-11-20T10:00:00+08:00"},
            {"role": "assistant", "content": "已整理好检查清单。", "at": "2026-11-20T10:00:05+08:00"},
        ], user_id="alice", subtype="agent.session", external_id="src-2")
        r3 = k.add(items=[{
            "schema_version": "1.0", "kind": "custom", "kind_version": "1",
            "subtype": "x.default.card", "external_id": "src-skip-1",
            "occurred_at": "2026-11-20T10:05:00+08:00", "payload": {"tag": "release"},
        }], user_id="alice")
        assert r1[0]["status"] == "accepted" and r2[0]["status"] == "accepted" and r3[0]["status"] == "accepted"

        # 等观察层把两条素材线都切段入库，且超过旧版 1–2 秒防抖窗口
        deadline = time.time() + 10
        while time.time() < deadline:
            i1 = k.services.items.get(k._caller("alice", None), r1[0]["item_id"], Access())["item"]
            i2 = k.services.items.get(k._caller("alice", None), r2[0]["item_id"], Access())["item"]
            if i1["processing"]["segmenting"] == "done" and i2["processing"]["segmenting"] == "done":
                break
            time.sleep(0.1)
        time.sleep(1.5)
        # 处于 30 分钟防抖合并窗口内：各记忆类型均未提前调大模型重建
        assert k.memories("alice")["memories"] == []
        assert k.social_memories("alice")["memories"] == []

        # 显式调 flush(full=True)：立即冲开防抖追平各记忆类型与用户本人画像
        assert k.flush(60, full=True)
        assert {m["data"]["level"] for m in k.memories("alice", levels=["day", "month", "year"])["memories"]} == {
            "day", "month", "year"
        }
        assert len(k.social_memories("alice")["memories"]) >= 1
        assert k.person("alice", "me")["person"].get("profile")


@pytest.mark.parametrize("subtype, expected_roles", [
    ("transcript.ambient", ["user", "participant"]),
    ("agent.session", ["user", "assistant"]),
])
def test_add_conversation_types(tmp_path, subtype, expected_roles):
    """库的 add 选素材类型：第一期标准对话类型（环境转写、助手主会话）都进观察层成段；暂缓类型如 chat.im 返回 rejected。"""
    msgs = [{"role": "user", "content": "帮我记一下：周五下午发布新版本", "at": "2026-11-20T09:00:00+08:00"},
            {"role": "assistant", "content": "好的，已记下周五下午发布。", "at": "2026-11-20T09:00:05+08:00"}]
    with _open(tmp_path) as k:
        [r] = k.add(msgs, user_id="alice", subtype=subtype)
        assert r["status"] == "accepted" and k.flush(120)
        item = k.services.items.get(k._caller("alice", None), r["item_id"], Access())["item"]
        assert [m["role"] for m in item["payload"]["messages"]] == expected_roles
        assert item["processing"]["segmenting"] == "done"
        [deferred] = k.add(msgs, user_id="alice", subtype="chat.im")
        assert deferred["status"] == "rejected" and deferred["error"]["code"] == 42201
