"""领域层：范围匹配、读取判定、权限设置替换规则。"""

from kristal.domain.access.reading import Decision, ReadContext, judge_item, view_item
from kristal.domain.models import App, ItemRecord, PermissionRecord
from kristal.domain.access.permissions import plan_setting
from kristal.domain.scopes import scope_matches, scope_within, scopes_overlap

WATCH = App("watch", "手表", "o", "d", [], "first_party")
MAC = App("macos-assistant", "Mac 助理", "o", "d", ["event/health.*"], "first_party")
B = App("partner-b", "B", "o", "d", ["event/health.heart_rate"], "third_party")


def item(item_id="itm_1", subtype="health.heart_rate", visibility="app", kind="event", owner="watch", payload=None,
         external_id="e1"):
    return ItemRecord(item_id, "d", "u1", owner, kind, subtype, external_id, "1.0", "1", payload or {}, visibility,
                      "declared", "t", "t", "t")


def perm(level, grantee="macos-assistant", scope="event/health.heart_rate", item_ids=None, session_id=None, pid="p"):
    return PermissionRecord(pid, "d", "u1", "watch", grantee, level, "settings", "t", scope, item_ids, session_id)


def test_enums_match_api_literals():
    """domain 的枚举和 api 层对外协议的 Literal 取值必须一致，改一边忘了另一边时这里报错。"""
    from typing import get_args

    from kristal.api import common, objects
    from kristal.api.platform import admin
    from kristal.domain.models import AppStatus, Kind, Stage, Trust, Visibility, VisibilitySource

    def lit(annotation):
        return {a for a in get_args(annotation) if isinstance(a, str)} or {
            v for arg in get_args(annotation) for v in get_args(arg)}

    assert set(get_args(common.Kind)) == set(Kind)
    assert set(get_args(common.Visibility)) == set(Visibility)
    assert set(get_args(common.Stage)) == set(Stage)
    assert lit(objects.ItemOut.model_fields["visibility_source"].annotation) == set(VisibilitySource)
    assert lit(objects.AppIn.model_fields["trust"].annotation) == set(Trust)
    assert lit(objects.AppIn.model_fields["status"].annotation) == set(AppStatus)
    assert lit(admin.AppPatchRequest.model_fields["trust"].annotation) == set(Trust)
    assert lit(admin.AppPatchRequest.model_fields["status"].annotation) == set(AppStatus)
    from kristal.api.memory import context
    from kristal.api.memory.types import life_timeline
    from kristal.domain.models import LifeLevel, MemoryType
    assert set(get_args(life_timeline.LifeLevelName)) == set(LifeLevel)
    # 记忆类型是开放集合（外部记忆类型由部署启用）：协议只约束名字的写法，内置类型都要符合
    import re
    pattern = next(m.pattern for m in get_args(context.MemoryTypeName)[1].metadata if hasattr(m, "pattern"))
    assert all(re.fullmatch(pattern, t) for t in MemoryType)


def test_life_timeline_period_to_unit():
    import pytest

    from kristal.domain.errors import DomainError
    from kristal.domain.memory.types.life_timeline import unit_of_period
    assert [unit_of_period(p) for p in ("2026", "2026-11", "2026-11-09")] == [
        "year:2026", "month:2026-11", "day:2026-11-09"]
    for bad in ("26", "2026-1", "2026-13", "2026-02-30", "2026/11", "2026-11-9", "", "day:2026"):
        with pytest.raises(DomainError) as e:
            unit_of_period(bad)
        assert e.value.http_status == 400


def test_enum_fields_coerced_and_validated():
    import pytest

    from kristal.domain.models import Kind, Stage, StageStatus, Trust, Visibility, VisibilitySource

    rec = item(visibility="once")
    assert rec.kind is Kind.EVENT and rec.visibility is Visibility.ONCE
    assert rec.visibility_source is VisibilitySource.DECLARED and rec.visibility == "once"  # 仍可和字符串比较
    assert rec.processing == {Stage.SEGMENTING: StageStatus.PENDING}
    rec.visibility = "app"  # 之后的赋值同样转换
    assert rec.visibility is Visibility.APP
    rec.processing = {"segmenting": "done"}
    assert rec.processing == {Stage.SEGMENTING: StageStatus.DONE}
    with pytest.raises(ValueError):
        rec.visibility = "public"
    with pytest.raises(ValueError):
        item(kind="video")
    assert WATCH.trust is Trust.FIRST_PARTY and WATCH.first_party and not B.first_party


def test_scope_matching():
    assert scope_matches("event/health.*", "event", "health.heart_rate")
    assert not scope_matches("event/health.*", "document", "health.x")
    assert scope_matches("*/*", "media", "photo")
    assert scope_within("event/health.heart_rate", "event/health.*")
    assert not scope_within("event/app.usage", "event/health.*")
    assert scopes_overlap("event/health.heart_rate", "event/health.*")
    assert not scopes_overlap("event/app.usage", "event/health.*")


def test_visibility_without_settings():
    assert judge_item(item(visibility="domain"), [], ReadContext(MAC))[0] is Decision.ALLOW
    assert judge_item(item(visibility="app"), [], ReadContext(MAC))[0] is Decision.WITHHELD
    assert judge_item(item(visibility="app"), [], ReadContext(WATCH))[0] is Decision.ALLOW
    # once：写入方自己也要确认
    assert judge_item(item(visibility="once"), [], ReadContext(WATCH))[0] is Decision.WITHHELD


def test_read_scopes_is_hard_ceiling():
    bp = item(subtype="health.blood_pressure", visibility="domain")
    assert judge_item(bp, [], ReadContext(B))[0] is Decision.NOT_FOUND
    # 权限设置也突破不了
    assert judge_item(bp, [perm("app", grantee="partner-b", scope="event/health.blood_pressure")],
                      ReadContext(B))[0] is Decision.NOT_FOUND


def test_settings_override_visibility_both_ways():
    assert judge_item(item(visibility="once"), [perm("app")], ReadContext(MAC))[0] is Decision.ALLOW
    assert judge_item(item(visibility="domain"), [perm("deny")], ReadContext(MAC))[0] is Decision.NOT_FOUND
    assert judge_item(item(visibility="domain"), [perm("once")], ReadContext(MAC))[0] is Decision.WITHHELD


def test_specificity_and_session_rules():
    parent_allow = perm("app", scope="event/health.*", pid="p1")
    child_deny = perm("deny", scope="event/health.heart_rate", pid="p2")
    assert judge_item(item(), [parent_allow, child_deny], ReadContext(MAC))[0] is Decision.NOT_FOUND
    s1 = perm("session", session_id="s1", pid="p3")
    once = perm("once", pid="p4")
    assert judge_item(item(), [s1, once], ReadContext(MAC, session_id="s1"))[0] is Decision.ALLOW
    # 会话不对的 session 设置当不存在
    assert judge_item(item(), [s1, once], ReadContext(MAC, session_id="s2"))[0] is Decision.WITHHELD
    # deny 同级最优先
    assert judge_item(item(), [s1, perm("deny", pid="p5")], ReadContext(MAC, session_id="s1"))[0] is Decision.NOT_FOUND


def test_conversation_message_placeholder():
    conv = item(kind="conversation", subtype="agent.session", owner="macos-assistant", external_id="sess-1",
                payload={"messages": [{"id": "m1", "role": "user", "content": []},
                                      {"id": "m2", "role": "user", "visibility": "session", "content": [], "at": "t"}]})
    v = view_item(conv, [], ReadContext(MAC), ticket_for=lambda _: "tk_x")
    assert v.decision is Decision.WITHHELD and v.withheld_visibility == "session"
    assert v.payload["messages"][1] == {"id": "m2", "role": "user", "content": [], "withheld": True, "at": "t",
                                        "ticket": "tk_x"}
    v2 = view_item(conv, [], ReadContext(MAC, session_id="sess-1"))
    assert v2.decision is Decision.ALLOW and len(v2.payload["messages"][1]) > 3


def test_plan_setting_replacement():
    s1 = perm("session", session_id="s1", pid="p1")
    once = perm("once", pid="p2")
    change = plan_setting([s1, once], perm("app", pid="new"))
    assert change.existing_id == "p2" and change.delete_ids == ["p1"]
    # session 只新增一条，不覆盖
    change = plan_setting([s1, once], perm("session", session_id="s2", pid="new"))
    assert change.existing_id is None and change.delete_ids == []
    # 指定数据：重叠的条目从旧设置里移除
    old = perm("once", scope=None, item_ids=["itm_1", "itm_2"], pid="p3")
    change = plan_setting([old], perm("app", scope=None, item_ids=["itm_1", "itm_3"], pid="new"))
    assert old.item_ids == ["itm_2"] and change.delete_ids == []


def test_latest_at_uses_the_newest_content_of_the_item():
    """车道看最新内容的发生时间：几个月前开始的会话今天接着聊，按最后一条消息算。"""
    from kristal.domain import timeutil
    from kristal.domain.capture.timing import latest_at
    t = timeutil.parse
    conv = {"messages": [{"id": "m1", "at": "2026-08-01T10:00:00+08:00"}, {"id": "m2", "at": "2026-11-11T09:00:00+08:00"},
                         {"id": "m3", "at": "不是时间"}]}
    assert latest_at("conversation", conv, "2026-08-01T10:00:00+08:00") == t("2026-11-11T09:00:00+08:00")
    assert latest_at("media", {"duration_ms": 300000}, "2026-11-09T10:45:32+08:00") == t("2026-11-09T10:50:32+08:00")
    assert latest_at("event", {"ended_at": "2026-11-09T11:00:00+08:00"}, "2026-11-09T10:00:00+08:00") == t("2026-11-09T11:00:00+08:00")
    assert latest_at("document", {}, "2026-11-09T10:00:00+08:00") == t("2026-11-09T10:00:00+08:00")
    assert latest_at("conversation", {}, "2026-11-09T10:00:00+08:00") == t("2026-11-09T10:00:00+08:00")


def test_auto_created_me_renders_as_user_in_third_person():
    """自动建档的用户本人没有名字：人生叙事（旁观者视角）里显示“你”，段这类第一人称的记录里仍是“我”；有名字时显示名字。"""
    from kristal.domain.graph.persons import PersonRecord, render
    me = PersonRecord("p_me", "d", "u", "user", "user", "t", "t")
    lookup = lambda code: me if code == "me" else None  # noqa: E731
    assert render("{{me}}走进会议室", lookup, third_person=True) == "你走进会议室"
    assert render("{{me}}走进会议室", lambda c: None, third_person=True) == "你走进会议室"
    assert render("{{me}}走进会议室", lookup) == "我走进会议室"
