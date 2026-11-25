"""记忆工作台（api.md §14）：AK/SK、只给第一方 app、只查 app 所在账号域；原始数据 + 阐述；keyset 分页。"""

from __future__ import annotations

from tests.test_api_e2e import ADMIN, make

WB = {"X-App-Key": "ak_mock_assistant"}   # mock 里的第一方 app，账号域 demo


def test_workbench_pages_and_views(tmp_path):
    c = make(tmp_path, pipeline="local")
    ov = c.get("/v1/workbench/overview", params={"user_id": "u_alice"}, headers=WB).json()
    assert ov["account_domain"] == "demo" and set(ov["memories"]) == {"day", "month", "year", "event", "story"}
    people = c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 1}, headers=WB).json()
    first = people["items"][0]
    assert first["text"].startswith("### ") and isinstance(first["raw"], dict)   # 阐述是 Markdown
    seen = {first["id"]}
    cursor = people.get("next_cursor")
    while cursor:   # 翻到底：不重不漏
        page = c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 1, "cursor": cursor}, headers=WB).json()
        assert not seen & {x["id"] for x in page["items"]}
        seen |= {x["id"] for x in page["items"]}
        cursor = page.get("next_cursor")
    assert len(seen) == ov["persons"]
    times = [x["raw"]["updated_at"] for x in c.get("/v1/workbench/persons", params={"user_id": "u_alice", "limit": 100},
                                                    headers=WB).json()["items"]]
    assert times == sorted(times, reverse=True)   # 按更新时间从近到远
    for path in ("memories", "events", "segments"):
        page = c.get(f"/v1/workbench/{path}", params={"user_id": "u_alice"}, headers=WB).json()
        assert all(x["text"] and isinstance(x["raw"], dict) for x in page["items"])
    assert c.get("/v1/workbench/memories", params={"user_id": "u_alice", "level": "x"}, headers=WB).status_code == 400
    assert c.get("/v1/workbench/memories", params={"user_id": "u_alice", "cursor": "bad"}, headers=WB).status_code == 400


def test_workbench_only_first_party_aksk(tmp_path):
    c = make(tmp_path, pipeline="local")
    app = c.post("/admin/v1/apps", headers=ADMIN, json={"app_id": "outsider", "name": "外部", "account_domain": "demo",
                                                         "trust": "third_party", "owner": "test"}).json()
    ak = app["keys"][0]["ak"] if "keys" in app else app["ak"]
    r = c.get("/v1/workbench/overview", params={"user_id": "u_alice"}, headers={"X-App-Key": ak})
    assert r.status_code == 403
    tok = c.post("/v1/tokens", headers={**WB, "X-User-Id": "u_alice"}, json={}).json()
    if "token" in tok:   # Bearer 令牌不认
        bearer = {"Authorization": f"Bearer {tok['token']}"}
        assert c.get("/v1/workbench/overview", params={"user_id": "u_alice"}, headers=bearer).status_code == 401
    assert c.get("/v1/workbench/overview", params={"user_id": "u_alice"}).status_code == 401
