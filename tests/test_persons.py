"""人物表（decisions/0011）第 1 步：存储和服务接上之后的专项用例。

覆盖：代号解析 :resolve、Person 新字段（外貌、声音、画像按维度锁定）、样本上限、用户隔离（每个按代号的接口）、
写入时归属（批量、订正不被覆盖）、生产链路里的人物卡片（worker 生成的段和叙事里配角有名字）、段的人物索引、
给模型的短代号、按日期取画像快照。内存存储 + 假时钟；同样的仓储语义在 test_person_repo.py 里对 MySQL 也跑一遍。
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mem_server.api.capture.items import ItemsBatchRequest
from mem_server.api.common import Access, Caller
from mem_server.api.graph.persons import (AssignRequest, MergeRequest, PersonCreateRequest, PersonPatchRequest,
                                          RelationCreateRequest, ResolveRequest, SamplesRequest)
from mem_server.application.container import build_services
from mem_server.domain.errors import DomainError
from mem_server.domain.graph.repositories import ProfileSnapshot
from mem_server.domain.observation.kinds.common import GapDurationSegmentation
from mem_server.infrastructure.llm.mock import MockGenerator
from mem_server.infrastructure.tasks.local import LocalTaskQueue, ManualClock

BEIJING = timezone(timedelta(hours=8))  # 发生时间写成用户当地（北京）的偏移，不用 Z
ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)


def caller(app, user="u_alice"):
    return Caller(app, "demo", user, None, "aksk")


AS, REC, AS_BOB, REC_BOB = caller("assistant"), caller("recorder"), caller("assistant", "u_bob"), caller("recorder", "u_bob")


@pytest.fixture()
def svc():
    return build_services(ROOT / "mock_data", "http://test")


def code(e: pytest.ExceptionInfo) -> int:
    return e.value.http_status


# ---------------- 代号解析 ----------------

def test_resolve_active_merged_deleted_unknown_and_isolation(svc):
    p = svc.persons
    lisi = p.create(AS, PersonCreateRequest(name="李四"))["person"]["person_id"]
    tmp = p.create(AS, PersonCreateRequest(name="临时"))["person"]["person_id"]
    gone = p.create(AS, PersonCreateRequest(name="要删的"))["person"]["person_id"]
    p.merge(AS, tmp, MergeRequest(into_person_id=lisi))
    p.delete(AS, gone)
    bob = p.create(AS_BOB, PersonCreateRequest(name="鲍勃的朋友"))["person"]["person_id"]
    out = p.resolve(AS, ResolveRequest(person_ids=["me", "p_3", lisi, tmp, gone, "p_4", "p_5", bob, "p_nope"]))["persons"]
    assert out["me"]["name"] == "林小雨" and out["me"]["person_type"] == "user" and out["me"]["status"] == "active"
    assert out["p_3"] == {"person_id": "p_3", "person_type": "human", "confirmed": True, "status": "active", "name": "张三"}
    assert out[tmp]["status"] == "merged" and out[tmp]["person_id"] == lisi and out[tmp]["name"] == "李四"
    assert out[gone]["status"] == "deleted" and "name" not in out[gone]
    assert out["p_4"]["name"] == "李四" and out["p_5"]["confirmed"] is False and "name" not in out["p_5"]  # 推断：高档给名字、中档不给
    assert out[bob]["status"] == "unknown" and out["p_nope"]["status"] == "unknown"  # 别人的代号 = 不存在


# ---------------- Person 新字段 ----------------

def test_appearance_voice_and_profile_dimensions(svc):
    p = svc.persons
    cr = p.create(AS, PersonCreateRequest(name="王五", appearance="短发、灰色卫衣", voice_traits="语速快",
                                          profile={"core": "在大厂扛上线的产品经理", "tension": "嘴上说排期排得下，手上一直在加班"}))
    person = cr["person"]
    assert person["appearance"] == "短发、灰色卫衣" and person["voice_traits"] == "语速快"
    assert person["profile"]["core"]["value"] == "在大厂扛上线的产品经理" and person["profile"]["core"]["locked"]
    assert person["profile"]["tension"]["source"] == "user"
    assert person["sample_counts"] == {m: {"anchor": 0, "observed": 0} for m in ("voice", "face", "body")}
    pid = person["person_id"]
    # 局部更新：给了的维度改并锁定，null 清空并解锁，没给的不动
    out = p.patch(AS, pid, PersonPatchRequest(profile={"arc": "年初还在观望，现在想带团队", "core": None}))
    assert "core" not in out["profile"] and out["profile"]["arc"]["value"] == "年初还在观望，现在想带团队"
    assert out["profile"]["tension"]["value"] == "嘴上说排期排得下，手上一直在加班"
    # 未登记的项拒绝；信号（signs）只由服务写，用户不能写
    for bad in ({"no_such": "x"}, {"signs": [{"day": "2026-11-10", "kind": "choice", "what": "x"}]}):
        with pytest.raises(DomainError) as e:
            p.patch(AS, pid, PersonPatchRequest(profile=bad))
        assert code(e) == 400
    me = p.patch(AS, "me", PersonPatchRequest(profile={"core": "工作第三年，在上海租房"}))
    assert me["profile"]["core"]["value"] == "工作第三年，在上海租房"
    with pytest.raises(DomainError):
        p.patch(AS, "me", PersonPatchRequest(profile={"with_user": "x"}))  # “和用户之间”不适用于本人
    # 清空外貌
    assert "appearance" not in p.patch(AS, pid, PersonPatchRequest(appearance=None))


def test_anchor_sample_limit(svc):
    p = svc.persons
    pid = p.create(AS, PersonCreateRequest(name="样本多的人"))["person"]["person_id"]
    from mem_server.domain.models import BlobRecord
    for i in range(11):
        svc.ctx.blobs.save(BlobRecord(f"blob_face_{i}", "demo", "u_alice", "assistant", "0" * 64, 100, "image/jpeg",
                                      "ready", None, ""))
    faces = [{"modality": "face", "ref": {"blob_id": f"blob_face_{i}"}} for i in range(11)]
    p.add_samples(AS, pid, SamplesRequest(samples=faces[:10]))
    with pytest.raises(DomainError) as e:
        p.add_samples(AS, pid, SamplesRequest(samples=faces[10:]))
    assert code(e) == 409
    got = p.get(AS, pid)
    assert got["person"]["samples"]["face"] == 10 and got["person"]["sample_counts"]["face"]["anchor"] == 10


def test_sample_register_is_idempotent_and_list_gives_download_url(svc):
    """同一个人、同一种模态、同一个文件重复注册返回原来那条（调用方重试安全）；样本列表只给锚点，上传的文件带下载地址；
    删除只删记录、文件还在；别的用户拿不到。"""
    from mem_server.domain.models import BlobRecord
    p = svc.persons
    for bid in ("blob_voice_a", "blob_voice_b"):
        svc.ctx.blobs.save(BlobRecord(bid, "demo", "u_alice", "recorder", "", 4096, "audio/mp4", "ready", None, ""))
    va, vb = ({"modality": "voice", "ref": {"blob_id": b}} for b in ("blob_voice_a", "blob_voice_b"))
    before = len(p.get(REC, "me")["samples"])
    first = p.add_samples(REC, "me", SamplesRequest(samples=[va]))["samples"][0]
    again = p.add_samples(REC, "me", SamplesRequest(samples=[va, va]))["samples"]
    assert [s["sample_id"] for s in again] == [first["sample_id"]] * 2 and first["usable"]
    assert len(p.get(REC, "me")["samples"]) == before + 1, "重试不会多出样本"
    second = p.add_samples(REC, "me", SamplesRequest(samples=[va, vb]))["samples"]   # 先加后删：换一份声纹
    assert second[0]["sample_id"] == first["sample_id"] and second[1]["sample_id"] != first["sample_id"]
    listed = p.list_samples(REC, "me", ["voice"])["samples"]
    mine = {s["sample_id"]: s for s in listed}
    assert {first["sample_id"], second[1]["sample_id"]} <= set(mine)
    assert all(s["modality"] == "voice" and s["kind"] == "anchor" for s in listed)
    dl = mine[second[1]["sample_id"]]["download"]
    assert "blob_voice_b" in dl["url"] and dl["expires_at"]
    assert all(s["modality"] == "face" for s in p.list_samples(REC, "me", ["face"])["samples"])
    p.delete_sample(REC, "me", first["sample_id"])
    left = {s["sample_id"] for s in p.list_samples(REC, "me", ["voice"])["samples"]}
    assert first["sample_id"] not in left and second[1]["sample_id"] in left
    assert svc.ctx.blobs.get("blob_voice_a") is not None, "删样本只删记录，文件不动"
    assert p.add_samples(REC, "me", SamplesRequest(samples=[va]))["samples"][0]["sample_id"] == first["sample_id"]
    assert not any("blob_voice" in str(s) for s in p.list_samples(REC_BOB, "me", None)["samples"])
    with pytest.raises(DomainError) as e:
        p.list_samples(Caller("recorder", "demo", "u_alice", frozenset({"items:write"}), "token"), "me", None)
    assert code(e) == 403


# ---------------- 用户隔离 ----------------

def test_every_person_api_rejects_other_users_codes(svc):
    """每个按代号的接口，拿别的用户的代号都是 404；别人的原文不能订正；列表、图谱只有自己的。"""
    p = svc.persons
    bob = p.create(AS_BOB, PersonCreateRequest(name="张三"))["person"]["person_id"]  # 和 alice 的张三同名
    calls = [
        lambda: p.get(AS, bob), lambda: p.patch(AS, bob, PersonPatchRequest(name="x")), lambda: p.delete(AS, bob),
        lambda: p.merge(AS, bob, MergeRequest(into_person_id="p_3")),
        lambda: p.merge(AS, "p_3", MergeRequest(into_person_id=bob)),
        lambda: p.create_relation(AS, RelationCreateRequest(from_person_id="me", to_person_id=bob, type="同事")),
        lambda: p.add_samples(AS, bob, SamplesRequest(samples=[{"modality": "voice", "from": {
            "item_id": "itm_101", "locator": {"time_ms": [0, 4500]}}}])),
        lambda: p.graph(AS, bob, 1, True, 0),
        lambda: p.assign(AS, AssignRequest(item_id="itm_101", locator={"time_ms": [0, 4500]}, person_id=bob)),
    ]
    for call in calls:
        with pytest.raises(DomainError) as e:
            call()
        assert code(e) == 404
    with pytest.raises(DomainError) as e:  # bob 订正 alice 的原文：原文不存在
        p.assign(AS_BOB, AssignRequest(item_id="itm_101", locator={"time_ms": [0, 4500]}, person_id=bob))
    assert code(e) == 404
    alice = {x["person_id"] for x in p.list(AS, None, None, None, 200, None)["persons"]}
    assert bob not in alice and {x["person_id"] for x in p.list(AS_BOB, None, None, None, 200, None)["persons"]} >= {bob}
    assert p.get(AS_BOB, bob)["person"]["name"] == "张三"  # bob 的数据没被 alice 的任何操作碰到


# ---------------- 写入时归属 ----------------

def recording(ext: str, at: datetime = START, segs=None, participants=None):
    segs = segs or [(0, 4500, "s1", "这周先把检索方案定下来。"), (5000, 9500, "s2", "我倾向混合检索。"),
                    (10000, 14500, "s3", "对比数据我来准备。")]
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": ext, "occurred_at": at.astimezone(BEIJING).isoformat(), "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101"},
                "participants": participants or [{"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"},
                                                 {"id": "s3", "name": "说话人3"}],
                "transcript": {"segments": [{"time_ms": [a, b], "sender": {"id": s}, "text": t}
                                            for a, b, s, t in segs]}}}


def stranger(s, pid="p_stranger", name=None, user="u_alice"):
    """服务判断出来、还没确认的人（现在只有身份比对会建）：测试里直接放进人物表，转写里用代号引用他。"""
    from mem_server.domain.graph.persons import PersonRecord
    ts = "2026-11-10T10:00:00+08:00"
    s.ctx.people.repo.insert(PersonRecord(pid, "demo", user, "human", "inferred", ts, ts, name=name, confidence=0.55))
    return pid


def test_write_time_attribution_is_idempotent_and_keeps_corrections(svc):
    """服务不自己建人、不自己归属（decisions/0016）：没给 person_id 的说话人写入时没有归属、人物表不变；
    同一条原文重复写、覆盖也一样；用户订正过的归属不会被之后的写入覆盖。"""
    before = {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")}
    res = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("r1")]))["results"][0]
    iid = res["item_id"]
    attrs = svc.items.get(REC, iid, Access())["item"]["attributions"]
    assert [(a.get("name"), a["source"]) for a in attrs] == [("张三", "imported"), ("我", "imported")]
    assert {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")} == before, "只有显示名的说话人不建人"
    # 用户订正：第三句其实是李四
    lisi = svc.persons.assign(AS, AssignRequest(item_id=iid, locator={"time_ms": [10000, 14500]},
                                                new_person={"name": "李四"}, scope="segment"))["person"]["person_id"]
    # 覆盖写入（内容变了）：还是不建人；订正过的那句还是李四
    v2 = recording("r1", segs=[(0, 4500, "s1", "这周先把检索方案定下来！"), (5000, 9500, "s2", "我倾向混合检索。"),
                               (10000, 14500, "s3", "对比数据我来准备。")])
    assert svc.items.write_batch(REC, ItemsBatchRequest(items=[v2]))["results"][0]["status"] == "updated"
    attrs = svc.items.get(REC, iid, Access())["item"]["attributions"]
    assert attrs[2]["person_id"] == lisi and attrs[2]["source"] == "user" and attrs[2]["name"] == "李四"
    after = {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")}
    assert after - before == {lisi}


def test_assign_reaches_speakers_that_were_never_attributed(svc):
    """没有身份的说话人写入时没有归属，订正照样能用：按调用方的说话人标识（cluster）选他的全部话；
    按位置选时默认带上同一个说话人的其余话；没给说话人标识的“其他人”只改选中的那一处。"""
    segs = [(0, 4500, "s2", "开始吧。"), (5000, 9500, "s3", "我先说。"), (10000, 14500, "s3", "还有一点。"),
            (15000, 19500, "s4", "我补充。")]
    parts = [{"id": "s2", "role": "user"}, {"id": "s3"}, {"id": "s4"}]
    iid = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("as-1", segs=segs, participants=parts)]))[
        "results"][0]["item_id"]
    out = svc.persons.assign(AS, AssignRequest(item_id=iid, cluster="s3", new_person={"name": "周周"}, as_sample=False))
    assert out["updated_count"] == 2 and out["rewrite_item_ids"] == [iid]
    by = {tuple(a["locator"]["time_ms"]): a for a in svc.items.get(REC, iid, Access())["item"]["attributions"]}
    assert by[(5000, 9500)]["name"] == by[(10000, 14500)]["name"] == "周周" and (15000, 19500) not in by
    with pytest.raises(DomainError) as e:
        svc.persons.assign(AS, AssignRequest(item_id=iid, cluster="nope", person_id="p_3"))
    assert code(e) == 422
    iid2 = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("as-2", segs=segs, participants=parts)]))[
        "results"][0]["item_id"]
    out = svc.persons.assign(AS, AssignRequest(item_id=iid2, locator={"time_ms": [5000, 9500]}, person_id="p_4",
                                               as_sample=False))
    assert out["updated_count"] == 2, "默认按说话人簇：s3 的两句一起改"
    # 转写里的“其他人”（没有 sender）：只改选中的那一句
    msgs = [{"id": "m1", "role": "user", "at": "2026-11-10T10:00:00+08:00", "content": [{"type": "text", "text": "到了吗"}]},
            {"id": "m2", "role": "participant", "at": "2026-11-10T10:00:05+08:00", "content": [{"type": "text", "text": "到了"}]},
            {"id": "m3", "role": "participant", "at": "2026-11-10T10:00:09+08:00", "content": [{"type": "text", "text": "我也到了"}]}]
    conv = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": "as-3", "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {"messages": msgs}}
    iid3 = svc.items.write_batch(REC, ItemsBatchRequest(items=[conv]))["results"][0]["item_id"]
    attrs = [a for a in svc.items.get(REC, iid3, Access())["item"]["attributions"] if a["role"] == "speaker"]
    assert [a["locator"]["message_id"] for a in attrs] == ["m1"], "其他人的话没有归属"
    out = svc.persons.assign(AS, AssignRequest(item_id=iid3, locator={"message_id": "m2"}, person_id="p_3"))
    assert out["updated_count"] == 1
    attrs = {a["locator"]["message_id"]: a for a in svc.items.get(REC, iid3, Access())["item"]["attributions"]
             if a["role"] == "speaker"}
    assert attrs["m2"]["name"] == "张三" and "m3" not in attrs


def test_batch_read_attributions_one_query_per_user(svc):
    """批量读原文：归属一次查询（不随条数增长）。"""
    ids = [svc.items.write_batch(REC, ItemsBatchRequest(items=[recording(f"b{i}")]))["results"][0]["item_id"]
           for i in range(5)]
    repo = svc.ctx.people.repo
    calls = []
    orig = repo.attributions_of_items

    def counting(d, u, item_ids):
        calls.append(len(list(item_ids)))
        return orig(d, u, item_ids)

    repo.attributions_of_items = counting
    from mem_server.api.capture.items import ItemsGetRequest
    out = svc.items.get_many(REC, ItemsGetRequest(item_ids=ids))
    assert len(out["items"]) == 5 and all(len(i["attributions"]) == 2 for i in out["items"])
    assert calls == [5]


# ---------------- 生产链路：人物卡片、段的人物索引、短代号、画像快照 ----------------

class Recorder(MockGenerator):
    def __init__(self):
        super().__init__()
        self.payloads: list[tuple[str, dict]] = []

    def run(self, spec, payload, *, trace="-"):
        self.payloads.append((spec.name, payload))
        return super().run(spec, payload, trace=trace)


@pytest.fixture()
def env():
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = Recorder()
    s = build_services(ROOT / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                       segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                       debounce_seconds=60)
    return s, clock, queue, gen


def test_pipeline_cards_have_names_and_models_see_short_codes(env):
    """worker 生成段和叙事时，配角从人物服务拿到名字、关系；模型的输入里只有短代号，没有长代号。"""
    s, clock, queue, gen = env
    svc_people = s.ctx.people
    svc_people.repo.save(_with(svc_people.repo.get_many("demo", "u_alice", ["p_3"])["p_3"], appearance="戴眼镜"))
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("pipe-1")]))
    queue.run_until_idle()
    und = [p for n, p in gen.payloads if n == "observation.understand"]
    assert und and "名字/称呼：张三" in und[0]["persons"] and "外貌：戴眼镜" in und[0]["persons"]
    assert "{{P1}}" in und[0]["persons"] and "p_3" not in str(und[0])
    days = [p for n, p in gen.payloads if n.startswith("life_timeline.style")]
    assert days and "张三" in days[0]["persons"] and "p_3" not in str(days[0])
    # 段的人物索引：这条录音的段里有张三
    rt = s.ctx.pipeline
    segs = rt.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    idx = svc_people.repo.segments_of_persons("demo", "u_alice", ["p_3"])
    assert segs and {x.segment_id for x in idx} >= {x.segment_id for x in segs if "p_3" in x.persons}
    # 叙事里存的是长代号（读取时渲染）
    day = rt.memories.of_units("demo", "u_alice", "life_timeline", ["day:2026-11-10"])
    assert day and "P1" not in day[0].content_template


def test_segment_index_superseded_on_overwrite(env):
    s, clock, queue, gen = env
    res = s.items.write_batch(REC, ItemsBatchRequest(items=[recording("pipe-2")]))["results"][0]
    queue.run_until_idle()
    repo = s.ctx.people.repo
    first = {x.segment_id for x in repo.segments_of_persons("demo", "u_alice", ["p_3"])}
    v2 = recording("pipe-2", segs=[(0, 4500, "s1", "换了一句话。"), (5000, 9500, "s2", "我倾向混合检索。")])
    s.items.write_batch(REC, ItemsBatchRequest(items=[v2]))
    queue.run_until_idle()
    now = {x.segment_id for x in repo.segments_of_persons("demo", "u_alice", ["p_3"])}
    assert first and now and not (first & now), "覆盖后旧段在索引里标为已替代"
    assert res["item_id"]


def test_profiles_by_date_through_directory(env):
    """按日期取画像快照：写旧日子时不用之后才知道的事；没有快照的人不给画像。"""
    s, *_ = env
    people = s.ctx.people
    for day, core in (("2026-11-03", "扛上线"), ("2026-11-10", "想回老家")):
        people.repo.put_snapshot(ProfileSnapshot("p_3", day, "demo", "u_alice", {"core": {"value": core}}))
    assert people.profiles("demo", "u_alice", ["p_3"], date(2026, 11, 5)) == {"p_3": {"core": "扛上线"}}
    assert people.profiles("demo", "u_alice", ["p_3"], date(2026, 11, 12)) == {"p_3": {"core": "想回老家"}}
    assert people.profiles("demo", "u_alice", ["p_3", "p_5"], date(2026, 11, 1)) == {}
    # 别的用户的代号、合并过的旧代号
    assert people.profiles("demo", "u_bob", ["p_3"], date(2026, 11, 12)) == {}
    tmp = s.persons.create(AS, PersonCreateRequest(name="临时"))["person"]["person_id"]
    s.persons.merge(AS, tmp, MergeRequest(into_person_id="p_3"))
    assert people.profiles("demo", "u_alice", [tmp], date(2026, 11, 12)) == {tmp: {"core": "想回老家"}}


def _with(p, **kw):
    from dataclasses import replace
    return replace(p, **kw)


# ---------------- 第 2 步：增删、合并、分离 ----------------

def test_segment_revived_when_identity_returns_to_a_superseded_one(env):
    """段的身份回到一个已经作废的旧段（说话人改了又改回去）：旧段复活，不能因为 INSERT IGNORE 撞键而丢掉这段。"""
    from mem_server.domain.observation.repositories import CommitBatch
    s, *_ = env
    rt = s.ctx.pipeline
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("revive")]))
    _, clock, queue, _ = env
    queue.run_until_idle()
    live = [x for x in rt.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))]
    seg = live[0]
    obs = rt.observations.get("demo", "u_alice", seg.observation_id)
    rt.segments.commit(CommitBatch(obs, [], [seg], []))              # 作废
    assert not rt.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    changes = rt.segments.commit(CommitBatch(obs, [seg], [], []))     # 同一个身份又提交：复活
    back = rt.segments.between("demo", "u_alice", START - timedelta(days=1), START + timedelta(days=1))
    assert [x.segment_id for x in back] == [seg.segment_id] and [c.op for c in changes] == ["add"]


def _segs(s, user="u_alice"):
    rt = s.ctx.pipeline
    return rt.segments.between("demo", user, START - timedelta(days=2), START + timedelta(days=2))


def _understood(gen) -> int:
    return sum(1 for n, _ in gen.payloads if n == "observation.understand")


def _speakers(seg) -> list[str]:
    import re
    return re.findall(r"\{\{(\w+)\}\}：", seg.text)


def test_split_rewrites_only_the_affected_segment(env):
    """分离：张三的第一句其实是李四说的 → 只有这条录音的那一段重写（重新理解一次），别的录音的段原样保留；
    叙事随之更新；读取时第一句的说话人是李四。"""
    s, clock, queue, gen = env
    r1 = s.items.write_batch(REC, ItemsBatchRequest(items=[recording("split-1")]))["results"][0]["item_id"]
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("split-2", START + timedelta(hours=3))]))
    queue.run_until_idle()
    before, n0 = {x.segment_id for x in _segs(s)}, _understood(gen)
    assert len(before) == 2
    out = s.persons.assign(AS, AssignRequest(item_id=r1, locators=[{"time_ms": [0, 4500]}], scope="segment",
                                             new_person={"name": "李四2"}))
    lisi = out["person"]["person_id"]
    assert out["rewrite_item_ids"] == [r1] and out["updated_count"] == 1
    queue.run_until_idle()
    after = {x.segment_id: x for x in _segs(s)}
    assert len(after) == 2 and len(set(after) - before) == 1, "只有一段被替代"
    assert _understood(gen) - n0 == 1, "只重新理解了一段"
    new = after[(set(after) - before).pop()]
    assert _speakers(new)[0] == lisi and "p_3" not in new.text
    day = s.ctx.pipeline.memories.of_units("demo", "u_alice", "life_timeline", ["day:2026-11-10"])[0]
    assert new.segment_id in {sid for sid, _ in day.sources}, "叙事用上了新段"
    attrs = s.items.get(REC, r1, Access())["item"]["attributions"]
    assert attrs[0]["name"] == "李四2" and attrs[0]["source"] == "user"


def test_merge_without_co_occurrence_rewrites_nothing(env):
    """合并两个从没在同一段出现过的人：不重新理解任何段；读取时旧代号显示成保留的人。"""
    s, clock, queue, gen = env
    wid = s.persons.create(AS, PersonCreateRequest(name="王工"))["person"]["person_id"]
    parts = [{"id": "s1", "person_id": wid}, {"id": "s2", "role": "user"}]
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("m-1", participants=parts,
                                                                segs=[(0, 4500, "s1", "上线前再测一遍。"),
                                                                      (5000, 9000, "s2", "好。")])]))
    queue.run_until_idle()
    wang = next(p for p in s.ctx.people.repo.list("demo", "u_alice") if p.name == "王工")
    n0 = _understood(gen)
    kept = s.persons.merge(AS, wang.person_id, MergeRequest(into_person_id="p_3"))
    queue.run_until_idle()
    assert _understood(gen) == n0 and kept["person_id"] == "p_3" and "王工" in kept["aliases"]
    from mem_server.api.memory.context import ContextQueryRequest
    pkg = s.context.query(REC, ContextQueryRequest.model_validate({"time_range": {
        "from": "2026-11-09T00:00:00+08:00", "to": "2026-11-12T00:00:00+08:00"}}))
    seg_ids = {x.segment_id for x in _segs(s)}
    assert seg_ids and all(wang.person_id in x.text for x in _segs(s))   # 段没重写，存的还是旧代号
    rendered = " ".join(m["content"] for sec in pkg["sections"] for m in sec["memories"])
    assert "王工" not in rendered or "张三" in rendered
    assert s.persons.resolve(AS, ResolveRequest(person_ids=[wang.person_id]))["persons"][wang.person_id]["name"] == "张三"


def test_merge_with_co_occurrence_rewrites_that_segment(env):
    """ASR 把张三一个人切成了 s1、s3 两个说话人（同一段里）：合并 s3 的人进张三 → 这一段重写，段里只剩张三一个代号。"""
    s, clock, queue, gen = env
    parts = [{"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}, {"id": "s3", "person_id": stranger(s)}]
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("co-1", participants=parts)]))
    queue.run_until_idle()
    [seg] = _segs(s)
    unknown = [c for c in seg.persons if c not in ("p_3", "me")][0]
    n0 = _understood(gen)
    s.persons.merge(AS, unknown, MergeRequest(into_person_id="p_3"))
    queue.run_until_idle()
    [new] = _segs(s)
    assert new.segment_id != seg.segment_id and _understood(gen) - n0 == 1
    assert unknown not in new.text and set(_speakers(new)) == {"p_3", "me"}


def test_merge_into_me_rewrites_all_of_their_segments(env):
    """“那个人其实就是我”：他出现过的段全部重写，段里写成 {{me}}。"""
    s, clock, queue, gen = env
    parts = [{"id": "s1", "person_id": stranger(s)}]
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("me-1", participants=parts,
                                                                segs=[(0, 4500, "s1", "我自己在念叨。")])]))
    queue.run_until_idle()
    [seg] = _segs(s)
    other = [c for c in seg.persons if c != "me"][0]
    s.persons.merge(AS, other, MergeRequest(into_person_id="me"))
    queue.run_until_idle()
    [new] = _segs(s)
    assert new.segment_id != seg.segment_id and _speakers(new) == ["me"] and other not in new.text


def test_many_corrections_regenerate_once_and_undo_revives(env):
    """连续订正 10 次只重新生成一次（按原文防抖）；改回原样：段复活成原来那一段。"""
    s, clock, queue, gen = env
    r1 = s.items.write_batch(REC, ItemsBatchRequest(items=[recording("many")]))["results"][0]["item_id"]
    queue.run_until_idle()
    [orig] = _segs(s)
    n0 = _understood(gen)
    lisi = s.persons.create(AS, PersonCreateRequest(name="李四3"))["person"]["person_id"]
    for i in range(10):
        target = lisi if i % 2 == 0 else "p_3"
        s.persons.assign(AS, AssignRequest(item_id=r1, locators=[{"time_ms": [0, 4500]}], scope="segment",
                                           person_id=target))
    s.persons.assign(AS, AssignRequest(item_id=r1, locators=[{"time_ms": [0, 4500]}], scope="segment", person_id=lisi))
    queue.run_until_idle()
    t1 = sum(1 for t, _ in queue.sent if t.name == "item.process" and "correction" in t.dedup)
    assert t1 == 1, f"同一原文的 11 次订正只投了 {t1} 张 T1"
    assert _understood(gen) - n0 == 1
    # 改回张三：段的身份回到原来那一段 → 复活（不丢段）
    s.persons.assign(AS, AssignRequest(item_id=r1, locators=[{"time_ms": [0, 4500]}], scope="segment", person_id="p_3"))
    queue.run_until_idle()
    [back] = _segs(s)
    assert back.segment_id == orig.segment_id


def test_correction_never_touches_another_user(env):
    s, clock, queue, gen = env
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("iso-a")]))
    s.items.write_batch(REC_BOB, ItemsBatchRequest(items=[recording("iso-b", participants=[
        {"id": "s1", "name": "鲍勃的同事"}, {"id": "s2", "role": "user"}, {"id": "s3", "name": "说话人3"}])]))
    queue.run_until_idle()
    bob_before = {x.segment_id for x in _segs(s, "u_bob")}
    a_item = next(i for i in s.ctx.items.of_user("demo", "u_alice") if i.external_id == "iso-a")
    s.persons.assign(AS, AssignRequest(item_id=a_item.item_id, cluster="s1", new_person={"name": "新人"}))
    queue.run_until_idle()
    assert {x.segment_id for x in _segs(s, "u_bob")} == bob_before
    bob_people = {p.name for p in s.ctx.people.repo.list("demo", "u_bob")}
    assert "新人" not in bob_people


def test_unknown_speaker_renamed_everywhere_without_rewrite(env):
    """业务方给了一个还没有名字的人的代号：段里写他的代号；用户说“这是李四” → 改名后段、叙事读出来都是李四，不重写。"""
    s, clock, queue, gen = env
    parts = [{"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}, {"id": "s3", "person_id": stranger(s)}]
    r1 = s.items.write_batch(REC, ItemsBatchRequest(items=[recording("rename", participants=parts)]))[
        "results"][0]["item_id"]
    queue.run_until_idle()
    [seg] = _segs(s)
    unknown = s.items.get(REC, r1, Access())["item"]["attributions"][2]["person_id"]
    assert f"{{{{{unknown}}}}}" in seg.text and unknown in seg.persons
    n0 = _understood(gen)
    s.persons.patch(AS, unknown, PersonPatchRequest(name="李四"))
    queue.run_until_idle()
    assert _understood(gen) == n0, "改名不重写"
    from mem_server.api.memory.context import ContextQueryRequest
    pkg = s.context.query(REC, ContextQueryRequest.model_validate({"time_range": {
        "from": "2026-11-09T00:00:00+08:00", "to": "2026-11-12T00:00:00+08:00"}, "include_segments": True}))
    seg_out = pkg["segments"][0] if pkg.get("segments") else None
    assert seg_out and "李四：对比数据我来准备" in seg_out["text"]


# ---------------- 第 3 步：身份比对 ----------------

def identify_req(subjects, material=None, modality="voice", create_unknown=True):
    from mem_server.api.graph.identity import IdentifyRequest
    body = {"modality": modality, "subjects": subjects, "create_unknown": create_unknown}
    if material:
        body["material"] = material
    return IdentifyRequest.model_validate(body)


def spk(key, start, end, name=None, role=None, blob="blob_101"):
    hint = {k: v for k, v in (("name", name), ("role", role)) if v}
    return {"key": key, "samples": [{"ref": {"blob_id": blob}, "range_ms": [start, end]}], **({"hint": hint} if hint else {})}


class FixedIdentifier:
    """按给定的判断返回，并记下交给它的输入（候选人、片段）。"""

    def __init__(self, decide):
        self.decide, self.calls = decide, []

    def identify(self, subjects, material, candidates, trace="-"):
        from mem_server.domain.graph.identify import Verdict
        self.calls.append((subjects, material, candidates))
        return [Verdict(s.key, *self.decide(s, candidates)) for s in subjects]


def test_identify_three_tiers_and_samples(svc):
    """高 → matched（名字 + 观察样本）；中 → candidate（不给名字、不留样本）；低 → created（新建未知人物 + 观察样本）；
    认出的是用户本人时结果里 person_type 为 user。"""
    def decide(s, cands):
        return {"spk1": ("p_3", 0.93), "spk2": ("p_1", 0.99), "spk3": ("p_4", 0.6),
                "spk4": (None, 0.2)}.get(s.key, (None, 0.0))
    svc.ctx.recognition.identifier = FixedIdentifier(decide)
    out = svc.identity.identify(REC, identify_req([spk("spk1", 0, 4500), spk("spk2", 5000, 9500, role="user"),
                                                   spk("spk3", 10000, 14500), spk("spk4", 15000, 19000)]))
    r = {x["key"]: x for x in out["results"]}
    assert r["spk1"]["status"] == "matched" and r["spk1"]["name"] == "张三" and r["spk1"]["samples_added"]
    assert r["spk3"]["status"] == "candidate" and "name" not in r["spk3"] and "samples_added" not in r["spk3"]
    assert r["spk4"]["status"] == "created" and r["spk4"]["samples_added"]
    # 调用方靠 person_type 知道哪个 key 是用户本人（写转写时 role: user）
    assert r["spk2"]["status"] == "matched" and r["spk2"]["person_type"] == "user"
    assert [r[k]["person_type"] for k in ("spk1", "spk3", "spk4")] == ["human"] * 3
    repo = svc.ctx.people.repo
    new = repo.get_many("demo", "u_alice", [r["spk4"]["person_id"]])[r["spk4"]["person_id"]]
    assert new.source == "inferred" and new.name is None
    obs = [s for s in repo.samples_of("demo", "u_alice", ["p_3"]) if s.kind == "observed"]
    assert len(obs) == 1 and obs[0].ref and obs[0].origin.startswith("identify:") and not obs[0].usable
    assert not [s for s in repo.samples_of("demo", "u_alice", ["p_4"]) if s.kind == "observed"]
    # 重复执行同一张比对单：已完成，什么都不变（不会多建人、多存样本）
    again = svc.ctx.recognition.run("demo", "u_alice", out["identification_id"])
    assert again.results == out["results"]
    assert len([s for s in repo.samples_of("demo", "u_alice", ["p_3"]) if s.kind == "observed"]) == 1


def test_identify_unknown_is_a_candidate_next_time(svc):
    """不知道名字的人也有样本：第二次比对时，第一次新建的未知人物带着他的观察样本进候选，模型才能认回他。"""
    first = FixedIdentifier(lambda s, c: (None, 0.1))
    svc.ctx.recognition.identifier = first
    out = svc.identity.identify(REC, identify_req([spk("spkX", 0, 4500)]))
    stranger = out["results"][0]["person_id"]
    second = FixedIdentifier(lambda s, c: (stranger, 0.9))
    svc.ctx.recognition.identifier = second
    out2 = svc.identity.identify(REC, identify_req([spk("spkY", 5000, 9500)]))
    _, _, cands = second.calls[0]
    seen = {c.card.code: c for c in cands}
    assert stranger in seen and seen[stranger].clips, "第一次新建的未知人物带着样本进了候选"
    assert out2["results"][0]["status"] == "matched" and out2["results"][0]["person_id"] == stranger
    assert "name" not in out2["results"][0]  # 认回来了，但他还没有名字


def test_identify_media_budget_and_candidate_order(svc):
    """媒体总数不超过 16 段：对象优先，候选人每人一段；本人排第一，有锚点的在前。"""
    from mem_server.domain.graph.identify import MEDIA_BUDGET
    fx = FixedIdentifier(lambda s, c: (None, 0.0))
    svc.ctx.recognition.identifier = fx
    subjects = [{"key": f"s{i}", "samples": [{"ref": {"blob_id": "blob_101"}, "range_ms": [i * 1000, i * 1000 + 900]}] * 3}
                for i in range(8)]
    svc.identity.identify(REC, identify_req(subjects))
    subs, material, cands = fx.calls[0]
    n = sum(len(s.clips) for s in subs) + sum(len(c.clips) for c in cands) + (1 if material and material.media else 0)
    assert n <= MEDIA_BUDGET and all(len(s.clips) <= 2 for s in subs)
    assert cands[0].card.is_user
    anchored = [c.anchored for c in cands[1:]]
    assert anchored == sorted(anchored, reverse=True)


def test_identify_isolation(svc):
    """别的用户的文件 403；别的用户的比对单 404；候选人只有自己的人物。"""
    from mem_server.domain.models import BlobRecord
    svc.ctx.blobs.save(BlobRecord("blob_bob", "demo", "u_bob", "recorder", "0" * 64, 10, "audio/mp4", "ready", None, ""))
    with pytest.raises(DomainError) as e:
        svc.identity.identify(REC, identify_req([spk("k", 0, 4000, blob="blob_bob")]))
    assert code(e) == 403
    fx = FixedIdentifier(lambda s, c: (None, 0.0))
    svc.ctx.recognition.identifier = fx
    out = svc.identity.identify(REC, identify_req([spk("k", 0, 4000)]))
    with pytest.raises(DomainError) as e:
        svc.identity.identification(REC_BOB, out["identification_id"])
    assert code(e) == 404
    bob_ids = {p.person_id for p in svc.ctx.people.repo.list("demo", "u_bob")}
    assert not ({c.card.code for c in fx.calls[0][2]} & bob_ids)


def test_observed_sample_limits(svc):
    """观察样本每种最多 20 个、同一条原文最多 3 段；锚点不动。"""
    from mem_server.domain.graph.persons import OBSERVED_LIMIT, SampleRecord
    repo = svc.ctx.people.repo
    smp = [SampleRecord(f"smp_o{i}", "p_3", "voice", 0.5 + (i % 5) / 10, f"2026-11-10T00:00:{i:02d}+08:00",
                        {"key": f"k{i}"}, {"item_id": f"itm_{i % 10}", "locator": {}}, "demo", "u_alice", "observed")
           for i in range(40)]
    repo.add_samples(smp)
    svc.ctx.recognition.enforce_limits("demo", "u_alice", "p_3")
    left = [s for s in repo.samples_of("demo", "u_alice", ["p_3"]) if s.kind == "observed"]
    per_item: dict[str, int] = {}
    for s in left:
        per_item[s.from_["item_id"]] = per_item.get(s.from_["item_id"], 0) + 1
    assert len(left) == OBSERVED_LIMIT and max(per_item.values()) <= 3
    assert all(s.kind == "anchor" for s in repo.samples_of("demo", "u_alice", ["p_3"]) if s.sample_id == "smp_1")


def test_describe_never_overwrites_user_fields(svc):
    """外貌、声音特点：模型从样本写；用户写过的不覆盖；没有对应模态的不写。"""
    rec = svc.ctx.recognition
    p = svc.persons
    pid = p.create(AS, PersonCreateRequest(name="小赵", appearance="用户写的外貌"))["person"]["person_id"]
    from mem_server.domain.graph.persons import SampleRecord
    svc.ctx.people.repo.add_samples([SampleRecord("smp_v", pid, "voice", 0.9, "2026-11-10T00:00:00+08:00",
                                                  {"key": "k"}, None, "demo", "u_alice", "observed")])
    rec.describe("demo", "u_alice", pid)
    got = svc.ctx.people.repo.get_many("demo", "u_alice", [pid])[pid]
    assert got.appearance == "用户写的外貌" and got.voice_traits == "mock：语速偏快"
    assert got.voice_traits_source == "inferred"


def test_model_identifier_verification_tiers():
    """复核规则：判给的人领先够 → 保持原判断；领先不够或被反超 → 不给代号（宁可新建，也不把代号给错的人）。
    中档的判断也要复核：中档同样会把代号给出去。"""
    from mem_server.domain.graph.directory import PersonCard
    from mem_server.domain.graph.identifiers import ModelIdentifier
    from mem_server.domain.graph.identify import Candidate, Media, Subject

    clip = (Media("audio", "http://x/a.wav"),)
    pool = [Candidate(PersonCard("p_zs", "张三"), clip, True), Candidate(PersonCard("p_ls", "李四"), clip, True)]

    class Scripted:
        def __init__(self, first, scores):
            self.first, self.scores, self.verified = first, scores, 0

        def run(self, spec, payload, trace="-"):
            if spec.name == "person.identify":
                return {"results": [{"key": "spk1", "person": self.first[0], "confidence": self.first[1], "reason": "r"}]}
            self.verified += 1
            claimed = next(c["code"] for c in payload["candidates"] if c["claimed"])
            other = next(c["code"] for c in payload["candidates"] if not c["claimed"])
            return {"scores": {claimed: self.scores[0], other: self.scores[1]}, "reason": "r"}

    def run(first, scores):
        g = Scripted(first, scores)
        v = ModelIdentifier(g).identify([Subject("spk1", "voice", clip)], None, pool)[0]
        return v, g.verified

    assert run(("P1", 0.95), (0.9, 0.3))[0].person_id == "p_zs" and run(("P1", 0.95), (0.9, 0.3))[0].confidence == 0.95
    v, _ = run(("P1", 0.95), (0.7, 0.6))           # 分不开：不给代号（中档的代号也会被写进转写）
    assert v.person_id is None
    v, _ = run(("P1", 0.7), (0.9, 0.3))            # 中档且复核明显领先：保持中档
    assert (v.person_id, v.confidence) == ("p_zs", 0.7)
    v, _ = run(("P1", 0.95), (0.5, 0.8))
    assert v.person_id is None and v.confidence < 0.5
    v, n = run(("P1", 0.7), (0.4, 0.8))       # 中档也复核：别人更像 → 不给代号
    assert n == 1 and v.person_id is None
    v, n = run(("new", 0.3), (0.0, 0.0))      # 认不出的不复核
    assert n == 0 and v.person_id is None


def test_identify_unclippable_file_fails_the_ticket(svc):
    """文件截不出片段（不是音视频、区间超长）：比对单 failed 并说明原因，任务本身不报错（不会被队列无限重投）。"""
    class Broken:
        def clip(self, source, media, range_ms, region):
            raise RuntimeError("ffmpeg 截取失败")
    svc.ctx.recognition.clipper = Broken()
    out = svc.identity.identify(REC, identify_req([spk("spk1", 0, 4500)]))
    got = svc.identity.identification(REC, out["identification_id"])
    assert got["status"] == "failed" and "片段截取失败" in got["error"] and "results" not in got
    assert svc.ctx.recognition.run("demo", "u_alice", out["identification_id"]).status == "failed"  # 重投：原样返回


def test_pipeline_registers_person_tasks():
    """接了生产链路时，人物的耗时任务都有处理器、都在 heavy 池（没注册的任务会被当成未知任务丢掉）。"""
    from mem_server.domain.models import Pool
    svc = build_services(ROOT / "mock_data", "http://test", pipeline=True)
    handlers = svc.ctx.pipeline.dispatcher.handlers
    for name in ("person.identify", "person.describe", "person.profile"):
        assert name in handlers and handlers[name].pool is Pool.HEAVY, name


def test_concurrent_opposite_merges_pick_one_direction(svc):
    """A→B 和 B→A 同时合并：认领重定向的只有一个，另一个 409；不会出现 A→B 又 B→A 的环，
    也不会把样本、归属搬了一半。两人的内容最后都归到同一个人。"""
    repo = svc.ctx.people.repo
    gate = threading.Barrier(2)
    real = repo.redirect

    def slow(d, u, s, t):           # 两个请求都走到认领这一步再一起放行（把并发窗口撑开）
        gate.wait(timeout=5)
        return real(d, u, s, t)
    repo.redirect = slow
    out, errs = [], []

    def go(a, b):
        try:
            out.append(svc.persons.merge(AS, a, MergeRequest(into_person_id=b))["person_id"])
        except DomainError as e:
            errs.append(e.http_status)
    ts = [threading.Thread(target=go, args=x) for x in (("p_3", "p_4"), ("p_4", "p_3"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(out) == 1 and errs == [409], f"{out} {errs}"
    kept, gone = (("p_3", "p_4") if out[0] == "p_3" else ("p_4", "p_3"))
    raw = repo.get_many("demo", "u_alice", ["p_3", "p_4"])
    assert raw[gone].merged_into == kept and raw[kept].merged_into is None
    assert svc.ctx.people.lookup("demo", "u_alice", ["p_3", "p_4"]) [gone].person_id == kept
    assert not repo.samples_of("demo", "u_alice", [gone]), "样本都搬到保留的人身上了"


def test_identification_weighs_persona_and_context_not_only_voice():
    """认人综合三类证据：复核时模型看得到待识别的人说了什么、素材上下文、每个候选人的人设（身份、画像）；
    候选人没有样本、只靠人设和上下文认出的最多中档；复核的新输出（voice / fit / overall）按 overall 判。"""
    from mem_server.domain.graph.directory import PersonCard
    from mem_server.domain.graph.identifiers import ModelIdentifier
    from mem_server.domain.graph.identify import Candidate, Material, Media, Subject
    from mem_server.domain.graph.identify_prompts import IDENTIFY, VERIFY

    clip = (Media("audio", "http://x/a.wav"),)
    boss = PersonCard("p_zs", "张三", relation_to_user="上级", profile={"core": "带着十来个人的组做检索方案"})
    pool = [Candidate(boss, clip, True), Candidate(PersonCard("p_ls", "李四", relation_to_user="同事"), clip, True)]
    material = Material(None, "[00:01] spk1：李四你压测完把结果同步一下\n[00:05] spk2：好的", "")
    seen = {}

    class Spy:
        def run(self, spec, payload, trace="-"):
            seen[spec.name] = payload
            if spec.name == "person.identify":
                out = {"results": [{"key": "spk1", "person": "P1", "confidence": 0.95, "reason": "r"}]}
            else:
                claimed = next(c["code"] for c in payload["candidates"] if c["claimed"])
                out = {"scores": {c["code"]: ({"voice": 0.9, "fit": 0.9, "overall": 0.9} if c["code"] == claimed
                                              else {"voice": 0.3, "fit": 0.2, "overall": 0.2})
                                  for c in payload["candidates"]}}
            return spec.parse(out, payload)   # 和真实生成器一样经过解析

    v = ModelIdentifier(Spy()).identify([Subject("spk1", "voice", clip)], material, pool)[0]
    assert v.person_id == "p_zs" and v.confidence == 0.95
    ver = seen["person.verify"]
    assert ver["subject"]["said"] == ["[00:01] spk1：李四你压测完把结果同步一下"] and "spk2" in ver["context"]
    personas = {c["persona"] for c in ver["candidates"]}
    assert any("上级" in x and "检索方案" in x for x in personas), personas
    rendered = "".join(x.get("text", "") for x in VERIFY.render(ver))
    assert "他在素材里说的话" in rendered and "上级" in rendered
    first = "".join(x.get("text", "") for x in IDENTIFY.render(seen["person.identify"]))
    assert "人物内核" in first and "他在素材里说的话" in first
    # 只靠人设和上下文（候选人没有样本）：最多 0.75，进不了高档
    out = IDENTIFY.parse({"results": [{"key": "spk1", "person": "P1", "confidence": 0.95, "reason": "r"}]},
                         {"subjects": [{"key": "spk1"}], "candidates": [{"code": "P1", "clips": []}]})
    assert out["results"][0]["confidence"] == 0.75
    # 几个对象判给同一个人（说话人分离把一个人拆开了）：最像的照常，其余的自己也达到高档才认，只是有点像的当作认不出
    cands = {"candidates": [{"code": "P1", "clips": [{"media": "audio"}]}]}
    both = IDENTIFY.parse({"results": [{"key": "spk1", "person": "P1", "confidence": 0.95},
                                        {"key": "spk2", "person": "P1", "confidence": 0.6},
                                        {"key": "spk3", "person": "P1", "confidence": 0.9}]},
                          {"subjects": [{"key": "spk1"}, {"key": "spk2"}, {"key": "spk3"}], **cands})["results"]
    assert [(r["person"], r["confidence"]) for r in both] == [("P1", 0.95), ("new", 0.4), ("P1", 0.9)]
    alone = IDENTIFY.parse({"results": [{"key": "spk1", "person": "P1", "confidence": 0.6}]},
                           {"subjects": [{"key": "spk1"}], **cands})["results"]
    assert alone[0]["person"] == "P1", "只有一个对象判给他：中档照常给代号"


def test_hundred_people_candidates_follow_clues(svc):
    """认识 100 个人时只比 15 个：名字对得上的（名字线索、转写里叫到的）和同一段素材里出现过的排在前面，
    没线索、最近没出现的排不进来。别的用户的人永远不在候选里。"""
    from mem_server.domain.graph.identify import MAX_CANDIDATES
    for i in range(100):
        svc.persons.create(AS, PersonCreateRequest(name=f"路人{i:03d}"))
    far = svc.persons.create(AS, PersonCreateRequest(name="周末同学"))["person"]["person_id"]
    hinted = svc.persons.create(AS, PersonCreateRequest(name="钱七"))["person"]["person_id"]
    svc.persons.create(REC_BOB, PersonCreateRequest(name="周末同学"))
    fx = FixedIdentifier(lambda s, c: (None, 0.0))
    svc.ctx.recognition.identifier = fx
    material = {"transcript": {"segments": [{"time_ms": [0, 4000], "sender": {"id": "spk1"}, "text": "周末同学，你那边怎么样"}]}}
    svc.identity.identify(REC, identify_req([spk("spk1", 0, 4500, name="钱七"), spk("spk2", 5000, 9500)], material))
    _, _, cands = fx.calls[0]
    codes = [c.card.code for c in cands]
    assert len(cands) == MAX_CANDIDATES and cands[0].card.is_user
    assert hinted in codes and far in codes, "名字线索、转写里叫到的人排进了前 15"
    assert codes.index(hinted) < 3 and codes.index(far) < 3
    bob_ids = {p.person_id for p in svc.ctx.people.repo.list("demo", "u_bob")}
    assert not set(codes) & bob_ids
    # 同一段素材：blob_101 已经被 itm_101 引用，那条原文里出现过的人有线索
    item_people = {a.person_id for a in svc.ctx.people.repo.attributions_of_items(
        "demo", "u_alice", [i.item_id for i in svc.ctx.items.referencing_blob("demo", "u_alice", "blob_101")])}
    assert item_people and (item_people - {svc.ctx.people.ensure_me("demo", "u_alice").person_id}) <= set(codes)


def test_verification_runs_in_parallel():
    """几个对象的复核同时做：总耗时约等于最慢的一次，不是相加。"""
    import time as _t
    from mem_server.domain.graph.directory import PersonCard
    from mem_server.domain.graph.identifiers import ModelIdentifier
    from mem_server.domain.graph.identify import Candidate, Media, Subject

    clip = (Media("audio", "http://x/a.wav"),)
    pool = [Candidate(PersonCard(f"p_{i}", f"人{i}"), clip, True) for i in range(4)]

    class Slow:
        def run(self, spec, payload, trace="-"):
            if spec.name == "person.identify":
                out = {"results": [{"key": f"s{i}", "person": f"P{i + 1}", "confidence": 0.95, "reason": "r"}
                                   for i in range(4)]}
            else:
                _t.sleep(0.4)
                out = {"scores": {c["code"]: (0.9 if c["claimed"] else 0.1) for c in payload["candidates"]}}
            return spec.parse(out, payload)

    t0 = _t.time()
    out = ModelIdentifier(Slow()).identify([Subject(f"s{i}", "voice", clip) for i in range(4)], None, pool)
    assert [v.person_id for v in out] == [f"p_{i}" for i in range(4)]
    assert _t.time() - t0 < 1.0, "4 次复核每次 0.4 秒，并行应在 1 秒内"


def test_recently_seen_stranger_beats_stale_anchored_people(svc):
    """昨天比对新建的陌生人（只有观察样本）排在注册了样本却很久没出现的人前面，并且分得到样本名额，
    否则隔天他再出现时没有样本可比，会被重复新建。"""
    for i in range(20):
        svc.persons.create(AS, PersonCreateRequest(name=f"老同事{i:02d}", samples=[
            {"modality": "voice", "ref": {"blob_id": "blob_voice_me"}}]))
    first = FixedIdentifier(lambda s, c: (None, 0.1))
    svc.ctx.recognition.identifier = first
    stranger = svc.identity.identify(REC, identify_req([spk("x", 0, 4500)]))["results"][0]["person_id"]
    second = FixedIdentifier(lambda s, c: (None, 0.1))
    svc.ctx.recognition.identifier = second
    svc.identity.identify(REC, identify_req([spk("y", 5000, 9500)]))
    _, _, cands = second.calls[0]
    seen = {c.card.code: c for c in cands}
    assert stranger in seen and seen[stranger].clips, "昨天的陌生人进了前 15，而且带着样本"


def scene_req(subjects, thread="rec-1", mode="incremental"):
    from mem_server.api.graph.identity import IdentifyRequest
    return IdentifyRequest.model_validate({"modality": "voice", "subjects": subjects, "thread_id": thread, "mode": mode})


def test_scene_reuses_known_keys_and_only_identifies_new_ones(svc):
    """同一个场景（thread_id）的多个文件：第一个文件认出 spk1=张三、spk2=新人；第二个文件的 spk1、spk2 直接沿用
    （不截片段、不调模型），只比新来的 spk3；已经认出的人照样在候选里（新的 key 可能就是他，decisions/0014）。
    别的场景、mode=full 照常全量比对。"""
    fx = FixedIdentifier(lambda s, c: ("p_3", 0.93) if s.key == "spk1" else (None, 0.1))
    svc.ctx.recognition.identifier = fx
    first = svc.identity.identify(REC, scene_req([spk("spk1", 0, 4500), spk("spk2", 5000, 9500)]))
    r1 = {r["key"]: r for r in first["results"]}
    assert r1["spk1"]["person_id"] == "p_3" and r1["spk2"]["status"] == "created" and "reused" not in r1["spk1"]
    clips = {"n": 0}
    real = svc.ctx.recognition._clip
    svc.ctx.recognition._clip = lambda *a, **k: (clips.__setitem__("n", clips["n"] + 1), real(*a, **k))[1]
    second = svc.identity.identify(REC, scene_req([spk("spk1", 10000, 14500), spk("spk2", 15000, 19500),
                                                   spk("spk3", 20000, 24500)]))
    r2 = {r["key"]: r for r in second["results"]}
    assert r2["spk1"] == {**r2["spk1"], "status": "matched", "person_id": "p_3", "person_type": "human", "name": "张三",
                          "reused": True}
    assert r2["spk2"]["person_id"] == r1["spk2"]["person_id"] and r2["spk2"]["reused"]
    assert "reused" not in r2["spk3"] and len(fx.calls) == 2
    subs, material, cands = fx.calls[1]
    assert [s.key for s in subs] == ["spk3"] and clips["n"] == 1, "只截、只比新来的 spk3"
    assert "p_3" in {c.card.code for c in cands}, "已经认出的人照样在候选里：新的 key 可能就是他"
    assert "spk1 是张三" in material.caption
    # 只有旧 key：不调模型，马上完成
    third = svc.identity.identify(REC, scene_req([spk("spk1", 30000, 34500)]))
    assert third["status"] == "done" and third["results"][0]["reused"] and len(fx.calls) == 2
    # 别的场景、mode=full：全量
    svc.identity.identify(REC, scene_req([spk("spk1", 0, 4500)], thread="rec-2"))
    svc.identity.identify(REC, scene_req([spk("spk1", 0, 4500)], mode="full"))
    assert len(fx.calls) == 4


def test_scene_retries_undecided_keys_and_follows_merges_and_corrections(svc):
    """没定下来的 key（中档、认不出）下个文件再比，最多 3 次之后沿用；合并过的人跟到保留的人；
    用户订正了这个场景里的说话人，后面的文件用订正后的人。别的用户看不到这个场景。"""
    fx = FixedIdentifier(lambda s, c: ("p_4", 0.6))     # 中档
    svc.ctx.recognition.identifier = fx
    req = lambda t: scene_req([spk("spkA", t, t + 4500)], thread="rec-9")  # noqa: E731
    for i in range(3):
        out = svc.identity.identify(REC, req(i * 5000))
        assert out["results"][0]["status"] == "candidate" and "reused" not in out["results"][0]
    out = svc.identity.identify(REC, req(20000))
    assert out["results"][0]["reused"] and len(fx.calls) == 3, "重试满 3 次后沿用最后一次的结果"
    # 合并：场景里记的是 p_4，并进 p_3 后读到 p_3
    svc.persons.merge(AS, "p_4", MergeRequest(into_person_id="p_3"))
    assert svc.identity.identify(REC, req(25000))["results"][0]["person_id"] == "p_3"
    # 别的用户：同一个 thread_id 是他自己的场景，什么都沿用不了
    from mem_server.domain.models import BlobRecord
    svc.ctx.blobs.save(BlobRecord("blob_b", "demo", "u_bob", "recorder", "0" * 64, 10, "audio/mp4", "ready", None, ""))
    bob = svc.identity.identify(REC_BOB, scene_req([spk("spkA", 0, 4500, blob="blob_b")], thread="rec-9"))
    assert "reused" not in bob["results"][0]


def test_correction_updates_the_scene(svc):
    """订正某条原文里 spk1 的说话人：同一个场景后面的文件比对时直接用订正后的人。"""
    from mem_server.api.capture.items import ItemsBatchRequest
    svc.ctx.recognition.identifier = FixedIdentifier(lambda s, c: ("p_3", 0.93))
    svc.identity.identify(REC, scene_req([spk("spk1", 0, 4500)], thread="meet-7"))
    item = {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": "meet-7-1", "thread_id": "meet-7", "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101"},
                "participants": [{"id": "spk1", "person_id": "p_3"}],
                "transcript": {"segments": [{"time_ms": [0, 4000], "sender": {"id": "spk1"}, "text": "大家好"}]}}}
    iid = svc.items.write_batch(REC, ItemsBatchRequest(items=[item]))["results"][0]["item_id"]
    svc.persons.assign(AS, AssignRequest(item_id=iid, cluster="spk1", person_id="p_4"))
    out = svc.identity.identify(REC, scene_req([spk("spk1", 5000, 9500)], thread="meet-7"))
    assert out["results"][0]["person_id"] == "p_4" and out["results"][0]["reused"]


def test_names_match_by_sound():
    """读音匹配：ASR 常把名字写错（同音字、n/l、平翘舌、前后鼻音），英文名、括号里的本名也算；不同的名字不匹配。"""
    from mem_server.domain.graph.phonetic import Mentions, readings, sounds_like
    assert readings("张三") == {"zhangsan"} and "gelan" in readings("格兰")
    assert {"zengxiaoming", "cengxiaoming"} <= readings("曾小明")          # 多音字
    for heard, names in [("格蓝", ["格兰"]), ("戈兰", ["格兰"]), ("张山", ["张三"]), ("zhangsan", ["张三"]),
                         ("郑成招", ["罗梭(郑成钊)"]), ("Gran", ["格兰", "Gran"]), ("林晓宇", ["林小雨"])]:
        assert sounds_like(heard, names), (heard, names)
    for heard, names in [("李四", ["张三"]), ("张三", ["张珊珊"]), ("王", ["王五"])]:
        assert not sounds_like(heard, names), (heard, names)
    text = Mentions("[00:01] spk1：格蓝你那边进度怎么样")
    assert text.has(["格兰"]) and not text.has(["李四"])


def test_write_time_attribution_and_search_by_sound(svc):
    """写入时只有显示名的说话人：服务不按名字、读音归属，也不建人（decisions/0016），哪怕名字和已有的人一模一样。
    人物列表按拼音、听错的写法也能搜到；spoken_names 可以写、读、合并时并过去。"""
    from mem_server.api.capture.items import ItemsBatchRequest
    gl = svc.persons.create(AS, PersonCreateRequest(name="格兰", spoken_names=["Gran"]))["person"]
    assert gl["spoken_names"] == ["Gran"]
    people = {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")}

    def write(name, ext):
        item = {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
                "external_id": ext, "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {
                    "media_type": "audio", "ref": {"blob_id": "blob_101"}, "participants": [{"id": "s1", "name": name}],
                    "transcript": {"segments": [{"time_ms": [0, 4000], "sender": {"id": "s1"}, "text": "好的"}]}}}
        iid = svc.items.write_batch(REC, ItemsBatchRequest(items=[item]))["results"][0]["item_id"]
        return [a.person_id for a in svc.ctx.people.repo.attributions_of_items("demo", "u_alice", [iid])
                if a.role == "speaker"]
    assert write("格兰", "snd-0") == [] and write("格蓝", "snd-1") == [] and write("说话人1", "snd-2") == []
    assert {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")} == people
    svc.persons.create(AS, PersonCreateRequest(name="戈兰"))
    names = lambda q: {p["name"] for p in svc.persons.list(AS, None, None, q, 50, None)["persons"]}  # noqa: E731
    assert "格兰" in names("gelan") and "格兰" in names("Gran") and "张三" in names("张山")
    other = svc.persons.create(AS, PersonCreateRequest(name="小格", spoken_names=["Gelan G"]))["person"]["person_id"]
    svc.persons.merge(AS, other, MergeRequest(into_person_id=gl["person_id"]))
    assert set(svc.persons.get(AS, gl["person_id"])["person"]["spoken_names"]) == {"Gran", "Gelan G"}


def test_identify_clue_by_sound_in_transcript(svc):
    """转写里把名字写错了（“格蓝”）：按读音也算“素材里叫到了他”，排进前面的候选；人物表里带上读音提示。"""
    for i in range(30):
        svc.persons.create(AS, PersonCreateRequest(name=f"路人{i:02d}"))
    gl = svc.persons.create(AS, PersonCreateRequest(name="格兰"))["person"]["person_id"]
    fx = FixedIdentifier(lambda s, c: (None, 0.0))
    svc.ctx.recognition.identifier = fx
    material = {"transcript": {"segments": [{"time_ms": [0, 4000], "sender": {"id": "spk1"}, "text": "格蓝你说一下"}]}}
    svc.identity.identify(REC, identify_req([spk("spk2", 0, 4500)], material))
    codes = [c.card.code for c in fx.calls[0][2]]
    assert gl in codes[:3]
    card = next(c.card for c in fx.calls[0][2] if c.card.code == gl)
    assert "gelan" in card.spoken and "读音" in card.line()


# ---------------- review（2026-11-15）发现的问题 ----------------

def test_patch_with_bad_profile_dimension_changes_nothing(svc):
    """PATCH 同时给了名字和一个不存在的画像维度：整个请求 400，名字也不能先被改掉（先校验、后写入）。"""
    p = svc.persons
    pid = p.create(AS, PersonCreateRequest(name="原名"))["person"]["person_id"]
    with pytest.raises(DomainError) as e:
        p.patch(AS, pid, PersonPatchRequest(name="新名", profile={"no_such": "x"}))
    assert code(e) == 400
    assert p.get(AS, pid)["person"]["name"] == "原名"


def test_hint_identifier_matches_spoken_names(svc):
    """只看线索的比对（模型不可用时的兜底）：调用方给的名字线索是这个人的 spoken_names（英文名、常被听成的写法）
    时也要对得上——写入时归属、候选人排序都认 spoken_names，兜底策略不能例外。"""
    from mem_server.domain.graph.identifiers import HintIdentifier
    gl = svc.persons.create(AS, PersonCreateRequest(name="格兰", spoken_names=["Gran"]))["person"]["person_id"]
    svc.ctx.recognition.identifier = HintIdentifier()
    out = svc.identity.identify(REC, identify_req([spk("spk1", 0, 4500, name="Gran")]))["results"][0]
    assert (out["status"], out["person_id"]) == ("matched", gl)


# ---------------- 段内认人：按上下文起名、并进已认识的人（decisions/0015） ----------------
# 0016 之后默认的规则包都不配这个策略（服务不自己认人）；策略实现还在，下面几条把它配回去测，保证以后要恢复时是好的。

def _called(name: str, ext: str = "call-1", s3=None):
    """用户点了名，s3 接的话；s3 默认没有身份。"""
    return recording(ext, segs=[(0, 4500, "s2", f"{name}，帮我看下这个。"), (5000, 9500, "s3", "好，发我一下。")],
                     participants=[{"id": "s2", "role": "user"}, {"id": "s3", **({"person_id": s3} if s3 else {})}])


def _with_identities(s, gen):
    from dataclasses import replace
    from mem_server.domain.observation.kinds.common import LlmIdentityResolver
    reg = s.ctx.pipeline.profiles
    reg._profiles["audio"] = replace(reg.get("audio"),
                                     identities=LlmIdentityResolver(gen, "observation.identify.audio"))


def _speaker(s, item_id: str, start_ms: int):
    attrs = s.ctx.people.repo.attributions_of_items("demo", "u_alice", [item_id])
    a = next(a for a in attrs if a.role == "speaker" and a.locator["time_ms"][0] == start_ms)
    return a, s.ctx.people.lookup("demo", "u_alice", [a.person_id])[a.person_id]


def test_unknown_speaker_gets_named_from_context(env):
    """“格兰，帮我看下这个”之后接话的未知说话人：起名格兰，直接当成确定的（叙事里显示名字），来源仍是服务推断。"""
    s, clock, queue, gen = env
    _with_identities(s, gen)
    iid = s.items.write_batch(REC, ItemsBatchRequest(items=[_called("格兰", s3=stranger(s))]))["results"][0]["item_id"]
    queue.run_until_idle()
    _, p = _speaker(s, iid, 5000)
    assert (p.name, p.source, p.confirmed) == ("格兰", "inferred", True)
    idf = [x for n, x in gen.payloads if n == "observation.identify"]
    assert len(idf) == 1 and "身份未知" in idf[0]["present"] and "p_" not in idf[0]["text"]
    und = [x for n, x in gen.payloads if n == "observation.understand"][-1]
    assert "名字/称呼：格兰" in und["persons"], "先认人再理解：理解这一段时人物表里已经有名字"
    # 人都认识的段不调认人的模型
    s.items.write_batch(REC, ItemsBatchRequest(items=[recording("known-1", at=START + timedelta(hours=3), participants=[
        {"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}, {"id": "s3", "person_id": "p_4"}])]))
    queue.run_until_idle()
    assert len([1 for n, _ in gen.payloads if n == "observation.identify"]) == 1


def test_unknown_speaker_merges_into_known_person_by_pronunciation(env):
    """转写把“格兰”写成了“葛兰”：读音对得上用户已认识的格兰，未知说话人并进他。用户起的名字、别名不动；
    归属不标成用户订正（之后带着声音比对结果重写转写仍然以它为准）。"""
    s, clock, queue, gen = env
    _with_identities(s, gen)
    gelan = s.persons.create(AS, PersonCreateRequest(name="格兰", aliases=["老格"]))["person"]["person_id"]
    iid = s.items.write_batch(REC, ItemsBatchRequest(items=[_called("葛兰", s3=stranger(s))]))["results"][0]["item_id"]
    queue.run_until_idle()
    a, p = _speaker(s, iid, 5000)
    assert p.person_id == gelan and a.person_id != gelan and a.source == "imported"
    assert (p.name, p.aliases, p.spoken_names) == ("格兰", ["老格"], [])
    known = [x for n, x in gen.payloads if n == "observation.identify"][0]["known"]
    assert "格兰" in known and "读音 gelan" in known and "也写作 老格" in known
    seg = next(x for x in _segs(s) if a.person_id in x.persons)
    assert s.ctx.people.cards("demo", "u_alice", seg.persons)[a.person_id].name == "格兰"


def test_identity_guards_and_user_names_are_kept(svc):
    """模型的判断照办，只挡物理上不成立的；用户指定的名字不改，听到的新叫法只追加。"""
    from mem_server.domain.observation.identities import guard
    from mem_server.domain.observation.strategies import IdentityVerdict as V
    todo, known, present = ["a", "b", "c"], ["k1", "k2"], ["p_here"]
    out = guard([V("a", "k1", "格兰"), V("a", "k2", "别的"), V("x", "k1", "外人"), V("b", "p_here", None),
                 V("c", "zzz", "说话人3")], todo, known, present)
    assert out == [V("a", "k1", "格兰")], "一人一个结论；不在待判断里的、判给在场的人、泛称都不认"
    assert guard([V("a", "k1", None), V("b", "k1", None)], todo, known, present) == [], "一个身份不给两个说话人"
    assert guard([V("a", None, "格兰"), V("b", None, "葛兰")], todo, known, present) == [], "同一个名字（读音相同）也一样"
    assert len(guard([V("a", None, "格兰"), V("b", None, "王五")], todo, known, present)) == 2
    people = svc.ctx.people
    unknown = stranger(svc, "p_stranger_1")
    # 判成已认识的张三（用户建的），听到的称呼是“老张”：并进去，名字不动，新叫法追加到 spoken_names
    assert people.apply_identities("demo", "u_alice", [V(unknown, "p_3", "老张")], []) == 1
    zhang = people.repo.get_many("demo", "u_alice", ["p_3"])["p_3"]
    assert zhang.name == "张三" and "老张" in zhang.spoken_names and "老张" not in zhang.aliases
    assert people.lookup("demo", "u_alice", [unknown])[unknown].person_id == "p_3"
    # 确认过但没有名字的人（用户只给了描述）：只补名字，不合并、来源不变；有了名字之后不再改
    anon = svc.persons.create(AS, PersonCreateRequest(description="楼下面馆的老板"))["person"]["person_id"]
    assert people.unresolved("demo", "u_alice", [anon, "p_3"]) == [anon]
    assert people.apply_identities("demo", "u_alice", [V(anon, "p_4", "老周")], []) == 1
    got = people.repo.get_many("demo", "u_alice", [anon])[anon]
    assert (got.name, got.source, got.merged_into) == ("老周", "user", None)
    assert people.apply_identities("demo", "u_alice", [V(anon, None, "老李")], []) == 0
    # 已经确认过的人、本人、在场的人：都不动
    assert people.apply_identities("demo", "u_alice", [V("p_3", "p_4", "李四"), V("p_1", None, "别名")], []) == 0
    other = stranger(svc, "p_stranger_2")
    assert people.apply_identities("demo", "u_alice", [V(other, "p_3", None)], ["p_3"]) == 0, "张三已经在这一段里"


def test_speakers_without_identity_are_others_and_nobody_is_created(env):
    """默认（decisions/0016）：没有身份的说话人不建人、不认人；段里统一写成“其他人”，不进段的人物表，叙事照常生成。
    调用方给的代号不存在时同样按“其他人”处理，不让不存在的代号进段。录音和转写两条线都一样。"""
    s, clock, queue, gen = env
    before = {p.person_id for p in s.ctx.people.repo.list("demo", "u_alice")}
    s.items.write_batch(REC, ItemsBatchRequest(items=[_called("格兰", "no-id")]))
    bogus = recording("bogus-id", at=START + timedelta(hours=3), participants=[
        {"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}, {"id": "s3", "person_id": "p_not_mine"}])
    s.items.write_batch(REC, ItemsBatchRequest(items=[bogus]))
    msgs = [("m1", "user", None, "今天去哪吃"), ("m2", "participant", None, "楼下那家面馆吧"),
            ("m3", "participant", {"id": "speaker_2", "name": "格兰"}, "我都行"), ("m4", "user", None, "那走吧")]
    conv = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "transcript.ambient",
            "external_id": "others-1", "occurred_at": (START + timedelta(hours=6)).astimezone(BEIJING).isoformat(),
            "payload": {"messages": [
                {"id": i, "role": r, "at": (START + timedelta(hours=6, seconds=5 * n)).isoformat(),
                 "content": [{"type": "text", "text": t}], **({"sender": sd} if sd else {})}
                for n, (i, r, sd, t) in enumerate(msgs)]}}
    s.items.write_batch(REC, ItemsBatchRequest(items=[conv]))
    queue.run_until_idle()
    assert {p.person_id for p in s.ctx.people.repo.list("demo", "u_alice")} == before
    assert not [1 for n, _ in gen.payloads if n == "observation.identify"]
    segs = sorted(_segs(s), key=lambda x: x.start_at)
    assert len(segs) == 3
    assert segs[0].persons == ["me"] and "其他人：好，发我一下。" in segs[0].text
    assert segs[1].persons == ["p_3", "me"] and "p_not_mine" not in segs[1].text and "其他人：对比数据我来准备。" in segs[1].text
    assert segs[2].persons == ["me"] and "格兰" not in segs[2].text and "speaker_2" not in segs[2].text
    assert segs[2].text.count("其他人：") == 1 and "楼下那家面馆吧我都行" in segs[2].text, "连续的其他人合成一条"
    und = [x for n, x in gen.payloads if n == "observation.understand"]
    assert all("身份未知" not in x["persons"] for x in und), "人物表里没有不认识的人"
    day = s.ctx.pipeline.memories.of_units("demo", "u_alice", "life_timeline", ["day:2026-11-10"])
    assert day and {sid for sid, _ in day[0].sources} >= {x.segment_id for x in segs}
