"""端到端：经过 HTTP、认证、切面和路由，按 docs/api.md §0 的主流程走一遍。"""

import hashlib
import os
import json
import re
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kristal.infrastructure import signing
from kristal.starter.web.app import create_app
from kristal.starter.config import Settings

ROOT = Path(__file__).resolve().parents[1]
AS = {"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_alice"}
REC = {"X-App-Key": "ak_mock_recorder", "X-User-Id": "u_alice"}
BOB = {"X-App-Key": "ak_mock_assistant", "X-User-Id": "u_bob"}
ADMIN = {"X-Admin-Token": "anything"}


def _unwrap(response):
    """测试里直接断言 data：把 {code, msg, data} 解开。错误转成 {"error": {"code": 标识, ...}} 方便断言。
    响应结构本身由 test_envelope 单独验证。"""
    response.read()
    if not response.headers.get("content-type", "").startswith("application/json"):
        return
    body = json.loads(response.content)
    if not isinstance(body, dict) or "code" not in body:
        return
    if body["code"] == 0:
        inner = body["data"]
    else:
        inner = {"error": {"code": body["data"]["error"], "message": body["msg"], "trace_id": body["trace_id"],
                           **({"details": body["data"]["details"]} if "details" in body["data"] else {})}}
    response._content = json.dumps(inner).encode()


_SQLITE = os.environ.get("KRISTAL_TEST_STORAGE") == "sqlite"
_MYSQL = os.environ.get("KRISTAL_TEST_STORAGE") == "mysql"
_LIVE: list = []   # MySQL 模式下建过的服务：下一个用例清表前先停掉


def make(tmp_path, raw=False, **kw):
    if _SQLITE and "storage" not in kw:
        # 同一套用例跑在 SQLite 上：每个服务一个新库，启动时写入 mock 数据（等同内存存储加载的初始数据）
        kw.update(storage="sqlite", data_dir=tmp_path / f"data-{uuid.uuid4().hex[:8]}", seed_mock_data=True)
    elif _MYSQL and "storage" not in kw:
        # 跑在 MySQL 上：清空测试表（mysql_db），启动时写入 mock 数据
        from urllib.parse import urlparse

        from conftest import mysql_db
        for prev in _LIVE:              # 上一个服务先停下（放掉租约、停后台线程），再清表
            prev.state.runtime.stop()
        _LIVE.clear()
        mysql_db().close()
        u = urlparse(os.environ["KRISTAL_TEST_MYSQL_URL"])
        kw.update(storage="mysql", mysql_host=u.hostname, mysql_port=u.port or 3306, mysql_user=u.username or "root",
                  mysql_password=u.password or "", mysql_database=u.path.lstrip("/"), mysql_table_prefix="kt_",
                  seed_mock_data=True, data_dir=tmp_path / "data")
    s = Settings(log_dir=tmp_path / "logs", mock_data_dir=ROOT / "mock_data", public_base_url="http://testserver",
                 _env_file=None, **kw)
    # 测试里写协议路径 /v1/...，由 base_url 补上根路径（默认为空）
    app = create_app(s)
    if _MYSQL and s.storage == "mysql":
        _LIVE.append(app)
    c = TestClient(app, base_url="http://testserver" + s.base_path)
    if not raw:
        c.event_hooks = {"request": [], "response": [_unwrap]}
    return c


@pytest.fixture()
def client(tmp_path):
    return make(tmp_path)


def test_trace_id_and_log_file(client, tmp_path):
    """链路 ID（api §1.2）：调用方传了合规的就沿用，写法不对、没传都由服务生成 32 位十六进制；响应头、响应体一致；
    这次请求的完整入参出参进日志，每行带 trace_id，签名类的头脱敏（observability.md §2）。"""
    r = client.get("/v1/items/itm_101")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_signature"
    assert re.fullmatch(r"[0-9a-f]{32}", r.headers["X-Trace-Id"]) and r.json()["error"]["trace_id"] == r.headers["X-Trace-Id"]
    r = client.get("/v1/items/itm_101", headers={**AS, "X-Trace-Id": "wearable-trace.1:abc", "X-Signature": "sig-secret"})
    assert r.headers["X-Trace-Id"] == "wearable-trace.1:abc" and "X-Request-Id" not in r.headers
    bad = client.get("/v1/items/itm_101", headers={**AS, "X-Trace-Id": "has space/slash"})
    assert re.fullmatch(r"[0-9a-f]{32}", bad.headers["X-Trace-Id"])
    assert client.post("/v1/items:batch", headers=AS, json={"items": "x"}).status_code == 400
    time.sleep(0.2)
    text = (tmp_path / "logs" / "kristal.log").read_text()
    mine = [ln for ln in text.splitlines() if "trace_id=wearable-trace.1:abc" in ln]
    assert any("收到请求" in ln and '"x-signature":"***"' in ln for ln in mine)
    assert any("返回响应" in ln and '"item_id":"itm_101"' in ln and "张三" in ln for ln in mine)  # 出参完整，含正文
    assert "sig-secret" not in text


def test_time_rules_over_http(client):
    """两种时间（concepts · 时间和时区）：写入的发生时间不带当地偏移 → 单条 422 带 path；查询的时刻不带时区 → 400。"""
    note = {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note", "external_id": "h-1",
            "payload": {"content": [{"type": "text", "text": "x"}]}}
    res = client.post("/v1/items:batch", headers=AS, json={"items": [
        note, {**note, "external_id": "h-2", "occurred_at": "2026-11-10T02:00:00Z"},
        {**note, "external_id": "h-3", "occurred_at": "2026-11-10T10:00:00-05:00"}]}).json()["results"]
    assert [(r["status"], r.get("error", {}).get("code")) for r in res] == [
        ("rejected", 42201), ("rejected", 42201), ("accepted", None)]
    assert res[0]["error"]["msg"] == "occurred_at 必填" and res[0]["error"]["details"]["path"] == "$.occurred_at"
    assert "不能用 Z" in res[1]["error"]["msg"] and res[1]["error"]["details"]["path"] == "$.occurred_at"
    got = client.get(f"/v1/items/{res[2]['item_id']}", headers=AS).json()["item"]
    assert got["occurred_at"] == "2026-11-10T10:00:00-05:00"  # 原样返回
    for path, body in (("/v1/context:query", {"time_range": {"from": "2026-11-01T00:00:00"}}),
                       ("/v1/context:query", {"time_range": {"from": "2026-11-02T00:00:00Z", "to": "2026-11-01T00:00:00Z"}}),
                       ("/v1/memories/life_timeline:list", {"time_range": {"to": "2026-11-01"}}),
                       ("/v1/data:delete", {"filter": {"occurred_at": {"to": "2026-11-01T00:00:00"}}})):
        r = client.post(path, headers=AS, json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request", (path, r.json())
        assert not r.json()["error"]["message"].startswith("Value error")
    assert client.post("/v1/context:query", headers=AS, json={"time_range": {
        "from": "2026-11-01T00:00:00Z", "to": "2026-11-02T00:00:00-08:00"}}).status_code == 200
    assert client.get("/v1/audit", headers=AS, params={"from": "2026-11-01T00:00:00"}).status_code == 400
    assert client.get("/v1/audit", headers=AS, params={"from": "2026-11-01T00:00:00Z"}).status_code == 200


def test_envelope(tmp_path):
    c = make(tmp_path, raw=True)
    ok = c.get("/v1/items/itm_101", headers=AS).json()
    assert ok["code"] == 0 and ok["msg"] == "ok" and ok["data"]["item"]["item_id"] == "itm_101" and ok["trace_id"]
    err = c.get("/v1/items/itm_201", headers=REC)
    assert err.status_code == 404 and err.json()["code"] == 40401 and err.json()["data"] == {"error": "not_found"}
    bad = c.post("/v1/items:batch", headers=AS, json={"items": [{"kind": "event"}]}).json()
    assert bad["code"] == 0 and bad["data"]["results"][0]["error"]["code"] == 42201
    deleted = c.delete("/v1/permissions/perm_1", headers=REC)
    assert deleted.status_code == 200 and deleted.json()["data"] is None
    assert c.post("/v1/items/itm_101:reprocess", headers=REC, json={"stages": ["segmenting"]}).status_code == 202


def test_strict_signature(tmp_path):
    c = make(tmp_path, auth_mode="strict", base_path="/api/mem")  # 签名的 PATH 包含根路径
    ts, nonce = str(int(time.time())), uuid.uuid4().hex
    params = [("session_id", "chat-20261106-review")]
    canon = signing.canonical_string("GET", "/api/mem/v1/items/itm_201", params, "u_alice", ts, nonce, b"")
    h = {**AS, "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": signing.sign("sk_mock_assistant_not_secret", canon)}
    assert c.get("/v1/items/itm_201", params=dict(params), headers=h).status_code == 200
    assert c.get("/v1/items/itm_201", params=dict(params), headers=h).json()["error"]["code"] == "nonce_reused"
    h2 = {**h, "X-Nonce": "n2", "X-User-Id": "u_bob"}
    assert c.get("/v1/items/itm_201", params=dict(params), headers=h2).json()["error"]["code"] == "invalid_signature"


def test_base_path(tmp_path):
    """全部路径都在根路径下，网关按前缀转发（docs/api.md §1.2）；根路径可配置，默认为空、挂在根上。"""
    c = make(tmp_path, raw=True, base_path="/api/mem")
    root = TestClient(c.app)
    assert root.get("/v1/items/itm_101", headers=AS).status_code == 404
    assert root.get("/healthz").status_code == 404
    for path in ("/api/mem/healthz", "/api/mem/docs", "/api/mem/openapi.json", "/api/mem/playground"):
        assert root.get(path).status_code == 200, path
    page = root.get("/api/mem/playground").text
    assert '"/api/mem"' in page and "__BASE_PATH__" not in page
    assert all(p.startswith("/api/mem/") for p in root.get("/api/mem/openapi.json").json()["paths"])
    # 重置只在内存存储下提供；数据库存储下明确拒绝（409）
    assert root.post("/api/mem/mock/reset").status_code == (409 if _SQLITE or _MYSQL else 200)

    bare = make(tmp_path, raw=True)
    assert bare.get("/v1/items/itm_101", headers=AS).json()["code"] == 0
    assert TestClient(bare.app).get("/healthz").status_code == 200


def test_token_scopes(client):
    tok = client.post("/v1/tokens", headers=AS, json={"scopes": ["persons:read"]}).json()["token"]
    bearer = {"Authorization": f"Bearer {tok}"}
    assert client.get("/v1/person/list", headers=bearer).status_code == 200
    assert client.post("/v1/person", headers=bearer, json={"name": "x"}).status_code == 403


def test_blob_upload_recording_and_correction(client):
    """录音：上传文件 → 写入带身份的转写（调用方自带 person_id）→ 订正没认出来的那一段。"""
    data = b"mock audio bytes"
    sha = hashlib.sha256(data).hexdigest()
    r = client.post("/v1/blobs", headers=REC, json={"sha256": sha, "size": len(data), "mime_type": "audio/mp4"}).json()
    assert r["upload"]["url"].startswith("http://testserver/mock-oss/")
    assert client.put(r["upload"]["url"], content=data).status_code == 200
    assert client.post(f"/v1/blobs/{r['blob_id']}:complete", headers=REC).json()["status"] == "ready"
    item = {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": "rec-x", "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {
                "media_type": "audio", "ref": {"blob_id": r["blob_id"]},
                "participants": [{"id": "s1", "role": "user"}, {"id": "s2", "person_id": "p_3"}, {"id": "s3"}],
                "transcript": {"segments": [
                    {"time_ms": [0, 4500], "sender": {"id": "s1"}, "text": "周五前把报告发出去。"},
                    {"time_ms": [5000, 9500], "sender": {"id": "s2"}, "text": "好的。"},
                    {"time_ms": [10000, 14500], "sender": {"id": "s3"}, "text": "PPT 我来做。"}]}}}
    res = client.post("/v1/items:batch", headers=REC, json={"items": [item]}).json()["results"][0]
    assert res["status"] == "accepted"
    got = client.get(f"/v1/items/{res['item_id']}", headers=REC).json()["item"]
    assert got["processing"] == {"segmenting": "skipped"}
    assert [a.get("name") for a in got["attributions"]] == ["我", "张三"]   # 没有身份的 s3 不归属、不建人
    fix = client.post("/v1/person/attributions:assign", headers=REC, json={
        "item_id": res["item_id"], "locator": {"time_ms": [10000, 14500]}, "person_id": "p_4"}).json()
    assert fix["updated_count"] == 1 and fix["person"]["name"] == "李四"
    attrs = client.get(f"/v1/items/{res['item_id']}", headers=REC).json()["item"]["attributions"]
    assert any(a["person_id"] == "p_4" and a.get("name") == "李四" for a in attrs)


def test_person_endpoints(client):
    me = client.get("/v1/person/me", headers=AS).json()
    assert me["person"]["person_type"] == "user" and me["person"]["name"] == "林小雨"
    lst = client.get("/v1/person/list", headers=AS, params={"source": "inferred"}).json()["persons"]
    assert {p["person_id"] for p in lst} >= {"p_4", "p_5"}
    g = client.get("/v1/person/graph", headers=AS, params={"include_inferred": "false"}).json()
    assert {n["person_id"] for n in g["nodes"]} == {"p_1", "p_3", "p_6"}
    created = client.post("/v1/person", headers=AS, json={
        "name": "赵六", "samples": [{"modality": "face", "ref": {"blob_id": "blob_face_zhangsan"}}]})
    assert created.status_code == 200 and created.json()["samples"][0]["usable"]  # 同一用户的文件可以作为样本
    pid = created.json()["person"]["person_id"]
    assert client.post(f"/v1/person/{pid}:merge", headers=AS, json={"into_person_id": "p_4"}).json()["aliases"] == ["赵六"]
    assert client.get(f"/v1/person/{pid}", headers=AS).json()["error"]["details"]["merged_into"] == "p_4"
    rel = client.post("/v1/person/relations", headers=AS, json={"from_person_id": "me", "to_person_id": "p_4",
                                                                 "type": "同事"}).json()
    assert rel["relation_id"] == "rel_2" and rel["source"] == "user"  # 确认了已推断的那条
    assert client.delete("/v1/person/me", headers=AS).status_code == 400


def test_old_framework_removed(client):
    """第一版的记忆接口、增强理解、派生结果都已去掉（decisions/0001），旧 scope 不能再申请。"""
    assert client.post("/v1/memories:search", headers=AS, json={"query": "x"}).status_code == 404
    assert client.get("/v1/memories/mem_1", headers=AS).status_code == 404
    assert client.post("/v1/understanding/asr", headers=REC, json={"blob_id": "blob_101"}).status_code == 404
    assert client.get("/v1/items/itm_101/derivations", headers=AS).status_code == 404
    for scope in ("memories:write", "understanding:run"):
        assert client.post("/v1/tokens", headers=AS, json={"scopes": [scope]}).status_code == 400
    assert client.get("/v1/items/itm_201", headers=BOB).status_code == 404  # alice 的数据 bob 看不到


def test_settings_and_changes(client):
    assert {a["app_id"] for a in client.get("/v1/apps", headers=AS).json()["apps"]} == {"recorder", "assistant", "wearable"}
    cat = client.get("/v1/catalog", headers=AS, params={"owner_app_id": "recorder"}).json()["entries"]
    assert {e["subtype"] for e in cat} == {"recording.meeting", "recording.call"}
    start = client.get("/v1/changes", headers=AS).json()
    client.patch("/v1/person/p_5", headers=REC, json={"name": "王五"})
    ch = client.get("/v1/changes", headers=AS, params={"cursor": start["next_cursor"]}).json()["changes"]
    assert ch[0]["type"] == "person.updated" and ch[0]["person_id"] == "p_5"
    assert client.get("/v1/person/p_5", headers=AS).json()["person"]["name"] == "王五"


def test_admin(client):
    assert client.get("/admin/v1/apps").status_code == 401
    r = client.post("/admin/v1/apps", headers=ADMIN, json={"app_id": "partner", "name": "合作方", "owner": "o",
                                                          "account_domain": "demo"}).json()
    assert r["sk"] and r["trust"] == "third_party"
    d = client.post("/admin/v1/users:delete", headers=ADMIN, json={"account_domain": "demo", "user_id": "u_alice"})
    assert d.status_code == 202
    assert client.get("/v1/items/itm_101", headers=AS).status_code == 404
    assert client.get("/v1/person/list", headers=AS).json()["persons"][0]["person_type"] == "user"  # 重新建档


def test_identify_async(client):
    """:identify 异步：202 + 比对单（本进程没接生产链路时就地执行完）；结果按比对单取；别人的比对单 404。
    待确认问题的两个接口（一直是 501 的占位）已经去掉。"""
    body = {"modality": "voice", "subjects": [
        {"key": "spk1", "samples": [{"ref": {"blob_id": "blob_101"}, "range_ms": [0, 4500]}], "hint": {"name": "张三"}},
        {"key": "spk2", "samples": [{"ref": {"blob_id": "blob_101"}, "range_ms": [5000, 9500]}], "hint": {"role": "user"}},
        {"key": "spk3", "samples": [{"ref": {"blob_id": "blob_101"}, "range_ms": [10000, 14500]}]}]}
    r = client.post("/v1/person:identify", headers=REC, json=body)
    assert r.status_code == 202
    x = r.json()
    got = client.get(f"/v1/person/identifications/{x['identification_id']}", headers=REC).json()
    assert got["status"] == "done" and [(a["key"], a["status"]) for a in got["results"]] == \
        [("spk1", "matched"), ("spk2", "matched"), ("spk3", "created")]
    assert got["results"][0]["person_id"] == "p_3" and got["results"][0]["name"] == "张三"
    assert client.get(f"/v1/person/identifications/{x['identification_id']}",
                      headers={**REC, "X-User-Id": "u_bob"}).status_code == 404
    assert client.post("/v1/person:identify", headers=REC, json={"subjects": [{"key": "k", "samples": [
        {"ref": {"blob_id": "blob_101"}}]}]}).status_code == 400   # 没有 modality
    paths = client.get("/openapi.json").json()["paths"]
    assert not [p for p in paths if "questions" in p], "待确认问题的接口已去掉"
    assert client.get("/v1/person/questions", headers=REC).status_code == 404   # 现在只是一个不存在的人物代号
    assert client.get("/v1/person/p_3", headers=REC).status_code == 200  # 固定路径没有吃掉人物路由


def test_recording_to_context_over_http(tmp_path):
    """真实的 HTTP 链路：pipeline=local（后台线程 + 真实时钟），写入带身份的转写 → 读上下文包拿到当天的叙事。"""
    import time
    c = make(tmp_path, pipeline="local", pipeline_silence_seconds=0, pipeline_debounce_seconds=0)
    model = c.app.state.runtime.pipeline.models.get("life_timeline")  # 真实时钟：归事件、梗概的防抖调成 0，不等 30 分钟
    model.assign_delay = model.event_debounce = model.story_debounce = 0
    model.followups = {"life_timeline.assign": 0}
    rec = {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
           "external_id": "http-rec-1", "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {
               "media_type": "audio", "ref": {"blob_id": "blob_101"},
               "participants": [{"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}],
               "transcript": {"segments": [{"time_ms": [0, 4000], "sender": {"id": "s1"}, "text": "方案定了。"},
                                           {"time_ms": [5000, 9000], "sender": {"id": "s2"}, "text": "好。"}]}}}
    r = c.post("/v1/items:batch", headers=REC, json={"items": [rec]})
    assert r.status_code == 200 and r.json()["results"][0]["status"] == "accepted"
    body = {"time_range": {"from": "2026-11-10T00:00:00+08:00", "to": "2026-11-11T00:00:00+08:00"}}
    deadline, memories = time.time() + 10, []
    while time.time() < deadline and not memories:
        memories = c.post("/v1/context:query", headers=REC, json=body).json()["sections"][0]["memories"]
        time.sleep(0.1)
    assert memories and memories[0]["data"]["period"] == "2026-11-10"
    item = c.get(f"/v1/items/{r.json()['results'][0]['item_id']}", headers=REC).json()["item"]
    assert item["processing"]["segmenting"] == "done" and item["observation_id"].startswith("obs_")
    assert c.post("/v1/context:query", headers=REC, json={"memory_types": ["nope"]}).status_code == 400
    # 下钻、按层级读挪到了人生叙事的专属接口：context:query 不再认这两个字段
    for gone in ({"memory_ids": ["mem_x"]}, {"types": {"life_timeline": {"limit": 1}}}):
        assert c.post("/v1/context:query", headers=REC, json=gone).status_code == 400
    got = c.post("/v1/memories/life_timeline:get", headers=REC, json={"periods": ["2026-11-10"],
                                                                     "include_segments": True}).json()
    assert got["complete"] and got["memories"][0]["memory_id"] == memories[0]["memory_id"] and got["segments"]
    listed = c.post("/v1/memories/life_timeline:list", headers=REC, json={"levels": ["day", "month", "year"]}).json()
    assert {m["data"]["level"] for m in listed["memories"]} == {"day", "month", "year"} and listed["next_cursor"] is None
    st = c.post("/v1/memories/life_timeline:status", headers=REC, json={"periods": ["2026-11-10", "2025"]}).json()
    assert [u["state"] for u in st["units"]] == ["ready", "none"]
    for path, body in (("get", {"periods": ["2026-11-31"]}), ("get", {}), ("list", {"cursor": "bad"}),
                       ("list", {"levels": ["week"]}), ("status", {"periods": []})):
        r = c.post(f"/v1/memories/life_timeline:{path}", headers=REC, json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request", (path, body, r.json())
    token = c.post("/v1/tokens", headers=REC, json={"scopes": ["items:read"]}).json()["token"]
    r = c.post("/v1/memories/life_timeline:list", headers={"Authorization": f"Bearer {token}"}, json={})
    assert r.status_code == 403
    assert c.post("/mock/reset").status_code == (409 if _SQLITE or _MYSQL else 200)


def test_life_events_routes(client):
    """人生事件的两个接口：走统一信封和认证；参数校验返回 400；没有事件时返回空列表。"""
    r = client.post("/v1/memories/life_timeline/events:list", headers=AS, json={})
    assert r.status_code == 200 and r.json()["events"] == [] and r.json()["complete"] is True
    assert client.post("/v1/memories/life_timeline/events:list", headers=AS, json={"status": ["nope"]}).status_code == 400
    assert client.post("/v1/memories/life_timeline/events:list", headers=AS, json={"cursor": "bad"}).status_code == 400
    r = client.post("/v1/memories/life_timeline/events:get", headers=AS, json={"event_ids": ["evt_x"]})
    assert r.status_code == 200 and r.json()["events"] == []
    assert client.post("/v1/memories/life_timeline/events:get", headers=AS, json={"event_ids": []}).status_code == 400
    assert client.post("/v1/memories/life_timeline/events:get", headers=AS,
                       json={"event_ids": [f"e{i}" for i in range(21)]}).status_code == 400
    assert client.post("/v1/memories/life_timeline/events:list", json={}).status_code in (401, 403)


def test_person_snapshot_routes(client):
    """人生快照的两个接口：版本列表、批量（含历史）；参数校验返回 400。"""
    r = client.get("/v1/person/me/snapshots", headers=AS)
    assert r.status_code == 200 and r.json()["versions"] == [] and r.json()["next_cursor"] is None
    r = client.post("/v1/person/snapshots:list", headers=AS, json={"latest_only": True})
    assert r.status_code == 200 and isinstance(r.json()["snapshots"], list)
    assert client.post("/v1/person/snapshots:list", headers=AS, json={"from_day": "2026/11/10"}).status_code == 400
    assert client.get("/v1/person/me/snapshots", headers=AS, params={"cursor": "bad"}).status_code == 400
    assert client.get("/v1/person/p_nope/snapshots", headers=AS).status_code == 404


def test_register_people_with_voiceprints_then_batch_fetch_and_attribute(client):
    """实验流程：提前注册本人和周围固定角色的声纹 → 转写前批量取声纹 → ASR 把说话人对上人物、写转写带 person_id → 话归到这个人。"""
    SV = {"X-App-Key": "ak_mock_wearable", "X-User-Id": "sv-exp"}

    def blob(name):
        r = client.post("/v1/blobs:register", headers=SV,
                        json={"key": f"wearable/voiceprint/demo/{name}.m4a", "mime_type": "audio/mp4", "name": f"{name}.m4a"})
        assert r.status_code == 200, r.json()
        return r.json()["blob_id"]

    assert client.post("/v1/person/me/samples", headers=SV,
                       json={"samples": [{"modality": "voice", "ref": {"blob_id": blob("v1")}}]}).status_code == 200
    friend = client.post("/v1/person", headers=SV, json={"name": "老周", "relation_to_user": "朋友",
                         "samples": [{"modality": "voice", "ref": {"blob_id": blob("laoyou")}}]}).json()["person"]["person_id"]
    boss = client.post("/v1/person", headers=SV, json={"name": "王总", "relation_to_user": "老板",
                       "samples": [{"modality": "voice", "ref": {"blob_id": blob("boss")}}]}).json()["person"]["person_id"]
    plain = client.post("/v1/person", headers=SV, json={"name": "没声纹的人"}).json()["person"]["person_id"]
    # 不指定人：有声纹的全部人物，本人在前，每个样本带下载地址
    got = client.post("/v1/person/samples:list", headers=SV, json={"modality": ["voice"]}).json()["persons"]
    assert got[0]["person_type"] == "user" and {x["person_id"] for x in got[1:]} == {friend, boss}
    assert all(x["samples"] and x["samples"][0]["download"]["url"] for x in got)
    assert plain not in {x["person_id"] for x in got}
    # 指定人：按请求顺序，没有样本的给空数组
    got = client.post("/v1/person/samples:list", headers=SV, json={"person_ids": [boss, plain, "me"]}).json()["persons"]
    assert [x["person_id"] for x in got][:2] == [boss, plain] and got[1]["samples"] == [] and got[2]["person_type"] == "user"
    assert client.post("/v1/person/samples:list", headers=SV, json={"person_ids": ["p_nope"]}).status_code == 404
    assert client.post("/v1/person/samples:list", headers=SV, json={"modality": ["smell"]}).status_code == 400
    # 别的用户看不到
    other = {**SV, "X-User-Id": "sv-other"}
    assert client.post("/v1/person/samples:list", headers=other, json={}).json()["persons"] == []
    # ASR 把说话人对上了人物：转写里带 sender.person_id，这个人的话归到他名下
    item = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": "exp-rec-1", "thread_id": "exp-rec", "occurred_at": "2026-11-16T10:00:00+08:00",
            "source": {"origin": "wearable"}, "payload": {"messages": [
                {"id": "u1", "role": "participant", "sender": {"id": "spk1", "person_id": friend},
                 "at": "2026-11-16T10:00:00+08:00", "content": [{"type": "text", "text": "最近还在找方向。"}]},
                {"id": "u2", "role": "user", "at": "2026-11-16T10:00:05+08:00",
                 "content": [{"type": "text", "text": "来我们团队聊聊？"}]}]}}
    res = client.post("/v1/items:batch", headers=SV, json={"items": [item]}).json()["results"][0]
    assert res["status"] == "accepted"
    attrs = client.get(f"/v1/items/{res['item_id']}", headers=SV).json()["item"]["attributions"]
    assert {(a["person_id"], a["source"]) for a in attrs} >= {(friend, "imported")}


def test_identity_change_backfills_over_http(tmp_path):
    """ASR 改口：同一个 thread 里 spk1 先声明老周、下一个文件声明王总 → 上一个文件里 spk1 的话回填给王总；显式 null 改回其他人。"""
    client = make(tmp_path, pipeline="local", pipeline_silence_seconds=0, pipeline_debounce_seconds=0)
    SV = {"X-App-Key": "ak_mock_wearable", "X-User-Id": "sv-bind"}
    friend = client.post("/v1/person", headers=SV, json={"name": "老周"}).json()["person"]["person_id"]
    boss = client.post("/v1/person", headers=SV, json={"name": "王总"}).json()["person"]["person_id"]

    def item(ext, at, sender):
        return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
                "external_id": ext, "thread_id": "bind-rec", "occurred_at": at, "source": {"origin": "wearable"},
                "payload": {"messages": [{"id": "m1", "role": "participant", "sender": sender, "at": at,
                                          "content": [{"type": "text", "text": "最近还在找方向。"}]}]}}

    def speaker(iid):
        attrs = client.get(f"/v1/items/{iid}", headers=SV).json()["item"]["attributions"]
        return [a["person_id"] for a in attrs if a["role"] == "speaker"]

    first = client.post("/v1/items:batch", headers=SV, json={"items": [
        item("b-1", "2026-11-16T10:00:00+08:00", {"id": "spk1", "person_id": friend})]}).json()["results"][0]["item_id"]
    time.sleep(0.5)
    assert speaker(first) == [friend]
    client.post("/v1/items:batch", headers=SV, json={"items": [
        item("b-2", "2026-11-16T10:05:00+08:00", {"id": "spk1", "person_id": boss})]})
    deadline = time.time() + 10
    while time.time() < deadline and speaker(first) != [boss]:
        time.sleep(0.2)
    assert speaker(first) == [boss]
    third = client.post("/v1/items:batch", headers=SV, json={"items": [
        item("b-3", "2026-11-16T10:06:00+08:00", {"id": "spk1"})]}).json()["results"][0]["item_id"]
    deadline = time.time() + 10
    while time.time() < deadline and speaker(third) != [boss]:
        time.sleep(0.2)
    assert speaker(third) == [boss]                       # 不带：沿用最新身份
    client.post("/v1/items:batch", headers=SV, json={"items": [
        item("b-4", "2026-11-16T10:07:00+08:00", {"id": "spk1", "person_id": None})]})
    deadline = time.time() + 10
    while time.time() < deadline and speaker(first):
        time.sleep(0.2)
    assert speaker(first) == [] and speaker(third) == []  # 显式 null：改回其他人
    bad = client.post("/v1/items:batch", headers=SV, json={"items": [
        item("b-5", "2026-11-16T10:08:00+08:00", {"id": "spk1", "person_id": 7})]}).json()["results"][0]
    assert bad["status"] == "rejected" and bad["error"]["details"]["path"].endswith("sender.person_id")


def test_optional_capabilities_are_off_by_default(tmp_path, monkeypatch):
    """身份比对、画像解读默认关：不组装、不声明模型阶段（不用为它们配模型）；身份比对接口返回 501；画像照常。"""
    from kristal.domain.graph.identify_prompts import STAGES as PERSON_STAGES
    from kristal.domain.graph.interpretation.registry import STAGES as INTERPRET_STAGES
    from kristal.starter.runtime import declared_stages
    monkeypatch.delenv("KRISTAL_RECOGNITION_ENABLED")
    monkeypatch.delenv("KRISTAL_INTERPRETATION_ENABLED")
    assert not Settings(_env_file=None).recognition_enabled and not Settings(_env_file=None).interpretation_enabled
    c = make(tmp_path)
    ctx = c.app.state.services.ctx
    assert ctx.recognition is None and ctx.person_interpretations is None and ctx.person_profiles is not None
    off = declared_stages(False, False)
    assert not off & set(PERSON_STAGES) and not off & set(INTERPRET_STAGES) and "person.profile" in off
    assert set(PERSON_STAGES) | set(INTERPRET_STAGES) <= declared_stages()
    r = c.post("/v1/person:identify", headers=REC, json={"modality": "voice", "subjects": [
        {"key": "spk1", "samples": [{"ref": {"blob_id": "blob_101"}, "range_ms": [0, 4500]}]}]})
    assert r.status_code == 501 and r.json()["error"]["code"] == "not_implemented"


def test_strict_by_default_and_admin_needs_a_configured_token(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTAL_AUTH_MODE", raising=False)
    assert Settings(_env_file=None).auth_mode == "strict"
    c = make(tmp_path, auth_mode="strict")
    assert c.get("/admin/v1/apps", headers=ADMIN).status_code == 401              # 没配管理凭证：管理接口不可用
    assert c.get("/v1/apps", headers=AS).status_code == 401                         # 不签名的请求不认
    c2 = make(tmp_path, auth_mode="strict", admin_token="adm")
    assert c2.get("/admin/v1/apps", headers={"X-Admin-Token": "adm"}).status_code == 200
    assert c2.get("/admin/v1/apps", headers=ADMIN).status_code == 401
