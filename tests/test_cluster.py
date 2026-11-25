"""多实例部署（MySQL + Redis + S3）的真实进程测试：两个 kristal serve 共用一套基建。

只在设置了 KRISTAL_TEST_CLUSTER=1 和基建地址（local/infra.sh env 给出的 KRISTAL_MYSQL_* / KRISTAL_REDIS_URL / KRISTAL_S3_*）
时跑。覆盖：部署档位、令牌跨实例、S3 签名直传、写入分散到两个实例、Redis 队列由两个实例共同消费、
杀掉一个实例后另一个认领它没做完的任务、叙事不重复、注销用户清干净。
"""

from __future__ import annotations

import hashlib
import os
import signal
import socket
import subprocess
import sys
import time
import uuid

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KRISTAL_TEST_CLUSTER") != "1", reason="要真实的 MySQL / Redis / S3")
ADMIN = {"X-Admin-Token": "anything"}


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _conversation(ext: str, day: str) -> dict:
    lines = [(0, True, f"{day} 早上把发布计划定下来了。"), (1, False, "测试还剩两个问题。"),
             (2, True, "周五下午发布，我来写发布说明。")]
    msgs = [{"id": f"m{i}", "role": "user" if me else "participant", "sender": {"id": "s_user" if me else "s1"},
             "at": f"{day}T09:0{m}:00+08:00", "content": [{"type": "text", "text": t}]}
            for i, (m, me, t) in enumerate(lines)]
    return {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": ext, "occurred_at": f"{day}T09:00:00+08:00", "payload": {"messages": msgs}}


@pytest.fixture()
def cluster(tmp_path):
    tag = uuid.uuid4().hex[:6]
    env = {**os.environ, "KRISTAL_STORAGE": "auto", "KRISTAL_PIPELINE": "auto", "KRISTAL_LLM_PROVIDER": "mock",
           "KRISTAL_CONFIG": "", "KRISTAL_MYSQL_TABLE_PREFIX": f"kc{tag}_", "KRISTAL_REDIS_PREFIX": f"kc{tag}",
           "KRISTAL_S3_PREFIX": f"kc{tag}/", "KRISTAL_LOG_DIR": str(tmp_path / "logs"), "KRISTAL_MILVUS_URI": "",
           "KRISTAL_PIPELINE_SILENCE_SECONDS": "2", "KRISTAL_PIPELINE_DEBOUNCE_SECONDS": "1",
           "KRISTAL_PIPELINE_ASSIGN_DELAY_SECONDS": "1", "KRISTAL_PIPELINE_STORY_DEBOUNCE_SECONDS": "2",
           "KRISTAL_PIPELINE_PROFILE_DELAY_SECONDS": "1", "KRISTAL_QUEUE_CLAIM_IDLE_SECONDS": "8"}
    procs: dict[str, tuple[subprocess.Popen, str]] = {}

    def start(name: str, cmd: str = "serve", **extra: str) -> str:
        port = _port()
        e = {**env, "KRISTAL_PORT": str(port), "KRISTAL_PUBLIC_BASE_URL": f"http://127.0.0.1:{port}", **extra}
        p = subprocess.Popen([sys.executable, "-m", "kristal.starter.main", cmd], env=e,
                             stdout=open(tmp_path / f"{name}.out", "w"), stderr=subprocess.STDOUT)
        if cmd == "worker":                     # 不对外提供接口：等它把消费线程起来
            time.sleep(4)
            assert p.poll() is None, (tmp_path / f"{name}.out").read_text()[-3000:]
            procs[name] = (p, "")
            return ""
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                    procs[name] = (p, base)
                    return base
            except httpx.HTTPError:
                time.sleep(0.3)
        p.kill()
        raise AssertionError((tmp_path / f"{name}.out").read_text()[-3000:])

    yield start, procs, env
    for p, _ in procs.values():
        if p.poll() is None:
            p.terminate()
            p.wait(30)
    from kristal.infrastructure.clients.mysql import MySQL
    db = MySQL(host=env["KRISTAL_MYSQL_HOST"], port=int(env["KRISTAL_MYSQL_PORT"]), user=env["KRISTAL_MYSQL_USER"],
               password=env.get("KRISTAL_MYSQL_PASSWORD", ""), database=env["KRISTAL_MYSQL_DATABASE"])
    for r in db.fetch_all("SELECT table_name AS t FROM information_schema.tables WHERE table_schema=%s AND table_name "
                          "LIKE %s", (db.database, f"kc{tag}\\_%")):
        db.execute(f"DROP TABLE `{r['t']}`")
    db.close()


def _wait(fn, timeout=120, step=0.5):
    deadline, last = time.time() + timeout, None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(step)
    return last


def test_two_instances_share_everything_and_survive_losing_one(cluster):
    start, procs, _ = cluster
    a, b = start("a"), start("b")
    health = httpx.get(b + "/healthz").json()["data"]
    assert (health["storage"], health["pipeline"], health["deployment"]) == ("mysql", "redis", "cluster")

    app = httpx.post(a + "/admin/v1/apps", headers=ADMIN, json={
        "app_id": "notes", "name": "Notes", "owner": "me", "account_domain": "home", "trust": "first_party"}).json()
    h = {"X-App-Key": app["data"]["ak"], "X-User-Id": "alice"}
    assert httpx.get(b + "/v1/apps", headers=h).json()["data"]["apps"]           # A 注册的 app，B 认得

    # 令牌在 A 签发，B 认（Redis 共享）
    tok = httpx.post(a + "/v1/tokens", headers=h, json={"scopes": ["items:read", "memories:read"]}).json()["data"]
    bearer = {"Authorization": f"Bearer {tok['token']}"}
    assert httpx.post(b + "/v1/memories/life_timeline:list", headers=bearer, json={}).status_code == 200

    # 文件：A 发签名地址，直传 S3（MinIO），B 确认完成、B 给下载地址
    data = b"fake audio bytes for the cluster test"
    blob = httpx.post(a + "/v1/blobs", headers=h, json={"sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                                                         "mime_type": "audio/mp4"}).json()["data"]
    up = blob["upload"]
    assert ":9100/" in up["url"] and httpx.put(up["url"], content=data, headers=up.get("headers") or {}).status_code == 200
    assert httpx.post(b + f"/v1/blobs/{blob['blob_id']}:complete", headers=h).json()["data"]["status"] == "ready"
    got = httpx.get(b + f"/v1/blobs/{blob['blob_id']}", headers=h).json()["data"]
    assert httpx.get(got["download"]["url"]).content == data

    # 写入分散到两个实例；任务由两个实例共同消费
    days = [f"2026-11-{d:02d}" for d in range(10, 16)]
    for i, day in enumerate(days):
        base = a if i % 2 == 0 else b
        r = httpx.post(base + "/v1/items:batch", headers=h, json={"items": [_conversation(f"c-{day}", day)]}).json()
        assert r["data"]["results"][0]["status"] == "accepted"
    # 立刻杀掉 A：它手上（已拉走、没确认）的任务由 B 在认领超时后接着做
    pa, _ = procs["a"]
    os.kill(pa.pid, signal.SIGKILL)
    pa.wait()

    def all_days():
        ms = httpx.post(b + "/v1/memories/life_timeline:list", headers=h,
                        json={"levels": ["day"], "limit": 50}).json()["data"]["memories"]
        return ms if len(ms) >= len(days) else None

    ms = _wait(all_days, 180)
    if not ms:
        got = httpx.post(b + "/v1/memories/life_timeline:list", headers=h,
                         json={"levels": ["day"], "limit": 50}).json()["data"]["memories"]
        raise AssertionError(f"B 没有把全部叙事写完：{sorted(m['data']['period'] for m in got)}")
    assert sorted(m["data"]["period"] for m in ms) == days                       # 每天一篇，不重复
    ctx = httpx.post(b + "/v1/context:query", headers=h, json={"query": "发布计划"}).json()["data"]
    assert ctx["sections"][0]["memories"]

    # 重启 A：照常加入（多实例没有单实例租约），读到的和 B 一样
    a2 = start("a2")
    assert len(httpx.post(a2 + "/v1/memories/life_timeline:list", headers=h,
                          json={"levels": ["day"], "limit": 50}).json()["data"]["memories"]) == len(days)

    # 注销：数据库、Redis 里这个用户的东西都清掉
    d = httpx.post(a2 + "/admin/v1/users:delete", headers=ADMIN,
                   json={"account_domain": "home", "user_id": "alice"}).json()["data"]
    assert d.get("deletion_id") or d.get("status") in ("done", "running"), d
    assert _wait(lambda: not httpx.post(b + "/v1/memories/life_timeline:list", headers=h,
                                        json={"levels": ["day"]}).json()["data"]["memories"], 30)


def test_web_only_instance_with_a_separate_worker(cluster):
    """web 实例不做后台处理（KRISTAL_WORKER_ENABLED=false），由单独的 kristal worker 进程消费：写入后叙事照样生成。"""
    start, procs, _ = cluster
    web = start("web", KRISTAL_WORKER_ENABLED="false")
    app = httpx.post(web + "/admin/v1/apps", headers=ADMIN, json={
        "app_id": "notes", "name": "Notes", "owner": "me", "account_domain": "home", "trust": "first_party"}).json()
    h = {"X-App-Key": app["data"]["ak"], "X-User-Id": "bob"}
    httpx.post(web + "/v1/items:batch", headers=h, json={"items": [_conversation("w-1", "2026-11-20")]})
    time.sleep(6)
    days = httpx.post(web + "/v1/memories/life_timeline:list", headers=h, json={}).json()["data"]["memories"]
    assert days == []                                                   # 没有 worker：只收不做
    start("worker", "worker")
    got = _wait(lambda: httpx.post(web + "/v1/memories/life_timeline:list", headers=h,
                                   json={}).json()["data"]["memories"], 90)
    assert got and got[0]["data"]["period"] == "2026-11-20"
