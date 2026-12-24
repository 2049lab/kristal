"""应用层：直接调服务（不经过 HTTP），按 mock_data 的故事覆盖主要规则。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from kristal.api.access.authorization import ApproveRequest, PermissionPutRequest, TicketGrant, TicketReadRequest
from kristal.api.common import Access, Caller
from kristal.api.capture.items import ItemsBatchRequest, ItemsGetRequest, ReprocessRequest
from kristal.api.objects import PermissionTarget
from kristal.api.graph.persons import (AssignRequest, MergeRequest, PersonCreateRequest, PersonPatchRequest,
                                          RelationCreateRequest)
from kristal.application.container import build_services
from kristal.application.graph.support import ensure_me
from kristal.domain.errors import DomainError

ROOT = Path(__file__).resolve().parents[1]


def caller(app, user="u_alice", scopes=None):
    return Caller(app, "demo", user, frozenset(scopes) if scopes else None, "token" if scopes else "aksk")


AS, REC, AS_BOB = caller("assistant"), caller("recorder"), caller("assistant", "u_bob")


@pytest.fixture()
def svc():
    return build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test")


def recording(external_id: str, **extra):
    """调用方自带带身份的转写：s1 是张三（person_id 已比对），s2 是本人，s3 没认出来。"""
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
            "external_id": external_id, "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101"},
                "participants": [{"id": "s1", "person_id": "p_3"}, {"id": "s2", "role": "user"}, {"id": "s3"}],
                "transcript": {"segments": [
                    {"time_ms": [0, 4500], "sender": {"id": "s1"}, "text": "这周先把检索方案定下来。"},
                    {"time_ms": [5000, 9500], "sender": {"id": "s2"}, "text": "我倾向混合检索。"},
                    {"time_ms": [10000, 14500], "sender": {"id": "s3"}, "text": "对比数据我来准备。"}]}},
            **extra}


def test_read_judgement_on_seed(svc):
    meeting = svc.items.get(AS, "itm_101", Access())  # perm_1 放行
    assert meeting["complete"] and {a["person_id"] for a in meeting["item"]["attributions"]} == {"p_1", "p_3", "p_5"}
    call = svc.items.get(AS, "itm_103", Access())  # 密级 once
    assert call["item"] is None and call["withheld"][0]["subtype"] == "transcript.ambient"
    assert svc.items.get(REC, "itm_103", Access())["item"] is None  # once：写入方也要确认
    with pytest.raises(DomainError) as e:
        svc.items.get(REC, "itm_201", Access())  # recorder 没有读对话的资格
    assert e.value.http_status == 404
    chat = svc.items.get(AS, "itm_201", Access())
    m3 = chat["item"]["payload"]["messages"][2]
    assert m3["withheld"] is True and all(a["locator"].get("message_id") != "m3" for a in chat["item"]["attributions"])
    assert svc.items.get(AS, "itm_201", Access(session_id="chat-20261106-review"))["complete"]


def test_isolation_between_users(svc):
    assert svc.items.get(AS_BOB, "itm_301", Access())["item"]["external_id"] == "chat-20261106-guitar"
    with pytest.raises(DomainError):
        svc.items.get(AS_BOB, "itm_201", Access())
    assert {p["person_id"] for p in svc.persons.list(AS_BOB, None, None, None, 50, None)["persons"]} == {"p_101",
                                                                                                         "p_102"}


def test_ticket_once_then_used(svc):
    tk = svc.items.get(AS, "itm_103", Access())["withheld"][0]["ticket"]
    svc.authorization.approve(AS, ApproveRequest(level="once", grants=[TicketGrant(ticket=tk, all=True)]))
    assert svc.authorization.ticket_read(AS, tk, TicketReadRequest())["item"]["item_id"] == "itm_103"
    with pytest.raises(DomainError) as e:
        svc.authorization.ticket_read(AS, tk, TicketReadRequest())
    assert e.value.code == "ticket_expired"
    assert svc.items.get(AS, "itm_103", Access())["item"] is None


def test_third_party_cannot_approve_others(svc):
    from kristal.api.objects import AppIn
    svc.admin.register_app(AppIn(app_id="partner", name="合作方", owner="o", account_domain="demo",
                                 read_scopes=["media/*"]))
    P = caller("partner")
    tk = svc.items.get(P, "itm_101", Access())["withheld"][0]["ticket"]
    res = svc.authorization.approve(P, ApproveRequest(level="app", grants=[TicketGrant(ticket=tk, all=True)]))
    assert res["results"][0]["error"]["error"] == "forbidden"
    svc.authorization.put_permission(REC, PermissionPutRequest(
        owner_app_id="recorder", target=PermissionTarget(scope="media/audio"),
        grantee_app_id="partner", level="app"))
    assert svc.items.get(P, "itm_101", Access())["item"] is not None


def test_write_dedup_overwrite_rejections(svc):
    item = {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
            "external_id": "n1", "occurred_at": "2026-11-10T10:00:00+08:00",
            "payload": {"content": [{"type": "text", "text": "v1"}]}}
    assert svc.items.write_batch(AS, ItemsBatchRequest(items=[item]))["results"][0]["status"] == "accepted"
    assert svc.items.write_batch(AS, ItemsBatchRequest(items=[item]))["results"][0]["status"] == "duplicate"
    item2 = {**item, "payload": {"content": [{"type": "text", "text": "v2"}]}}
    assert svc.items.write_batch(AS, ItemsBatchRequest(items=[item2]))["results"][0]["version"] == 2
    bad = [{**item, "subtype": "health.mood", "external_id": "x"},
           {**item, "subtype": "x.recorder.memo", "kind": "custom", "external_id": "y"}]
    assert [x["error"]["error"] for x in svc.items.write_batch(AS, ItemsBatchRequest(items=bad))["results"]] == [
        "schema_invalid", "forbidden"]


def test_zero_shot_attribution_on_write(svc):
    conv = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
            "external_id": "c-new", "visibility": "app", "occurred_at": "2026-11-10T09:00:00+08:00", "payload": {"messages": [
                {"id": "a", "role": "user", "at": "2026-11-10T09:00:00+08:00", "content": [{"type": "text", "text": "明天和三哥开会"}]},
                {"id": "b", "role": "assistant", "at": "2026-11-10T09:00:05+08:00", "content": []}]}}
    iid = svc.items.write_batch(AS, ItemsBatchRequest(items=[conv]))["results"][0]["item_id"]
    attrs = svc.items.get(AS, iid, Access())["item"]["attributions"]
    assert {(a["role"], a["person_id"]) for a in attrs} >= {("speaker", "p_1"), ("mentioned", "p_3")}


def test_processing_stages_and_delete_before_observation(svc):
    """processing 只有 segmenting（服务不扫描判定密级）；观察层还没接入时 segmenting 为 skipped，原文都还能删。"""
    res = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("rec-a")]))["results"][0]
    rec = svc.items.get(REC, res["item_id"], Access())["item"]
    assert rec["processing"] == {"segmenting": "skipped"}
    note = {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note", "external_id": "n1",
            "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {"content": [{"type": "text", "text": "x"}]}}
    nid = svc.items.write_batch(AS, ItemsBatchRequest(items=[note]))["results"][0]["item_id"]
    got = svc.items.get(AS, nid, Access())["item"]
    assert got["processing"] == {"segmenting": "skipped"}
    assert (got["visibility"], got["visibility_source"]) == ("app", "default")  # 没声明：默认 app，服务不改判
    svc.items.reprocess(AS, nid, ReprocessRequest(stages=["segmenting"]))
    with pytest.raises(ValidationError):
        ReprocessRequest(stages=["memory"])
    svc.items.delete(REC, "itm_101")
    with pytest.raises(DomainError) as e:
        svc.items.get(REC, "itm_101", Access())
    assert e.value.http_status == 404


def test_person_crud_merge_relations(svc):
    created = svc.persons.create(AS, PersonCreateRequest(name="赵六", relation_to_user="朋友"))
    pid = created["person"]["person_id"]
    assert created["person"]["source"] == "user"
    svc.persons.patch(AS, pid, PersonPatchRequest(aliases=["老赵"]))
    rel = svc.persons.create_relation(AS, RelationCreateRequest(from_person_id="me", to_person_id=pid, type="朋友"))
    assert rel["from_person_id"] == "p_1"
    graph = svc.persons.graph(AS, "me", 1, True, 0)
    assert pid in {n["person_id"] for n in graph["nodes"]}
    merged = svc.persons.merge(AS, "p_4", MergeRequest(into_person_id=pid))  # 李四其实是赵六
    assert "李四" in merged["aliases"]
    with pytest.raises(DomainError) as e:
        svc.persons.get(AS, "p_4")
    assert e.value.details["merged_into"] == pid
    with pytest.raises(DomainError):
        svc.persons.delete(AS, "me")
    svc.persons.delete(AS, "p_6")
    mentioned = [a for a in svc.items.get(AS, "itm_202", Access())["item"]["attributions"] if a["person_id"] == "p_6"]
    assert mentioned and all("name" not in a for a in mentioned)  # 删除人物后引用处不再显示名字


def test_assign_updates_history(svc):
    res = svc.persons.assign(AS, AssignRequest(item_id="itm_101", locator={"time_ms": [10000, 14500]},
                                               new_person=PersonCreateRequest(name="王五", relation_to_user="同事")))
    assert res["updated_count"] == 2 and res["item_ids"] == ["itm_101", "itm_102"] and res["sample"]["usable"]
    attrs = svc.items.get(AS, "itm_102", Access())["item"]["attributions"]
    assert any(a.get("name") == "王五" for a in attrs)


def test_me_auto_created_and_speaker_identity_from_caller(svc):
    """音频由调用方自带带身份的转写：给了 person_id 的直接归属，role=user 是本人，其他人不归属、不建人。"""
    me = ensure_me(svc.ctx, "demo", "u_new")
    # 存在共享存储里：再取一次是同一个人（代号由账号域 + 用户确定），不会建第二个
    assert me.person_type == "user" and ensure_me(svc.ctx, "demo", "u_new").person_id == me.person_id
    assert len([p for p in svc.ctx.people.repo.list("demo", "u_new") if p.person_type == "user"]) == 1
    before = {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")}
    res = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("rec-new")]))["results"][0]
    attrs = {tuple(a["locator"]["time_ms"]): a for a in svc.items.get(REC, res["item_id"], Access())["item"]["attributions"]}
    assert attrs[(0, 4500)]["person_id"] == "p_3" and attrs[(0, 4500)]["source"] == "imported"
    assert attrs[(5000, 9500)]["person_id"] == "p_1"
    assert (10000, 14500) not in attrs
    assert {p.person_id for p in svc.ctx.people.repo.list("demo", "u_alice")} == before


def test_changes_include_person_events(svc):
    start = svc.observe.changes(AS, None, 50, None)
    svc.persons.create(AS, PersonCreateRequest(name="钱七"))
    got = svc.observe.changes(REC, None, 50, start["next_cursor"])  # 别的 app 也收到
    assert "person.created" in [c["type"] for c in got["changes"]]


def test_thread_defaults_and_consistency(svc):
    """thread_id 不传时按 kind 取默认值；同一 thread 的 kind/subtype 必须相同；同一 external_id 不能换 thread。"""
    a = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("rec-t1", thread_id="meeting-1")]))["results"][0]
    b = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("rec-t2", thread_id="meeting-1")]))["results"][0]
    assert a["status"] == b["status"] == "accepted"
    assert svc.items.get(REC, a["item_id"], Access())["item"]["thread_id"] == "meeting-1"
    default = svc.items.write_batch(REC, ItemsBatchRequest(items=[recording("rec-t3")]))["results"][0]
    assert svc.items.get(REC, default["item_id"], Access())["item"]["thread_id"] == "rec-t3"
    other = {**recording("rec-t4", thread_id="meeting-1"), "subtype": "file",
             "payload": {"media_type": "file", "ref": {"blob_id": "blob_101"}}}
    moved = recording("rec-t1", thread_id="meeting-2")
    too_long = recording("rec-t5", thread_id="x" * 129)
    res = svc.items.write_batch(REC, ItemsBatchRequest(items=[other, moved, too_long]))["results"]
    assert [r["error"]["error"] for r in res] == ["conflict", "conflict", "schema_invalid"]
    assert res[1]["error"]["details"]["path"] == "$.thread_id"
    from kristal.domain.capture.threads import default_thread_id
    assert default_thread_id("event", "x.assistant.steps", "hr-1", {}) == "auto:x.assistant.steps"
    assert default_thread_id("media", "image", "p1", {"media_type": "image"}) == "p1"


def test_message_at_required(svc):
    conv = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
            "external_id": "c-noat", "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {"messages": [{"id": "a", "role": "user", "content": []}]}}
    r = svc.items.write_batch(AS, ItemsBatchRequest(items=[conv]))["results"][0]
    assert r["status"] == "rejected" and r["error"]["details"]["path"] == "$.payload.messages[0].at"


T_OK = "2026-11-10T22:30:00-08:00"  # 洛杉矶用户的晚上


def _one_of_each_kind():
    """每种 kind 一条合格的写入，发生时间都写成用户当地（洛杉矶）的偏移。"""
    msg = {"id": "a", "role": "user", "at": T_OK, "content": [{"type": "text", "text": "x"}]}
    return {
        "conversation": {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "agent.session",
                         "external_id": "tz-c", "occurred_at": T_OK, "payload": {"messages": [msg]}},
        "document": {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                     "external_id": "tz-d", "occurred_at": T_OK,
                     "payload": {"content": [{"type": "text", "text": "x"}], "published_at": T_OK}},
        "media": recording("tz-m", occurred_at=T_OK),
        "event": {"schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "x.assistant.metric",
                  "external_id": "tz-e", "occurred_at": T_OK, "payload": {"value": 72, "unit": "bpm"}},
        "custom": {"schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "x.assistant.memo",
                   "external_id": "tz-x", "occurred_at": T_OK, "payload": {"text": "x"}},
    }


def _write_one(svc, item, who=AS):
    return svc.items.write_batch(who, ItemsBatchRequest(items=[item]))["results"][0]


@pytest.mark.parametrize("kind", ["conversation", "document", "media", "event", "custom"])
@pytest.mark.parametrize("bad", [None, "", "2026-11-11T06:30:00Z", "2026-11-10T22:30:00", "2026-11-10",
                                 "2026-11-10T22:30:00+0800", "2026-11-10T22:30:00+15:00", "2026-02-30T10:00:00+08:00",
                                 "昨天晚上"])
def test_occurred_at_required_with_local_offset_for_every_kind(svc, kind, bad):
    """occurred_at 所有 kind 必填，必须带用户当地的数字偏移；Z、不带偏移、超范围、写错的整条拒收。"""
    item = _one_of_each_kind()[kind]
    who = REC if kind == "media" else AS
    assert _write_one(svc, item, who)["status"] == "accepted"
    item = {k: v for k, v in item.items() if k != "occurred_at"} if bad is None else \
        {**item, "occurred_at": bad, "external_id": item["external_id"] + "-bad"}
    r = _write_one(svc, item, who)
    assert r["status"] == "rejected" and r["error"]["error"] == "schema_invalid", r
    assert r["error"]["details"]["path"] == "$.occurred_at"
    assert "必填" in r["error"]["msg"] if not bad else "Z" in r["error"]["msg"]


@pytest.mark.parametrize("path, mutate", [
    ("$.payload.messages[1].at", lambda it: it["payload"]["messages"].append(
        {"id": "b", "role": "assistant", "at": "2026-11-11T06:30:05Z", "content": []})),
    ("$.payload.messages[0].tool_calls[0].async_output.at", lambda it: it["payload"]["messages"][0].update(
        tool_calls=[{"id": "t1", "name": "run", "async_output": {"status": "completed", "at": "2026-11-10T22:31:00"}}])),
])
def test_message_times_are_local_times(svc, path, mutate):
    item = _one_of_each_kind()["conversation"]
    mutate(item)
    r = _write_one(svc, item)
    assert r["status"] == "rejected" and r["error"]["details"]["path"] == path, r


def test_document_and_event_end_times_are_local_times(svc):
    each = _one_of_each_kind()
    doc = {**each["document"], "payload": {**each["document"]["payload"], "published_at": "2026-11-11T06:30:00Z"}}
    ev = {**each["event"], "payload": {**each["event"]["payload"], "ended_at": "2026-11-10 23:00"}}
    assert _write_one(svc, doc)["error"]["details"]["path"] == "$.payload.published_at"
    assert _write_one(svc, ev)["error"]["details"]["path"] == "$.payload.ended_at"
    ok = {**each["event"], "payload": {**each["event"]["payload"], "ended_at": "2026-11-10T23:00:00-08:00"}}
    assert _write_one(svc, ok)["status"] == "accepted"


def test_occurred_at_kept_as_written(svc):
    """原文按写入的原样返回发生时间（保留用户当地的偏移）；服务自己写的时间是 UTC。"""
    iid = _write_one(svc, _one_of_each_kind()["document"])["item_id"]
    got = svc.items.get(AS, iid, Access())["item"]
    assert got["occurred_at"] == T_OK and got["payload"]["published_at"] == T_OK
    assert got["created_at"].endswith("+00:00")


def test_delete_filter_time_range_is_instant(svc):
    """删除条件里的 occurred_at 是时刻：按时刻比较，和写入时用的偏移无关；不带时区、倒置的拒收。"""
    from kristal.api.capture.items import DataDeleteRequest
    _write_one(svc, _one_of_each_kind()["document"])  # 洛杉矶 11-10 22:30 = 北京 11-11 14:30
    keep = DataDeleteRequest.model_validate({"filter": {"kinds": ["document"], "occurred_at": {
        "from": "2026-11-11T14:31:00+08:00"}}})
    assert svc.items.deletion_status(AS, svc.items.delete_by_filter(AS, keep)["deletion_id"])["deleted"] == 0
    hit = DataDeleteRequest.model_validate({"filter": {"kinds": ["document"], "occurred_at": {
        "from": "2026-11-11T06:30:00Z", "to": "2026-11-11T06:31:00Z"}}})
    assert svc.items.deletion_status(AS, svc.items.delete_by_filter(AS, hit)["deletion_id"])["deleted"] == 1
    for bad in ({"from": "2026-11-11T00:00:00"}, {"from": "2026-11-12T00:00:00Z", "to": "2026-11-11T00:00:00Z"}):
        with pytest.raises(ValidationError):
            DataDeleteRequest.model_validate({"filter": {"occurred_at": bad}})


def test_delete_attached_item_leaves_tombstone_and_hides_it(svc):
    """已归入素材线的原文也能删（concepts §6.7）：立即对所有读取“不存在”，库里留墓碑（版本 +1、内容清空、pending）
    等 T2 撤回；按条件删除不再跳过它。"""
    from kristal.api.capture.items import DataDeleteRequest
    from kristal.domain.models import Stage, StageStatus
    rec = svc.ctx.items.get("demo", "u_alice", "itm_101")
    rec.processing[Stage.SEGMENTING], rec.observation_id = StageStatus.RUNNING, "obs_1"
    svc.ctx.items.update(rec, rec.version)
    svc.items.delete(REC, "itm_101")
    tomb = svc.ctx.items.get("demo", "u_alice", "itm_101", with_deleted=True)
    assert tomb.deleted and tomb.version == rec.version + 1 and tomb.payload == {}
    assert tomb.processing[Stage.SEGMENTING] is StageStatus.PENDING
    for read in (lambda: svc.items.get(AS, "itm_101", Access()), lambda: svc.items.delete(REC, "itm_101"),
                 lambda: svc.items.lookup(REC, "media", rec.external_id)):
        with pytest.raises(DomainError) as e:
            read()
        assert e.value.http_status == 404
    assert svc.items.get_many(AS, ItemsGetRequest(item_ids=["itm_101"]))["not_found"] == ["itm_101"]
    did = svc.items.delete_by_filter(REC, DataDeleteRequest())["deletion_id"]
    st = svc.items.deletion_status(REC, did)
    assert st["skipped"] == 0 and st["deleted"] == 2   # 墓碑不再出现在列表里，其余两条照常删


def test_delete_falls_back_to_tombstone_when_t1_attaches_concurrently(svc):
    """读到时还没归入素材线、物理删除前 T1 刚把它挂上：条件删除失败，重读后改打墓碑，不会漏掉已经成段的内容。"""
    from kristal.domain.models import Stage, StageStatus
    repo = svc.ctx.items
    orig = repo.delete_unattached

    def t1_first(rec):
        cur = repo.get(rec.account_domain, rec.user_id, rec.item_id)
        cur.processing[Stage.SEGMENTING], cur.observation_id = StageStatus.RUNNING, "obs_1"
        repo.update(cur, cur.version)
        repo.delete_unattached = orig
        return orig(rec)

    repo.delete_unattached = t1_first
    svc.items.delete(REC, "itm_101")
    tomb = repo.get("demo", "u_alice", "itm_101", with_deleted=True)
    assert tomb is not None and tomb.deleted and tomb.observation_id == "obs_1"


def test_identify_runs_in_place_without_pipeline(svc):
    from kristal.api.graph.identity import IdentifyRequest
    req = IdentifyRequest.model_validate({"modality": "voice", "subjects": [
        {"key": "spk1", "samples": [{"ref": {"blob_id": "blob_101"}, "range_ms": [0, 4500]}]}]})
    out = svc.identity.identify(REC, req)   # 异步比对，本进程没接生产链路时就地执行
    assert out["status"] == "done" and out["results"][0]["status"] in ("created", "matched")
    with pytest.raises(DomainError) as e:
        svc.identity.identify(caller("recorder", scopes=["persons:read"]), req)
    assert e.value.http_status == 403
    with pytest.raises(ValidationError):
        IdentifyRequest.model_validate({"modality": "voice", "subjects": [{"key": "k", "samples": [{}]}]})


def test_delete_by_filter_pages_through_items_instead_of_loading_all(svc):
    """按条件删除：按 item_id 分页读这个 app 的原文（不一次读全量），跨页的数据也全部处理到；别的 app 的不碰。"""
    import kristal.application.capture.items as items_mod
    from kristal.api.capture.items import DataDeleteRequest, ItemsBatchRequest
    old, items_mod.DELETE_PAGE = items_mod.DELETE_PAGE, 2
    calls = []
    real = svc.ctx.items.page_of_owner
    svc.ctx.items.page_of_owner = lambda *a, **k: calls.append(a[3]) or real(*a, **k)
    try:
        notes = [{"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                  "external_id": f"pg-del-{i}", "occurred_at": "2026-11-10T10:00:00+08:00", "payload": {"title": "t", "content": [{"type": "text", "text": f"第 {i} 条"}]}} for i in range(5)]
        svc.items.write_batch(REC, ItemsBatchRequest(items=notes))
        before = [i.item_id for i in svc.ctx.items.of_user("demo", "u_alice", "assistant")]
        did = svc.items.delete_by_filter(REC, DataDeleteRequest.model_validate({"filter": {"kinds": ["document"]}}))["deletion_id"]
        assert svc.items.deletion_status(REC, did)["deleted"] == 5 and len(calls) >= 3, calls
        assert [i.item_id for i in svc.ctx.items.of_user("demo", "u_alice", "assistant")] == before
    finally:
        items_mod.DELETE_PAGE = old
        svc.ctx.items.page_of_owner = real


def test_register_external_blob(svc):
    """登记调用方自己的 OSS 对象：触达到才返回 blob_id，不拷贝；同一个 key 去重；服务自己的前缀不许登记；
    删除、注销时不删对方的对象（见 api.md :register）。"""
    from kristal.api.capture.blobs import BlobRegisterRequest as R
    store = svc.ctx.blob_storage
    store.external["wearable/a/rec-1.m4a"] = b"abc"
    out = svc.blobs.register(REC, R(key="/wearable/a/rec-1.m4a", mime_type="audio/mp4", name="rec-1.m4a"))
    assert out["status"] == "ready" and out["size"] == 3 and "sha256" not in out
    assert svc.blobs.register(REC, R(key="wearable/a/rec-1.m4a", mime_type="audio/mp4"))["blob_id"] == out["blob_id"]
    for key, status in (("wearable/a/missing.m4a", 422), ("kristal/blobs/x", 403), ("wearable/../kristal/x", 422)):
        with pytest.raises(DomainError) as e:
            svc.blobs.register(REC, R(key=key, mime_type="audio/mp4"))
        assert e.value.http_status == status, key
    b = svc.ctx.blobs.get(out["blob_id"])
    assert store.read(b) == b"abc"
    store.remove(b)
    assert store.external["wearable/a/rec-1.m4a"] == b"abc", "不能删调用方的对象"
    from kristal.api.platform.admin import UserDeleteRequest
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    assert store.external["wearable/a/rec-1.m4a"] == b"abc" and svc.ctx.blobs.get(out["blob_id"]) is None
