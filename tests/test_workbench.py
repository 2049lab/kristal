"""记忆工作台（docs/api.md §14）：页面挂载、第一方 AK/SK 与 X-Admin-Token 双模鉴权、多记忆类型与社交图谱浏览、keyset 分页、零写副作用。"""

from __future__ import annotations

import time
import uuid

from kristal.infrastructure import signing
from tests.test_api_e2e import ADMIN, make

WB = {"X-App-Key": "ak_mock_assistant"}  # mock 第一方 app，所属账号域 demo


def test_workbench_html_page_and_base_path(tmp_path):
    with make(tmp_path, base_path="/api/mem", pipeline="local") as c:
        r_root = c.get("/", follow_redirects=False)
        assert r_root.status_code == 307 and r_root.headers["location"] == "/api/mem/workbench"
        r = c.get("/workbench")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert 'const BASE = "/api/mem";' in r.text
        assert "KRISTAL" in r.text


def test_workbench_overview_pages_and_read_only(tmp_path):
    with make(tmp_path, pipeline="local") as c:
        apps = c.get("/v1/workbench/apps", headers=WB).json()["apps"]
        assert len(apps) == 1 and apps[0]["app_id"] == "assistant" and apps[0]["account_domain"] == "demo"

        admin_apps = c.get("/v1/workbench/apps", headers=ADMIN).json()["apps"]
        assert len(admin_apps) >= 2

        ov = c.get("/v1/workbench/overview", params={"user_id": "u_alice"}, headers=WB).json()
        assert ov["account_domain"] == "demo"
        assert set(ov["memories"]) == {"day", "month", "year", "event", "story"}
        assert "life_timeline" in ov["memory_types"] and "social_graph" in ov["memory_types"]
        assert "life_timeline" in ov["by_memory_type"] and "social_graph" in ov["by_memory_type"]

        # 查询不存在的用户绝不能顺手创建 me 人物行（工作台严格只读）
        ov_ghost = c.get("/v1/workbench/overview", params={"user_id": "u_never_existed"}, headers=WB).json()
        assert ov_ghost["persons"] == 0
        ghost_persons = c.get("/v1/workbench/persons", params={"user_id": "u_never_existed"}, headers=WB).json()
        assert ghost_persons["items"] == []

        # 人物列表 keyset 翻页不重不漏、按更新时间降序
        people = c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 1}, headers=WB).json()
        first = people["items"][0]
        assert first["text"].startswith("### ") and isinstance(first["raw"], dict) and first["meta"]["kind"] == "person"
        seen = {first["id"]}
        cursor = people.get("next_cursor")
        while cursor:
            page = c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 1, "cursor": cursor},
                         headers=WB).json()
            assert not seen & {x["id"] for x in page["items"]}
            seen |= {x["id"] for x in page["items"]}
            cursor = page.get("next_cursor")
        assert len(seen) == ov["persons"]
        all_people = c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 100}, headers=WB).json()["items"]
        assert len(all_people) == ov["persons"]

        # 各分类与兼容参数检查（含全部模块 updated_at 字段完整性）
        for path in ("memories", "events", "segments", "persons"):
            page = c.get(f"/v1/workbench/{path}", params={"user_id": "u_alice"}, headers=WB).json()
            assert all(
                x["text"] and isinstance(x["raw"], dict) and isinstance(x["meta"], dict) and x["meta"].get("updated_at")
                for x in page["items"]
            )
        sg = c.get("/v1/workbench/social_graph", params={"user_id": "u_alice"}, headers=WB).json()
        assert isinstance(sg["nodes"], list) and isinstance(sg["edges"], list) and any(n["is_user"] for n in sg["nodes"])

        # 验证 ASR 未命名声纹节点（即使顺手带了默认 relation_to_user="朋友"）仍标为 source=imported 且 has_identity=False
        unnamed = c.post("/v1/person", headers={**WB, "X-User-Id": "u_alice"}, json={
            "relation_to_user": "朋友",
            "samples": [{"modality": "voice", "ref": {"blob_id": "blob_voice_me"}}],
        }).json()["person"]
        assert unnamed["source"] == "imported"
        sg_after = c.get("/v1/workbench/social_graph", params={"user_id": "u_alice"}, headers=WB).json()
        non_user_nodes = [n for n in sg_after["nodes"] if not n["is_user"]]
        assert non_user_nodes[-1]["person_id"] == unnamed["person_id"]
        assert non_user_nodes[-1]["has_identity"] is False and non_user_nodes[-1]["tie_strength"] == "distant"
        assert all(n["has_identity"] is True for n in non_user_nodes[:-1] if n.get("name") != "（未命名）")
        p_after = c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 100}, headers=WB).json()["items"]
        flags_order = [x["meta"]["has_identity"] for x in p_after]
        assert flags_order == sorted(flags_order, reverse=True)
        assert any(x["id"] == unnamed["person_id"] and x["meta"]["has_identity"] is False for x in p_after)
        wb_html = c.get("/workbench").text
        assert "onlyIdentified" in wb_html and "onlyIdBtn" in wb_html

        # 兼容旧参数名 facet=day，同时拦截非法 memory_type / level / cursor
        assert c.get("/v1/workbench/memories", params={"user_id": "u_alice", "facet": "day"}, headers=WB).status_code == 200
        assert c.get("/v1/workbench/memories", params={"user_id": "u_alice", "level": "bad"}, headers=WB).status_code == 400
        assert c.get("/v1/workbench/memories", params={"user_id": "u_alice", "memory_type": "unknown"},
                     headers=WB).status_code == 400
        assert c.get("/v1/workbench/memories", params={"user_id": "u_alice", "cursor": "bad"}, headers=WB).status_code == 400


def test_workbench_social_graph_and_multi_memory_production(tmp_path):
    with make(tmp_path, pipeline="local", pipeline_silence_seconds=0.1, pipeline_debounce_seconds=0.1,
              pipeline_social_delay_seconds=0.1, pipeline_assign_delay_seconds=0.1,
              pipeline_event_debounce_seconds=0.1) as c:
        user_hdr = {"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_wb_social"}
        item = {
            "schema_version": "1.0",
            "kind": "conversation",
            "kind_version": "1",
            "subtype": "transcript.ambient",
            "external_id": "wb-s1",
            "thread_id": "wb-th-1",
            "occurred_at": "2026-12-01T10:00:00+08:00",
            "visibility": "once",  # 验证即使密级是 once，工作台也能直接只读排查不卡票据
            "payload": {
                "messages": [
                    {
                        "id": "m1",
                        "role": "user",
                        "at": "2026-12-01T10:00:00+08:00",
                        "content": [{"type": "text", "text": "林薇是我好朋友，她是独立建筑师，今天约我周末一起去看设计展。"}],
                    },
                    {
                        "id": "m2",
                        "role": "participant",
                        "at": "2026-12-01T10:00:05+08:00",
                        "content": [{"type": "text", "text": "周末看展很放松。"}],
                    },
                ]
            },
        }
        res = c.post("/v1/items:batch", headers=user_hdr, json={"items": [item]}).json()
        assert res["results"][0]["status"] == "accepted"

        # 等进程内流水线完成切段、日叙事与社交图谱记忆构建
        deadline = time.time() + 10.0
        while time.time() < deadline:
            ov = c.get("/v1/workbench/overview", params={"user_id": "u_wb_social"}, headers=WB).json()
            if ov["by_memory_type"].get("social_graph", 0) >= 1 and ov["memories"]["day"] >= 1:
                break
            time.sleep(0.15)

        ov = c.get("/v1/workbench/overview", params={"user_id": "u_wb_social"}, headers=WB).json()
        assert ov["by_memory_type"]["social_graph"] >= 1
        assert ov["social_clues"] >= 1
        assert ov["memories"]["day"] >= 1
        assert ov["segments"] >= 1

        sg = c.get("/v1/workbench/social_graph", params={"user_id": "u_wb_social"}, headers=WB).json()
        names = [n.get("name") for n in sg["nodes"] if not n["is_user"]]
        assert "林薇" in names
        assert len(sg["edges"]) >= 1
        assert len(sg["items"]) >= 1
        lw_card = sg["items"][0]
        assert lw_card["meta"]["kind"] == "social_graph"
        assert lw_card["meta"]["clue_count"] >= 1
        assert len(lw_card["meta"]["clues"]) >= 1

        # 通过 /v1/workbench/memories?memory_type=social_graph 同样能按统一接口翻页查出
        sg_page = c.get("/v1/workbench/memories",
                        params={"user_id": "u_wb_social", "memory_type": "social_graph"}, headers=WB).json()
        assert len(sg_page["items"]) >= 1 and sg_page["items"][0]["id"] == lw_card["id"]

        # X-Admin-Token 指定 account_domain 跨模式查看同一用户结果一致
        ov_admin = c.get("/v1/workbench/overview",
                         params={"user_id": "u_wb_social", "account_domain": "demo"}, headers=ADMIN).json()
        assert ov_admin["by_memory_type"] == ov["by_memory_type"]


def test_workbench_auth_and_domain_isolation(tmp_path):
    # 1. relaxed 下验证第三方 app 403、跨账号域 403、Bearer 令牌 401、无凭证 401、Admin 漏传 domain 400
    with make(tmp_path, pipeline="local") as c:
        outsider = c.post("/admin/v1/apps", headers=ADMIN, json={
            "app_id": "outsider", "name": "外部应用", "account_domain": "demo", "trust": "third_party", "owner": "qa",
        }).json()
        assert c.get("/v1/workbench/overview", params={"user_id": "u_alice"},
                     headers={"X-App-Key": outsider["ak"]}).status_code == 403
        assert c.get("/v1/workbench/overview", params={"user_id": "u_alice", "account_domain": "other"},
                     headers=WB).status_code == 403
        assert c.get("/v1/workbench/overview", params={"user_id": "u_alice"}, headers=ADMIN).status_code == 400

        tok = c.post("/v1/tokens", headers={**WB, "X-User-Id": "u_alice"}, json={}).json()
        assert c.get("/v1/workbench/overview", params={"user_id": "u_alice"},
                     headers={"Authorization": f"Bearer {tok['token']}"}).status_code == 401
        assert c.get("/v1/workbench/overview", params={"user_id": "u_alice"}).status_code == 401

    # 2. strict 下验证真实 AK/SK HMAC-SHA256 签名与 X-Admin-Token 校验
    with make(tmp_path, auth_mode="strict", admin_token="sec-adm", pipeline="local") as sc:
        reg = sc.post("/admin/v1/apps", headers={"X-Admin-Token": "sec-adm"}, json={
            "app_id": "fp-probe", "name": "Probe", "account_domain": "demo", "trust": "first_party", "owner": "qa",
        }).json()
        ak, sk = reg["ak"], reg["sk"]
        assert sc.get("/v1/workbench/overview", params={"user_id": "u_alice"},
                      headers={"X-App-Key": ak}).status_code == 401

        ts, nonce = str(int(time.time())), uuid.uuid4().hex
        canon = signing.canonical_string("GET", "/v1/workbench/overview", [("user_id", "u_alice")], "", ts, nonce, b"")
        sig = signing.sign(sk, canon)
        ok = sc.get("/v1/workbench/overview", params={"user_id": "u_alice"}, headers={
            "X-App-Key": ak, "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sig,
        })
        assert ok.status_code == 200 and ok.json()["account_domain"] == "demo"

        assert sc.get("/v1/workbench/overview", params={"user_id": "u_alice", "account_domain": "demo"},
                      headers={"X-Admin-Token": "wrong"}).status_code == 401
        assert sc.get("/v1/workbench/overview", params={"user_id": "u_alice", "account_domain": "demo"},
                      headers={"X-Admin-Token": "sec-adm"}).status_code == 200
