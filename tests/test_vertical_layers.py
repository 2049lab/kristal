"""纵切面能力（发现层、Item 层、Segment 层、多模态流式读写、HTTP Server 与本地库模式对称性）全链路测试。"""

from __future__ import annotations

import hashlib
import io
import os
import tracemalloc
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from kristal import Kristal, KristalClient, KristalError
from kristal.starter.config import Settings
from kristal.starter.web.app import create_app


def _unwrap_client(app) -> TestClient:
    """将 EnvelopeRoute 的 {code, msg, data} 自动断言并解包，便于 HTTP 协议测试。"""
    raw = TestClient(app)

    class _Client:
        def request(self, method: str, url: str, **kw):
            r = raw.request(method, url, **kw)
            if url.startswith("/files/"):
                return r
            body = r.json()
            assert "trace_id" in body
            r._unwrapped = body["data"]
            return r

        def get(self, url: str, **kw):
            return self.request("GET", url, **kw)

        def post(self, url: str, **kw):
            return self.request("POST", url, **kw)

        def put(self, url: str, **kw):
            return self.request("PUT", url, **kw)

    return _Client()  # type: ignore[return-value]


def test_public_discovery_endpoints_ignore_missing_or_invalid_auth(tmp_path):
    """GET /v1/types、/v1/origins、/v1/memories/types 在 strict 模式下免认证，即使带无效凭证也不报错。"""
    app = create_app(Settings(
        storage="memory",
        pipeline="off",
        llm_provider="mock",
        auth_mode="strict",
        admin_token="adm-secret",
        log_dir=tmp_path / "logs",
    ))
    with TestClient(app) as c:
        # 1. 完全不带任何认证头：公开标准类型目录严格收敛为第一期 8 种类型
        r_types = c.get("/v1/types")
        assert r_types.status_code == 200
        type_keys = {f"{t['kind']}/{t['subtype']}" for t in r_types.json()["data"]["types"]}
        assert type_keys == {
            "conversation/transcript.ambient",
            "conversation/agent.session",
            "document/note",
            "document/doc",
            "media/image",
            "media/audio",
            "media/video",
            "media/file",
        }
        # 确保没有泄露内部切段状态字段
        for entry in r_types.json()["data"]["types"]:
            assert "segmentable" not in entry

        r_origins = c.get("/v1/origins")
        assert r_origins.status_code == 200
        assert {"apple_watch", "claude_code", "glasses"} <= {o["origin"] for o in r_origins.json()["data"]["origins"]}

        r_mtypes = c.get("/v1/memories/types")
        assert r_mtypes.status_code == 200
        mt_map = {m["memory_type"]: m for m in r_mtypes.json()["data"]["memory_types"]}
        assert mt_map["life_timeline"]["mode"] == "builtin"
        assert "conversation/transcript.ambient" in mt_map["life_timeline"]["sources"]
        assert "media/audio" in mt_map["life_timeline"]["sources"]
        assert mt_map["social_graph"]["mode"] == "builtin"

        # 2. 带错误的 AK/SK 或伪造的 Bearer Token，依然 200 放行不校验签名
        bad_headers = {"X-App-Key": "nonexistent-ak", "X-Signature": "bad", "Authorization": "Bearer fake-token"}
        assert c.get("/v1/types", headers=bad_headers).status_code == 200
        assert c.get("/v1/origins", headers=bad_headers).status_code == 200
        assert c.get("/v1/memories/types", headers=bad_headers).status_code == 200


def test_items_list_cross_timezone_filters_pagination_light_and_tickets(tmp_path):
    """Item 纵切面检索：跨时区时刻排序、多维过滤、页码分页、轻模式省略 payload、once 票据批准取回。"""
    with Kristal(data_dir=tmp_path / "kdata", storage="sqlite", pipeline="local",
                 app="health-app", llm_provider="mock") as k:
        # 写入跨时区原始事件（event/* 不会进 Segment，保存在 Item 层）：
        # item A: 东京 10:30+09:00 -> UTC 01:30（物理时刻更早，但字符串 "10:30" > "10:00"）
        # item B: 新加坡 10:00+08:00 -> UTC 02:00
        # item C: 纽约前一日 21:30-05:00 -> UTC 02:30
        k.add(items=[
            {
                "schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "x.health-app.heart_rate",
                "external_id": "hr-tokyo", "occurred_at": "2026-12-10T10:30:00+09:00",
                "source": {"origin": "apple_watch", "device_id": "watch-jp"},
                "visibility": "domain",
                "payload": {"value": 72, "unit": "bpm"},
            },
            {
                "schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "x.health-app.heart_rate",
                "external_id": "hr-sg", "occurred_at": "2026-12-10T10:00:00+08:00",
                "source": {"origin": "apple_watch", "device_id": "watch-sg"},
                "visibility": "domain",
                "payload": {"value": 85, "unit": "bpm"},
            },
            {
                "schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "x.health-app.workout",
                "external_id": "wo-nyc", "occurred_at": "2026-12-09T21:30:00-05:00",
                "source": {"origin": "garmin", "device_id": "garmin-1"},
                "visibility": "once",
                "payload": {"attributes": {"sport": "running", "km": 5}},
            },
            {
                "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                "external_id": "note-1", "occurred_at": "2026-12-10T11:00:00+08:00",
                "visibility": "app",
                "payload": {"content": [{"type": "text", "text": "长篇阅读笔记正文"}]},
            },
        ], user_id="u_tz")

        # 1. 跨时区物理时刻升序：hr-tokyo (01:30Z) 必须排在 hr-sg (02:00Z) 前面，note-1 (03:00Z) 最后；once 的 wo-nyc 进 withheld
        asc_res = k.items("u_tz", order="asc", page=1, page_size=10)
        assert [x["external_id"] for x in asc_res["items"]] == ["hr-tokyo", "hr-sg", "note-1"]
        assert asc_res["total"] == 3 and asc_res["has_more"] is False
        assert asc_res["complete"] is False
        assert len(asc_res["withheld"]) == 1 and asc_res["withheld"][0]["subtype"] == "x.health-app.workout"

        # 2. 分页与 include_payload=False 轻模式
        p1 = k.items("u_tz", kinds=["event"], subtypes=["x.health-app.*"], include_payload=False, order="asc",
                     page=1, page_size=1)
        assert p1["total"] == 2 and p1["has_more"] is True
        assert p1["items"][0]["external_id"] == "hr-tokyo"
        assert "payload" not in p1["items"][0] and "attributions" not in p1["items"][0]

        p2 = k.items("u_tz", kinds=["event"], subtypes=["x.health-app.*"], include_payload=True, order="asc",
                     page=2, page_size=1)
        assert p2["total"] == 2 and p2["has_more"] is False
        assert p2["items"][0]["external_id"] == "hr-sg"
        assert p2["items"][0]["payload"]["value"] == 85

        # 3. 按 origin / device_id / time_range 精确筛选
        by_dev = k.items("u_tz", origins=["apple_watch"], device_ids=["watch-jp"])
        assert [x["external_id"] for x in by_dev["items"]] == ["hr-tokyo"]

        by_window = k.items("u_tz", time_range={
            "from": "2026-12-10T01:45:00Z",
            "to": "2026-12-10T02:15:00Z",
        })
        assert [x["external_id"] for x in by_window["items"]] == ["hr-sg"]

        # 4. 跨 App 权限隔离：reader-app 只能读 domain 密级的两条，读不到 app 密级的 note-1
        r_view = k.app("reader-app").items("u_tz", order="asc")
        assert [x["external_id"] for x in r_view["items"]] == ["hr-tokyo", "hr-sg"]

        # 5. catalog 能反映用户实际有哪些 kind/subtype
        cat = k.catalog("u_tz")
        assert {(e["kind"], e["subtype"]) for e in cat["entries"]} == {
            ("event", "x.health-app.heart_rate"),
            ("event", "x.health-app.workout"),
            ("document", "note"),
        }


def test_segments_list_get_filters_person_merge_light_and_ticket_release(tmp_path):
    """Segment 纵切面检索：类型/素材线/时间窗/出场人物（含本人 me 与合并人物）、轻模式、覆盖作废过滤、segments:read 令牌与票据取回。"""
    app = create_app(Settings(
        data_dir=tmp_path / "srv",
        storage="sqlite",
        pipeline="local",
        llm_provider="mock",
        auth_mode="relaxed",
        admin_token="adm",
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
        log_dir=tmp_path / "logs",
    ))
    with TestClient(app) as raw:
        adm = {"X-Admin-Token": "adm"}
        rec_ak = raw.post("/admin/v1/apps", headers=adm, json={
            "app_id": "recorder", "name": "录音笔", "owner": "dev", "account_domain": "d1",
            "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]["ak"]
        reader_ak = raw.post("/admin/v1/apps", headers=adm, json={
            "app_id": "viewer", "name": "看板", "owner": "dev", "account_domain": "d1",
            "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]["ak"]

        rec_h = {"X-App-Key": rec_ak, "X-User-Id": "u1"}
        view_h = {"X-App-Key": reader_ak, "X-User-Id": "u1"}

        # 创建两个人物 p_old 和 p_keep，之后把 p_old 合并进 p_keep
        p_keep = raw.post("/v1/person", headers=rec_h, json={"name": "张三", "relation_to_user": "同事"}).json()["data"]["person"]["person_id"]
        p_old = raw.post("/v1/person", headers=rec_h, json={"name": "老张"}).json()["data"]["person"]["person_id"]

        # 写入两条会话（一条 domain 密级含 p_old，一条 once 密级需确认）
        raw.post("/v1/items:batch", headers=rec_h, json={"items": [
            {
                "schema_version": "1.0", "kind": "conversation", "kind_version": "1",
                "subtype": "transcript.ambient", "external_id": "mtg-1", "thread_id": "th-mtg-1",
                "occurred_at": "2026-12-12T14:00:00+08:00", "visibility": "domain",
                "payload": {"messages": [
                    {"id": "m1", "role": "participant", "at": "2026-12-12T14:00:05+08:00",
                     "sender": {"id": "s1", "person_id": p_old, "name": "老张"},
                     "content": [{"type": "text", "text": "今天对齐纵切面接口设计。"}]},
                    {"id": "m2", "role": "user", "at": "2026-12-12T14:00:20+08:00",
                     "content": [{"type": "text", "text": "没问题，分页用 page 和 page_size。"}]},
                ]},
            },
            {
                "schema_version": "1.0", "kind": "conversation", "kind_version": "1",
                "subtype": "agent.session", "external_id": "call-secret", "thread_id": "th-call-1",
                "occurred_at": "2026-12-12T16:00:00+08:00", "visibility": "once",
                "payload": {"messages": [
                    {"id": "c1", "role": "user", "at": "2026-12-12T16:00:05+08:00",
                     "content": [{"type": "text", "text": "私密会话内容。"}]},
                ]},
            },
        ]})
        flushed = raw.post("/v1/memories:flush", headers=rec_h, json={}).json()["data"]
        import time as _time
        deadline = _time.time() + 15
        while flushed["status"] == "running" and _time.time() < deadline:
            _time.sleep(0.2)
            flushed = raw.get(f"/v1/memories/flushes/{flushed['flush_id']}", headers=rec_h).json()["data"]
        assert flushed["status"] == "done"

        # 合并 p_old -> p_keep
        assert raw.post(f"/v1/person/{p_old}:merge", headers=rec_h, json={"into_person_id": p_keep}).status_code == 200

        # 1. 短期令牌缺少 segments:read 返回 403；具备 segments:read 正常访问，且可用于 /v1/catalog
        tok_items_only = raw.post("/v1/tokens", headers=view_h, json={"scopes": ["items:read"]}).json()["data"]["token"]
        assert raw.post("/v1/segments:list", headers={"Authorization": f"Bearer {tok_items_only}"}, json={}).status_code == 403

        tok_seg = raw.post("/v1/tokens", headers=view_h,
                           json={"scopes": ["segments:read", "tickets:approve"]}).json()["data"]["token"]
        seg_auth = {"Authorization": f"Bearer {tok_seg}"}
        assert raw.get("/v1/catalog", headers=seg_auth).status_code == 200

        # 2. 轻模式 segments:list（include_entries=False）：返回 mtg-1 段，once 段进入 withheld；人物名字渲染为合并后的“张三”
        res_light = raw.post("/v1/segments:list", headers=seg_auth, json={
            "kinds": ["conversation"],
            "include_entries": False,
            "page": 1,
            "page_size": 10,
        }).json()["data"]
        assert res_light["total"] == 1 and res_light["has_more"] is False
        assert res_light["complete"] is False and len(res_light["withheld"]) == 1
        seg0 = res_light["segments"][0]
        assert "entries" not in seg0 and "text" not in seg0
        assert seg0["seq"] == 0 and "attachments" not in seg0 and "data" not in seg0
        assert any(m.get("name") == "张三" for m in seg0["mentions"])

        # 3. 按合并后的人物 p_keep、按本人 me、按 thread_ids 均可命中该段
        for filt in ({"person_ids": [p_keep]}, {"person_ids": ["me"]}, {"thread_ids": ["th-mtg-1"]}):
            hit = raw.post("/v1/segments:list", headers=seg_auth, json=filt).json()["data"]
            assert [s["segment_id"] for s in hit["segments"]] == [seg0["segment_id"]]

        # 4. segments:get 批量点查完整内容（含 entries 与渲染后人名的 text）
        got = raw.post("/v1/segments:get", headers=seg_auth, json={
            "segment_ids": [seg0["segment_id"], "seg_nonexistent"],
        }).json()["data"]
        assert len(got["segments"]) == 1 and got["not_found"] == ["seg_nonexistent"]
        assert "张三" in got["segments"][0]["text"]
        assert len(got["segments"][0]["entries"]) == 2

        # 5. 批准 once 段的票据并经 POST /v1/tickets/{ticket}:read 取回被挡住的 Segment
        tk = res_light["withheld"][0]["ticket"]
        ap = raw.post("/v1/tickets:approve", headers=seg_auth, json={
            "level": "once",
            "grants": [{"ticket": tk, "all": True}],
        }).json()["data"]
        assert ap["results"][0]["status"] == "approved"
        released = raw.post(f"/v1/tickets/{tk}:read", headers=seg_auth, json={}).json()["data"]
        assert len(released["segments"]) == 1
        assert released["segments"][0]["subtype"] == "agent.session"


def test_local_library_and_http_client_multimodal_large_blob_and_vertical_flow(tmp_path):
    """本地库模式（零上云桌面可视化 App 场景）与 HTTP Server + KristalClient 对称性及多 MiB 大文件流式内存安全验证。"""
    # 构造一个 6 MiB（跨多个 1 MiB 分块）的模拟录音文件
    large_audio = tmp_path / "meeting_6mb.m4a"
    chunk_unit = os.urandom(64 * 1024)
    expected_hasher = hashlib.sha256()
    with open(large_audio, "wb") as fh:
        for _ in range(96):  # 96 * 64 KiB = 6 MiB
            fh.write(chunk_unit)
            expected_hasher.update(chunk_unit)
    expected_sha = expected_hasher.hexdigest()
    expected_size = 6 * 1024 * 1024

    # ---------- Part A: 纯本地库模式（SQLite + LocalBlobStorage，不起 HTTP 服务） ----------
    local_dir = tmp_path / "local_kristal"
    with Kristal(data_dir=local_dir, storage="sqlite", pipeline="local", app="viz-app", llm_provider="mock",
                 pipeline_silence_seconds=1, pipeline_debounce_seconds=1) as k:
        assert {"audio", "video", "image", "file"} == {t["subtype"] for t in k.types(kind="media")["types"]}
        assert "glasses" in {o["origin"] for o in k.origins()["origins"]}
        assert "life_timeline" in {m["memory_type"] for m in k.memory_types()["memory_types"]}

        tracemalloc.start()
        b1 = k.put_blob(large_audio, user_id="u_local", mime_type="audio/mp4")
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        # 6 MiB 文件采用 1 MiB 分块流式哈希与落盘，Python 峰值内存分配远小于整文件双倍拷贝
        assert peak_bytes < 4 * 1024 * 1024, f"Streaming peak memory too high: {peak_bytes}"
        assert b1["size"] == expected_size and b1["sha256"] == expected_sha
        assert Path(b1["path"]).is_file()

        # 重复上传同一大文件秒传去重，复用同一个 blob_id
        b2 = k.put_blob(large_audio, user_id="u_local", mime_type="audio/mp4")
        assert b2["blob_id"] == b1["blob_id"]

        # 写入引用该录音文件的 media/audio 原文 + 一条随手记
        k.add(items=[
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1",
                "subtype": "audio", "external_id": "rec-01",
                "occurred_at": "2026-12-15T09:00:00+08:00", "visibility": "app",
                "source": {"origin": "glasses"},
                "payload": {
                    "media_type": "audio",
                    "duration_ms": 180000,
                    "ref": {"blob_id": b1["blob_id"]},
                    "transcript": {"segments": [
                        {"time_ms": [1000, 8000], "role": "user", "text": "我们把本地记忆工作台的多模态播放跑通。"},
                    ]},
                },
            },
            {
                "schema_version": "1.0", "kind": "document", "kind_version": "1",
                "subtype": "note", "external_id": "note-01",
                "occurred_at": "2026-12-15T07:30:00+08:00", "visibility": "app",
                "source": {"origin": "obsidian"},
                "payload": {"content": [{"type": "text", "text": "晨泳 1000 米记录"}]},
            },
        ], user_id="u_local")
        assert k.flush(timeout=30)

        # 从 Memory → Segment → Item → 本地多模态文件全链路贯通
        mems = k.memories("u_local")["memories"]
        assert len(mems) >= 1
        traced = k.trace("u_local", mems[0]["memory_id"])
        assert len(traced["segments"]) >= 1 and len(traced["items"]) >= 1

        segs = k.segments("u_local", kinds=["media"])
        assert segs["total"] == 1
        seg0 = segs["segments"][0]
        assert "attachments" not in seg0 and "data" not in seg0 and seg0["seq"] == 0
        audio_block = seg0["entries"][0]["content"][0]
        assert audio_block["type"] == "audio"
        assert audio_block["ref"]["blob_id"] == b1["blob_id"] and audio_block["time_ms"] == [1000, 8000]
        assert audio_block["description"] == "我们把本地记忆工作台的多模态播放跑通。"

        # 本地可视化 App 通过 blob() 直接拿到磁盘路径播放，或 open_blob() 流式读取
        meta = k.blob("u_local", b1["blob_id"])
        assert Path(meta["path"]).is_file()
        stream_sha = hashlib.sha256()
        with k.open_blob("u_local", b1["blob_id"]) as stream:
            for part in iter(lambda: stream.read(512 * 1024), b""):
                stream_sha.update(part)
        assert stream_sha.hexdigest() == expected_sha

        # 未授权的其他 app 无法读取该用户的私密文件
        with pytest.raises(KristalError) as exc_info:
            k.app("untrusted-other").blob("u_local", b1["blob_id"])
        assert exc_info.value.http_status == 404

    # ---------- Part B: HTTP Server（strict 验签 + 本地文件存储兜底）+ KristalClient 对称验证 ----------
    srv_dir = tmp_path / "http_kristal"
    app = create_app(Settings(
        data_dir=srv_dir,
        storage="sqlite",
        pipeline="local",
        llm_provider="mock",
        auth_mode="strict",
        admin_token="adm-tok",
        public_base_url="http://testserver",
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
        log_dir=tmp_path / "http_logs",
    ))
    with TestClient(app) as tc:
        reg = tc.post("/admin/v1/apps", headers={"X-Admin-Token": "adm-tok"}, json={
            "app_id": "desktop-client", "name": "桌面端", "owner": "dev",
            "account_domain": "default", "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]
        http_transport = httpx.WSGITransport if hasattr(httpx, "ASGITransport") else None
        assert http_transport is not None or tc is not None
        # 复用 TestClient（本身即是 httpx.Client 子类）驱动 KristalClient 走真实 strict 签名请求
        kc = KristalClient("http://testserver", reg["ak"], reg["sk"], client=tc)  # type: ignore[arg-type]

        assert "note" in {t["subtype"] for t in kc.types(kind="document")["types"]}
        assert len(kc.origins()["origins"]) > 0
        assert "life_timeline" in {m["memory_type"] for m in kc.memory_types()["memory_types"]}

        # 通过流对象上传图片/音频文件并自动完成签名 PUT + :complete
        sample_bytes = b"multimodal-stream-payload-" * 1024
        up_blob = kc.put_blob(io.BytesIO(sample_bytes), user_id="u_http", mime_type="audio/mp4", name="clip.m4a")
        assert up_blob["size"] == len(sample_bytes)
        # HTTP 响应绝不泄露服务端本地路径 path，只给签名 download.url
        remote_meta = kc.blob("u_http", up_blob["blob_id"])
        assert "path" not in remote_meta and "download" in remote_meta
        assert kc.read_blob("u_http", up_blob["blob_id"]) == sample_bytes

        kc.add(items=[{
            "schema_version": "1.0", "kind": "media", "kind_version": "1",
            "subtype": "audio", "external_id": "http-rec-1",
            "occurred_at": "2026-12-15T15:00:00+08:00",
            "payload": {
                "media_type": "audio",
                "ref": {"blob_id": up_blob["blob_id"]},
                "transcript": {"segments": [{"time_ms": [0, 3000], "role": "user", "text": "服务端模式联调成功。"}]},
            },
        }], user_id="u_http")
        fl = kc._call("POST", "/v1/memories:flush", "u_http", {})
        import time as _time
        deadline = _time.time() + 15
        while fl["status"] == "running" and _time.time() < deadline:
            _time.sleep(0.2)
            fl = kc._call("GET", f"/v1/memories/flushes/{fl['flush_id']}", "u_http")
        assert fl["status"] == "done"

        http_segs = kc.segments("u_http", include_entries=False)
        assert http_segs["total"] == 1
        sid = http_segs["segments"][0]["segment_id"]
        full_seg = kc.get_segments("u_http", [sid])["segments"][0]
        assert "服务端模式联调成功" in full_seg["text"]

        http_items = kc.items("u_http", kinds=["media"])
        assert http_items["total"] == 1
        iid = http_items["items"][0]["item_id"]
        assert kc.item("u_http", iid)["item"]["external_id"] == "http-rec-1"
        assert kc.get_items("u_http", [iid])["items"][0]["item_id"] == iid
        assert len(kc.catalog("u_http")["entries"]) == 1


def test_forward_compatibility_zero_ddl_and_list_performance(tmp_path):
    """验证 schema.sql 零改动向前兼容存量 SQLite/MySQL 表结构，且千条大 payload 原文下分页检索毫秒级完成。"""
    import subprocess
    import time as _time
    from kristal.infrastructure.clients.sqlite import SQLite
    from kristal.infrastructure.storage.schema import ensure_schema

    # 1. 确认 schema.sql 与 main 分支完全一致（零 DDL 变更）
    diff = subprocess.check_output(
        ["git", "diff", "main", "--", "src/kristal/infrastructure/storage/mysql/schema.sql"],
        cwd=Path(__file__).resolve().parents[1],
    )
    assert diff == b"", "schema.sql should remain untouched for zero-DDL forward compatibility"

    # 2. 模拟已有存量数据库并批量写入 500 条带 8 KiB payload 的跨时区历史记录
    data_dir = tmp_path / "legacy_db"
    data_dir.mkdir(parents=True)
    db = SQLite(path=data_dir / "kristal.db")
    ensure_schema(db)
    db.close()

    heavy_note = "历史长文本归档内容-" * 400
    with Kristal(data_dir=data_dir, storage="sqlite", pipeline="off", app="legacy-app", llm_provider="mock") as k:
        for batch_idx in range(5):
            batch = []
            for j in range(100):
                idx = batch_idx * 100 + j
                tz = "+08:00" if idx % 2 == 0 else "+09:00"
                batch.append({
                    "schema_version": "1.0",
                    "kind": "document",
                    "kind_version": "1",
                    "subtype": "note",
                    "external_id": f"doc-{idx:04d}",
                    "occurred_at": f"2026-11-{(idx % 28) + 1:02d}T10:{idx % 60:02d}:00{tz}",
                    "source": {"origin": "macos"},
                    "payload": {"content": [{"type": "text", "text": heavy_note}]},
                })
            k.add(items=batch, user_id="u_perf")

        t0 = _time.perf_counter()
        light_page = k.items("u_perf", kinds=["document"], include_payload=False, page=3, page_size=20)
        light_ms = (_time.perf_counter() - t0) * 1000

        t1 = _time.perf_counter()
        full_page = k.items("u_perf", kinds=["document"], include_payload=True, page=3, page_size=20)
        full_ms = (_time.perf_counter() - t1) * 1000

        assert light_page["total"] == 500 and light_page["has_more"] is True and len(light_page["items"]) == 20
        assert "payload" not in light_page["items"][0]
        assert full_page["total"] == 500 and len(full_page["items"]) == 20
        assert full_page["items"][0]["payload"]["content"][0]["text"] == heavy_note
        assert light_ms < 250 and full_ms < 500, f"Unexpected latency: light={light_ms:.1f}ms full={full_ms:.1f}ms"


def test_exact_roundtrip_fidelity_for_items_and_segments_with_multimodal(tmp_path):
    """验证全部 5 类 Item（含多模态图片/音频/自定义 JSON 块）原样进原样出，以及 Segment 返回结构与 context(include_segments=True) 严格一致。"""
    from kristal.api.objects import TypeDefinition

    with Kristal(data_dir=tmp_path / "rt", storage="sqlite", pipeline="local", app="rt-app",
                 llm_provider="mock", pipeline_silence_seconds=1, pipeline_debounce_seconds=1) as k:
        img_bytes = b"\x89PNG\r\n\x1a\nfidelity-image-bytes"
        aud_bytes = b"ID3fidelity-audio-bytes"
        b_img = k.put_blob(img_bytes, user_id="u_rt", mime_type="image/png", name="menu.png")
        b_aud = k.put_blob(aud_bytes, user_id="u_rt", mime_type="audio/mp4", name="meeting.m4a")
        k.services.config.put_type(k._caller("u_rt"), "custom", "x.rt-app.clip", TypeDefinition(version="1"))

        # 简写 k.add(messages=[...]) 直接传多模态内容块数组也原样保留
        k.add(messages=[{
            "id": "mm1",
            "role": "user",
            "at": "2026-12-16T09:30:00+08:00",
            "content": [
                {"type": "text", "text": "看这张架构白板"},
                {"type": "image", "ref": {"blob_id": b_img["blob_id"]}, "mime_type": "image/png", "name": "menu.png",
                 "description": "白板上画着三层网关拓扑"},
            ],
        }], user_id="u_rt", external_id="short-mm", subtype="agent.session")

        raw_items = [
            {
                "schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
                "external_id": "conv-full", "occurred_at": "2026-12-16T10:00:00+08:00",
                "source": {"origin": "macos", "device_id": "mac-pro"},
                "context": {"description": "点餐讨论", "focus": ["偏好"]},
                "metadata": {"room": "r1", "flags": {"starred": True}},
                "payload": {
                    "title": "午餐讨论",
                    "messages": [{
                        "id": "m1", "role": "user", "at": "2026-12-16T10:00:05+08:00",
                        "content": [
                            {"type": "text", "text": "菜单在这里"},
                            {"type": "image", "ref": {"blob_id": b_img["blob_id"]}, "mime_type": "image/png",
                             "name": "menu.png", "description": "今日粤菜双人套餐菜单"},
                            {"type": "json", "data": {"custom_card_id": 99}},
                        ],
                    }],
                },
            },
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
                "external_id": "media-rec", "occurred_at": "2026-12-16T11:00:00+08:00",
                "payload": {
                    "media_type": "audio", "duration_ms": 15000, "ref": {"blob_id": b_aud["blob_id"]},
                    "mime_type": "audio/mp4",
                    "transcript": {"segments": [{"time_ms": [1000, 6000], "role": "user", "text": "确认上线窗口。"}]},
                },
            },
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
                "external_id": "media-photo", "occurred_at": "2026-12-16T12:00:00+08:00",
                "payload": {"media_type": "image", "ref": {"blob_id": b_img["blob_id"]}, "description": "现场照片"},
            },
            {
                "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                "external_id": "doc-note", "occurred_at": "2026-12-16T13:00:00+08:00",
                "payload": {
                    "title": "设计纪要", "content": [{"type": "text", "text": "纵横切面统一"}],
                    "attachments": [{"type": "image", "ref": {"blob_id": b_img["blob_id"]}}],
                },
            },
            {
                "schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "x.rt-app.heart_rate",
                "external_id": "evt-hr", "occurred_at": "2026-12-16T14:00:00+09:00",
                "payload": {"value": 70, "unit": "bpm", "attributes": {"resting": True}},
            },
            {
                "schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "x.rt-app.clip",
                "type_version": "1", "external_id": "cust-clip", "occurred_at": "2026-12-16T15:00:00+08:00",
                "payload": {"url": "https://example.org", "nested": {"tags": ["a", "b"]}},
            },
        ]
        assert all(r["status"] == "accepted" for r in k.add(items=raw_items, user_id="u_rt"))
        assert k.flush(timeout=30)

        # 1. Item 层：全部字段（含 occurred_at 原始时区偏移、嵌套 JSON、多模态引用）100% 原样进原样出
        by_ext = {x["external_id"]: x for x in k.items("u_rt", page=1, page_size=20)["items"]}
        for orig in raw_items:
            got = by_ext[orig["external_id"]]
            for key in ("schema_version", "kind", "kind_version", "subtype", "type_version", "external_id",
                        "occurred_at", "source", "context", "metadata", "payload"):
                if key in orig:
                    assert got[key] == orig[key]
        assert by_ext["short-mm"]["payload"]["messages"][0]["content"][1]["ref"]["blob_id"] == b_img["blob_id"]
        assert k.read_blob("u_rt", b_img["blob_id"]) == img_bytes
        assert k.read_blob("u_rt", b_aud["blob_id"]) == aud_bytes

        # 2. Segment 层：自包含多模态 entries（无顶层 attachments / data，带 seq），且与 context(include_segments=True) 逐字段一致
        all_segs = k.segments("u_rt", page=1, page_size=20)["segments"]
        assert all("attachments" not in s and "data" not in s and isinstance(s["seq"], int) for s in all_segs)
        sess_segs = [s for s in all_segs if s["subtype"] == "agent.session"]
        conv_seg = next(s for s in sess_segs if "菜单在这里" in s["text"])
        assert "[图片：今日粤菜双人套餐菜单]" in conv_seg["text"]
        assert conv_seg["entries"][0]["content"][1]["ref"]["blob_id"] == b_img["blob_id"]
        assert any(m.get("name") == "我" for m in conv_seg["mentions"])

        rec_seg = next(s for s in all_segs if s["subtype"] == "audio")
        assert rec_seg["entries"][0]["content"][0] == {
            "type": "audio",
            "ref": {"blob_id": b_aud["blob_id"]},
            "mime_type": "audio/mp4",
            "duration_ms": 15000,
            "time_ms": [1000, 6000],
            "description": "确认上线窗口。",
        }
        ctx_segs = k.context("u_rt", memory_types=["life_timeline"], include_segments=True)["segments"]
        assert ctx_segs == [rec_seg]


def test_foundational_subtypes_multimodal_lists_overwrite_origins_and_segment_error_library(tmp_path):
    """库模式（SQLite）真实数据样例全链路验证：
    1) 6 个新标准类型（media/{image,audio,video,file}、document/{web.clip,doc}）写入、item_id 定位与原样读取；
    2) put_blobs 批量上传与单条 media 的 files 多文件列表（含 >20 上限拦截）；
    3) 音视频同 external_id 覆盖上传保持 item_id / thread_id 不变且 version+1；
    4) agent.session（含分离式 role=tool + tool_call_id、content=None、thinking、usage）无损往返；
    5) 未登记标准 subtype（含 */general）报 42201；未预置合法小写 origin 放行且不写入 origins 表；
    6) segments() 查询未配置切段规则的 kind/subtype 或 thread_id 返回 42203 segmenting_not_supported。
    """
    from kristal import KristalError

    with Kristal(data_dir=tmp_path / "lib_univ", storage="sqlite", pipeline="local", app="desk-app",
                 llm_provider="mock", pipeline_silence_seconds=1, pipeline_debounce_seconds=1) as k:
        origins_before = {o["origin"] for o in k.origins()["origins"]}
        assert {"gemini", "cursor", "obsidian", "ios"} <= origins_before
        assert "raycast_ai" not in origins_before

        # 1. 批量上传多模态二进制文件（含图片×2、音频、视频 v1、PDF 原始文件）
        blobs = k.put_blobs([
            {"data": b"\x89PNG-slide-1", "mime_type": "image/png", "name": "slide-1.png"},
            {"data": b"\x89PNG-slide-2", "mime_type": "image/png", "name": "slide-2.png"},
            {"data": b"ID3-voice-memo", "mime_type": "audio/mpeg", "name": "memo.mp3"},
            {"data": b"\x00\x00\x00\x18ftypmp42-video-v1", "mime_type": "video/mp4", "name": "demo-v1.mp4"},
            {"data": b"%PDF-1.7-architecture-spec", "mime_type": "application/pdf", "name": "spec.pdf"},
        ], user_id="u_uni")
        assert len(blobs) == 5 and all(b["status"] == "ready" for b in blobs)
        b_img1, b_img2, b_aud, b_vid1, b_pdf = blobs

        with pytest.raises(KristalError) as exc_many_blobs:
            k.put_blobs([{"data": b"x", "mime_type": "text/plain"} for _ in range(21)], user_id="u_uni")
        assert exc_many_blobs.value.numeric == 41301

        # 2. 写入全部新基础通用类型 + 免预注册 custom/x.desk-app.reading_card（使用未预置的合法小写 origin: raycast_ai / logseq）
        batch_items = [
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
                "external_id": "album-whiteboard", "occurred_at": "2026-12-18T10:00:00+08:00",
                "source": {"origin": "ios", "device_id": "iphone-16"},
                "payload": {
                    "media_type": "image",
                    "title": "白板推演组图",
                    "description": "存储切面草图共两张",
                    "files": [
                        {"ref": {"blob_id": b_img1["blob_id"]}, "mime_type": "image/png", "name": "slide-1.png",
                         "width": 1920, "height": 1080},
                        {"ref": {"blob_id": b_img2["blob_id"]}, "mime_type": "image/png", "name": "slide-2.png",
                         "width": 1920, "height": 1080},
                    ],
                },
            },
            {
                # 无转写的 media/audio：在批次 4 自动理解前暂不进入观察层，保持 skipped
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
                "external_id": "voice-memo-01", "occurred_at": "2026-12-18T10:15:00+08:00",
                "payload": {
                    "media_type": "audio", "ref": {"blob_id": b_aud["blob_id"]}, "duration_ms": 8000,
                    "title": "灵感备忘",
                },
            },
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "video",
                "external_id": "vid-walkthrough", "occurred_at": "2026-12-18T10:30:00+08:00",
                "payload": {
                    "media_type": "video", "ref": {"blob_id": b_vid1["blob_id"]}, "duration_ms": 30000,
                    "title": "功能演示 v1", "width": 1280, "height": 720,
                },
            },
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                "external_id": "raw-spec-pdf", "occurred_at": "2026-12-18T10:45:00+08:00",
                "payload": {
                    "media_type": "file", "ref": {"blob_id": b_pdf["blob_id"]},
                    "mime_type": "application/pdf", "title": "spec.pdf", "description": "架构评审原件",
                },
            },
            {
                "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                "external_id": "note-sqlite-wal", "occurred_at": "2026-12-18T11:00:00+08:00",
                "source": {"origin": "obsidian"},
                "metadata": {"css_selector": "main > article"},
                "payload": {
                    "title": "SQLite WAL 调优笔记", "url": "https://example.com/wal",
                    "content": [
                        {"type": "text", "format": "markdown", "text": "> `synchronous=NORMAL` 在 WAL 下兼顾安全与吞吐。"},
                        {"type": "image", "ref": {"blob_id": b_img1["blob_id"]}, "mime_type": "image/png"},
                    ],
                },
            },
            {
                "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "doc",
                "external_id": "doc-handbook", "occurred_at": "2026-12-18T11:20:00+08:00",
                "source": {"origin": "logseq"},
                "payload": {
                    "title": "接入规范手册",
                    "content": [{"type": "text", "format": "markdown", "text": "# 第一章\n统一上下文模型说明。"}],
                    "attachments": [{"type": "file", "ref": {"blob_id": b_pdf["blob_id"]}, "name": "spec.pdf"}],
                },
            },
            {
                "schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "x.desk-app.reading_card",
                "external_id": "card-ddia", "occurred_at": "2026-12-18T11:40:00+08:00",
                "payload": {"book": "DDIA", "chapter": 3, "progress": 0.65},
            },
        ]
        write_res = k.add(items=batch_items, user_id="u_uni")
        assert all(r["status"] == "accepted" and r["item_id"].startswith("itm_") for r in write_res)
        id_by_ext = {r["external_id"]: r["item_id"] for r in write_res}

        # 3. 快捷写入完整 Agent 会话（含未预置 origin="raycast_ai"、content=None 纯工具轮、分离式 role="tool" + tool_call_id）
        [agent_res] = k.add(
            messages=[
                {"id": "u1", "role": "user", "at": "2026-12-18T12:00:00+08:00", "content": "查一下缓存配置"},
                {
                    "id": "a1", "role": "assistant", "at": "2026-12-18T12:00:03+08:00",
                    "content": None, "thinking": "先读取 config.toml",
                    "tool_calls": [{"id": "tc_1", "name": "read_file", "input": {"path": "config.toml"}, "status": "ok"}],
                    "model": "claude-sonnet-4", "usage": {"input_tokens": 320, "output_tokens": 45},
                },
                {
                    "id": "t1", "role": "tool", "tool_call_id": "tc_1", "is_error": False,
                    "at": "2026-12-18T12:00:04+08:00", "content": "ttl_seconds = 300",
                },
                {
                    "id": "a2", "role": "assistant", "at": "2026-12-18T12:00:08+08:00",
                    "content": "当前缓存 TTL 为 300 秒。",
                },
            ],
            user_id="u_uni",
            subtype="agent.session",
            external_id="sess-raycast-1",
            title="检查缓存 TTL",
            context_info={"cwd": "/workspace/demo", "git_branch": "main"},
            source={"origin": "raycast_ai", "device_id": "mac-studio"},
            metadata={"tag": "debug"},
        )
        assert agent_res["status"] == "accepted"

        assert k.flush(timeout=30)

        # 4. 校验尚未接入观察层的类型保持 segmenting == "skipped"，已接入的 agent.session 与 document/{note,doc} 进入了 Segment
        for ext in ("album-whiteboard", "voice-memo-01", "vid-walkthrough", "raw-spec-pdf", "card-ddia"):
            got_item = k.item("u_uni", id_by_ext[ext])["item"]
            assert got_item["processing"]["segmenting"] == "skipped", ext
        for ext in ("note-sqlite-wal", "doc-handbook"):
            got_doc = k.item("u_uni", id_by_ext[ext])["item"]
            assert got_doc["processing"]["segmenting"] == "done", ext
        assert k.segments("u_uni", kinds=["document"])["total"] == 2

        album_item = k.item("u_uni", id_by_ext["album-whiteboard"])["item"]
        assert [f["ref"]["blob_id"] for f in album_item["payload"]["files"]] == [b_img1["blob_id"], b_img2["blob_id"]]
        assert k.read_blob("u_uni", b_pdf["blob_id"]) == b"%PDF-1.7-architecture-spec"

        agent_item = k.item("u_uni", agent_res["item_id"])["item"]
        assert agent_item["payload"]["title"] == "检查缓存 TTL"
        assert agent_item["payload"]["context_info"] == {"cwd": "/workspace/demo", "git_branch": "main"}
        assert agent_item["payload"]["messages"][1]["thinking"] == "先读取 config.toml"
        assert agent_item["payload"]["messages"][1]["content"] == []
        assert agent_item["payload"]["messages"][1]["usage"] == {"input_tokens": 320, "output_tokens": 45}
        assert agent_item["payload"]["messages"][2]["tool_call_id"] == "tc_1"
        assert agent_item["payload"]["messages"][2]["is_error"] is False
        assert len(k.segments("u_uni", subtypes=["agent.session"])["segments"]) == 1

        # 5. 视频同 external_id 覆盖上传（不传 thread_id 自动沿用原 thread_id，item_id 不变，version 升为 2）
        b_vid2 = k.put_blob(b"\x00\x00\x00\x18ftypmp42-video-v2-hd", user_id="u_uni", mime_type="video/mp4",
                            name="demo-v2.mp4")
        [upd_vid] = k.add(items=[{
            "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "video",
            "external_id": "vid-walkthrough", "occurred_at": "2026-12-18T10:35:00+08:00",
            "payload": {
                "media_type": "video", "ref": {"blob_id": b_vid2["blob_id"]}, "duration_ms": 42000,
                "title": "功能演示 v2（高清重录）", "width": 1920, "height": 1080,
            },
        }], user_id="u_uni")
        assert upd_vid["status"] == "updated"
        assert upd_vid["item_id"] == id_by_ext["vid-walkthrough"]
        assert upd_vid["version"] == 2
        vid_now = k.item("u_uni", upd_vid["item_id"])["item"]
        assert vid_now["thread_id"] == "vid-walkthrough"
        assert vid_now["payload"]["ref"]["blob_id"] == b_vid2["blob_id"]
        assert k.read_blob("u_uni", vid_now["payload"]["ref"]["blob_id"]) == b"\x00\x00\x00\x18ftypmp42-video-v2-hd"

        # 6. 校验未注册标准 subtype（包括已剔除的 */general）、超限 files、非法 origin 的精准报错，且未知合法 origin 不污染 origins 表
        assert {o["origin"] for o in k.origins()["origins"]} == origins_before
        assert [x["external_id"] for x in k.items("u_uni", origins=["raycast_ai"])["items"]] == ["sess-raycast-1"]
        assert [x["external_id"] for x in k.items("u_uni", origins=["logseq"])["items"]] == ["doc-handbook"]

        rejects = k.add(items=[
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "general",
             "external_id": "bad-gen-1", "occurred_at": "2026-12-18T13:00:00+08:00",
             "payload": {"media_type": "file", "ref": {"blob_id": b_pdf["blob_id"]}}},
            {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "general",
             "external_id": "bad-gen-2", "occurred_at": "2026-12-18T13:00:00+08:00",
             "payload": {"content": [{"type": "text", "text": "x"}]}},
            {"schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "general",
             "external_id": "bad-gen-3", "occurred_at": "2026-12-18T13:00:00+08:00",
             "payload": {"a": 1}},
            {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
             "external_id": "bad-origin-upper", "occurred_at": "2026-12-18T13:00:00+08:00",
             "source": {"origin": "GeminiPro"},
             "payload": {"content": [{"type": "text", "text": "x"}]}},
            {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
             "external_id": "bad-origin-other-app", "occurred_at": "2026-12-18T13:00:00+08:00",
             "source": {"origin": "x.other-app.tool"},
             "payload": {"content": [{"type": "text", "text": "x"}]}},
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
             "external_id": "bad-too-many-files", "occurred_at": "2026-12-18T13:00:00+08:00",
             "payload": {"media_type": "image", "files": [{"ref": {"blob_id": b_img1["blob_id"]}} for _ in range(21)]}},
        ], user_id="u_uni")
        assert [r["error"]["code"] for r in rejects] == [42201, 42201, 42201, 42201, 40301, 41301]

        # 7. 校验全部 21 种暂缓开放的标准 subtype 写入时一律返回 42201 schema_invalid
        deferred_21 = [
            ("conversation", "transcript.meeting", {"messages": []}),
            ("conversation", "transcript.call", {"messages": []}),
            ("conversation", "chat.im", {"messages": []}),
            ("conversation", "support.ticket", {"messages": []}),
            ("media", "recording.ambient", {"media_type": "audio", "ref": {"blob_id": b_aud["blob_id"]}}),
            ("media", "recording.meeting", {"media_type": "audio", "ref": {"blob_id": b_aud["blob_id"]}}),
            ("media", "recording.call", {"media_type": "audio", "ref": {"blob_id": b_aud["blob_id"]}}),
            ("media", "photo", {"media_type": "image", "ref": {"blob_id": b_img1["blob_id"]}}),
            ("media", "screen.screenshot", {"media_type": "image", "ref": {"blob_id": b_img1["blob_id"]}}),
            ("media", "screen.video", {"media_type": "video", "ref": {"blob_id": b_vid1["blob_id"]}}),
            ("document", "web.clip", {"content": []}),
            ("document", "web.article", {"content": []}),
            ("document", "paper", {"content": []}),
            ("document", "web.video_page", {"content": []}),
            ("document", "web.chat", {"content": []}),
            ("event", "health.heart_rate", {"value": 72, "unit": "bpm"}),
            ("event", "health.blood_pressure", {"attributes": {"sys": 120}}),
            ("event", "health.workout", {"value": 5, "unit": "km"}),
            ("event", "health.sleep", {"attributes": {"hours": 7}}),
            ("event", "app.usage", {"attributes": {"app_name": "Safari"}}),
            ("event", "location.visit", {"attributes": {"place": "office"}}),
        ]
        assert len(deferred_21) == 21
        def_res = k.add(
            defaults={"schema_version": "1.0", "kind_version": "1", "occurred_at": "2026-12-18T14:00:00+08:00"},
            items=[{"kind": kd, "subtype": sb, "external_id": f"def-{i}", "payload": pl}
                   for i, (kd, sb, pl) in enumerate(deferred_21)],
            user_id="u_uni",
        )
        assert all(r["status"] == "rejected" and r["error"]["code"] == 42201 for r in def_res)

        # 8. Segment 层查询未配置切段规则的 kind/subtype 或未切段原文的 thread_id → 42203 segmenting_not_supported
        assert k.segments("u_uni", subtypes=["video"])["segments"] == []
        for bad_kw, expected_unsup in (
            ({"kinds": ["event"]}, ["event/*"]),
            ({"kinds": ["custom"]}, ["custom/*"]),
            ({"subtypes": ["file"]}, ["file"]),
            ({"subtypes": ["support.ticket"]}, ["support.ticket"]),
            ({"kinds": ["media"], "subtypes": ["audio", "file"]}, ["media/file"]),
            ({"thread_ids": ["raw-spec-pdf"]}, ["media/file"]),
        ):
            with pytest.raises(KristalError) as exc_seg:
                k.segments("u_uni", **bad_kw)
            assert exc_seg.value.http_status == 422
            assert exc_seg.value.code == "segmenting_not_supported"
            assert exc_seg.value.numeric == 42203
            assert exc_seg.value.details["unsupported"] == expected_unsup
            assert "media/audio" in exc_seg.value.details["supported_scopes"]


def test_http_server_strict_blobs_batch_foundational_types_and_segment_guard(tmp_path):
    """HTTP Server（strict 签名鉴权 + KristalClient）端到端验证：
    POST /v1/blobs:batch、8 种公开标准类型收敛、多文件 media、未预置 origin 不写库、以及 POST /v1/segments:list 返回 42203。
    """
    from kristal import KristalError

    s = Settings(
        _env_file=None,
        storage="sqlite",
        pipeline="local",
        data_dir=tmp_path / "srv_univ",
        log_dir=tmp_path / "srv_univ_logs",
        auth_mode="strict",
        admin_token="adm-univ",
        mock_data_dir=None,
        llm_provider="mock",
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
    )
    with TestClient(create_app(s)) as tc:
        reg = tc.post("/admin/v1/apps", headers={"X-Admin-Token": "adm-univ"}, json={
            "app_id": "clipper-web", "name": "Web Clipper", "owner": "team",
            "account_domain": "prod", "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]
        kc = KristalClient("http://testserver", reg["ak"], reg["sk"], client=tc)

        type_keys = {f"{t['kind']}/{t['subtype']}" for t in kc.types()["types"]}
        assert type_keys == {
            "conversation/transcript.ambient", "conversation/agent.session",
            "document/note", "document/doc",
            "media/image", "media/audio", "media/video", "media/file",
        }

        origins_before = [o["origin"] for o in kc.origins()["origins"]]
        assert "arc_browser" not in origins_before

        # 走 HTTP POST /v1/blobs:batch 批量上传 3 个文件（其中第 3 个与第 1 个内容相同，触发秒传去重）
        uploaded = kc.put_blobs([
            {"data": b"\x89PNG-clip-hero", "mime_type": "image/png", "name": "hero.png"},
            {"data": b"PK\x03\x04-archive-bundle", "mime_type": "application/zip", "name": "bundle.zip"},
            {"data": b"\x89PNG-clip-hero", "mime_type": "image/png", "name": "hero-copy.png"},
        ], user_id="u_web")
        assert len(uploaded) == 3
        assert uploaded[0]["blob_id"] == uploaded[2]["blob_id"]

        res = kc.add(items=[
            {
                "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "doc",
                "external_id": "doc-01", "occurred_at": "2026-12-19T09:00:00+08:00",
                "source": {"origin": "arc_browser"},
                "payload": {
                    "title": "Context Engineering 实践",
                    "url": "https://example.org/context-eng",
                    "content": [
                        {"type": "text", "format": "markdown", "text": "核心原则：原始层保真，观察层成段。"},
                        {"type": "image", "ref": {"blob_id": uploaded[0]["blob_id"]}, "mime_type": "image/png"},
                    ],
                },
            },
            {
                "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                "external_id": "zip-01", "occurred_at": "2026-12-19T09:05:00+08:00",
                "source": {"origin": "arc_browser"},
                "payload": {
                    "media_type": "file", "ref": {"blob_id": uploaded[1]["blob_id"]},
                    "mime_type": "application/zip", "title": "bundle.zip",
                },
            },
        ], user_id="u_web")
        assert [r["status"] for r in res] == ["accepted", "accepted"]

        # 通过返回的 item_id 定位原始 Item 并下载原始二进制文件
        zip_item = kc.item("u_web", res[1]["item_id"])["item"]
        assert zip_item["subtype"] == "file" and zip_item["payload"]["media_type"] == "file"
        assert kc.read_blob("u_web", zip_item["payload"]["ref"]["blob_id"]) == b"PK\x03\x04-archive-bundle"

        # 未预置 origin 查询正常，且远端 /v1/origins 清单未被写入新记录
        assert [o["origin"] for o in kc.origins()["origins"]] == origins_before
        listed = kc.items("u_web", origins=["arc_browser"])
        assert listed["total"] == 2

        # HTTP POST /v1/segments:list 查询未切段类型返回 HTTP 422 / code 42203
        with pytest.raises(KristalError) as exc_http_seg:
            kc.segments("u_web", kinds=["media"], subtypes=["file"])
        assert exc_http_seg.value.http_status == 422
        assert exc_http_seg.value.numeric == 42203
        assert exc_http_seg.value.code == "segmenting_not_supported"
        assert exc_http_seg.value.details["unsupported"] == ["media/file"]

        tok = kc._call("POST", "/v1/tokens", "u_web", {"scopes": ["segments:read"]})["token"]
        raw_resp = tc.post("/v1/segments:list", headers={"Authorization": f"Bearer {tok}"},
                           json={"subtypes": ["file"]})
        assert raw_resp.status_code == 422
        body = raw_resp.json()
        assert body["code"] == 42203
        assert body["data"]["error"] == "segmenting_not_supported"
        assert body["data"]["details"]["unsupported"] == ["file"]


@pytest.mark.parametrize("storage_mode", ["memory", "sqlite"])
def test_derived_blob_dedup_permission_inheritance_and_same_timestamp_seq_ordering(tmp_path, storage_mode):
    """验证观察层新增底座：
    1) 服务端抠图派生子文件 put_derived 按 sha256 去重不撞号，通过 kristal_item_blobs 自动继承母 Item 权限与改密级/删除生命周期；
    2) 同一时间戳拆出的多个 Segment（如长文档/同一秒多批切分）严格按 seq 保序返回。
    """
    from kristal.api.capture.items import SetVisibilityRequest

    with Kristal(data_dir=tmp_path / f"db_{storage_mode}", storage=storage_mode, pipeline="local",
                 app="doc-app", llm_provider="mock", pipeline_silence_seconds=0, pipeline_debounce_seconds=1) as k:
        pdf_blob = k.put_blob(b"%PDF-1.7-source", user_id="u_seq", mime_type="application/pdf", name="arch.pdf")
        [w_item] = k.add(items=[{
            "schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
            "external_id": "pdf-01", "occurred_at": "2026-12-20T10:00:00+08:00", "visibility": "app",
            "payload": {"media_type": "file", "ref": {"blob_id": pdf_blob["blob_id"]}, "mime_type": "application/pdf"},
        }], user_id="u_seq")
        iid = w_item["item_id"]

        # 1. 服务端派生两张图，其中第 3 次与第 1 次字节相同：复用同一 blob_id，不同内容分配新 blob_id
        fig_a = k.services.blobs.put_derived("default", "u_seq", "doc-app", iid, b"\x89PNG-fig-a",
                                             mime_type="image/png", name="fig-a.png")
        fig_b = k.services.blobs.put_derived("default", "u_seq", "doc-app", iid, b"\x89PNG-fig-b",
                                             mime_type="image/png", name="fig-b.png")
        fig_a_dup = k.services.blobs.put_derived("default", "u_seq", "doc-app", iid, b"\x89PNG-fig-a",
                                                 mime_type="image/png", name="fig-a-2.png")
        assert fig_a.blob_id == fig_a_dup.blob_id
        assert fig_a.blob_id != fig_b.blob_id

        # 写入方可读派生图；其他 app 在母 Item 为 app 密级时读不到（404）
        assert k.read_blob("u_seq", fig_a.blob_id) == b"\x89PNG-fig-a"
        with pytest.raises(KristalError) as exc_unauth:
            k.app("reader-app").read_blob("u_seq", fig_a.blob_id)
        assert exc_unauth.value.http_status == 404

        # 母 Item 放宽密级为 domain（触发 ItemRepo.update）后，派生绑定不丢失，reader-app 立即有权读取派生图
        k.services.items.set_visibility(k._caller("u_seq"), iid, SetVisibilityRequest(visibility="domain"))
        assert k.app("reader-app").read_blob("u_seq", fig_a.blob_id) == b"\x89PNG-fig-a"

        # 删除尚未进入观察层的母 Item：母文件与派生子图一并自动回收
        k.services.items.delete(k._caller("u_seq"), iid)
        assert k.services.ctx.blobs.get(fig_a.blob_id) is None
        assert k.services.ctx.blobs.get(fig_b.blob_id) is None

        # 2. 同一时刻（完全相同的 start_ms）切出多段时，segments() 按 seq 严格保序
        ts = "2026-12-20T15:00:00+08:00"
        msgs = [{"id": f"m{i}", "role": "user" if i % 2 == 0 else "assistant", "at": ts,
                 "content": [{"type": "text", "text": f"同秒第 {i:03d} 句"}]} for i in range(95)]
        [s_res] = k.add(messages=msgs, user_id="u_seq", subtype="agent.session", external_id="same-sec-sess")
        assert s_res["status"] == "accepted" and k.flush(timeout=30)

        asc_segs = k.segments("u_seq", thread_ids=["same-sec-sess"], order="asc")["segments"]
        desc_segs = k.segments("u_seq", thread_ids=["same-sec-sess"], order="desc")["segments"]
        assert len(asc_segs) == 2
        assert [s["seq"] for s in asc_segs] == [0, 1]
        assert [s["seq"] for s in desc_segs] == [1, 0]
        assert "同秒第 000 句" in asc_segs[0]["text"] and "同秒第 094 句" in asc_segs[1]["text"]


def test_batch1_inline_multimodal_auto_blob_optional_describer_and_http_sdk_symmetry(tmp_path):
    """批次 1 全链路验证（HTTP Server + KristalClient 与本地库 Kristal 完全对称）：
    1) 免手动传 blob_id：直接传标准 data(Base64/Path/bytes)、OpenAI image_url/input_audio、Anthropic source，
       自动按 sha256 秒传去重落入 Blob，库内 Item 不残留 Base64；
    2) 安全防线：HTTP JSON 传入本地路径字符串（如 /etc/passwd）直接拒绝返回 42201，绝不读服务端磁盘；
    3) 多模态理解器可选项：
       - 未配置 [multimodal] 时，Segment.entries 完整保留各模态块与 blob_id，Segment.text 优雅回退 [图片：...] 占位符；
       - 配置 [multimodal] 后，自动结合前后对话上下文补齐 entries[].content[].description 与纯文本 text，
         且会话增量续写时已闭合的历史段零重复调用多模态模型。
    """
    import base64

    png_bytes = b"\x89PNG\r\n\x1a\nredis-pool-100-spike"
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00voice-clip"
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    wav_b64 = base64.b64encode(wav_bytes).decode("ascii")
    local_png = tmp_path / "local-shot.png"
    local_png.write_bytes(png_bytes)

    # ---------- A. 未配置 [multimodal]（本地库模式）：免传 blob_id 写入 + 自动回退占位符 ----------
    with Kristal(data_dir=tmp_path / "no_mm", storage="sqlite", pipeline="local", app="cursor",
                 llm_provider="mock", pipeline_silence_seconds=0, pipeline_debounce_seconds=1) as k_plain:
        res_plain = k_plain.add(
            messages=[
                {
                    "id": "m1", "role": "user", "at": "2026-12-21T10:00:00+08:00",
                    "content": [
                        {"type": "text", "text": "帮我看下这张报错截图和语音补充"},
                        {"type": "image", "data": local_png, "name": "local-shot.png"},
                        {"type": "input_audio", "input_audio": {"data": wav_b64, "format": "wav"}},
                    ],
                },
                {
                    "id": "m2", "role": "assistant", "at": "2026-12-21T10:00:05+08:00",
                    "content": "收到，我来定位问题。",
                },
            ],
            user_id="u_mm", subtype="agent.session", external_id="sess-no-mm",
        )
        assert res_plain[0]["status"] == "accepted" and k_plain.flush(timeout=30)

        saved_item = k_plain.item("u_mm", res_plain[0]["item_id"])["item"]
        c_blocks = saved_item["payload"]["messages"][0]["content"]
        assert "data" not in c_blocks[1] and c_blocks[1]["ref"]["blob_id"].startswith("blob_")
        assert c_blocks[2]["type"] == "audio" and c_blocks[2]["ref"]["blob_id"].startswith("blob_")
        assert k_plain.read_blob("u_mm", c_blocks[1]["ref"]["blob_id"]) == png_bytes
        assert k_plain.read_blob("u_mm", c_blocks[2]["ref"]["blob_id"]) == wav_bytes

        [seg_plain] = k_plain.segments("u_mm")["segments"]
        assert [b["type"] for b in seg_plain["entries"][0]["content"]] == ["text", "image", "audio"]
        assert "description" not in seg_plain["entries"][0]["content"][1]
        assert "[图片：local-shot.png]" in seg_plain["text"] and "[音频]" in seg_plain["text"]

    # ---------- B. 配置 [multimodal] + HTTP Server (strict) + KristalClient：上下文看图 & 秒传去重 & 安全拦截 ----------
    mm_cfg = {
        "models": {"m": {"provider": "mock"}},
        "stages": {"default": {"model": "m"}},
        "multimodal": {"provider": "mock"},
        "asr": {"provider": "mock"},
        "jev": {"provider": "mock"},
        "embedding": {"provider": "mock", "dimensions": 64},
        "rerank": {"provider": "mock"},
    }
    srv_settings = Settings(
        _env_file=None,
        storage="sqlite",
        pipeline="local",
        data_dir=tmp_path / "srv_mm",
        log_dir=tmp_path / "srv_mm_logs",
        auth_mode="strict",
        admin_token="adm-mm",
        mock_data_dir=None,
        llm_provider="config",
        models_config=mm_cfg,
        pipeline_silence_seconds=0,
        pipeline_debounce_seconds=1,
    )
    app = create_app(srv_settings)
    with TestClient(app) as tc:
        reg = tc.post("/admin/v1/apps", headers={"X-Admin-Token": "adm-mm"}, json={
            "app_id": "claude-code", "name": "Claude Code", "owner": "dev",
            "account_domain": "prod", "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]
        kc = KristalClient("http://testserver", reg["ak"], reg["sk"], client=tc)

        # Spy 记录多模态描述器调用次数，验证续写时不重复处理已闭合段
        describer = app.state.runtime.services.ctx.media_describer
        calls = []
        orig_describe = describer.describe

        def spy_describe(inp, *, trace="-"):
            calls.append((inp.media_type, inp.context))
            return orig_describe(inp, trace=trace)

        describer.describe = spy_describe

        # 1. 安全拦截：HTTP JSON 传本机路径字符串必须报 42201 schema_invalid
        bad_path = kc.add(
            messages=[{"id": "b1", "role": "user", "at": "2026-12-21T11:00:00+08:00",
                       "content": [{"type": "image", "data": "/etc/passwd"}]}],
            user_id="u_http_mm", subtype="agent.session", external_id="sess-bad-path",
        )
        assert bad_path[0]["status"] == "rejected" and bad_path[0]["error"]["code"] == 42201

        # 2. 同时传 SDK Path、OpenAI image_url(data URI) 与 Anthropic source(base64)，相同图片字节自动秒传复用同一 blob_id
        w1 = kc.add(
            messages=[
                {
                    "id": "m1", "role": "user", "at": "2026-12-21T12:00:00+08:00",
                    "content": [
                        {"type": "text", "text": "排查 Redis 连接池打满毛刺"},
                        {"type": "image", "data": local_png, "name": "local-shot.png"},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png_b64}"}},
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                    ],
                },
                {
                    "id": "m2", "role": "assistant", "at": "2026-12-21T12:00:05+08:00",
                    "content": "确认活跃连接触顶 100，建议扩容连接池。",
                },
            ],
            user_id="u_http_mm", subtype="agent.session", external_id="sess-mm-1",
        )
        assert w1[0]["status"] == "accepted"

        fl = kc._call("POST", "/v1/memories:flush", "u_http_mm", {})
        import time as _t
        deadline = _t.time() + 15
        while fl["status"] == "running" and _t.time() < deadline:
            _t.sleep(0.1)
            fl = kc._call("GET", f"/v1/memories/flushes/{fl['flush_id']}", "u_http_mm")
        assert fl["status"] == "done"

        # 三种写法传入同一张 PNG：全部复用同一个 blob_id，且同一段内缓存只调 1~2 次描述器（按 name/缓存键）
        segs = kc.segments("u_http_mm")["segments"]
        assert len(segs) == 1
        img_blocks = [b for b in segs[0]["entries"][0]["content"] if b["type"] == "image"]
        assert len(img_blocks) == 3
        assert len({b["ref"]["blob_id"] for b in img_blocks}) == 1
        assert all("排查 Redis 连接池打满毛刺" in b["description"] for b in img_blocks)
        assert "模拟看图" in segs[0]["text"]
        assert kc.read_blob("u_http_mm", img_blocks[0]["ref"]["blob_id"]) == png_bytes

        # 3. 超过 7 天间隔续写同一 external_id（产生第 2 个段 seq=1）：第 1 个已闭合段不重跑多模态描述器！
        calls_before = len(calls)
        w2 = kc.add(
            messages=[
                {"id": "m3", "role": "user", "at": "2026-12-30T12:00:00+08:00", "content": "扩容后压测通过了"},
                {"id": "m4", "role": "assistant", "at": "2026-12-30T12:00:03+08:00", "content": "太好了，归档结单。"},
            ],
            user_id="u_http_mm", subtype="agent.session", external_id="sess-mm-1",
        )
        assert w2[0]["status"] == "updated"
        fl2 = kc._call("POST", "/v1/memories:flush", "u_http_mm", {})
        deadline = _t.time() + 15
        while fl2["status"] == "running" and _t.time() < deadline:
            _t.sleep(0.1)
            fl2 = kc._call("GET", f"/v1/memories/flushes/{fl2['flush_id']}", "u_http_mm")
        assert fl2["status"] == "done"
        assert len(calls) == calls_before
        segs_after = kc.segments("u_http_mm", order="asc")["segments"]
        assert [s["seq"] for s in segs_after] == [0, 1]
        assert segs_after[0]["segment_id"] == segs[0]["segment_id"]


def test_batch2_document_note_and_doc_block_segmentation_multimodal_and_graceful_degradation(tmp_path):
    """批次 2 全链路验证（document/note 与 document/doc）：
    1) Kristal 与 KristalClient 对称支持 k.add(content=...) 快捷写入（字符串或图文块数组，默认 silence=0 写入即成段）；
    2) 按 ContentBlock 边界切分 + 单条无 speaker/role 的 entries + Markdown 代码块/表格保护（含懒人超大单块安全预拆）；
    3) 多模态理解“应理解尽理解、失败自动退化”：
       - 正常图片结合文档标题与前后段落生成 description；
       - 超过 max_media_mb 的大视频与模型报错的损坏音频均记 WARNING 并优雅退化为 [视频：...] / [音频：...]，原文件 blob_id 保留，不中断成段；
    4) 增量修改长文档第 2 节时，第 1 节（seq=0）segment_id 保持不变且零重复模型调用；
    5) 当前阶段仅打通至 Segment 层，不写入 life_timeline / social_graph 记忆。
    """
    png_bytes = b"\x89PNG\r\n\x1a\nsharding-architecture-diagram"
    oversized_mp4 = b"\x00\x00\x00\x18ftypmp42" + (b"v" * (2 * 1024 * 1024))  # 2 MiB（设置 max_media_mb = 1 触发软护栏退化）
    corrupt_wav = b"RIFF\x10\x00\x00\x00WAVEcorrupt-audio"

    arch_path = tmp_path / "sharding-router.png"
    arch_path.write_bytes(png_bytes)

    # ---------- 1. 本地库模式：k.add(content="...", subtype="note") 写入即闭合，不进记忆层 ----------
    with Kristal(data_dir=tmp_path / "lib_doc", storage="sqlite", pipeline="local", app="obsidian",
                 llm_provider="mock", pipeline_silence_seconds=600, pipeline_debounce_seconds=1) as k_doc:
        # 注意 pipeline_silence_seconds=600（10分钟），但文档规则包 silence=0，无需调 flush 也会立即成段！
        [r_note] = k_doc.add(
            content="## 今日架构复盘\n先开启双写对账跑满 48 小时，确认零差异后再切读流量。",
            subtype="note",
            title="迁移复盘手记",
            user_id="u_doc",
            external_id="note-instant-1",
            occurred_at="2026-12-22T10:00:00+08:00",
        )
        assert r_note["status"] == "accepted"
        import time as _t
        deadline = _t.time() + 10
        while _t.time() < deadline:
            if k_doc.item("u_doc", r_note["item_id"])["item"]["processing"]["segmenting"] == "done":
                break
            _t.sleep(0.1)
        assert k_doc.item("u_doc", r_note["item_id"])["item"]["processing"]["segmenting"] == "done"

        note_segs = k_doc.segments("u_doc", subtypes=["note"])["segments"]
        assert len(note_segs) == 1
        assert len(note_segs[0]["entries"]) == 1
        assert "speaker" not in note_segs[0]["entries"][0] and "role" not in note_segs[0]["entries"][0]
        assert "# 迁移复盘手记" in note_segs[0]["text"]
        assert k_doc.flush(timeout=15, user_id="u_doc")
        assert k_doc.memories("u_doc")["memories"] == []
        assert k_doc.social_memories("u_doc")["memories"] == []

        # 验证“懒人单超大 Markdown 块”（>6,000 字，含代码块与表格）自动按标题切段且不劈裂代码块/表格
        code_block = "```sql\n" + "\n".join(f"SELECT * FROM orders_{i:02d} WHERE user_id = 1;" for i in range(40)) + "\n```"
        md_table = "| 分片 | QPS | 延迟 |\n|---|---|---|\n" + "\n".join(f"| db_{i:02d} | 2000 | 4ms |" for i in range(30))
        giant_md = (
            "## 第一章 路由规则\n\n" + ("路由一致性哈希说明段落。" * 220) + "\n\n" + code_block + "\n\n"
            "## 第二章 分片压测表\n\n" + ("压测基线说明段落。" * 220) + "\n\n" + md_table
        )
        assert len(giant_md) > 6500
        [r_giant] = k_doc.add(content=giant_md, subtype="doc", title="超长单块方案", user_id="u_doc",
                              external_id="doc-giant-1", occurred_at="2026-12-22T11:00:00+08:00")
        assert r_giant["status"] == "accepted" and k_doc.flush(timeout=15, user_id="u_doc")
        giant_segs = k_doc.segments("u_doc", thread_ids=["doc-giant-1"], order="asc")["segments"]
        assert len(giant_segs) >= 2
        assert [s["seq"] for s in giant_segs] == list(range(len(giant_segs)))
        assert any(code_block in s["text"] for s in giant_segs), "围栏代码块必须完整保留在同一段中不被劈断"
        assert any(md_table in s["text"] for s in giant_segs), "Markdown 表格必须完整保留在同一段中不被劈断"

    # ---------- 2. HTTP Server (strict) + KristalClient：长文档多块切段 + 多模态软上限/报错退化 + 增量编辑免重算 ----------
    mm_cfg = {
        "models": {"m": {"provider": "mock"}},
        "stages": {"default": {"model": "m"}},
        "multimodal": {"provider": "mock", "max_media_mb": 1},  # 设 1 MiB 软上限以触发 2 MiB 视频自动退化
        "asr": {"provider": "mock"},
        "jev": {"provider": "mock"},
        "embedding": {"provider": "mock", "dimensions": 64},
        "rerank": {"provider": "mock"},
    }
    app = create_app(Settings(
        _env_file=None, storage="sqlite", pipeline="local",
        data_dir=tmp_path / "srv_doc", log_dir=tmp_path / "srv_doc_logs",
        auth_mode="strict", admin_token="adm-doc", mock_data_dir=None,
        llm_provider="config", models_config=mm_cfg,
        pipeline_silence_seconds=0, pipeline_debounce_seconds=1,
    ))
    with TestClient(app) as tc:
        reg = tc.post("/admin/v1/apps", headers={"X-Admin-Token": "adm-doc"}, json={
            "app_id": "wiki-sync", "name": "知识库同步", "owner": "team",
            "account_domain": "prod", "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]
        kc = KristalClient("http://testserver", reg["ak"], reg["sk"], client=tc)

        describer = app.state.runtime.services.ctx.media_describer
        orig_describe = describer.describe
        desc_calls = []

        def flaky_describe(inp, *, trace="-"):
            desc_calls.append((inp.media_type, inp.name, inp.context))
            if inp.name == "corrupt.wav":
                raise RuntimeError("Invalid audio codec header")
            return orig_describe(inp, trace=trace)

        describer.describe = flaky_describe

        sec1_text = "## 1. 背景与读写路由架构\n" + ("单表突破八亿行，按 user_id 哈希拆分为 16 库 64 表。" * 70)
        table_text = "| 阶段 | 读流量 | 回滚 |\n|---|---|---|\n| 一 | 旧库 | 关异步 |\n| 二 | 灰度 | 切回 |"
        sec2_text = "## 2. 压测录屏与排期\n" + ("两万 QPS 下 P99 稳定在 8ms，下周三凌晨执行切换。" * 60)

        [w_doc] = kc.add(
            content=[
                {"type": "text", "format": "markdown", "text": sec1_text},
                {"type": "image", "data": arch_path, "name": "sharding-router.png"},
                {"type": "text", "format": "markdown", "text": table_text},
                {"type": "text", "format": "markdown", "text": sec2_text},
                {"type": "video", "data": oversized_mp4, "name": "stress-record.mp4", "mime_type": "video/mp4"},
                {"type": "audio", "data": corrupt_wav, "name": "corrupt.wav", "mime_type": "audio/wav"},
            ],
            attachments=[
                {"type": "file", "data": b"-- rollback sql\nDROP TABLE tmp;", "name": "rollback.sql",
                 "mime_type": "text/x-sql"},
            ],
            subtype="doc",
            title="订单库分库分表技术方案",
            author="陈明",
            url="https://docs.example.com/sharding",
            occurred_at="2026-12-22T14:00:00+08:00",
            user_id="u_wiki",
            external_id="doc-sharding-01",
        )
        assert w_doc["status"] == "accepted"

        fl = kc._call("POST", "/v1/memories:flush", "u_wiki", {})
        deadline = _t.time() + 15
        while fl["status"] == "running" and _t.time() < deadline:
            _t.sleep(0.1)
            fl = kc._call("GET", f"/v1/memories/flushes/{fl['flush_id']}", "u_wiki")
        assert fl["status"] == "done"

        doc_segs = kc.segments("u_wiki", subtypes=["doc"], order="asc")["segments"]
        assert len(doc_segs) == 2
        assert [s["seq"] for s in doc_segs] == [0, 1]

        # 第 0 段：包含第 1 节正文 + 正常理解出的架构图 description + 表格，单条无 speaker entry
        s0, s1 = doc_segs
        assert len(s0["entries"]) == 1 and "speaker" not in s0["entries"][0]
        assert [b["type"] for b in s0["entries"][0]["content"]] == ["text", "image", "text"]
        assert "订单库分库分表技术方案" in s0["entries"][0]["content"][1]["description"]
        assert "# 订单库分库分表技术方案" in s0["text"] and "| 阶段 | 读流量 | 回滚 |" in s0["text"]

        # 第 1 段：超 1 MiB 软上限的视频与抛异常的损坏音频均优雅退化为占位符，原文件 blob_id 与末尾附件完整保留！
        assert [b["type"] for b in s1["entries"][0]["content"]] == ["text", "video", "audio", "file"]
        assert "description" not in s1["entries"][0]["content"][1]
        assert "description" not in s1["entries"][0]["content"][2]
        assert "[视频：stress-record.mp4]" in s1["text"]
        assert "[音频：corrupt.wav]" in s1["text"]
        assert "[文件：rollback.sql]" in s1["text"]
        assert kc.read_blob("u_wiki", s1["entries"][0]["content"][1]["ref"]["blob_id"]) == oversized_mp4

        # 增量修改第 2 节文字再次提交同一 external_id：第 0 段（s0）哈希不变、不重新调多模态模型！
        calls_before = len(desc_calls)
        [w_doc_v2] = kc.add(
            content=[
                {"type": "text", "format": "markdown", "text": sec1_text},
                {"type": "image", "data": arch_path, "name": "sharding-router.png"},
                {"type": "text", "format": "markdown", "text": table_text},
                {"type": "text", "format": "markdown", "text": sec2_text + "\n补充：切流窗口调整为周四凌晨两点。"},
            ],
            subtype="doc",
            title="订单库分库分表技术方案",
            author="陈明",
            url="https://docs.example.com/sharding",
            occurred_at="2026-12-22T14:00:00+08:00",
            user_id="u_wiki",
            external_id="doc-sharding-01",
        )
        assert w_doc_v2["status"] == "updated" and w_doc_v2["version"] == 2
        fl2 = kc._call("POST", "/v1/memories:flush", "u_wiki", {})
        deadline = _t.time() + 15
        while fl2["status"] == "running" and _t.time() < deadline:
            _t.sleep(0.1)
            fl2 = kc._call("GET", f"/v1/memories/flushes/{fl2['flush_id']}", "u_wiki")
        assert fl2["status"] == "done"

        assert len(desc_calls) == calls_before, "第 0 段未改动，不应重复调用多模态理解"
        doc_segs_v2 = kc.segments("u_wiki", subtypes=["doc"], order="asc")["segments"]
        assert len(doc_segs_v2) == 2
        assert doc_segs_v2[0]["segment_id"] == s0["segment_id"]
        assert doc_segs_v2[1]["segment_id"] != s1["segment_id"]
        assert "周四凌晨两点" in doc_segs_v2[1]["text"]

        # 4. 验证多图多章节文档在 T2 内并发执行多模态描述与章节理解（4 张不同图片 + 4 个章节，每调耗时 0.15s：
        #    若串行至少需 8 * 0.15 = 1.20s，有界并发应在 ~0.45s 内完成，且 Observation.pending 始终为空无未闭合状态）
        import threading
        active_mm, max_mm = 0, 0
        mm_lock = threading.Lock()

        def slow_mm_describe(inp, *, trace="-"):
            nonlocal active_mm, max_mm
            with mm_lock:
                active_mm += 1
                max_mm = max(max_mm, active_mm)
            try:
                _t.sleep(0.12)
                return orig_describe(inp, trace=trace)
            finally:
                with mm_lock:
                    active_mm -= 1

        describer.describe = slow_mm_describe
        blocks_parallel = []
        for idx in range(4):
            blocks_parallel.append({"type": "text", "format": "markdown",
                                    "text": f"## 第 {idx + 1} 章\n" + ("章节核心设计说明文字。" * 130)})
            blocks_parallel.append({"type": "image", "data": b"\x89PNG\r\n\x1a\nimg-" + str(idx).encode(),
                                    "name": f"fig-{idx}.png"})
        t_par0 = _t.perf_counter()
        [w_par] = kc.add(content=blocks_parallel, subtype="doc", title="并发切段压测文档",
                         occurred_at="2026-12-22T16:00:00+08:00", user_id="u_par", external_id="doc-parallel-4")
        assert w_par["status"] == "accepted"
        deadline = _t.time() + 10
        while _t.time() < deadline:
            if kc.item("u_par", w_par["item_id"])["item"]["processing"]["segmenting"] == "done":
                break
            _t.sleep(0.03)
        elapsed_par = _t.perf_counter() - t_par0
        assert max_mm >= 2, f"Expected concurrent multimodal calls, got max_mm={max_mm}"
        assert elapsed_par < 0.9, f"Expected parallel T2 speedup, took {elapsed_par:.2f}s"
        par_segs = kc.segments("u_par", order="asc")["segments"]
        assert [s["seq"] for s in par_segs] == [0, 1, 2, 3]
        obs_rec = app.state.runtime.pipeline.observations.get("prod", "u_par", par_segs[0]["observation_id"])
        assert obs_rec.pending == [] and obs_rec.tail_days == []


def test_p1_media_image_audio_video_validation_attached_mllm_and_sdk_symmetry(tmp_path):
    """P1 独立媒体（media/image、media/audio、media/video）全链路专项验证：
    1) 写入前置强校验：subtype 与 media_type 错配、0 字节文件、MIME/文件头错配、单张图超 20MiB、非法 transcript/script 全部拦截；
    2) 附加理解内容直通（图片 description、音频留空说话人 transcript、视频分镜 script）：结构合法即直接采信，0 次 MLLM 调用；
    3) 音频说话人语义：与 conversation/transcript.ambient 一致支持留空 sender/role（归“其他人”），且不同未知 sender.id / speaker_tag 不误合并；
    4) SimpleMultimodalAnalyzer 裸媒体理解：单图/组图 files 并发理解、裸音频时间段+说话人轮次转写（及改密级重切免重算缓存）、长视频分镜逻辑切段；
    5) 空壳段防护：未配多模态时裸媒体记 skipped；配了多模态但损坏视频返回空切片时记 failed 并发 processing.failed，绝不生成 [视频] 空壳段；
    6) 可扩展 MediaAnalyzer 契约：自定义关键帧图文精加工实现可调 put_derived_blob 产出图文混排块并自动继承母 Item 权限；
    7) Kristal 库模式与 KristalClient HTTP 模式对称支持 add(media=Path / BinaryIO / blob_id / [Path, ...]) 批量流式上传。
    """
    import io
    import time as _t
    from fastapi.testclient import TestClient
    from kristal import KristalClient
    from kristal.domain.ports import MediaAnalyzer, MediaClip
    from kristal.starter.web.app import create_app

    png_1 = b"\x89PNG\r\n\x1a\nslide-arch-1"
    png_2 = b"\x89PNG\r\n\x1a\nslide-arch-2"
    wav_raw = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    mp4_ok = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom-ok-video"
    mp4_bad = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00corrupted-unreadable"

    f_img1 = tmp_path / "arch-1.png"
    f_img2 = tmp_path / "arch-2.png"
    f_wav = tmp_path / "standup.wav"
    f_mp4 = tmp_path / "deploy-demo.mp4"
    f_img1.write_bytes(png_1)
    f_img2.write_bytes(png_2)
    f_wav.write_bytes(wav_raw)
    f_mp4.write_bytes(mp4_ok)

    # ---------- A. 库模式验证：前置拦截 + 附加理解 0 MLLM 调用 + 自定义图文精加工 MediaAnalyzer ----------
    with Kristal(
        data_dir=tmp_path / "p1_lib",
        storage="sqlite",
        pipeline="local",
        app="media-app",
        llm_provider="mock",
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
    ) as k:
        # 1. 前置校验拦截测试
        b_mp4 = k.put_blob(mp4_ok, user_id="u_val", mime_type="video/mp4", name="v.mp4")
        b_empty = k.put_blob(b"", user_id="u_val", mime_type="image/png", name="empty.png")
        bad_cases = [
            # subtype 与 media_type 不一致
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
             "external_id": "bad-mtype", "occurred_at": "2026-12-20T10:00:00+08:00",
             "payload": {"media_type": "video", "ref": {"blob_id": b_mp4["blob_id"]}}},
            # 0 字节空文件
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
             "external_id": "bad-zero", "occurred_at": "2026-12-20T10:01:00+08:00",
             "payload": {"media_type": "image", "ref": {"blob_id": b_empty["blob_id"]}}},
            # media/image 却引用 video/mp4（MIME 与文件头均错配）
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
             "external_id": "bad-mime", "occurred_at": "2026-12-20T10:02:00+08:00",
             "payload": {"media_type": "image", "ref": {"blob_id": b_mp4["blob_id"]}}},
            # media/video 非法空 script
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "video",
             "external_id": "bad-script", "occurred_at": "2026-12-20T10:03:00+08:00",
             "payload": {"media_type": "video", "ref": {"blob_id": b_mp4["blob_id"]}, "script": {"segments": []}}},
            # media/audio 非法 transcript role
            {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
             "external_id": "bad-tr", "occurred_at": "2026-12-20T10:04:00+08:00",
             "payload": {"media_type": "audio", "data": "UklGRiQAAABXQVZFZm10IBAAAAABAAEA",
                         "transcript": {"segments": [{"text": "hi", "role": "assistant"}]}}},
        ]
        val_res = k.add(items=bad_cases, user_id="u_val")
        assert all(r["status"] == "rejected" and r["error"]["code"] == 42201 for r in val_res)

        # 单张图片超过 20 MiB 前置拒收 41301
        b_huge_img = k.put_blob(b"\x89PNG\r\n\x1a\n" + b"0" * (20 * 1024 * 1024 + 64),
                                user_id="u_val", mime_type="image/png", name="huge.png")
        [huge_res] = k.add(media=b_huge_img["blob_id"], subtype="image", user_id="u_val", external_id="huge-img")
        assert huge_res["status"] == "rejected" and huge_res["error"]["code"] == 41301

        # 2. 未启用多模态分析器时：附带理解内容的三模态全部直接成段；未附带的裸视频记 skipped（绝无空壳 [视频] 段）
        [r_img_att] = k.add(
            media=f_img1, subtype="image", title="核心拓扑图",
            description="客户端经网关哈希路由至 16 个分片节点",
            occurred_at="2026-12-20T11:00:00+08:00", user_id="u_att", external_id="img-with-desc",
        )
        [r_aud_att] = k.add(
            media=io.BytesIO(wav_raw), subtype="audio", mime_type="audio/wav", title="晨会同步",
            occurred_at="2026-12-20T11:10:00+08:00", user_id="u_att", external_id="aud-with-tr",
            transcript=[
                # 说话人完全留空（外部转写未做说话人分离）-> 标 "unknown"
                {"time_ms": [0, 5000], "text": "监控告警已经恢复了。"},
                # 带分离标签 sender.id="spk2" 但无 person_id -> 保留分离代号 "spk2"
                {"time_ms": [5500, 10000], "sender": {"id": "spk2"}, "text": "压测报告下午发出来。"},
                # 明确本人 role="user"，留空 sender -> 归“我”
                {"time_ms": [10500, 15000], "role": "user", "text": "好，我下班前确认回滚预案。"},
            ],
        )
        [r_vid_att] = k.add(
            media=f_mp4, subtype="video", title="灰度切换录屏", duration_ms=40000,
            occurred_at="2026-12-20T11:20:00+08:00", user_id="u_att", external_id="vid-with-script",
            script=[
                {"time_ms": [0, 18000], "text": "切入 1% 灰度读流量，观察错误率为 0。"},
                {"time_ms": [18000, 40000], "text": "推进至 100% 流量并关闭旧库双写开关。"},
            ],
        )
        [r_vid_raw_noop] = k.add(
            media=f_mp4, subtype="video", title="无剧本裸视频",
            occurred_at="2026-12-20T11:30:00+08:00", user_id="u_att", external_id="vid-raw-noop",
        )
        assert k.flush(timeout=20)

        assert k.item("u_att", r_vid_raw_noop["item_id"])["item"]["processing"]["segmenting"] == "skipped"
        att_segs = {s["subtype"]: s for s in k.segments("u_att", page_size=20)["segments"]}
        assert set(att_segs) == {"image", "audio", "video"}
        assert "客户端经网关哈希路由" in att_segs["image"]["text"]
        assert "speaker" not in att_segs["image"]["entries"][0]

        aud_entries = att_segs["audio"]["entries"]
        assert len(aud_entries) == 3
        assert [(e["speaker"], e["role"]) for e in aud_entries] == [
            ("unknown", "participant"),
            ("spk2", "participant"),
            ("我", "user"),
        ]
        assert "[00:00-00:18：" in att_segs["video"]["text"] or "00:00-00:18" in att_segs["video"]["text"]
        assert [b["time_ms"] for b in att_segs["video"]["entries"][0]["content"]] == [[0, 18000], [18000, 40000]]

        # 3. 验证自定义高级 MediaAnalyzer（如视频抽帧精加工变成图文混排 + 派生图片 Blob 继承母 Item 权限）
        class KeyframeRichVideoAnalyzer(MediaAnalyzer):
            def enabled_for(self, media_type: str) -> bool:
                return media_type == "video"

            def analyze(self, inp, *, trace="-"):
                assert inp.put_derived_blob is not None
                kf_id = inp.put_derived_blob(png_1, "image/png", "keyframe-01.png")
                return [MediaClip(
                    time_ms=(0, 15000),
                    blocks=(
                        {"type": "text", "format": "markdown", "text": "**关键帧场景**：展示分片路由拓扑"},
                        {"type": "image", "ref": {"blob_id": kf_id}, "mime_type": "image/png",
                         "description": "抽帧画面：16 实例哈希环"},
                        {"type": "video", "ref": dict(inp.ref), "mime_type": inp.mime_type,
                         "time_ms": [0, 15000], "description": "讲解一致性哈希迁移步骤"},
                    ),
                )]

        k.services.ctx.media_analyzer = KeyframeRichVideoAnalyzer()
        [r_rich_vid] = k.add(media=f_mp4, subtype="video", title="架构精加工视频", visibility="app",
                             occurred_at="2026-12-20T12:00:00+08:00", user_id="u_rich", external_id="vid-rich-kf")
        assert k.flush(timeout=20)
        rich_segs = k.segments("u_rich", subtypes=["video"])["segments"]
        assert len(rich_segs) == 1
        rich_blocks = rich_segs[0]["entries"][0]["content"]
        assert [b["type"] for b in rich_blocks] == ["text", "image", "video"]
        kf_blob_id = rich_blocks[1]["ref"]["blob_id"]
        assert k.read_blob("u_rich", kf_blob_id) == png_1

    # ---------- B. HTTP 服务端 + KristalClient 对称联调（CompositeMediaAnalyzer: [multimodal] + [asr]） ----------
    mm_srv_cfg = {
        "models": {"m": {"provider": "mock"}},
        "stages": {"default": {"model": "m"}},
        "multimodal": {"provider": "mock", "max_media_mb": 10},
        "asr": {"provider": "mock"},
        "jev": {"provider": "mock"},
        "embedding": {"provider": "mock", "dimensions": 64},
        "rerank": {"provider": "mock"},
    }
    app = create_app(Settings(
        _env_file=None,
        data_dir=tmp_path / "p1_srv",
        log_dir=tmp_path / "p1_srv_logs",
        storage="sqlite",
        pipeline="local",
        auth_mode="strict",
        admin_token="adm-p1",
        mock_data_dir=None,
        llm_provider="config",
        models_config=mm_srv_cfg,
        pipeline_silence_seconds=1,
        pipeline_debounce_seconds=1,
    ))
    with TestClient(app) as http:
        reg = http.post("/admin/v1/apps", headers={"X-Admin-Token": "adm-p1"}, json={
            "app_id": "media-cli", "name": "媒体客户端", "owner": "qa",
            "account_domain": "prod", "trust": "first_party", "read_scopes": ["*/*"],
        }).json()["data"]
        analyzer = app.state.runtime.services.ctx.media_analyzer
        analyze_calls: list[tuple[str, str]] = []
        orig_analyze = analyzer.analyze

        def tracked_analyze(inp, *, trace="-"):
            analyze_calls.append((inp.media_type, inp.name))
            # 模拟损坏视频理解返回空切片 []
            if inp.name == "corrupted.mp4":
                return []
            if inp.media_type == "video" and inp.duration_ms and inp.duration_ms >= 400_000:
                return [
                    MediaClip(
                        time_ms=(0, 320_000),
                        blocks=({"type": "video", "ref": dict(inp.ref), "mime_type": inp.mime_type,
                                 "time_ms": [0, 320_000], "description": "上半场：压测环境搭建与流量预热"},),
                    ),
                    MediaClip(
                        time_ms=(320_000, 620_000),
                        blocks=({"type": "video", "ref": dict(inp.ref), "mime_type": inp.mime_type,
                                 "time_ms": [320_000, 620_000], "description": "下半场：全量切换与回滚演练"},),
                    ),
                ]
            return orig_analyze(inp, trace=trace)

        analyzer.analyze = tracked_analyze
        kc = KristalClient("http://testserver", reg["ak"], reg["sk"], client=http)
        init_cursor = kc._call("GET", "/v1/changes", "u_http_mm")["next_cursor"]

        # 1. 组图列表批量流式上传 + 并发图像理解（写入即闭合）
        [w_album] = kc.add(
            media=[f_img1, {"data": f_img2, "description": "人工精修图注：分片双写对账表"}],
            subtype="image", title="上线评审组图",
            occurred_at="2026-12-21T10:00:00+08:00", user_id="u_http_mm", external_id="album-2",
        )
        # 2. 裸音频流式上传 -> SimpleMultimodalAnalyzer 自动转写为 spk_1 / spk_2 两条独立“其他人”轮次
        [w_raw_aud] = kc.add(
            media=f_wav, subtype="audio", title="走廊讨论录音", duration_ms=16000,
            occurred_at="2026-12-21T10:15:00+08:00", user_id="u_http_mm", external_id="raw-aud-1",
        )
        # 3. 长视频（>5 分钟）-> 自动按分镜边界切分为 seq=0, 1 两段且原视频零拷贝
        [w_long_vid] = kc.add(
            media=f_mp4, subtype="video", title="全链路压测完整录屏", duration_ms=620_000,
            occurred_at="2026-12-21T10:30:00+08:00", user_id="u_http_mm", external_id="long-vid-1",
        )
        # 4. 损坏裸视频 -> 理解返回 []，必须标 failed 并发 processing.failed，绝不产出 [视频] 空壳段
        f_bad_mp4 = tmp_path / "corrupted.mp4"
        f_bad_mp4.write_bytes(mp4_bad)
        [w_bad_vid] = kc.add(
            media=f_bad_mp4, subtype="video", title="损坏视频",
            occurred_at="2026-12-21T10:45:00+08:00", user_id="u_http_mm", external_id="corrupted-vid",
        )

        fl = kc._call("POST", "/v1/memories:flush", "u_http_mm", {})
        deadline = _t.time() + 20
        while fl["status"] == "running" and _t.time() < deadline:
            _t.sleep(0.05)
            fl = kc._call("GET", f"/v1/memories/flushes/{fl['flush_id']}", "u_http_mm")
        assert fl["status"] == "done"

        # 组图第 2 张带了人工 description，验证只对第 1 张调了图像分析器
        img_calls = [name for mt, name in analyze_calls if mt == "image"]
        assert img_calls == ["arch-1.png"]
        img_segs = kc.segments("u_http_mm", subtypes=["image"])["segments"]
        assert len(img_segs) == 1
        assert "模拟图像理解：arch-1.png" in img_segs[0]["text"]
        assert "人工精修图注：分片双写对账表" in img_segs[0]["text"]

        # 裸音频验证 [asr] 产出 spk1 / spk2 两条独立说话人代号轮次
        aud_segs = kc.segments("u_http_mm", subtypes=["audio"])["segments"]
        assert len(aud_segs) == 1
        assert [(e["speaker"], e["role"]) for e in aud_segs[0]["entries"]] == [
            ("spk1", "participant"),
            ("spk2", "participant"),
        ]
        assert "[10:15:00] spk1：" in aud_segs[0]["text"] and "[10:15:08] spk2：" in aud_segs[0]["text"]

        # 修改裸音频密级触发重切：验证命中 ObservationState.media_cache，0 重复音频分析调用
        aud_calls_before = sum(1 for mt, _ in analyze_calls if mt == "audio")
        kc._call("POST", f"/v1/items/{w_raw_aud['item_id']}:set-visibility", "u_http_mm", {"visibility": "domain"})
        fl_vis = kc._call("POST", "/v1/memories:flush", "u_http_mm", {})
        deadline = _t.time() + 15
        while fl_vis["status"] == "running" and _t.time() < deadline:
            _t.sleep(0.05)
            fl_vis = kc._call("GET", f"/v1/memories/flushes/{fl_vis['flush_id']}", "u_http_mm")
        assert fl_vis["status"] == "done"
        assert sum(1 for mt, _ in analyze_calls if mt == "audio") == aud_calls_before

        # 长视频拆成 seq=0, 1 两段，均指向同一原视频 blob_id；损坏视频标 failed 且无对应 Segment
        vid_segs = kc.segments("u_http_mm", subtypes=["video"], order="asc")["segments"]
        assert [s["seq"] for s in vid_segs] == [0, 1]
        orig_vid_blob = kc.item("u_http_mm", w_long_vid["item_id"])["item"]["payload"]["ref"]["blob_id"]
        assert vid_segs[0]["entries"][0]["content"][0]["ref"]["blob_id"] == orig_vid_blob
        assert vid_segs[1]["entries"][0]["content"][0]["ref"]["blob_id"] == orig_vid_blob

        bad_item = kc.item("u_http_mm", w_bad_vid["item_id"])["item"]
        assert bad_item["processing"]["segmenting"] == "failed"
        assert all(w_bad_vid["item_id"] not in {src["item_id"] for src in s["sources"]} for s in vid_segs)
        changes = kc._call("GET", "/v1/changes", "u_http_mm", params={"cursor": init_cursor})["changes"]
        assert any(c["type"] == "processing.failed" and c.get("item_id") == w_bad_vid["item_id"] for c in changes)

        # 验证 media/image 与 media/video 当前仅止步于 Segment 层，不进入下游记忆
        assert w_album["status"] == "accepted"
        tl_mems = kc.memories("u_http_mm")["memories"]
        for m in tl_mems:
            used_seg_ids = {s["segment_id"] for s in m.get("sources", [])}
            assert not (used_seg_ids & {img_segs[0]["segment_id"], vid_segs[0]["segment_id"], vid_segs[1]["segment_id"]})


