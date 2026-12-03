"""运行时 SPI 扩展点、委托用户注销闭环、EraseRecheck 延迟复查与样本分页契约测试。"""

from __future__ import annotations

import threading
import time
import uuid

import fakeredis
import pytest
from fastapi.testclient import TestClient

from kristal.api.graph.persons import PersonOut
from kristal.api.platform.admin import UserDeleteRequest
from kristal.domain.models import BlobRecord
from kristal.domain.ports import Task, TaskQueue
from kristal.infrastructure import signing
from kristal.infrastructure.clients.connections import Infra
from kristal.infrastructure.clients.s3 import S3
from kristal.infrastructure.clients.sqlite import SQLite
from kristal.infrastructure.storage.local_blobs import LocalBlobStorage
from kristal.infrastructure.storage.s3_blobs import S3BlobStorage
from kristal.infrastructure.storage.schema import ensure_schema
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock
from kristal.infrastructure.telemetry import trace
from kristal.starter.config import Settings
from kristal.starter.runtime import ConfigError, resolve_plan
from kristal.starter.web.app import create_app
from kristal.starter.worker import worker_lanes
from tests.test_api_e2e import AS, make


class _ExternalQueue(TaskQueue):
    """模拟外部注入的消息队列（如 Pulsar / Kafka），只开通 rt 和 bulk 两条车道，heavy 自动回退同车道。"""

    def __init__(self) -> None:
        self._handlers: dict[str, object] = {}
        self.sent: list[tuple[str, Task, float]] = []
        self.closed = False

    def configured_lanes(self) -> tuple[str, ...]:
        return ("rt", "bulk")

    def _lane(self, task: Task) -> str:
        return task.queue if task.queue in self.configured_lanes() else str(task.lane)

    def send(self, task: Task, delay_seconds: float = 0) -> None:
        q = self._lane(task)
        self.sent.append((q, task, delay_seconds))
        h = self._handlers.get(q)
        if h is not None and delay_seconds <= 0.2:
            threading.Thread(target=h, args=(Task.from_body(task.to_body()),), daemon=True).start()

    def send_many(self, tasks: list[Task]) -> None:
        for t in tasks:
            self.send(t, 0)

    def consume(self, queue: str, handler, concurrency: int) -> None:
        self._handlers[queue] = handler

    def close(self) -> bool:
        self.closed = True
        return True


class _FakeDiscoveryRedis:
    """模拟外部服务发现构造的自定义 Redis 包装器（只实现最小鸭子类型协议）。"""

    def __init__(self) -> None:
        self.client = fakeredis.FakeRedis()
        self.closed = False

    def key(self, *parts: str) -> str:
        return "corp:mem:" + ":".join(str(p) for p in parts)

    def ping(self) -> None:
        assert self.client.ping()

    def close(self) -> None:
        self.closed = True


class _DummyS3:
    bucket_name = "corp-bucket"
    prefix = "mem/"

    def object_key(self, *parts: str) -> str:
        return "mem/" + "/".join(parts)

    def head(self, key: str):
        return None

    def close(self) -> None:
        pass


def test_external_infra_and_task_queue_spi(tmp_path):
    """外部发行版通过 create_app(settings, infra=..., task_queue=...) 注入自定义连接池、外部队列及自定义链路字段。"""
    db = SQLite(path=tmp_path / "cluster_sim.db", table_prefix="mem_")
    ensure_schema(db)
    fake_redis = _FakeDiscoveryRedis()
    ext_queue = _ExternalQueue()
    infra = Infra(mysql=db, redis=fake_redis, s3=_DummyS3())  # type: ignore[arg-type]

    s = Settings(
        _env_file=None,
        log_dir=tmp_path / "logs",
        base_path="/api/mem",
        auth_mode="relaxed",
        admin_token="adm",
        storage="mysql",
        pipeline="external",
        llm_provider="mock",
        mysql_table_prefix="mem_",
        trace_header="X-Custom-Trace",
        trace_field="customTraceId",
        pipeline_silence_seconds=0.05,
        pipeline_debounce_seconds=0.05,
        pipeline_social_delay_seconds=0.05,
        pipeline_assign_delay_seconds=0.05,
        mock_data_dir=None,
    )
    assert resolve_plan(s, infra, has_external_queue=True).pipeline == "external"
    with pytest.raises(ConfigError, match="TaskQueue"):
        resolve_plan(s, infra, has_external_queue=False)
    assert set(worker_lanes(s, ext_queue.configured_lanes())) == {"rt", "bulk"}
    with pytest.raises(ConfigError, match="未在外部队列中配置"):
        worker_lanes(s.model_copy(update={"worker_lanes": "heavy-rt"}), ext_queue.configured_lanes())

    try:
        app = create_app(s, infra=infra, task_queue=ext_queue)
        with TestClient(app, base_url="http://testserver/api/mem") as c:
            hz = c.get("/healthz", headers={"X-Custom-Trace": "trace-ext-001"})
            assert hz.status_code == 200
            assert hz.headers["X-Custom-Trace"] == "trace-ext-001"
            body = hz.json()
            assert body["customTraceId"] == "trace-ext-001"
            assert body["data"]["pipeline"] == "external" and body["data"]["deployment"] == "cluster"

            reg = c.post("/admin/v1/apps", headers={"X-Admin-Token": "adm"}, json={
                "app_id": "wearable", "name": "Wearable", "owner": "qa", "account_domain": "wearable", "trust": "first_party",
            }).json()["data"]
            ak = reg["ak"]

            w = c.post("/v1/items:batch", headers={"X-App-Key": ak, "X-User-Id": "u1", "X-Custom-Trace": "trace-w-1"}, json={
                "items": [{
                    "schema_version": "1.0", "kind": "conversation", "kind_version": "1",
                    "subtype": "transcript.ambient", "external_id": "e1", "thread_id": "t1",
                    "occurred_at": "2026-12-01T10:00:00+08:00",
                    "payload": {"messages": [
                        {"id": "m1", "role": "user", "at": "2026-12-01T10:00:00+08:00",
                         "content": [{"type": "text", "text": "周明是我好朋友，他是建筑师，今天一起吃午饭。"}]},
                    ]},
                }],
            })
            assert w.status_code == 200 and w.json()["customTraceId"] == "trace-w-1"
            assert len(ext_queue.sent) >= 1
            assert any(k.decode().startswith("corp:mem:") for k in fake_redis.client.keys("*"))
        assert ext_queue.closed and fake_redis.closed
    finally:
        trace.configure()
        db.close()


def test_delegated_user_deletion_and_storage_failure_safety(tmp_path, monkeypatch):
    """POST /v1/users:delete：strict 签名 + user_deletion_apps 白名单 + 空请求体 + 审计 + 对象存储失败保留元数据可重试。"""
    with make(tmp_path, auth_mode="strict", base_path="/api/mem", user_deletion_apps=["assistant"],
              pipeline="local") as c:
        ctx = c.app.state.services.ctx
        route = "/v1/users:delete"

        def signed(method: str, path: str, *, app: str = "assistant", user: str = "u_alice", body: bytes = b"") -> dict:
            ts, nonce = str(int(time.time())), uuid.uuid4().hex
            canon = signing.canonical_string(method, "/api/mem" + path, [], user, ts, nonce, body)
            return {
                "X-App-Key": f"ak_mock_{app}",
                **({"X-User-Id": user} if user else {}),
                "X-Timestamp": ts,
                "X-Nonce": nonce,
                "X-Signature": signing.sign(f"sk_mock_{app}_not_secret", canon),
            }

        assert c.post(route, headers=signed("POST", route, app="recorder")).status_code == 403
        assert c.post(route, headers=signed("POST", route, user="")).status_code == 400
        bad_body = b'{"user_id":"u_bob"}'
        assert c.post(route, headers=signed("POST", route, body=bad_body), content=bad_body).status_code == 400

        tok_body = b'{"scopes":["items:read"]}'
        tok = c.post("/v1/tokens", headers={"Content-Type": "application/json",
                                            **signed("POST", "/v1/tokens", body=tok_body)}, content=tok_body).json()["token"]
        assert c.post(route, headers={"Authorization": f"Bearer {tok}"}).status_code == 401

        # 对象存储瞬时故障时：blob 与 item 记录必须保留，恢复后重试才能不留孤儿文件
        storage = ctx.blob_storage
        with monkeypatch.context() as mp:
            mp.setattr(storage, "remove", lambda _b: (_ for _ in ()).throw(OSError("storage down")))
            with pytest.raises(OSError):
                c.app.state.services.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
        assert ctx.blobs.get("blob_101") is not None
        assert ctx.items.get("demo", "u_alice", "itm_201") is not None

        # 存储恢复后正式委托注销
        alice_before = ctx.items.of_user("demo", "u_alice")
        bob_before = ctx.items.of_user("demo", "u_bob")
        assert alice_before and bob_before
        r = c.post(route, headers=signed("POST", route))
        assert r.status_code == 202
        did = r.json()["deletion_id"]
        assert ctx.blobs.get("blob_101") is None
        assert not ctx.items.of_user("demo", "u_alice")
        assert ctx.items.of_user("demo", "u_bob") == bob_before

        # 进度查询不带 X-User-Id，且只有发起注销的 app 可见
        st_path = f"/v1/data/deletions/{did}"
        assert c.get(st_path, headers=signed("GET", st_path, user="")).json() == {
            "deletion_id": did, "status": "done", "deleted": len(alice_before), "skipped": 0,
        }
        assert c.get(st_path, headers=signed("GET", st_path, app="recorder", user="")).status_code == 404
        audits = ctx.audits.list("demo", "u_alice", None, 10)
        assert (audits[0]["action"], audits[0]["actor_app_id"], audits[0]["resources"]) == (
            "users.delete", "assistant", [did],
        )

        # relaxed 模式下拒绝委托注销
        c.app.state.settings.auth_mode = "relaxed"
        assert c.post(route, headers=AS).status_code == 403


def test_erase_recheck_sweeps_inflight_residue_and_skips_reused_user(tmp_path):
    """EraseRecheck：清理注销后在途任务写回的派生数据（含 social_graph 线索），但若用户重新主动写入则保留。"""
    from kristal.application.container import build_services
    from kristal.domain.memory.types.social_graph.clues import SocialClue
    from kristal.domain.models import ClueMode

    from kristal.infrastructure.storage.catalog import bootstrap_catalog
    clock = ManualClock()
    queue = LocalTaskQueue(clock)
    svc = build_services(None, "http://test", pipeline=True, clock=clock, queue=queue)
    bootstrap_catalog(svc.ctx)
    rt = svc.ctx.pipeline

    # 1. 注销后模拟在途任务把 me 人物与 social_graph 线索写回库里 → 600 秒到期复查应清零
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_race"))
    svc.ctx.people.ensure_me("demo", "u_race")
    rt.social_graph.apply_extract("demo", "u_race", [], [
        SocialClue("seg_1", "p_1", "demo", "u_race", "2026-12-01", 1000, ClueMode.MENTIONED, "残留线索", label_id="l1")
    ], 1, 1000)
    assert svc.ctx.people.repo.list("demo", "u_race", include_hidden=True)
    assert rt.social_graph.clues_of_user("demo", "u_race")

    clock.advance(601)
    queue.drain()
    assert not svc.ctx.people.repo.list("demo", "u_race", include_hidden=True)
    assert not rt.social_graph.clues_of_user("demo", "u_race")

    # 2. 注销后若调用方重新为该用户写入新 Item → 复查识别为新用户，绝不误删
    from kristal.api.capture.items import ItemsBatchRequest
    from kristal.api.common import Caller
    from kristal.api.objects import AppIn
    svc.admin.register_app(AppIn(app_id="notes", name="Notes", owner="qa", account_domain="demo", trust="first_party"))
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_reborn"))
    svc.items.write_batch(Caller("notes", "demo", "u_reborn", None, "aksk"), ItemsBatchRequest(items=[{
        "schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
        "external_id": "new-1", "occurred_at": "2026-12-02T10:00:00+08:00",
        "payload": {"content": [{"type": "text", "text": "新生活"}]},
    }]))
    clock.advance(601)
    queue.drain()
    assert len(svc.ctx.items.of_user("demo", "u_reborn")) == 1


def test_samples_list_pagination_and_blob_locations_and_person_source(tmp_path):
    """samples:list 按人分页（offset / page_size / total / next_offset）、download 带 bucket/object_key，PersonOut 支持 source=memory。"""
    # 1. 三种 BlobStorage 的 location() 契约一致
    blob = BlobRecord("blob_9", "demo", "u_alice", "assistant", "a" * 64, 12, "audio/wav", "ready", "v.wav", "2026-12-01T00:00:00Z")
    ext_blob = BlobRecord("blob_ext", "demo", "u_alice", "assistant", "b" * 64, 12, "audio/wav", "ready", "e.wav",
                          "2026-12-01T00:00:00Z", external_key="custom/voice.wav")
    local_st = LocalBlobStorage(tmp_path / "files", "http://localhost:8000")
    assert local_st.location(blob) == {"bucket": "local", "object_key": "blobs/blob_9"}
    assert local_st.location(ext_blob) == {"bucket": "local", "object_key": "custom/voice.wav"}
    s3_st = S3BlobStorage(S3(access_key="ak", secret_key="sk", bucket="bkt", endpoint="https://s3.example.com",
                             region="us-east-1", prefix="p"))
    assert s3_st.location(blob) == {"bucket": "bkt", "object_key": "p/blobs/demo/u_alice/blob_9"}
    assert s3_st.location(ext_blob) == {"bucket": "bkt", "object_key": "custom/voice.wav"}

    # 2. PersonOut 允许 source="memory"
    po = PersonOut(
        person_id="p_mem", person_type="human", name="梓涵", aliases=[], source="memory",
        samples={"voice": 0, "face": 0, "body": 0},
        sample_counts={"voice": {"anchor": 0, "observed": 0}, "face": {"anchor": 0, "observed": 0},
                       "body": {"anchor": 0, "observed": 0}},
        appearance_count=1, created_at="2026-12-01T00:00:00Z", updated_at="2026-12-01T00:00:00Z",
    )
    assert po.source == "memory"

    # 3. HTTP 接口校验分页与 download.{bucket, object_key}
    with make(tmp_path) as c:
        full = c.post("/v1/person/samples:list", headers=AS, json={}).json()
        assert full["total"] == len(full["persons"]) and full["total"] >= 2
        assert full.get("next_offset") is None
        first_dl = next(
            s["download"] for p in full["persons"] for s in p["samples"] if s.get("download")
        )
        assert "bucket" in first_dl and "object_key" in first_dl and "url" in first_dl

        p1 = c.post("/v1/person/samples:list", headers=AS, json={"offset": 0, "page_size": 1}).json()
        assert len(p1["persons"]) == 1 and p1["total"] == full["total"] and p1["next_offset"] == 1
        p2 = c.post("/v1/person/samples:list", headers=AS, json={"offset": 1, "page_size": 1}).json()
        assert len(p2["persons"]) == 1 and p2["persons"][0]["person_id"] != p1["persons"][0]["person_id"]
