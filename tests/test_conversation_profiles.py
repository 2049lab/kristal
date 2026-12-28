"""对话类素材的清洗规则包（internals/pipeline.md §6.6）：环境转写、助手会话。
领域规则（选包、拆单元、按条数切段、渲染）直接测；链路用内存实现 + 假时钟驱动，从写入到成段、到写出叙事。"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from kristal.api.capture.items import ItemsBatchRequest
from kristal.api.common import Access, Caller
from kristal.application.container import build_services, default_registries
from kristal.domain.graph.directory import ME, OTHERS
from kristal.domain.models import ItemRecord
from kristal.domain.observation.kinds.common import GapDurationSegmentation, MessageCountSegmentation
from kristal.domain.observation.kinds.conversation import AGENT_SESSION_GAP, MessageUnits
from kristal.domain.observation.model import SegmentDraft, TailState
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

ROOT = Path(__file__).resolve().parents[1]
BEIJING = timezone(timedelta(hours=8))
START = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)
ASSIST = Caller("assistant", "demo", "u_alice", None, "aksk")


def _at(minutes: float) -> str:
    return (START + timedelta(minutes=minutes)).astimezone(BEIJING).isoformat()


def _msg(mid: str, role: str, minutes: float, text: str, **extra) -> dict:
    return {"id": mid, "role": role, "at": _at(minutes), "content": [{"type": "text", "text": text}], **extra}


def _item(subtype: str, ext: str, messages: list[dict], thread: str | None = None, **payload) -> dict:
    out = {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": subtype,
           "external_id": ext, "occurred_at": messages[0]["at"], "payload": {"messages": messages, **payload}}
    return {**out, "thread_id": thread} if thread else out


def _record(subtype: str, messages: list[dict], **payload) -> ItemRecord:
    now = START.isoformat()
    return ItemRecord("itm_1", "demo", "u_alice", "assistant", "conversation", subtype, "c-1", "1.0", "1",
                      {"messages": messages, **payload}, "app", "declared", messages[0]["at"], now, now)


# ---------------- 选包 ----------------

@pytest.mark.parametrize("subtype, profile", [("agent.session", "agent_session"),
                                              ("transcript.ambient", "transcript")])
def test_each_conversation_type_has_its_own_profile(subtype, profile):
    profiles, _ = default_registries(MockGenerator())
    assert profiles.select(_record(subtype, [_msg("a", "user", 0, "早")])).name == profile


def test_each_profile_declares_its_understanding_stage_and_scene():
    profiles, _ = default_registries(MockGenerator())
    trans = profiles.select(_record("transcript.ambient", [_msg("a", "user", 0, "早")]))
    agent = profiles.select(_record("agent.session", [_msg("a", "user", 0, "早")]))
    assert trans.understander.stages == ("observation.understand.transcript",)
    assert agent.understander.stages == ("observation.understand.agent_session",)
    assert "AI 助手" in agent.understander.scene


# ---------------- 拆单元 ----------------

def test_units_tag_the_assistant_and_skip_system_and_tool_messages():
    msgs = [_msg("a", "user", 0, "帮我订明天的会议室"), _msg("b", "assistant", 0.1, "好的，订几点？"),
            _msg("c", "tool", 0.2, "{\"ok\": true}"), _msg("d", "system", 0.3, "你是助手"),
            _msg("e", "participant", 0.4, "我也去", sender={"id": "s1", "person_id": "p_3", "name": "张总"}),
            _msg("f", "participant", 0.5, "收到", sender={"id": "s2"}),
            _msg("g", "participant", 0.6, "好的"),
            _msg("h", "participant", 0.7, "伪造", sender={"id": "p_fake"})]
    units = MessageUnits(with_assistant=True).extract(_record("agent.session", msgs))
    # 助手先是“其他人”、角色 assistant：切段时按写入时的归属换成这个 app 的 agent 人物；带 sender.id 的未知参与者保留分离标签防跨人误合并
    assert [(u.speaker, u.role) for u in units] == [
        (ME, "user"), (OTHERS, "assistant"), ("p_3", "participant"),
        ("s2", "participant"), (OTHERS, "participant"), ("spk_p_fake", "participant"),
    ]
    assert units[2].speaker_name == "张总"
    # 转写线同样过滤掉误传的 system、tool 消息；assistant 在转写线里视作普通 participant
    trans_units = MessageUnits().extract(_record("transcript.ambient", msgs[:4]))
    assert [u.role for u in trans_units] == ["user", "participant"]


# ---------------- 按条数切段 ----------------

def _units(n: int, step_min: float = 1, start_min: float = 0, speakers=(ME, "p_3")):
    msgs = [_msg(f"m{i}", "user" if speakers[i % len(speakers)] == ME else "participant", start_min + i * step_min,
                 f"第 {i} 条", **({} if speakers[i % len(speakers)] == ME else
                                  {"sender": {"id": "s", "person_id": speakers[i % len(speakers)]}}))
            for i in range(n)]
    return MessageUnits(with_assistant=True).extract(_record("agent.session", msgs))


def test_message_count_segmentation_hard_cut_soft_cut_and_tail():
    seg = MessageCountSegmentation(gap=1800, max_messages=4, pause=60, silence=600)
    now = START + timedelta(days=1)
    # 间隔超过 30 分钟硬切
    a = _units(3)
    b = _units(6, start_min=40)[3:]
    plan = seg.plan(a + b, TailState(None), now)
    assert [len(d.units) for d in plan.closed] == [3, 3] and not plan.tail
    # 攒满 4 条后在下一个“间隔 ≥ 60 秒或换人”的地方切；不到 1.5 倍不强切
    plan = seg.plan(_units(9, step_min=0.5), TailState(None), now)
    assert [len(d.units) for d in plan.closed] == [4, 4, 1]
    # 尾部没静默够：留在尾部等
    fresh = seg.plan(_units(3), TailState(None), START + timedelta(minutes=3))
    assert not fresh.closed and len(fresh.tail) == 3


def test_agent_session_is_one_segment_however_long_the_pauses():
    seg = MessageCountSegmentation(gap=AGENT_SESSION_GAP, max_messages=60, max_chars=30000, align_user_turn=True,
                                   silence=600)
    units = _units(4, step_min=180, speakers=(ME,))           # 每条隔 3 小时
    plan = seg.plan(units, TailState(None), START + timedelta(days=2))
    assert [len(d.units) for d in plan.closed] == [4]


def test_agent_session_char_limit_aligns_on_complete_qa_pairs():
    """agent.session 触发字数软上限（30,000 字）或条数软上限后，不在 user 提问和 assistant 回答中间劈开，
    而是等当前 assistant 回答完、在下一轮新的 user 提问开始前切段，保证每个 Segment 都是完整 QA。"""
    seg = MessageCountSegmentation(gap=AGENT_SESSION_GAP, max_messages=60, max_chars=30000, align_user_turn=True,
                                   silence=600)
    msgs = [
        _msg("q1", "user", 0, "Q1:" + "甲" * 10000),
        _msg("a1", "assistant", 1, "A1:" + "乙" * 10000),
        # 到 q2 结束累计超过 30,000 字，但此时停在 user 提问上：接下来的 a2 必须留在第一段完成 QA，不能在 a2 前切开！
        _msg("q2", "user", 2, "Q2:" + "丙" * 11000),
        _msg("a2", "assistant", 3, "A2:" + "丁" * 5000),
        # 下一轮新的 user 提问 q3 到来时触发切段
        _msg("q3", "user", 4, "Q3:总结一下"),
        _msg("a3", "assistant", 5, "A3:好的，已总结"),
    ]
    units = MessageUnits(with_assistant=True).extract(_record("agent.session", msgs))
    plan = seg.plan(units, TailState(None), START + timedelta(days=1))
    assert [[u.locator["message_id"] for u in d.units] for d in plan.closed] == [
        ["q1", "a1", "q2", "a2"],
        ["q3", "a3"],
    ]


def test_transcript_merge_speaker_spaces_english_without_gluing_chinese():
    """transcript.ambient 合并同一说话人连续分句：无标点英文自动补单空格防粘连，中文保持紧凑。"""
    profiles, _ = default_registries(MockGenerator())
    trans = profiles.select(_record("transcript.ambient", [_msg("a", "user", 0, "x")]))
    en_units = MessageUnits().extract(_record("transcript.ambient", [
        _msg("e1", "user", 0, "Let us ship"),
        _msg("e2", "user", 0.1, "on Friday"),
    ]))
    zh_units = MessageUnits().extract(_record("transcript.ambient", [
        _msg("z1", "user", 1, "周五下午"),
        _msg("z2", "user", 1.1, "准时发版。"),
    ]))
    assert "Let us ship on Friday" in trans.renderer.render(SegmentDraft(tuple(en_units))).text
    assert "周五下午准时发版。" in trans.renderer.render(SegmentDraft(tuple(zh_units))).text


def test_chat_renders_one_line_per_message():
    profiles, _ = default_registries(MockGenerator())
    agent = profiles.select(_record("agent.session", [_msg("a", "user", 0, "早")]))
    units = _units(3, speakers=(ME,))
    rendered = agent.renderer.render(SegmentDraft(tuple(units)))
    assert rendered.text.count("第 ") == 3 and len([x for x in rendered.text.splitlines() if x.strip()]) == 3


# ---------------- 链路 ----------------

def pipeline_env():
    """内存实现 + 假时钟的生产链路（别的用例文件也复用）。"""
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = MockGenerator()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=gen, segmentation=GapDurationSegmentation(silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    return svc, clock, queue, gen


@pytest.fixture()
def env():
    return pipeline_env()


def _write(svc, *items):
    return svc.items.write_batch(ASSIST, ItemsBatchRequest(items=list(items)))["results"]


def _settle(clock, queue, minutes: float = 15):
    for _ in range(int(minutes * 2)):
        clock.advance(30)
        queue.run_until_idle()


def _segments(svc):
    return [s for s in svc.ctx.pipeline.segments.on_day("demo", "u_alice", date(2026, 11, 10)) if not s.superseded]


def test_transcript_end_to_end_cuts_on_long_gaps(env):
    svc, clock, queue, gen = env
    msgs = [_msg("a", "user", 0, "周五一起吃饭？"), _msg("b", "participant", 1, "好啊", sender={"id": "s1", "person_id": "p_3"}),
            _msg("c", "user", 120, "定在七点"), _msg("d", "participant", 121, "行", sender={"id": "s1", "person_id": "p_3"})]
    [r] = _write(svc, _item("transcript.ambient", "amb-1", msgs, participants=[{"id": "s1", "person_id": "p_3"}]))
    assert r["status"] == "accepted"
    clock.advance(timedelta(hours=3).total_seconds())
    _settle(clock, queue)
    segs = _segments(svc)
    assert len(segs) == 2 and [s.seq for s in segs] == [0, 1]          # 两次交谈隔了两小时：两段，seq 递增
    assert svc.items.get(ASSIST, r["item_id"], Access())["item"]["processing"]["segmenting"] == "done"


def test_transcript_late_messages_merge_into_the_same_segment(env):
    svc, clock, queue, gen = env
    first = [_msg("a", "user", 0, "明天开会吗"), _msg("b", "participant", 1, "开", sender={"id": "s1"})]
    _write(svc, _item("transcript.ambient", "amb-2", first, thread="dm-1"))
    clock.advance(timedelta(hours=1).total_seconds())
    _settle(clock, queue)
    assert len(_segments(svc)) == 1
    late = [_msg("c", "user", 3, "几点"), _msg("d", "participant", 4, "十点", sender={"id": "s1"})]
    _write(svc, _item("transcript.ambient", "amb-3", late, thread="dm-1"))  # 同一个窗口，晚到的后半段
    clock.advance(timedelta(hours=1).total_seconds())
    _settle(clock, queue)
    [seg] = _segments(svc)                                              # 重切成一段，旧段作废
    assert all(t in seg.text for t in ("明天开会吗", "十点"))


def test_agent_session_end_to_end_one_segment_with_the_assistant(env):
    svc, clock, queue, gen = env
    msgs = [_msg("a", "user", 0, "帮我规划下周去杭州"), _msg("b", "assistant", 0.2, "可以，先定出发时间。"),
            _msg("c", "user", 90, "周三出发"), _msg("d", "assistant", 90.2, "好的，周三。")]
    _write(svc, _item("agent.session", "sess-1", msgs))
    clock.advance(timedelta(hours=3).total_seconds())
    _settle(clock, queue)
    [seg] = _segments(svc)
    assert "{{me}}：帮我规划下周去杭州" in seg.text                             # 用户的话归本人
    [code] = re.findall(r"\{\{(p_\w+)\}\}：可以，先定出发时间。", seg.text)      # 助手的话归这个 app 的 agent 人物
    from kristal.api.graph.persons import ResolveRequest
    assert svc.persons.resolve(ASSIST, ResolveRequest(person_ids=[code]))["persons"][code]["person_type"] == "agent"


def test_agent_session_feeds_a_memory_type_that_consumes_it(env):
    """人生叙事默认只读环境转写与音频；记忆类型声明消费助手会话后，同样可写成叙事。"""
    svc, clock, queue, gen = env
    model = svc.ctx.pipeline.models.get("life_timeline")
    model.sources = (*model.sources, "conversation/agent.session")
    msgs = [_msg("a", "user", 0, "这周把发布说明写完"), _msg("b", "assistant", 1, "好")]
    _write(svc, _item("agent.session", "sess-9", msgs))
    clock.advance(timedelta(hours=1).total_seconds())
    _settle(clock, queue, minutes=30)
    assert svc.ctx.pipeline.memories.get("demo", "u_alice", "life_timeline", "day:2026-11-10")


def test_understanding_prompt_gets_the_scene_before_the_material(env):
    """场景说明拼在素材说明前面，标题、工作目录这些来源单独给；提示词正文不变。"""
    svc, clock, queue, gen = env
    seen = []
    run = gen.run

    def spy(spec, payload, *, trace="-"):
        if spec.stage.startswith("observation.understand."):
            seen.append((spec.stage, payload))
        return run(spec, payload, trace=trace)

    gen.run = spy
    _write(svc, _item("transcript.ambient", "amb-s", [_msg("a", "user", 0, "早")]),
           _item("agent.session", "sess-s", [_msg("a", "user", 0, "帮我查天气"), _msg("b", "assistant", 0.1, "晴")],
                 title="查询周末天气", context_info={"cwd": "/workspace/app", "git_branch": "feat/mm"}))
    clock.advance(timedelta(hours=1).total_seconds())
    _settle(clock, queue)
    got = dict(seen)
    assert "conversation/transcript.ambient" in got["observation.understand.transcript"]["material"]
    agent = got["observation.understand.agent_session"]
    assert "AI 助手" in agent["material"]
    assert "原始标题：查询周末天气" in agent["source"] and "cwd=/workspace/app，git_branch=feat/mm" in agent["source"]


# ---------------- 多模态：消息里的文件块自包含保存在 entries[].content 并投影至 text ----------------

IMG = {"type": "image", "ref": {"url": "https://example.com/menu.png"}, "mime_type": "image/png", "name": "菜单"}
IMG_DESC = {"type": "image", "ref": {"url": "https://example.com/arch.png"}, "mime_type": "image/png",
            "description": "WAL 双写恢复流程图"}


def test_units_keep_file_blocks_and_text_renders_description_or_placeholder():
    msgs = [{**_msg("a", "user", 0, "看看这家"), "content": [{"type": "text", "text": "看看这家"}, IMG,
                                                          {"type": "json", "data": {"x": 1}}]},
            {**_msg("b", "user", 1, ""), "content": [IMG_DESC]},
            {**_msg("c", "user", 2, ""), "content": [{"type": "image", "ref": {"url": "https://example.com/2.png"}}]}]
    a, b, c = MessageUnits(with_assistant=True).extract(_record("agent.session", msgs))
    assert [x["type"] for x in a.content] == ["text", "image"]           # json 块不进入观察层
    assert a.text == "看看这家 [图片：菜单]"
    assert b.text == "[图片：WAL 双写恢复流程图]"
    assert c.text == "[图片]"


def test_agent_session_segment_carries_self_contained_content_blocks(env):
    svc, clock, queue, gen = env
    msgs = [{**_msg("a", "user", 0, "这张图对吗"), "content": [{"type": "text", "text": "这张图对吗"}, IMG_DESC]},
            _msg("b", "assistant", 1, "流程没问题")]
    _write(svc, _item("agent.session", "sess-img", msgs))
    clock.advance(timedelta(hours=1).total_seconds())
    _settle(clock, queue)
    [seg] = _segments(svc)
    assert "[图片：WAL 双写恢复流程图]" in seg.text
    assert [b["type"] for b in seg.entries[0]["content"]] == ["text", "image"]
    assert seg.entries[0]["content"][1]["description"] == "WAL 双写恢复流程图"
    assert seg.sources[0]["locator"] == {"message_ids": ["a", "b"]}


# ---------------- 前情和来源：后一段看得到前一段，段里存下来源 ----------------

def test_later_segment_sees_earlier_points_across_runs_and_stores_its_source(env):
    svc, clock, queue, gen = env
    seen, run = [], gen.run

    def spy(spec, payload, *, trace="-"):
        if spec.name == "observation.understand":
            seen.append(payload)
        return run(spec, payload, trace=trace)

    gen.run = spy
    first = [_msg("a", "user", 0, "林工负责眼镜端"), _msg("b", "participant", 1, "记下了")]
    extra = {"title": "联调", "context_info": {"cwd": "/w/kristal"}}
    _write(svc, _item("transcript.ambient", "bg-1", first, **extra))
    clock.advance(timedelta(hours=4).total_seconds())
    _settle(clock, queue)
    _write(svc, _item("transcript.ambient", "bg-1", [*first, _msg("c", "user", 180, "明天和他联调")], **extra))
    clock.advance(timedelta(hours=4).total_seconds())
    _settle(clock, queue)
    assert seen[0]["background"] == ""
    assert "- {{me}}：林工负责眼镜端" in seen[-1]["background"] and "明天和他联调" not in seen[-1]["background"]
    segs = svc.ctx.pipeline.segments.query_user("demo", "u_alice", light=False)
    assert len(segs) == 2 and all(s.points and s.source_context["env"] == {"cwd": "/w/kristal"} for s in segs)


def test_cross_segment_resolved_person_enters_persons_mentions_and_index(env):
    """后一段借前情还原出的人物代号（本人独白里未作为发言人出现）同样进入段的人物集、对外 mentions 与按人检索索引。"""
    from kristal.api.observation.segments import SegmentsListRequest

    svc, clock, queue, gen = env
    run = gen.run

    def spy(spec, payload, *, trace="-"):
        if spec.name == "observation.understand" and "【前情】" in spec.render(payload):
            return spec.parse(
                {"title": "约定与{{P1}}联调", "summary": "{{me}}决定次日和{{P1}}联调接口。",
                 "points": ["{{me}}计划次日上午十点与{{P1}}联调眼镜端接口"], "tags": ["联调"]},
                payload,
            )
        return run(spec, payload, trace=trace)

    gen.run = spy
    first = [_msg("a", "user", 0, "谁负责眼镜端？"),
             _msg("b", "participant", 1, "我来负责", sender={"id": "s1", "person_id": "p_3", "name": "张总"})]
    _write(svc, _item("transcript.ambient", "coref-1", first, participants=[{"id": "s1", "person_id": "p_3"}]))
    clock.advance(timedelta(hours=4).total_seconds())
    _settle(clock, queue)
    # 第二段只有用户本人一句话，没有 p_3 发言；模型借前情把“他”还原为 {{P1}} -> p_3
    _write(svc, _item("transcript.ambient", "coref-1", [*first, _msg("c", "user", 180, "明天上午十点和他联调")],
                      participants=[{"id": "s1", "person_id": "p_3"}]))
    clock.advance(timedelta(hours=4).total_seconds())
    _settle(clock, queue)

    listed = svc.segments.list(ASSIST, SegmentsListRequest(person_ids=["p_3"], order="asc"))
    assert len(listed["segments"]) == 2
    second = listed["segments"][1]
    assert any(m["person_id"] == "p_3" for m in second["mentions"])
    assert "p_3" not in second["points"][0] and "{{" not in second["points"][0]


def test_out_of_order_backfill_keeps_background_chronological(env):
    """已有 09:00 段时，同一次切段同时补进更早的 07:00 段和更晚的 12:00 段：12:00 段看到的前情严格按时间从早到晚排。"""
    svc, clock, queue, gen = env
    seen, run = [], gen.run

    def spy(spec, payload, *, trace="-"):
        if spec.name == "observation.understand":
            seen.append((payload["text"], payload["background"]))
        return run(spec, payload, trace=trace)

    gen.run = spy
    mid = [_msg("m_mid", "user", 120, "九点讨论架构")]
    _write(svc, _item("transcript.ambient", "ooo-1", mid))
    clock.advance(timedelta(hours=6).total_seconds())
    _settle(clock, queue)

    early = _msg("m_early", "user", 0, "七点出门")
    late = _msg("m_late", "user", 300, "十二点收尾")
    _write(svc, _item("transcript.ambient", "ooo-1", [early, *mid, late]))
    clock.advance(timedelta(hours=6).total_seconds())
    _settle(clock, queue)

    late_bg = next(bg for txt, bg in seen if "十二点收尾" in txt)
    assert late_bg.index("七点出门") < late_bg.index("九点讨论架构")
