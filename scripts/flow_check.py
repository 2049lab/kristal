"""核心流程验收：对一个正在运行的 kristal 按 docs/api.md §0 的全流程逐项调用并核对结果。

用法：
    kristal &                                   # 先起服务（relaxed 或 strict 都行）
    python scripts/flow_check.py --base http://127.0.0.1:8000

每次运行前服务应是刚启动的状态，并加载了示例数据（KRISTAL_MOCK_DATA_DIR=tests/fixtures/mock_data）。脚本自己签名，所以 strict 模式也能跑。
结果打印到终端并写入 logs/flow_check.log。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kristal.infrastructure import signing  # noqa: E402

KEYS = {"as": ("ak_mock_assistant", "sk_mock_assistant_not_secret"),
        "rec": ("ak_mock_recorder", "sk_mock_recorder_not_secret")}


class Client:
    def __init__(self, base: str, admin_token: str):
        self.http = httpx.Client(base_url=base, timeout=10)
        self.admin_token = admin_token
        # 调用时写协议路径 /v1/...；签名的 PATH 要用实际请求路径，即带上根路径（如 /api/mem）
        self.base_path = urlparse(base).path.rstrip("/")

    def call(self, method: str, path: str, who=None, user: str | None = "u_alice", token: str | None = None,
             params: dict | None = None, body=None, admin: bool = False, raw: bytes | None = None,
             headers: dict | None = None) -> httpx.Response:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        headers = {**({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})}
        if admin:
            headers["X-Admin-Token"] = self.admin_token
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        elif who:
            ak, sk = KEYS[who] if who in KEYS else who
            ts, nonce = str(int(time.time())), uuid.uuid4().hex
            items = sorted((k, str(v)) for k, v in (params or {}).items())
            canon = signing.canonical_string(method, self.base_path + path, items, user or "", ts, nonce, data)
            headers.update({"X-App-Key": ak, "X-Timestamp": ts, "X-Nonce": nonce,
                            "X-Signature": signing.sign(sk, canon)})
            if user:
                headers["X-User-Id"] = user
        url = path + ("?" + urlencode(sorted((params or {}).items())) if params else "")
        return self.http.request(method, url, content=data, headers=headers)


class Report:
    def __init__(self):
        self.passed, self.failed, self.lines = 0, [], []

    def check(self, flow: str, name: str, ok: bool, detail: str = "") -> bool:
        line = f"[{'PASS' if ok else 'FAIL'}] {flow} · {name}" + ("" if ok else f"  —— {detail}")
        print(line)
        self.lines.append(line)
        if ok:
            self.passed += 1
        else:
            self.failed.append(line)
        return ok


def run(c: Client, r: Report) -> None:  # noqa: C901  按流程顺序写，读起来就是验收清单
    j = lambda resp: resp.json()["data"]  # noqa: E731  响应统一是 {code, msg, data}
    env = {"schema_version": "1.0", "kind_version": "1", "occurred_at": "2026-11-10T10:00:00+08:00"}

    # ---------- 通用约定 ----------
    f = "通用约定"
    ok = c.call("GET", "/v1/items/itm_101", "as").json()
    r.check(f, "成功响应 {code:0, msg, data, trace_id}", ok["code"] == 0 and ok["msg"] == "ok" and ok["trace_id"])
    mine = c.call("GET", "/v1/items/itm_101", "as", headers={"X-Trace-Id": "flow-check.1"})
    r.check(f, "调用方传的 trace_id 沿用（响应头、响应体）", mine.headers.get("X-Trace-Id") == "flow-check.1"
            and mine.json()["trace_id"] == "flow-check.1")
    err = c.call("GET", "/v1/items/itm_201", "rec")
    r.check(f, "错误响应带数字码和标识", err.status_code == 404 and err.json()["code"] == 40401
            and err.json()["data"]["error"] == "not_found")
    r.check(f, "未知字段 400", c.call("POST", "/v1/items:batch", "as", body={"items": [{}], "oops": 1}).status_code == 400)
    noauth = c.call("GET", "/admin/v1/apps")
    r.check(f, "缺管理凭证 40102", noauth.status_code == 401 and noauth.json()["code"] == 40102)

    # ---------- 接入 ----------
    f = "接入"
    reg = c.call("POST", "/admin/v1/apps", admin=True, body={
        "app_id": "partner", "name": "合作方", "owner": "qa@example.com", "account_domain": "demo",
        "read_scopes": ["media/*"], "trust": "third_party"})
    r.check(f, "平台注册第三方 app，SK 只给一次", reg.status_code == 200 and j(reg).get("sk"))
    partner = (j(reg)["ak"], j(reg)["sk"])
    r.check(f, "新 app 能调用", c.call("GET", "/v1/apps", partner, user=None).status_code == 200)
    r.check(f, "app 列表（第三方也能看全部，不含负责人）",
            {a["app_id"] for a in j(c.call("GET", "/v1/apps", partner, user=None))["apps"]} == {
                "recorder", "assistant", "wearable", "partner"} and all("owner" not in a for a in j(
                    c.call("GET", "/v1/apps", partner, user=None))["apps"]))
    prof = j(c.call("GET", "/v1/apps/me/profile", "rec", user=None))
    r.check(f, "读 App Profile", prof["types"]["media/audio"]["default_visibility"] == "app")
    r.check(f, "第一期 8 种标准类型清单", {f"{t['kind']}/{t['subtype']}" for t in j(c.call("GET", "/v1/types", "rec",
            user=None))["types"]} == {
                "conversation/transcript.ambient", "conversation/agent.session",
                "document/note", "document/doc",
                "media/image", "media/audio", "media/video", "media/file"})
    r.check(f, "origin 清单", any(o["origin"] == "glasses" for o in j(c.call("GET", "/v1/origins", "rec",
                                                                            user=None))["origins"]))
    r.check(f, "注册自定义类型", c.call("PUT", "/v1/types/custom/x.recorder.todo", "rec", user=None, body={
        "version": "1", "schema": {"type": "object", "required": ["title"]}}).status_code == 200)
    tok = c.call("POST", "/v1/tokens", "rec", body={"scopes": ["items:write", "blobs:write", "items:read",
                                                               "persons:read"]})
    r.check(f, "后端换令牌", tok.status_code == 200 and len(j(tok)["scopes"]) == 4)
    token = j(tok)["token"]
    r.check(f, "令牌缺 scope 403", c.call("GET", "/v1/permissions", token=token).status_code == 403)
    r.check(f, "已去掉的 scope 不能申请", c.call("POST", "/v1/tokens", "rec", body={
        "scopes": ["understanding:run"]}).status_code == 400)

    # ---------- 读取与授权（mock 数据里的故事） ----------
    f = "读取与授权"
    m = j(c.call("GET", "/v1/items/itm_101", "as"))
    r.check(f, "助理读会议：权限设置 perm_1 放行，带说话人归属", m["complete"] and [
        a.get("name") for a in m["item"]["attributions"]] == ["张三", "我", None])
    call = j(c.call("GET", "/v1/items/itm_103", "as"))
    r.check(f, "银行来电（密级 once）被挡住", call["item"] is None and call["withheld"][0]["subtype"] == "transcript.ambient")
    r.check(f, "once 对写入方也要确认", j(c.call("GET", "/v1/items/itm_103", "rec"))["item"] is None)
    r.check(f, "录音 app 没资格读对话 → 404", c.call("GET", "/v1/items/itm_201", "rec").status_code == 404)
    chat = j(c.call("GET", "/v1/items/itm_201", "as"))
    m3 = chat["item"]["payload"]["messages"][2]
    r.check(f, "会话里 session 消息只留占位", m3.get("withheld") and m3["content"] == [])
    r.check(f, "带对的 session_id 全部可读", j(c.call("GET", "/v1/items/itm_201", "as", params={
        "session_id": "chat-20261106-review"}))["complete"])
    tk = call["withheld"][0]["ticket"]
    r.check(f, "未批准 :read 403", c.call("POST", f"/v1/tickets/{tk}:read", "as", body={}).status_code == 403)
    ap = j(c.call("POST", "/v1/tickets:approve", "as", body={"level": "once", "grants": [{"ticket": tk, "all": True}]}))
    r.check(f, "批准“仅一次”", ap["results"][0] == {"ticket": tk, "status": "approved"})
    r.check(f, "取回", j(c.call("POST", f"/v1/tickets/{tk}:read", "as", body={}))["item"]["item_id"] == "itm_103")
    r.check(f, "用完再读 410", c.call("POST", f"/v1/tickets/{tk}:read", "as", body={}).status_code == 410)
    tk2 = j(c.call("GET", "/v1/items/itm_103", "as"))["withheld"][0]["ticket"]
    ap = j(c.call("POST", "/v1/tickets:approve", "as", body={"level": "session", "session_id": "s1",
                                                            "grants": [{"ticket": tk2, "all": True}]}))
    r.check(f, "批准“本会话”生成设置", bool(ap["results"][0].get("permission_id")))
    r.check(f, "同会话能读、换会话要再问", j(c.call("GET", "/v1/items/itm_103", "as", params={"session_id": "s1"}))["item"]
            and j(c.call("GET", "/v1/items/itm_103", "as", params={"session_id": "s2"}))["item"] is None)
    tk_p = j(c.call("GET", "/v1/items/itm_101", partner))["withheld"][0]["ticket"]
    r.check(f, "第三方批准别人的数据 → 单项 forbidden", j(c.call("POST", "/v1/tickets:approve", partner, body={
        "level": "app", "grants": [{"ticket": tk_p, "all": True}]}))["results"][0]["error"]["error"] == "forbidden")
    many = j(c.call("POST", "/v1/items:get", "as", body={"item_ids": ["itm_101", "itm_103", "itm_999"]}))
    r.check(f, "批量读原文：能读 / 挡住 / 不存在", [i["item_id"] for i in many["items"]] == ["itm_101"]
            and many["not_found"] == ["itm_999"])
    r.check(f, "能读原文才能读文件", c.call("GET", "/v1/blobs/blob_101", "as").status_code == 200
            and c.call("GET", "/v1/blobs/blob_101", partner).status_code == 404)

    # ---------- 设置页 ----------
    f = "设置页"
    cat = j(c.call("GET", "/v1/catalog", "as", params={"owner_app_id": "recorder"}))["entries"]
    r.check(f, "数据目录", {e["subtype"] for e in cat} == {"audio", "transcript.ambient"})
    r.check(f, "第三方的数据目录只有自己的", j(c.call("GET", "/v1/catalog", partner))["entries"] == [])
    perms = j(c.call("GET", "/v1/permissions", "as", params={"owner_app_id": "recorder"}))["permissions"]
    r.check(f, "列出权限设置", any(p["permission_id"] == "perm_1" for p in perms))
    pu = c.call("PUT", "/v1/permissions", "as", body={"owner_app_id": "recorder", "target": {
        "scope": "media/audio"}, "grantee_app_id": "assistant", "level": "deny"})
    r.check(f, "设成禁止", pu.status_code == 200 and c.call("GET", "/v1/items/itm_101", "as").status_code == 404)
    c.call("PUT", "/v1/permissions", "as", body={"owner_app_id": "recorder", "target": {
        "scope": "media/audio"}, "grantee_app_id": "assistant", "level": "app"})
    r.check(f, "改回一直允许", c.call("GET", "/v1/items/itm_101", "as").status_code == 200)
    sh = c.call("PUT", "/v1/permissions", "rec", body={"owner_app_id": "recorder", "target": {
        "scope": "media/audio"}, "grantee_app_id": "partner", "level": "app"})
    r.check(f, "写入方共享给第三方", j(sh)["set_by"] == "owner" and j(c.call("GET", "/v1/items/itm_101", partner))["item"])
    r.check(f, "第三方改别人的数据 403", c.call("PUT", "/v1/permissions", partner, body={
        "owner_app_id": "recorder", "target": {"scope": "media/file"}, "grantee_app_id": "partner",
        "level": "app"}).status_code == 403)
    aud = j(c.call("GET", "/v1/audit", "as", params={"actor_app_id": "partner"}))["records"]
    r.check(f, "审计：谁看过我的数据", len(aud) > 0)

    # ---------- 用户隔离、旧框架已去掉 ----------
    f = "隔离与旧框架"
    r.check(f, "用户隔离：alice 看不到 bob 的数据", c.call("GET", "/v1/items/itm_301", "as").status_code == 404
            and j(c.call("GET", "/v1/items/itm_301", "as", user="u_bob"))["item"]["external_id"]
            == "chat-20261106-guitar")
    r.check(f, "第一版记忆接口已去掉 404", c.call("POST", "/v1/memories:search", "as", body={
        "query": "x"}).status_code == 404 and c.call("GET", "/v1/memories/mem_1", "as").status_code == 404)
    r.check(f, "增强理解、派生结果已去掉 404", c.call("POST", "/v1/understanding/asr", "rec", body={
        "blob_id": "blob_101"}).status_code == 404 and c.call("GET", "/v1/items/itm_101/derivations",
                                                             "as").status_code == 404)

    # ---------- 社交图谱 ----------
    f = "社交图谱"
    me = j(c.call("GET", "/v1/person/me", "as"))["person"]
    r.check(f, "用户本人用 me 访问", me["person_id"] == "p_1" and me["person_type"] == "user")
    newbie = j(c.call("GET", "/v1/person/me", "as", user="u_newbie"))["person"]
    r.check(f, "新用户第一次出现自动建档", newbie["person_type"] == "user" and newbie["source"] == "user")
    lst = j(c.call("GET", "/v1/person/list", "as", params={"source": "inferred"}))["persons"]
    r.check(f, "列表：只看服务推断的", {p["person_id"] for p in lst} >= {"p_4", "p_5"})
    g = j(c.call("GET", "/v1/person/graph", "as", params={"include_inferred": "false"}))
    r.check(f, "图谱：只看确认过的", {n["person_id"] for n in g["nodes"]} == {"p_1", "p_3", "p_6"})
    zs = j(c.call("GET", "/v1/person/p_3", "as"))
    r.check(f, "人物详情：样本和关系", zs["person"]["samples"] == {"voice": 1, "face": 1, "body": 0}
            and zs["relations"])
    cr = j(c.call("POST", "/v1/person", "as", body={"name": "赵六", "relation_to_user": "朋友", "samples": [
        {"modality": "face", "ref": {"blob_id": "blob_face_zhangsan"}}]}))
    r.check(f, "注册人物（名字 + 照片）", cr["person"]["source"] == "user" and cr["samples"][0]["usable"])
    zl = cr["person"]["person_id"]
    r.check(f, "注册时缺内容 400", c.call("POST", "/v1/person", "as", body={}).status_code == 400)
    r.check(f, "修改人物", j(c.call("PATCH", f"/v1/person/{zl}", "as", body={"aliases": ["老赵"]}))["aliases"] == ["老赵"])
    rel = j(c.call("POST", "/v1/person/relations", "as", body={"from_person_id": "me", "to_person_id": zl,
                                                                "type": "朋友"}))
    r.check(f, "新增关系", rel["from_person_id"] == "p_1")
    r.check(f, "修改关系", j(c.call("PATCH", f"/v1/person/relations/{rel['relation_id']}", "as", body={
        "type": "大学同学"}))["type"] == "大学同学")
    r.check(f, "删除关系", c.call("DELETE", f"/v1/person/relations/{rel['relation_id']}", "as").status_code == 200)
    smp = j(c.call("POST", "/v1/person/me/samples", "as", body={"samples": [
        {"modality": "voice", "ref": {"blob_id": "blob_voice_me"}}]}))["samples"][0]
    r.check(f, "补充本人样本", smp["usable"])
    again = j(c.call("POST", "/v1/person/me/samples", "as", body={"samples": [
        {"modality": "voice", "ref": {"blob_id": "blob_voice_me"}}]}))["samples"][0]
    r.check(f, "同一个文件再注册：返回原来那条（幂等）", again["sample_id"] == smp["sample_id"])
    voices = j(c.call("GET", "/v1/person/me/samples", "as", params={"modality": "voice"}))["samples"]
    mine = next((x for x in voices if x["sample_id"] == smp["sample_id"]), None)
    r.check(f, "样本列表：只有声音的锚点样本，带下载地址", bool(mine) and bool(mine.get("download", {}).get("url"))
            and all(x["modality"] == "voice" and x["kind"] == "anchor" for x in voices), str(voices)[:200])
    r.check(f, "删除样本", c.call("DELETE", f"/v1/person/me/samples/{smp['sample_id']}", "as").status_code == 200)
    asg = j(c.call("POST", "/v1/person/attributions:assign", "as", body={
        "item_id": "itm_101", "locator": {"time_ms": [10000, 14500]},
        "new_person": {"name": "王五", "relation_to_user": "同事"}}))
    r.check(f, "订正“这段是王五”：同一个声音的两场会一起改", asg["updated_count"] == 2
            and asg["item_ids"] == ["itm_101", "itm_102"] and asg["sample"]["usable"])
    a2 = j(c.call("GET", "/v1/items/itm_102", "as"))["item"]["attributions"]
    r.check(f, "历史原文自动指向新人物", any(a.get("name") == "王五" for a in a2))
    mg = j(c.call("POST", "/v1/person/p_5:merge", "as", body={"into_person_id": asg["person"]["person_id"]}))
    r.check(f, "合并 p_5 进王五", mg["name"] == "王五")
    gone = c.call("GET", "/v1/person/p_5", "as")
    r.check(f, "被合并的人物 404 并给出去向", gone.status_code == 404 and gone.json()["data"]["details"]["merged_into"]
            == asg["person"]["person_id"])
    r.check(f, "删除人物", c.call("DELETE", "/v1/person/p_6", "as").status_code == 200)
    mentioned = [a for a in j(c.call("GET", "/v1/items/itm_202", "as"))["item"]["attributions"]
                 if a["person_id"] == "p_6"]
    r.check(f, "删除后原文归属不再显示名字", bool(mentioned) and all("name" not in a for a in mentioned))
    r.check(f, "不能删本人", c.call("DELETE", "/v1/person/me", "as").status_code == 400)

    # ---------- 录音写入：调用方自带带身份的转写 ----------
    f = "录音写入"
    audio = silent_wav(5)   # 真的能解码的音频：身份比对要从里面截片段
    bl = j(c.call("POST", "/v1/blobs", token=token, body={"sha256": hashlib.sha256(audio).hexdigest(),
                                                           "size": len(audio), "mime_type": "audio/wav"}))
    r.check(f, "申请上传", bl["status"] == "pending")
    c.http.put(bl["upload"]["url"], content=audio, headers=bl["upload"].get("headers") or {})
    r.check(f, "上传完成", j(c.call("POST", f"/v1/blobs/{bl['blob_id']}:complete", token=token))["status"] == "ready")
    st = j(c.call("GET", "/v1/changes", token=token))
    rec = {**env, "kind": "media", "subtype": "audio", "external_id": "flow-rec-1", "payload": {
        "media_type": "audio", "ref": {"blob_id": bl["blob_id"]},
        "participants": [{"id": "s1", "role": "user"}, {"id": "s2", "person_id": "p_3"}, {"id": "s3"}],
        "transcript": {"segments": [
            {"time_ms": [0, 4500], "sender": {"id": "s1"}, "text": "下周一前把方案发给张总。"},
            {"time_ms": [5000, 9500], "sender": {"id": "s2"}, "text": "好，我周二看。"},
            {"time_ms": [10000, 14500], "sender": {"id": "s3"}, "text": "我来约会议室。"}]}}}
    sub = j(c.call("POST", "/v1/items:batch", token=token, body={"items": [rec]}))["results"][0]
    r.check(f, "写入带 person_id 的转写", sub["status"] == "accepted")
    got = j(c.call("GET", f"/v1/items/{sub['item_id']}", token=token))["item"]
    pipeline = c.call("GET", "/healthz").json()["data"].get("pipeline", "off")
    if pipeline == "off":
        r.check(f, "processing 只有 segmenting，观察层未接入时为 skipped",
                got["processing"] == {"segmenting": "skipped"}, str(got["processing"]))
    else:
        r.check(f, "生产链路接入：segmenting 进入 pending / running / done",
                got["processing"]["segmenting"] in ("pending", "running", "done"), str(got["processing"]))
    r.check(f, "说话人归属：本人 / 张三；没有身份的 s3 不归属", [a.get("name") for a in got["attributions"]]
            == ["我", "张三"] and got["attributions"][1]["source"] == "imported")
    types = [x["type"] for x in j(c.call("GET", "/v1/changes", token=token, params={"cursor": st["next_cursor"]}))[
        "changes"]]
    r.check(f, "变更 item.created", "item.created" in types and "understanding.completed" not in types, str(types))

    # ---------- 写入 ----------
    f = "写入"
    note = {**env, "kind": "document", "subtype": "note", "external_id": "flow-note",
            "payload": {"content": [{"type": "text", "text": "v1"}]}}
    res = j(c.call("POST", "/v1/items:batch", "as", body={"items": [note]}))["results"][0]
    r.check(f, "新写入 accepted", res["status"] == "accepted")
    r.check(f, "重复写 duplicate", j(c.call("POST", "/v1/items:batch", "as", body={"items": [note]}))["results"][0][
        "status"] == "duplicate")
    res2 = j(c.call("POST", "/v1/items:batch", "as", body={"items": [{**note, "payload": {
        "content": [{"type": "text", "text": "v2"}]}}]}))["results"][0]
    r.check(f, "内容变化覆盖，version 2", res2["status"] == "updated" and res2["version"] == 2)
    r.check(f, "lookup", j(c.call("GET", "/v1/items:lookup", "as", params={"kind": "document",
                                                                          "external_id": "flow-note"}))["item_id"]
            == res["item_id"])
    conv = {**env, "kind": "conversation", "subtype": "agent.session", "external_id": "flow-chat", "visibility": "app",
            "payload": {"messages": [{"id": "a", "role": "user", "at": "2026-11-10T09:00:00+08:00", "content": [{"type": "text", "text": "明天和三哥吃饭"}]}]}}
    cid = j(c.call("POST", "/v1/items:batch", "as", body={"items": [conv]}))["results"][0]["item_id"]
    at = j(c.call("GET", f"/v1/items/{cid}", "as"))["item"]["attributions"]
    r.check(f, "写入即零样本归属：本人说话、提到张三（别名三哥）",
            {(a["role"], a["person_id"]) for a in at} >= {("speaker", "p_1"), ("mentioned", "p_3")})
    bad = j(c.call("POST", "/v1/items:batch", "as", body={"items": [
        {**note, "external_id": "b1", "subtype": "health.mood"},
        {**note, "external_id": "b2", "kind": "custom", "subtype": "x.recorder.todo"}]}))["results"]
    r.check(f, "不合格逐条拒绝", [x["error"]["code"] for x in bad] == [42201, 40301])
    no_tz = {k: v for k, v in note.items() if k != "occurred_at"}
    bad = j(c.call("POST", "/v1/items:batch", "as", body={"items": [
        {**note, "external_id": "t1", "occurred_at": "2026-11-10T02:00:00Z"},
        {**note, "external_id": "t2", "occurred_at": "2026-11-10T10:00:00"},
        {**no_tz, "external_id": "t3"},
        {**conv, "external_id": "t4", "payload": {"messages": [{**conv["payload"]["messages"][0],
                                                                "at": "2026-11-10T01:00:00Z"}]}}]}))["results"]
    r.check(f, "发生时间写成 Z、不带偏移、缺 occurred_at、消息时间写成 Z：逐条拒绝",
            [(x["status"], x["error"]["details"]["path"]) for x in bad] == [
                ("rejected", "$.occurred_at"), ("rejected", "$.occurred_at"), ("rejected", "$.occurred_at"),
                ("rejected", "$.payload.messages[0].at")], str(bad)[:300])
    r.check(f, "改密级", j(c.call("POST", f"/v1/items/{res['item_id']}:set-visibility", "as", body={
        "visibility": "domain"}))["visibility"] == "domain")
    r.check(f, "重新处理 202", c.call("POST", f"/v1/items/{res['item_id']}:reprocess", "as", body={
        "stages": ["segmenting"]}).status_code == 202)
    r.check(f, "旧阶段名 400", c.call("POST", f"/v1/items/{res['item_id']}:reprocess", "as", body={
        "stages": ["memory"]}).status_code == 400)

    # ---------- 上下文包与身份接口 ----------
    f = "上下文包"
    ctoken = j(c.call("POST", "/v1/tokens", "rec", body={"scopes": ["memories:read", "persons:read",
                                                                  "persons:write"]}))["token"]
    week = {"from": "2026-11-04T00:00:00+08:00", "to": "2026-11-12T00:00:00+08:00"}
    pkg = c.call("POST", "/v1/context:query", token=ctoken, body={"time_range": week})
    data = j(pkg)
    r.check(f, "按记忆类型分组，没有内容也返回空组", pkg.status_code == 200 and data["recipe"] == "default"
            and [x["memory_type"] for x in data["sections"]] == ["life_timeline", "social_graph"], str(data)[:200])
    r.check(f, "不认识的组合规则 400", c.call("POST", "/v1/context:query", token=ctoken,
                                         body={"recipe": "nope"}).status_code == 400)
    r.check(f, "time_range 倒置 400", c.call("POST", "/v1/context:query", token=ctoken, body={
        "time_range": {"from": week["to"], "to": week["from"]}}).status_code == 400)
    r.check(f, "time_range 不带时区 400", c.call("POST", "/v1/context:query", token=ctoken, body={
        "time_range": {"from": "2026-11-01T00:00:00"}}).status_code == 400)
    r.check(f, "缺 memories:read 403", c.call("POST", "/v1/context:query", token=j(c.call(
        "POST", "/v1/tokens", "rec", body={"scopes": ["items:read"]}))["token"], body={}).status_code == 403)
    as_ctoken = j(c.call("POST", "/v1/tokens", "as", body={"scopes": ["memories:read", "persons:read",
                                                                      "persons:write"]}))["token"]
    if pipeline != "off":  # 生产链路接入时：录音 + 助手会话融合写成当天人生叙事（assistant 获授权可读，recorder 未获授权返回 withheld）
        deadline, mems = time.time() + 120, []
        while time.time() < deadline and not mems:
            mems = j(c.call("POST", "/v1/context:query", token=as_ctoken, body={"time_range": {
                "from": "2026-11-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"}}))["sections"][0]["memories"]
            time.sleep(2)
        r.check(f, "录音写成当天的人生叙事", bool(mems) and mems[0]["memory_type"] == "life_timeline"
                and "{{" not in mems[0]["content"], str(mems)[:200])
        rec_pkg = j(c.call("POST", "/v1/context:query", token=ctoken, body={"time_range": {
            "from": "2026-11-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"}}))
        r.check(f, "跨 app 配料表隔离：未获授权的 recorder 读不到含 assistant 私有素材的融合记忆",
                rec_pkg["sections"][0]["memories"] == [], str(rec_pkg)[:200])
    if pipeline != "off" and mems:
        qa = c.call("POST", "/v1/context:query", token=as_ctoken, body={
            "query": "周会定检索方案", "conversation": [{"role": "user", "text": "上周的会"}]})
        qm = j(qa)["sections"][0]["memories"] if qa.status_code == 200 else []
        r.check(f, "带问题读取：按相关度排、带 score", bool(qm) and all("score" in m for m in qm), str(j(qa))[:200])
    r.check(f, "conversation 角色不对 400", c.call("POST", "/v1/context:query", token=ctoken, body={
        "query": "q", "conversation": [{"role": "system", "text": "x"}]}).status_code == 400)
    r.check(f, "下钻挪到人生叙事接口：context:query 不再认 memory_ids、types", all(
        c.call("POST", "/v1/context:query", token=ctoken, body=b).status_code == 400
        for b in ({"memory_ids": ["mem_x"]}, {"types": {"life_timeline": {"limit": 1}}})))

    f = "人生叙事接口"
    lt = lambda m, body: c.call("POST", f"/v1/memories/life_timeline:{m}", token=as_ctoken, body=body)  # noqa: E731
    page = lt("list", {"levels": ["day", "month", "year"], "limit": 1})
    r.check(f, ":list 200、带 next_cursor 和 withheld", page.status_code == 200 and
            {"memories", "next_cursor", "complete", "withheld"} <= set(j(page)), str(j(page))[:200])
    r.check(f, ":list 坏游标、不认识的层级 400", lt("list", {"cursor": "bad"}).status_code == 400
            and lt("list", {"levels": ["week"]}).status_code == 400)
    got = lt("get", {"periods": ["2026-11", "2026"]})
    r.check(f, ":get 按周期取 200", got.status_code == 200 and isinstance(j(got)["memories"], list))
    r.check(f, ":get memory_ids、periods 二选一，周期格式不对 400", lt("get", {}).status_code == 400
            and lt("get", {"periods": ["2026-13"]}).status_code == 400)
    st = lt("status", {"periods": ["2026-11-10", "2026-11", "2020"]})
    r.check(f, ":status 每个周期一项", st.status_code == 200 and [u["level"] for u in j(st)["units"]] ==
            ["day", "month", "year"] and j(st)["units"][2]["state"] == "none", str(j(st))[:200])
    if pipeline != "off" and mems:
        r.check(f, ":get 取到上下文包里的同一条叙事", [m["memory_id"] for m in j(lt("get", {
            "memory_ids": [mems[0]["memory_id"]]}))["memories"]] == [mems[0]["memory_id"]])
        r.check(f, ":status 已生成的是 ready", j(lt("status", {"periods": [mems[0]["data"]["period"]]}))
                ["units"][0]["state"] == "ready")

    f = "社交图谱记忆接口"
    sg = lambda m, body: c.call("POST", f"/v1/memories/social_graph:{m}", token=ctoken, body=body)  # noqa: E731
    sg_page = sg("list", {"limit": 5})
    r.check(f, ":list 200、带 next_cursor 和 withheld", sg_page.status_code == 200
            and {"memories", "next_cursor", "complete", "withheld"} <= set(j(sg_page)), str(j(sg_page))[:200])
    r.check(f, ":list 坏游标 400", sg("list", {"cursor": "bad"}).status_code == 400)
    r.check(f, ":get 缺参数 400", sg("get", {}).status_code == 400)
    sg_got = sg("get", {"person_ids": ["p_3"], "include_clues": True})
    r.check(f, ":get 按人物代号取 200", sg_got.status_code == 200 and isinstance(j(sg_got)["memories"], list))
    sg_graph = sg("graph", {})
    r.check(f, ":graph 返回以本人为中心的属性图 {nodes, edges}", sg_graph.status_code == 200
            and j(sg_graph)["nodes"][0]["is_user"] is True and isinstance(j(sg_graph)["edges"], list),
            str(j(sg_graph))[:200])

    f = "身份比对接口"
    ident = c.call("POST", "/v1/person:identify", token=ctoken, body={"modality": "voice", "subjects": [
        {"key": "spk1", "samples": [{"ref": {"blob_id": bl["blob_id"]}, "range_ms": [0, 4500]}]}]})
    if ident.status_code == 501:  # 可选能力，默认关（KRISTAL_RECOGNITION_ENABLED）
        r.check(f, "没启用时返回 501 not_implemented", j(ident).get("error") == "not_implemented", str(j(ident))[:200])
    else:
        r.check(f, "异步：202 + 比对单", ident.status_code == 202 and j(ident).get("identification_id"),
                str(j(ident))[:200])
    if ident.status_code == 202:
        iid, deadline, got = j(ident)["identification_id"], time.time() + 60, {}
        while time.time() < deadline:
            got = j(c.call("GET", f"/v1/person/identifications/{iid}", token=ctoken))
            if got.get("status") in ("done", "failed"):
                break
            time.sleep(1)
        r.check(f, "按比对单取结果：每个对象一条（静音、没线索 → 不会认成已有的人）", got.get("status") == "done" and [
            x["key"] for x in got["results"]] == ["spk1"] and got["results"][0]["status"] in ("created", "unknown"),
                str(got)[:200])
        r.check(f, "别的用户取不到这张比对单（404）", c.call(
            "GET", f"/v1/person/identifications/{iid}", "rec", user="u_bob").status_code == 404)

    # ---------- 删除与注销 ----------
    f = "删除与注销"
    unobs = j(c.call("POST", "/v1/items:batch", "as", body={"items": [
        {**env, "kind": "custom", "subtype": "x.assistant.draft", "external_id": "flow-unobs", "payload": {"k": 1}}
    ]}))["results"][0]["item_id"]
    r.check(f, "删除未入观察层的原文 202，之后读不到", c.call("DELETE", f"/v1/items/{unobs}", "as").status_code == 202
            and c.call("GET", f"/v1/items/{unobs}", "as").status_code == 404)
    r.check(f, "删除已入观察层的原文 202，之后读不到", c.call("DELETE", f"/v1/items/{res['item_id']}", "as").status_code == 202
            and c.call("GET", f"/v1/items/{res['item_id']}", "as").status_code == 404)
    dd = c.call("POST", "/v1/data:delete", "rec", body={"filter": {"subtypes": ["audio", "transcript.*"]}})
    st = j(c.call("GET", f"/v1/data/deletions/{j(dd)['deletion_id']}", "rec"))
    r.check(f, "按条件删：进入了观察层的也删（段和记忆随后异步更新）", st["status"] == "done"
            and st["skipped"] == 0 and st["deleted"] >= 3, str(st))
    ud = c.call("POST", "/admin/v1/users:delete", admin=True, body={"account_domain": "demo", "user_id": "u_alice"})
    r.check(f, "注销 202", ud.status_code == 202)
    r.check(f, "注销后数据全删", c.call("GET", "/v1/items/itm_201", "as").status_code == 404)
    r.check(f, "注销后令牌失效", c.call("GET", "/v1/person/list", token=token).status_code == 401)
    r.check(f, "bob 不受影响", j(c.call("GET", "/v1/items/itm_301", "as", user="u_bob"))["item"] is not None)


def silent_wav(seconds: int) -> bytes:
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000 * seconds)
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000", help="服务地址，含根路径（配了 KRISTAL_BASE_PATH 时带上它）")
    ap.add_argument("--admin-token", default="flow-check")
    args = ap.parse_args()
    c, rep = Client(args.base, args.admin_token), Report()
    try:
        run(c, rep)
    except Exception as e:  # 中途崩溃也把已有结果落盘
        import traceback; traceback.print_exc()
        rep.check("脚本", "未预期的异常", False, repr(e))
    summary = f"\n通过 {rep.passed}，失败 {len(rep.failed)}"
    print(summary)
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "flow_check.log").write_text("\n".join(rep.lines) + summary + "\n", encoding="utf-8")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
