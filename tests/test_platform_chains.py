"""平台、文件、授权三条链路的端到端用例（HTTP，跑在内存 / SQLite / MySQL 上，见 test_api_e2e.make）：

- 管理：注册 app、改、列、读、加 / 停 AK、注销用户和进度、注册标准类型和 origin；管理凭证必填；
- 配置：账号域内的 app、App Profile 读写、类型和 origin 清单、自定义类型只能注册本 app 前缀；
- 文件：申请上传 → 直传 → 完成（校验大小、sha256）→ 读和下载；登记外部对象；不存在、别人的文件；
- 授权：读到被挡住的数据 → 票据 → 批准 → 取回；票据翻页；权限设置的增删改；第三方看不到别人的票据。
"""

from __future__ import annotations

import hashlib

import pytest

from test_api_e2e import ADMIN, AS, REC, make


@pytest.fixture()
def c(tmp_path):
    return make(tmp_path)


def test_admin_apps_keys_types_origins(c):
    assert c.get("/admin/v1/apps").status_code == 401                              # 管理凭证必填
    app = c.post("/admin/v1/apps", headers=ADMIN, json={"app_id": "notes", "name": "Notes", "owner": "o",
                                                         "account_domain": "demo"}).json()
    assert app["ak"] and app["sk"] and app["trust"] == "third_party"
    assert c.post("/admin/v1/apps", headers=ADMIN, json={"app_id": "notes", "name": "x", "owner": "o"}).status_code == 409
    assert c.patch("/admin/v1/apps/notes", headers=ADMIN, json={"name": "Notes 2"}).json()["name"] == "Notes 2"
    assert "notes" in {a["app_id"] for a in c.get("/admin/v1/apps", headers=ADMIN,
                                                    params={"account_domain": "demo"}).json()["apps"]}
    assert c.get("/admin/v1/apps/nope", headers=ADMIN).status_code == 404
    k2 = c.post("/admin/v1/apps/notes/keys", headers=ADMIN).json()
    keys = c.get("/admin/v1/apps/notes", headers=ADMIN).json()["keys"]
    assert {k["ak"] for k in keys} == {app["ak"], k2["ak"]} and all("sk" not in k for k in keys)   # SK 只给一次
    me = {"X-App-Key": k2["ak"], "X-User-Id": "u_alice"}
    assert c.get("/v1/apps", headers=me).status_code == 200
    assert c.delete(f"/admin/v1/apps/notes/keys/{k2['ak']}", headers=ADMIN).status_code == 200   # 信封里 data 为空
    assert c.get("/v1/apps", headers=me).status_code == 401                         # 停用的 AK 不再认
    assert c.patch("/admin/v1/apps/notes", headers=ADMIN, json={"status": "disabled"}).status_code == 200
    assert c.get("/v1/apps", headers={"X-App-Key": app["ak"], "X-User-Id": "u_alice"}).status_code == 403

    t = c.put("/admin/v1/types/event/health.steps", headers=ADMIN, json={"version": "1"}).json()
    assert t["version"] == "1"
    assert "health.steps" in {x["subtype"] for x in c.get("/v1/types", headers=AS).json()["types"]}
    assert c.put("/admin/v1/origins/ring", headers=ADMIN, json={"name": "Ring", "description": "智能戒指"}).status_code == 200
    assert "ring" in {o["origin"] for o in c.get("/v1/origins", headers=AS).json()["origins"]}


def test_user_deletion_and_progress(c):
    d = c.post("/admin/v1/users:delete", headers=ADMIN, json={"account_domain": "demo", "user_id": "u_alice"}).json()
    st = c.get(f"/admin/v1/deletions/{d['deletion_id']}", headers=ADMIN).json()
    assert st["status"] in ("running", "done")
    assert c.get("/v1/items/itm_101", headers=AS).status_code == 404
    assert c.get("/admin/v1/deletions/del_nope", headers=ADMIN).status_code == 404


def test_app_profile_and_custom_types(c):
    p = c.get("/v1/apps/me/profile", headers=REC).json()
    p2 = c.put("/v1/apps/me/profile", headers=REC,
               json={**p, "context": {**(p.get("context") or {}), "description": "会议录音 app"}}).json()
    assert p2["context"]["description"] == "会议录音 app" and c.get("/v1/apps/me/profile", headers=REC).json() == p2
    ok = c.put("/v1/types/event/x.recorder.note_mark", headers=REC, json={"version": "1"})
    assert ok.status_code == 200
    assert c.put("/v1/types/event/x.assistant.note_mark", headers=REC, json={"version": "1"}).status_code == 403
    assert c.put("/v1/types/event/health.fake", headers=REC, json={"version": "1"}).status_code in (400, 403)


def test_blob_upload_register_and_errors(c):
    data = b"hello blob"
    sha = hashlib.sha256(data).hexdigest()
    b = c.post("/v1/blobs", headers=REC, json={"sha256": sha, "size": len(data), "mime_type": "text/plain",
                                              "name": "a.txt"}).json()
    assert b["status"] == "pending" and b["upload"]["method"] == "PUT"
    path = b["upload"]["url"].split("testserver", 1)[1]
    assert "expires=" in path and "sig=" in path                                               # 地址带过期时间和签名
    assert c.put(path.split("?")[0], content=data).status_code == 404                          # 不带签名不认
    assert c.put(path[:-4] + "0000", content=data).status_code == 404                          # 签名不对不认
    assert c.post(f"/v1/blobs/{b['blob_id']}:complete", headers=REC).status_code in (400, 409, 422)  # 还没传
    assert c.put(path, content=b"wrong!").status_code == 200
    assert c.post(f"/v1/blobs/{b['blob_id']}:complete", headers=REC).status_code in (400, 409, 422)  # 内容对不上
    assert c.put(path, content=data).status_code == 200
    assert c.post(f"/v1/blobs/{b['blob_id']}:complete", headers=REC).json()["status"] == "ready"
    got = c.get(f"/v1/blobs/{b['blob_id']}", headers=REC).json()
    assert got["size"] == len(data) and c.get(got["download"]["url"].split("testserver", 1)[1]).content == data
    assert c.get(f"/v1/blobs/{b['blob_id']}", headers={**REC, "X-User-Id": "u_bob"}).status_code == 404
    assert c.get("/v1/blobs/blob_nope", headers=REC).status_code == 404
    dup = c.post("/v1/blobs", headers=REC, json={"sha256": sha, "size": len(data), "mime_type": "text/plain"}).json()
    assert dup["blob_id"] == b["blob_id"] or dup["status"] in ("pending", "ready")            # 同内容：复用或新建
    reg = c.post("/v1/blobs:register", headers={"X-App-Key": "ak_mock_wearable", "X-User-Id": "u_alice"},
                 json={"key": "wearable/audio/demo/rec-001.m4a", "mime_type": "audio/mp4"}).json()
    assert reg["status"] == "ready" and reg["size"] > 0
    bad = c.post("/v1/blobs:register", headers=REC, json={"key": "kristal/own/object", "mime_type": "audio/mp4"})
    assert bad.status_code in (400, 403)                                                       # 服务自己的前缀不许登记
    missing = c.post("/v1/blobs:register", headers=REC, json={"key": "nope/missing.m4a", "mime_type": "audio/mp4"})
    assert missing.status_code in (400, 404, 422)


def test_tickets_approve_read_and_permissions(c):
    """读到被挡住的数据 → 票据 → 批准一次 → 取回（用完失效）；第三方不能批准别人的数据，要写入方设权限；删掉设置恢复默认。"""
    r = c.get("/v1/items/itm_103", headers=AS).json()
    assert r["item"] is None and r["withheld"]
    tk = r["withheld"][0]["ticket"]
    page = c.get(f"/v1/tickets/{tk}/items", headers=AS).json()
    assert "itm_103" in str(page)
    assert c.post(f"/v1/tickets/{tk}:read", headers=AS, json={}).status_code == 403           # 还没批准
    appr = c.post("/v1/tickets:approve", headers=AS, json={"level": "once", "grants": [{"ticket": tk, "all": True}]})
    assert appr.json()["results"][0]["status"] == "approved"
    assert c.post(f"/v1/tickets/{tk}:read", headers=AS, json={}).json()["item"]["item_id"] == "itm_103"
    again = c.post(f"/v1/tickets/{tk}:read", headers=AS, json={}).json()
    assert again["error"]["code"] == "ticket_expired"                                          # 一次性批准用完即失效
    assert c.get(f"/v1/tickets/{tk}/items", headers=REC).status_code in (403, 404, 410)        # 别的 app 看不到这张票据

    c.post("/admin/v1/apps", headers=ADMIN, json={"app_id": "partner", "name": "P", "owner": "o",
                                                   "account_domain": "demo", "read_scopes": ["media/recording.*"]})
    keys = c.get("/admin/v1/apps/partner", headers=ADMIN).json()["keys"]
    P = {"X-App-Key": keys[0]["ak"], "X-User-Id": "u_alice"}
    w = c.get("/v1/items/itm_101", headers=P).json()
    tk2 = w["withheld"][0]["ticket"]
    res = c.post("/v1/tickets:approve", headers=P, json={"level": "app", "grants": [{"ticket": tk2, "all": True}]})
    assert res.json()["results"][0]["error"]["error"] == "forbidden"                          # 第三方不能批准别人的
    perm = c.put("/v1/permissions", headers=REC, json={"owner_app_id": "recorder", "grantee_app_id": "partner",
                                                       "target": {"scope": "media/recording.meeting"},
                                                       "level": "app"}).json()
    assert perm["permission_id"]
    assert perm["permission_id"] in {p["permission_id"] for p in c.get("/v1/permissions", headers=REC).json()["permissions"]}
    assert c.get("/v1/items/itm_101", headers=P).json()["item"]["item_id"] == "itm_101"
    assert c.delete(f"/v1/permissions/{perm['permission_id']}", headers=REC).status_code == 200
    assert c.get("/v1/items/itm_101", headers=P).json()["item"] is None
    audit = c.get("/v1/audit", headers=REC).json()["records"]
    assert any(a["actor_app_id"] == "partner" for a in audit)                                  # 第三方的读都有审计
