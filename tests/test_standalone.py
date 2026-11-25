"""单机部署（SQLite + 进程内队列 + 巡检 + 单实例租约）和按配置推出部署档位（starter/runtime.resolve_plan）。

真实的 SQLite 文件、真实的后台线程、mock 模型：写入一段转写 → 生成人生叙事 → 重启后数据还在 → 第二个进程拒绝启动。
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from kristal.infrastructure.clients.connections import Infra
from kristal.starter.config import Settings
from kristal.starter.runtime import ConfigError, resolve_plan
from kristal.starter.web.app import create_app

ADMIN = {"X-Admin-Token": "anything"}
FAST = dict(pipeline_silence_seconds=1, pipeline_debounce_seconds=0.5, pipeline_assign_delay_seconds=1,
            pipeline_event_debounce_seconds=1, pipeline_story_debounce_seconds=2, pipeline_profile_delay_seconds=1)


def _settings(tmp_path, **kw):
    base = dict(storage="auto", pipeline="auto", data_dir=tmp_path / "data", log_dir=tmp_path / "logs",
                mock_data_dir=None, **FAST)
    return Settings(_env_file=None, **{**base, **kw})


class _Fake:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.mark.parametrize("given, expected", [
    ({}, ("sqlite", "local", "standalone")),
    ({"mysql": 1}, ("mysql", "local", "standalone")),
    ({"mysql": 1, "redis": 1, "s3": 1}, ("mysql", "redis", "cluster")),
])
def test_plan_follows_configured_infrastructure(tmp_path, given, expected):
    infra = Infra(**{k: _Fake() for k in given})
    p = resolve_plan(_settings(tmp_path), infra)
    assert (p.storage, p.pipeline, p.deployment) == expected
    assert (p.db_path.endswith("kristal.db")) == (p.storage == "sqlite")


@pytest.mark.parametrize("given, kw, msg", [
    ({"redis": 1}, {}, "MySQL"),                                  # 多实例但只有 SQLite
    ({"mysql": 1, "redis": 1}, {}, "S3"),                         # 多实例没配 S3
    ({}, {"storage": "mysql"}, "KRISTAL_MYSQL_HOST"),
    ({}, {"pipeline": "redis"}, "多实例"),
    ({"mysql": 1, "redis": 1, "s3": 1}, {"pipeline": "local"}, "进程内队列"),
    ({}, {"storage": "nope"}, "KRISTAL_STORAGE"),
])
def test_unsafe_combinations_are_refused(tmp_path, given, kw, msg):
    with pytest.raises(ConfigError, match=msg):
        resolve_plan(_settings(tmp_path, **kw), Infra(**{k: _Fake() for k in given}))


def _register(c) -> dict:
    app = c.post("/admin/v1/apps", headers=ADMIN, json={"app_id": "notes", "name": "Notes", "owner": "me",
                                                         "account_domain": "home", "trust": "first_party"}).json()
    return {"X-App-Key": app["data"]["ak"], "X-User-Id": "alice"}


def _transcript(ext: str) -> dict:
    lines = [(0, True, "今天把新版本的发布计划定下来了。"), (1, False, "测试还剩两个问题。"),
             (2, True, "那就周五下午发布，我来写发布说明。")]
    msgs = [{"id": f"m{i}", "role": "user" if me else "participant", "sender": {"id": "s_user" if me else "s1"},
             "at": f"2026-11-20T09:0{m}:00+08:00", "content": [{"type": "text", "text": t}]}
            for i, (m, me, t) in enumerate(lines)]
    return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": ext, "occurred_at": "2026-11-20T09:00:00+08:00", "payload": {"messages": msgs}}


def _days(c, h) -> list:
    return c.post("/v1/memories/life_timeline:list", headers=h, json={"levels": ["day"]}).json()["data"]["memories"]


def test_standalone_persists_resumes_and_refuses_a_second_process(tmp_path):
    s = _settings(tmp_path)
    with TestClient(create_app(s)) as c:
        health = c.get("/healthz").json()["data"]
        assert (health["storage"], health["pipeline"], health["deployment"]) == ("sqlite", "local", "standalone")
        with pytest.raises(ConfigError, match="另一个 Kristal 进程"):   # 同一个库：第二个进程起不来
            create_app(s)
        h = _register(c)
        r = c.post("/v1/items:batch", headers=h, json={"items": [_transcript("t-1")]}).json()
        assert r["data"]["results"][0]["status"] == "accepted"
        deadline = time.time() + 60
        while time.time() < deadline and not _days(c, h):
            time.sleep(0.5)
        days = _days(c, h)
        assert days and days[0]["data"]["period"] == "2026-11-20"
        assert (tmp_path / "data" / "kristal.db").is_file()
    # 重启：数据、app 和密钥都还在；租约已释放，新进程能起来
    with TestClient(create_app(s)) as c:
        assert _days(c, h)[0]["memory_id"] == days[0]["memory_id"]


def test_restart_recovers_work_lost_with_the_in_process_queue(tmp_path):
    """进程在处理前退出（进程内队列丢了）：重启后的补偿巡检从数据库把没做完的活补回来。"""
    s = _settings(tmp_path, local_workers_main=0, local_workers_heavy=0)   # 第一个进程收下就退出：任务没人执行
    with TestClient(create_app(s)) as c:
        h = _register(c)
        assert c.post("/v1/items:batch", headers=h, json={"items": [_transcript("t-2")]}).status_code == 200
        assert not _days(c, h)
    with TestClient(create_app(_settings(tmp_path))) as c:
        deadline = time.time() + 60
        while time.time() < deadline and not _days(c, h):
            time.sleep(0.5)
        assert _days(c, h), "重启后没有补回没处理的原文"


def test_lease_taken_over_from_a_dead_local_process_without_waiting(tmp_path):
    """持有租约的本机进程已经不在了（kill -9、崩溃）：不用等租约到期，新进程直接接管；活着的进程照样挡住。"""
    import os
    import socket

    from conftest import sqlite_db
    from kristal.infrastructure.storage.mysql.standalone import SqlLease
    db = sqlite_db()
    far = int(time.time() * 1000) + 600_000
    db.execute(f"INSERT INTO {db.table('leases')} (name, holder, expires_ms) VALUES (%s,%s,%s)",
               ("standalone", f"{socket.gethostname()}-999999-dead0000", far))
    assert SqlLease(db).try_acquire()
    db.execute(f"UPDATE {db.table('leases')} SET holder=%s, expires_ms=%s WHERE name='standalone'",
               (f"{socket.gethostname()}-{os.getpid()}-alive000", far))
    assert not SqlLease(db).try_acquire()
    db.execute(f"UPDATE {db.table('leases')} SET holder=%s WHERE name='standalone'", ("elsewhere-999999-x", ))
    assert not SqlLease(db).try_acquire()    # 别的机器上的进程：看不到它死没死，只能等到期


def test_kill_9_and_restart_recovers_everything(tmp_path):
    """真进程：kristal serve 收下几段对话后被 kill -9（进程内队列里的任务全丢），立刻重启：
    租约直接接管（不等到期），补偿巡检从数据库把没做完的活补回，每段对话都写成叙事。"""
    import os
    import signal
    import socket
    import subprocess
    import sys

    import httpx

    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    env = {**os.environ, "KRISTAL_STORAGE": "auto", "KRISTAL_PIPELINE": "auto", "KRISTAL_LLM_PROVIDER": "mock",
           "KRISTAL_DATA_DIR": str(tmp_path / "data"), "KRISTAL_LOG_DIR": str(tmp_path / "logs"),
           "KRISTAL_PORT": str(port), "KRISTAL_MOCK_DATA_DIR": "", "KRISTAL_PIPELINE_SILENCE_SECONDS": "3",
           "KRISTAL_PIPELINE_DEBOUNCE_SECONDS": "1", "KRISTAL_PIPELINE_ASSIGN_DELAY_SECONDS": "1",
           "KRISTAL_PIPELINE_STORY_DEBOUNCE_SECONDS": "2", "KRISTAL_PIPELINE_PROFILE_DELAY_SECONDS": "1"}
    base = f"http://127.0.0.1:{port}"

    def start():
        p = subprocess.Popen([sys.executable, "-m", "kristal.starter.main", "serve"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                    return p
            except httpx.HTTPError:
                time.sleep(0.2)
        p.kill()
        raise AssertionError("服务没起来")

    p = start()
    try:
        app = httpx.post(base + "/admin/v1/apps", headers=ADMIN, json={
            "app_id": "notes", "name": "Notes", "owner": "me", "account_domain": "home", "trust": "first_party"}).json()
        h = {"X-App-Key": app["data"]["ak"], "X-User-Id": "alice"}
        items = [{**_transcript(f"k-{i}"), "occurred_at": f"2026-11-{10 + i}T09:00:00+08:00", "payload": {"messages": [
            {**m, "at": m["at"].replace("2026-11-20", f"2026-11-{10 + i}")} for m in _transcript("x")["payload"]["messages"]]}}
            for i in range(3)]
        r = httpx.post(base + "/v1/items:batch", headers=h, json={"items": items}).json()
        assert [x["status"] for x in r["data"]["results"]] == ["accepted"] * 3
    finally:
        os.kill(p.pid, signal.SIGKILL)   # 还在静默期里：段没切完，叙事一条都没写
        p.wait()
    p = start()                          # 不等租约到期就能起来
    try:
        deadline, days = time.time() + 90, []
        while time.time() < deadline and len(days) < 3:
            days = httpx.post(base + "/v1/memories/life_timeline:list", headers=h,
                              json={"levels": ["day"], "limit": 10}).json()["data"]["memories"]
            time.sleep(0.5)
        assert sorted(d["data"]["period"] for d in days) == ["2026-11-10", "2026-11-11", "2026-11-12"]
    finally:
        p.terminate()
        p.wait(30)


def test_cli_version_and_worker_refuses_standalone(capsys, monkeypatch, tmp_path):
    from kristal import __version__
    from kristal.starter import main
    main.run(["version"])
    assert capsys.readouterr().out.strip() == __version__
    monkeypatch.setenv("KRISTAL_STORAGE", "auto")
    monkeypatch.setenv("KRISTAL_PIPELINE", "auto")
    monkeypatch.setenv("KRISTAL_DATA_DIR", str(tmp_path / "data"))
    with pytest.raises(ConfigError, match="多实例"):            # 单机部署没有单独的 worker
        main.run(["worker"])
