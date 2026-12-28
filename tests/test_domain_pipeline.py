"""领域层（观察层、记忆层、配料表）：切段、Unit 展开、渲染、Profile 选择、周期换算、配料表判定、组合规则。

都是纯规则，不碰存储；模型用 MockGenerator（走 PromptSpec 自带的 mock 和同一个 parse）。
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from kristal.domain import timeutil
from kristal.domain.access.labels import Label, PermissionGroup, VisibleLabels, item_level_blocks, judge_group
from kristal.domain.access.reading import Decision, ReadContext
from kristal.domain.errors import DomainError
from kristal.domain.graph.directory import PersonCard, PersonCodec
from kristal.domain.memory.base import RRF
from kristal.domain.memory.model import Candidate, MemoryRecord, UserKey
from kristal.domain.memory.recipes import resolve, validate_recipes
from kristal.domain.memory.registry import MemoryModelRegistry
from kristal.domain.memory.types.life_timeline.model import LifeTimelineModel, heat
from kristal.domain.models import App, ItemRecord, PermissionRecord
from kristal.domain.observation.kinds.audio import AudioUnits, audio_profile
from kristal.domain.observation.background import background_of, section_paths, source_context_of, source_lines
from kristal.domain.observation.kinds.common import GapDurationSegmentation, \
    TimelineRenderer, describe_material
from kristal.domain.observation.model import Segment, SegmentChange, SegmentDraft, TailState, Unit
from kristal.domain.observation.profiles import ProfileRegistry
from kristal.infrastructure.llm.mock import MockGenerator

UTC = timezone.utc
T0 = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)  # 北京时间 10:00
G = PermissionGroup("glasses", "media", "audio", "app")
REC = App("glasses", "眼镜", "o", "d", [], "first_party")
AGENT = App("agent", "助理", "o", "d", ["media/*"], "first_party")
THIRD = App("partner", "合作方", "o", "d", ["media/audio"], "third_party")


def unit(sec: float, dur: float = 4, speaker="p_3", item="itm_1", text="说话", arrived=T0, group=G):
    at = T0 + timedelta(seconds=sec)
    span = [int(sec * 1000), int((sec + dur) * 1000)]
    return Unit(item, 1, {"time_ms": span}, at, at + timedelta(seconds=dur),
                ({"type": "audio", "ref": {"blob_id": "b1"}, "time_ms": list(span), "description": text},),
                group, "+08:00", arrived, speaker=speaker, role="participant")


def audio_item(**payload):
    base = {"media_type": "audio", "ref": {"blob_id": "b1"},
            "participants": [{"id": "s1", "person_id": "p_3", "name": "张总"}, {"id": "s2", "role": "user"},
                             {"id": "s3", "name": "说话人3"}],
            "transcript": {"segments": [
                {"time_ms": [0, 4000], "sender": {"id": "s1"}, "text": "这周把检索方案定下来。"},
                {"time_ms": [5000, 9000], "sender": {"id": "s2"}, "text": "我倾向混合检索。"},
                {"time_ms": [10000, 12000], "sender": {"id": "s3"}, "text": "  "},
                {"time_ms": [13000, 15000], "sender": {"id": "s3"}, "text": "数据我来准备。"}]}}
    base.update(payload)
    return ItemRecord("itm_1", "d", "u1", "glasses", "media", "audio", "rec-1", "1.0", "1", base, "app",
                      "declared", "2026-11-10T02:00:00Z", "2026-11-10T02:30:00Z", "2026-11-10T02:00:00Z")


# ---------------- 时间 ----------------

def test_timeutil_offsets_and_day_window():
    assert timeutil.offset_of("2026-11-10T02:00:00Z") == "+00:00"  # Z 不说明用户在哪个时区：按 UTC
    assert timeutil.offset_of("2026-11-10T10:00:00+09:00") == "+09:00"
    assert timeutil.offset_of("2026-11-10T10:00:00-05:00") == "-05:00"
    assert timeutil.local_day(datetime(2026, 11, 9, 17, tzinfo=UTC), "+08:00").isoformat() == "2026-11-10"
    lo, hi = timeutil.day_window(datetime(2026, 11, 10).date(), "+08:00")
    assert timeutil.iso(lo) == "2026-11-09T16:00:00+00:00" and (hi - lo) == timedelta(days=1)   # 服务写出的是 UTC


@pytest.mark.parametrize("ts, local, instant", [
    ("2026-11-17T20:00:00+08:00", True, True),
    ("2026-11-17T20:00+08:00", True, True),               # 秒可省
    ("2026-11-17T20:00:00.123456-07:00", True, True),     # 微秒
    ("2026-11-17T20:00:00+05:45", True, True),            # 加德满都
    ("2026-11-17T20:00:00+14:00", True, True),            # 最东
    ("2026-11-17T20:00:00-12:00", True, True),            # 最西
    ("2026-11-17T20:00:00+00:00", True, True),            # 伦敦冬令时：写数字偏移可以
    ("2026-11-17T12:00:00Z", False, True),                # Z：只说明哪一刻，不说明用户在哪
    ("2026-11-17T20:00:00", False, False),                # 不带偏移
    ("2026-11-17", False, False),
    ("2026-11-17T20:00:00+0800", False, False),           # 偏移不带冒号
    ("2026-11-17 20:00:00+08:00", False, False),          # 空格代替 T
    ("2026-11-17T20:00:00+15:00", False, False),          # 超出实际时区范围
    ("2026-11-17T20:00:00-13:00", False, False),
    ("2026-02-30T20:00:00+08:00", False, False),          # 日期不存在
    ("2026-11-17T25:00:00+08:00", False, False),
    ("", False, False), (None, False, False), (1700000000, False, False),
])
def test_two_kinds_of_time(ts, local, instant):
    """发生时间（local_time）必须带数字偏移、Z 拒收；时刻（time）带时区就行（concepts · 时间和时区）。"""
    assert timeutil.is_local_time(ts) is local and timeutil.is_instant(ts) is instant


def test_any_zone_window_covers_every_zone():
    """不知道时区时“某一天”可能落在的全部时刻：每个时区的这一天都在里面，前后一天的都不完全在里面。"""
    day = date(2026, 11, 10)
    lo, hi = timeutil.any_zone_window(day)
    for off in ("+14:00", "+08:00", "+05:45", "+00:00", "-08:00", "-12:00"):
        a, b = timeutil.day_window(day, off)
        assert lo <= a and b <= hi
    assert hi - lo == timedelta(hours=50)


def test_segment_local_day_and_open_tail():
    """段挂在开始时间在它自己的时区落到的那一天；素材线只挡住尾部单元落在的那几天。"""
    at = datetime(2026, 11, 11, 6, 30, tzinfo=UTC)  # 同一刻：北京 11-11 14:30，洛杉矶 11-10 22:30
    assert segment("a", at, at, offset="+08:00").local_day == date(2026, 11, 11)
    assert segment("b", at, at, offset="-08:00").local_day == date(2026, 11, 10)
    assert segment("c", at, at, offset="+14:00").local_day == date(2026, 11, 11)
    from kristal.domain.observation.model import Observation, UnitRef
    o = Observation("o", "d", "u", "a", "media", "recording.meeting", "t", "audio",
                    pending=[UnitRef("i", 1, "{}")], tail_days=["2026-11-11"])
    assert o.is_open_on(date(2026, 11, 11)) and not o.is_open_on(date(2026, 11, 10))
    assert Observation("o", "d", "u", "a", "media", "m", "t", "audio", tail_days=["2026-11-11"]).is_open_on(
        date(2026, 11, 11)) is False  # 尾部空：哪天都不挡
    legacy = Observation("o", "d", "u", "a", "media", "m", "t", "audio", pending=list(o.pending), tail_days=None)
    assert legacy.is_open_on(date(2026, 1, 1))  # 加字段之前写的行：不知道落在哪天，当作哪天都可能


def test_conversation_units_use_each_message_offset():
    """会话可能跨时区（坐飞机）：每条消息按它自己的偏移算本地时间；存量数据的 Z 消息用这条会话的偏移。"""
    from kristal.domain.observation.kinds.conversation import MessageUnits
    msgs = [{"id": "m1", "role": "user", "at": "2026-11-10T22:00:00+08:00", "content": [{"type": "text", "text": "登机"}]},
            {"id": "m2", "role": "user", "at": "2026-11-10T07:00:00-08:00", "content": [{"type": "text", "text": "落地"}]},
            {"id": "m3", "role": "user", "at": "2026-11-10T15:30:00Z", "content": [{"type": "text", "text": "存量"}]}]
    item = ItemRecord("itm_c", "d", "u1", "agent", "conversation", "chat.im", "c1", "1.0", "1", {"messages": msgs},
                      "app", "declared", "2026-11-10T22:00:00+08:00", "2026-11-11T00:00:00+08:00",
                      "2026-11-10T22:00:00+08:00")
    units = MessageUnits().extract(item)
    assert [u.utc_offset for u in units] == ["+08:00", "-08:00", "+08:00"]
    assert [timeutil.local_day(u.at, u.utc_offset).isoformat() for u in units] == \
        ["2026-11-10", "2026-11-10", "2026-11-10"]  # 北京 22 点出发、洛杉矶当天早上 7 点落地：都还是 11-10
    assert units[1].at == datetime(2026, 11, 10, 15, tzinfo=UTC)


def test_audio_units_take_offset_from_occurred_at():
    """音频的每句话按文件 occurred_at 的偏移（句子时间是相对文件开头的毫秒）。"""
    from dataclasses import replace
    it = replace(audio_item(), occurred_at="2026-11-10T21:00:00-05:00")
    units = AudioUnits().extract(it)
    assert {u.utc_offset for u in units} == {"-05:00"} and units[0].at == datetime(2026, 11, 11, 2, tzinfo=UTC)
    assert timeutil.local_day(units[0].at, units[0].utc_offset) == date(2026, 11, 10)


# ---------------- Unit 展开 ----------------

def test_audio_units_identity_and_time():
    units = AudioUnits().extract(audio_item())
    # 空文本跳过；role=user 是本人；无 person_id 但带 sender.id 的保留分离代号（如 s3）；连 sender 都留空的外部转写标 unknown
    assert [u.speaker for u in units] == ["p_3", "me", "s3"]
    assert units[0].speaker_name == "张总" and units[1].speaker_name is None and units[2].speaker_name is None
    assert units[0].at == T0 and units[0].end == T0 + timedelta(seconds=4)
    assert units[0].group == G and units[0].utc_offset == "+00:00"
    assert units[0].content[0] == {"type": "audio", "ref": {"blob_id": "b1"}, "time_ms": [0, 4000],
                                   "description": "这周把检索方案定下来。"}
    assert AudioUnits().extract(audio_item(transcript=None)) == []  # 没有转写 → 不进入观察层
    whole = AudioUnits().extract(audio_item(transcript={"segments": [{"text": "一整段", "sender": {"id": "s1"}}]}))
    assert len(whole) == 1 and whole[0].locator == {} and whole[0].end_at is None and whole[0].ref.seq == 0
    no_sender = AudioUnits().extract(audio_item(transcript={"segments": [{"time_ms": [0, 3000], "text": "外部无分离转写"}]}))
    assert len(no_sender) == 1 and no_sender[0].speaker == "unknown"


def test_profile_selection_by_selector_and_payload():
    gen = MockGenerator()
    broad = ProfileRegistry([audio_profile(gen)])
    assert broad.select(audio_item()).name == "audio"
    photo = audio_item(media_type="image")
    assert broad.select(photo) is None  # 图片还没有清洗规则 → skipped
    conv = ItemRecord("i", "d", "u", "a", "conversation", "agent.session", "c", "1.0", "1", {"messages": []}, "app",
                      "declared", "t", "t", "t")
    assert broad.select(conv) is None
    from dataclasses import replace
    wildcard_media = replace(audio_profile(gen), name="media-any", selector="media/*",
                             segmentation=GapDurationSegmentation(gap=60))
    broad.register(wildcard_media)
    assert broad.select(audio_item()).name == "audio"  # 精确选择器 media/audio 比前缀 media/* 更优先
    with pytest.raises(ValueError):
        broad.register(wildcard_media)


# ---------------- 切段 ----------------

def test_segmentation_hard_soft_force_and_tail():
    pol = GapDurationSegmentation(gap=300, max_duration=900, silence=600, pause=2)
    now = T0 + timedelta(hours=2)
    # 硬切：间隔 > gap
    plan = pol.plan([unit(0), unit(10), unit(400), unit(410)], TailState(None), now)
    assert [len(d.units) for d in plan.closed] == [2, 2] and plan.tail == ()
    # 尾部还没静默满：最后一组留在尾部；中间的段立即切出（存量导入也是这样）
    fresh = T0 + timedelta(seconds=420)
    plan = pol.plan([unit(0), unit(10), unit(400, arrived=fresh), unit(410, arrived=fresh)], TailState(fresh),
                    fresh + timedelta(seconds=60))
    assert [len(d.units) for d in plan.closed] == [2] and len(plan.tail) == 2
    assert pol.wake_after(plan.tail, TailState(fresh), fresh + timedelta(seconds=60)) == pytest.approx(541)
    # 软切：满 max 后在停顿处切；没有停顿、同一人一直说，到 1.5 × max 强切
    # 未来时间的数据（调用方时钟偏差）：按到达时间算静默，不等到未来那个时刻
    future = [unit(3600 * 24, arrived=T0)]
    assert len(pol.plan(future, TailState(T0), T0 + timedelta(seconds=601)).closed) == 1
    assert pol.wake_after(future, TailState(T0), T0) == pytest.approx(601)
    soft = [unit(i * 100, dur=99.5) for i in range(12)]
    soft[10] = unit(1000, dur=99, speaker="p_4")
    plan = pol.plan(soft, TailState(None), now)
    assert len(plan.closed[0].units) == 10
    force = [unit(i * 10, dur=10) for i in range(200)]
    plan = pol.plan(force, TailState(None), now)
    assert plan.closed[0].end - plan.closed[0].start <= timedelta(seconds=1360)


def test_segmentation_affected_neighbours():
    pol = GapDurationSegmentation(gap=300)
    seg = segment("s1", T0, T0 + timedelta(minutes=10))
    far = segment("s2", T0 + timedelta(hours=3), T0 + timedelta(hours=3, minutes=5))
    gone = segment("s3", T0, T0 + timedelta(minutes=1), superseded=True)
    hit = pol.affected([seg, far, gone], [unit(60 * 14)])  # 比 s1 结束晚 4 分钟：段要接着长
    assert [s.segment_id for s in hit] == ["s1"]
    assert pol.affected([seg], []) == []


def segment(sid, start, end, superseded=False, title="周会", summary="定方案", vis="app", text="t", persons=(),
            offset="+08:00"):
    g = PermissionGroup("glasses", "media", "audio", vis)
    return Segment(sid, sid, "d", "u1", "obs", "glasses", "media", "audio", start, end, offset, [],
                   text, title, summary, [], [{"item_id": "itm_1", "item_version": 1}], list(persons),
                   "lbl", Label.of([g]), [], superseded=superseded)


# ---------------- 渲染 ----------------

def test_timeline_renderer_merges_and_references():
    units = [unit(0, text="这周"), unit(4, text="定方案。"), unit(10, speaker="me", text="好。"),
             unit(20, item="itm_2", speaker="说话人3", text="我来。")]
    r = TimelineRenderer().render(SegmentDraft(tuple(units)))
    assert len(r.entries) == 3 and r.entries[0]["source"]["locator"] == {"time_ms": [0, 8000]}
    assert r.entries[0]["content"] == [{"type": "audio", "ref": {"blob_id": "b1"}, "time_ms": [0, 8000],
                                        "description": "这周定方案。"}]
    assert r.text.splitlines() == ["[10:00:00] {{p_3}}：这周定方案。", "[10:00:10] {{me}}：好。", "[10:00:20] 说话人3：我来。"]
    assert r.persons == ["p_3", "me"]
    assert [s["locator"]["time_ms"] for s in r.sources] == [[0, 14000], [20000, 24000]]
    assert [s["item_id"] for s in r.sources] == ["itm_1", "itm_2"]
    assert r.label.keys == [G.key] and r.utc_offset == "+08:00"
    flat = TimelineRenderer(merge_speaker=False).render(SegmentDraft(tuple(units[:2])))
    assert len(flat.entries) == 2


def test_draft_key_is_deterministic():
    a = SegmentDraft((unit(0), unit(10)))
    b = SegmentDraft((unit(10), unit(0)))
    assert a.key("obs1") == b.key("obs1") != a.key("obs2")


def test_background_gives_near_segments_in_full_and_far_ones_shorter():
    segs = [segment(f"s{i}", T0 + timedelta(minutes=i), T0 + timedelta(minutes=i + 1), title=f"第{i}段") for i in range(10)]
    for i, x in enumerate(segs):
        x.summary, x.points = f"摘要{i}" + "长" * 40, [f"要点{i}" + "长" * 60]
    full = background_of(segs[:3], "app")
    assert full.index("第0段") < full.index("第1段") < full.index("第2段")   # 按时间排
    assert all(f"摘要{i}" in full and f"- 要点{i}" in full for i in range(3))   # 放得下就都带摘要和要点
    tight = background_of(segs, "app", limit=700)
    assert len(tight) <= 700 + 60
    assert "- 要点9" in tight and "要点0" not in tight and "摘要0" not in tight   # 近的给全，远的只剩标题或从略
    assert tight.index("第8段") < tight.index("第9段")
    assert background_of([], "app") == ""
    assert "更早还有" in background_of(segs, "app", limit=250)


def test_background_never_leaks_a_stricter_segment_into_a_wider_one():
    public, secret = segment("a", T0, T0, title="公开的事", vis="domain"), \
        segment("b", T0 + timedelta(minutes=20), T0 + timedelta(minutes=20), title="银行卡", vis="once")
    assert "银行卡" not in background_of([public, secret], "app") and "公开的事" in background_of([public, secret], "app")
    assert "银行卡" in background_of([public, secret], "once")


def test_section_paths_follow_headings_and_ignore_code():
    texts = ["# 设计\n## 存储\n正文", "```\n# 注释不是标题\n```\n继续讲存储", "### 索引\n正文", "## 队列\n正文", "尾声"]
    assert section_paths(texts) == ["", "设计 > 存储", "设计 > 存储", "设计 > 存储 > 索引", "设计 > 队列"]


def test_source_context_merges_items_and_keeps_only_readable_values():
    def item(payload, source=None):
        return ItemRecord("i", "d", "u", "app", "conversation", "agent.session", "e", "1.0", "1", payload, "app", "declared",
                          "2026-11-10T10:00:00+08:00", "t", "t", source=source)
    got = source_context_of([item({"title": " 重构 ", "context_info": {"cwd": "/w/kristal", "nested": {"a": 1}, "empty": ""}},
                                  {"origin": "claude_code"}),
                             item({"title": "别的", "files": [{"name": "a.pdf"}, {"name": "a.pdf"}],
                                   "context_info": {"cwd": "/other", "git_branch": "main"}})],
                            ["user", None, "assistant", "user"])
    assert got == {"origin": "claude_code", "title": "重构", "file_names": ["a.pdf"],
                   "env": {"cwd": "/w/kristal", "git_branch": "main"}, "roles": ["user", "assistant"]}
    assert source_context_of([item({})], []) == {"roles": []}
    lines = source_lines(got, "研发助手", {"tag": "周报", "deep": {}}, "共 2 段，这是第 1 段")
    assert "- 写入方：研发助手" in lines and "cwd=/w/kristal" in lines and "tag=周报" in lines and "deep" not in lines
    many = [item({"files": [{"name": f"f{i}.pdf"} for i in range(30)],
                  "context_info": {f"k{i}_" + "x" * 80: f"v{i}" for i in range(20)}})]
    bounded = source_context_of(many, [f"r{i}" for i in range(15)])
    assert len(bounded["file_names"]) == 20 and len(bounded["env"]) == 12 and len(bounded["roles"]) == 8
    assert all(len(k) <= 64 for k in bounded["env"])
    s = segment("s_b", T0, T0)
    s.source_context = got
    assert "重构" in s.source_brief and "a.pdf" in s.source_brief and "cwd=/w/kristal" in s.source_brief
    from kristal.domain.observation.model import ObservationState
    assert ObservationState.from_dict({"tiers": {"0": {}}, "media_cache": "bad"}).media_cache == {}


# ---------------- 人物代号 ----------------

def test_person_codec():
    codec = PersonCodec(["p_3", "p_1", "me"], {"p_3": "张总"}, {"p_1": PersonCard("p_1", "林小雨", is_user=True)})
    # 模型只看短代号：长代号 p_3 → P1；图谱里的本人 p_1 → me，名字并到 me 上
    assert "{{me}}：用户本人（故事的主角）；名字：林小雨" in codec.table() and "{{P1}}：名字/称呼：张总" in codec.table()
    assert "p_3" not in codec.table() and "p_1" not in codec.table()
    out = codec.decode("{{P1}}和张总聊起“张总你来一下”，{{P9}}也在，{{p_1}}在场")
    assert out == "{{p_3}}和{{p_3}}聊起“张总你来一下”，某人也在，{{me}}在场"
    assert PersonCodec.codes_in("{{me}} 和 {{p_3}}") == ["me", "p_3"]


def test_person_codec_long_short_round_trip():
    """长代号（共享存储下 p_ + 19 位随机串）给模型前一律换成短代号，输出再换回来；没分配的短代号 → 某人。"""
    long_a, long_b = "p_0mhx3k2a1q7f9c2e4b", "p_0mhx3k2a1q7f9c9zzz"
    codec = PersonCodec([long_a], {long_a: "张三"},
                        {"p_me0000000000000000": PersonCard("p_me0000000000000000", "林小雨", is_user=True)})
    enc = codec.encode_obj({"text": f"{{{{{long_a}}}}}对{{{{{long_b}}}}}说，{{{{p_me0000000000000000}}}}听着",
                            "list": [f"{{{{{long_b}}}}}"]})
    assert enc == {"text": "{{P1}}对{{P2}}说，{{me}}听着", "list": ["{{P2}}"]}
    table = codec.table()
    assert "{{P1}}：名字/称呼：张三" in table and "{{P2}}：身份未知" in table and "p_0" not in table
    assert codec.decode("{{P2}}回了{{P1}}，“张三你别急”，{{P7}}没来") == \
        f"{{{{{long_b}}}}}回了{{{{{long_a}}}}}，“张三你别急”，某人没来"
    assert codec.long("P1") == long_a and codec.long("P7") is None and codec.long(long_b) == long_b
    assert codec.long("p_unknown") is None and codec.long("me") == "me"


# ---------------- 配料表 ----------------

def perm(level, grantee="agent", scope="media/audio", item_ids=None, session_id=None, pid="p"):
    return PermissionRecord(pid, "d", "u1", "glasses", grantee, level, "settings", "t", scope, item_ids, session_id)


def test_judge_group_rules():
    assert judge_group(G, [], ReadContext(REC)) is Decision.ALLOW               # 自己写的 app 密级
    assert judge_group(G, [], ReadContext(AGENT)) is Decision.WITHHELD          # 别人写的 app 密级
    assert judge_group(G, [perm("app")], ReadContext(AGENT)) is Decision.ALLOW  # 权限设置优先
    assert judge_group(G, [perm("deny")], ReadContext(AGENT)) is Decision.NOT_FOUND
    assert judge_group(G, [perm("once")], ReadContext(AGENT)) is Decision.WITHHELD
    assert judge_group(G, [perm("once")], ReadContext(AGENT), frozenset({G.category})) is Decision.ALLOW
    assert judge_group(G, [perm("app", scope=None, item_ids=["itm_1"])], ReadContext(AGENT)) is Decision.WITHHELD
    other = PermissionGroup("watch", "event", "health.heart_rate", "domain")
    assert judge_group(other, [], ReadContext(THIRD)) is Decision.NOT_FOUND     # 没有资格
    sess = PermissionGroup("agent", "conversation", "agent.session", "session", "s1")
    assert judge_group(sess, [], ReadContext(AGENT, session_id="s1")) is Decision.ALLOW
    assert judge_group(sess, [], ReadContext(AGENT, session_id="s2")) is Decision.WITHHELD


def test_visible_labels_and_item_level_blocks():
    once = PermissionGroup("glasses", "media", "recording.call", "once")
    hr = PermissionGroup("watch", "event", "health.heart_rate", "domain")
    labels = {"l1": Label.of([G]), "l2": Label.of([G, once]), "l3": Label.of([G, hr])}
    v = VisibleLabels.compute(labels, [perm("app")], ReadContext(AGENT))
    assert v.readable == {"l1"} and list(v.confirm) == ["l2"] and v.confirm["l2"] == [once]
    assert "l3" not in v.readable and "l3" not in v.confirm  # 助理对手表数据没有资格：整条不存在
    deny, once_ids = item_level_blocks([perm("deny", scope=None, item_ids=["a"]),
                                        perm("once", scope=None, item_ids=["b"]),
                                        perm("deny", grantee="x", scope=None, item_ids=["c"])], ReadContext(AGENT))
    assert deny == {"a"} and once_ids == {"b"}
    assert Label.of([G, once]).label_id("d", "u1") == Label.of([once, G]).label_id("d", "u1")
    assert Label.of([G]).label_id("d", "u1") != Label.of([G]).label_id("d", "u2")
    assert Label.of([G, once]).visibility == "once"
    assert PermissionGroup.parse(once.key) == once


# ---------------- 人生叙事 ----------------

class FakeReader:
    def __init__(self, segments, memories=()):
        self.segs, self.mems = segments, list(memories)

    def segments_on_day(self, key, day):
        return sorted([s for s in self.segs if s.local_day == day], key=lambda s: s.start_at)

    def segments_before(self, key, before, limit):
        return sorted([s for s in self.segs if s.start_at < before], key=lambda s: s.start_at)[-limit:]

    def memories(self, key, memory_type, units):
        return [m for m in self.mems if m.unit in units]

    def material(self, s):
        return f"{s.kind}/{s.subtype}"

    def lines(self, key, segments):
        return {s.observation_id: f"来自 {s.owner_app_id}" for s in segments}

    def persons(self, key, codes):
        return {}

    def life_events(self):
        return None  # 没有事件线：叙事照旧只读段

    def segments_by_ids(self, key, ids, light=False):
        return [s for s in self.segs if s.segment_id in ids]

    def assign_lag(self, key):
        return 10 ** 9, 0  # 都归过事件了


def test_life_timeline_units_and_parents():
    m = LifeTimelineModel()
    late = SegmentChange(1, "s", "add", datetime(2026, 11, 9, 17, tzinfo=UTC), "+08:00")  # 北京时间 11-10 凌晨
    assert m.affected_units([late]) == {"day:2026-11-10"}
    assert m.parents("day:2026-11-10") == {"month:2026-11"} and m.parents("month:2026-11") == {"year:2026"}
    assert m.parents("year:2026") == set()


@pytest.mark.parametrize("offset", ["+08:00", "+00:00", "-08:00", "+05:45", "+14:00", "-12:00"])
def test_life_timeline_days_follow_user_local_calendar(offset):
    """同样的本地作息（前一天 21:00、当天 08:00、23:30），无论用户在哪个时区，挂到的日子、承接的前一天都一样。"""
    tz = timeutil.tz(offset)
    at = lambda d, h, m=0: datetime(2026, 11, d, h, m, tzinfo=tz)  # noqa: E731
    prev = segment("p", at(9, 21), at(9, 22), offset=offset)
    morning = segment("a", at(10, 8), at(10, 9), offset=offset)
    late = segment("b", at(10, 23, 30), at(11, 0, 20), offset=offset)  # 跨零点：挂在开始那天
    m, key = LifeTimelineModel(), UserKey("d", "u1")
    changes = [SegmentChange(i, s.segment_id, "add", s.start_at, offset) for i, s in enumerate([prev, morning, late])]
    assert m.affected_units(changes) == {"day:2026-11-09", "day:2026-11-10"}
    inp = m.gather(key, "day:2026-11-10", FakeReader([prev, morning, late]))
    assert [s.segment_id for s in inp.primary] == ["a", "b"] and [s.segment_id for s in inp.context] == ["p"]
    assert m.gather(key, "day:2026-11-11", FakeReader([prev, morning, late])).empty
    [draft] = m.generate(inp, MockGenerator())
    assert draft.data["period"] == "2026-11-10"


def test_life_timeline_ready_waits_only_for_threads_on_that_day():
    class Reader(FakeReader):
        def __init__(self, obs):
            super().__init__([])
            self.obs = obs

        def open_threads(self, key, day, consumes=None):
            return sum(1 for o in self.obs if o.is_open_on(day) and (consumes is None or consumes(o.kind, o.subtype)))

    from kristal.domain.observation.model import Observation, UnitRef
    rec = Observation("o", "d", "u", "glasses", "media", "audio", "t", "audio",
                      pending=[UnitRef("i", 1, "{}")], tail_days=["2026-11-11"])
    m, key = LifeTimelineModel(), UserKey("d", "u1")
    r = Reader([rec])
    assert m.ready(key, "day:2026-11-10", r)        # 第二天早上的录音还在收：不挡前一天
    assert not m.ready(key, "day:2026-11-11", r)    # 这一天自己的素材线没收完：等
    assert m.ready(key, "month:2026-11", r)
    picky = LifeTimelineModel()
    picky.consumes = lambda kind, subtype: kind == "conversation"  # type: ignore[method-assign]
    assert picky.ready(key, "day:2026-11-11", r)    # 不读的素材不挡


def test_life_timeline_plan_today_is_users_local_date():
    """问题里的“今天”“昨天”按用户现在所在时区的日期理解：同一刻，北京已是 11-11，洛杉矶还是 11-10。"""
    from kristal.domain.memory.base import RecallQuery
    seen = {}

    class Store:
        def of_units(self, *a):
            return []

        def persons(self, key):
            return []

        def plan(self, spec, payload, trace):
            seen["today"] = payload["today"]
            return None

    now = datetime(2026, 11, 11, 3, 0, tzinfo=UTC)
    for off, want in (("+08:00", "2026-11-11"), ("-08:00", "2026-11-10"), ("+14:00", "2026-11-11"),
                      ("-12:00", "2026-11-10")):
        q = RecallQuery(UserKey("d", "u1"), "life_timeline", "昨天干了什么", None, None, 5, {}, (), now,
                        utc_offset=off)
        LifeTimelineModel().plan(q, Store())
        assert seen["today"].startswith(want), (off, seen)


def test_life_timeline_day_and_rollup_with_mock_model():
    m, gen, key = LifeTimelineModel(), MockGenerator(), UserKey("d", "u1")
    prev = segment("s0", T0 - timedelta(days=2), T0 - timedelta(days=2) + timedelta(minutes=5), title="前天的事")
    s1 = segment("s1", T0, T0 + timedelta(minutes=10), title="周会", persons=["p_3", "me"])
    s2 = segment("s2", T0 + timedelta(hours=8), T0 + timedelta(hours=9), title="晚饭", vis="once")
    reader = FakeReader([prev, s1, s2])
    inp = m.gather(key, "day:2026-11-10", reader)
    assert [s.segment_id for s in inp.primary] == ["s1", "s2"] and [s.segment_id for s in inp.context] == ["s0"]
    assert inp.label.visibility == "once" and len(inp.label.groups) == 2  # 配料表 = 全部输入（含承接的摘要）
    [draft] = m.generate(inp, gen)
    assert draft.level == "day" and draft.data["level"] == "day" and draft.data["period"] == "2026-11-10"
    own = [w for s, w in draft.sources if s != "s0"]
    assert draft.data["heat"] == heat(own, 2 / 10) and draft.data["highlights"][0]["segment_id"] == "s1"
    # 承接的段也记进来源（权重 0）：指定条目的 deny / once 按来源找记忆
    assert {s for s, _ in draft.sources} == {"s0", "s1", "s2"} and dict(draft.sources)["s0"] == 0.0 and draft.start_at == T0
    assert m.generate(m.gather(key, "day:2026-11-12", reader), gen) == []  # 没有素材的日子没有节点
    day = MemoryRecord("mem_d", "d", "u1", "life_timeline", "day:2026-11-10", "day", draft.content_template,
                       draft.data, draft.start_at, draft.end_at, "lbl", inp.label, list(draft.sources), 3)
    month = m.gather(key, "month:2026-11", FakeReader([], [day]))
    [md] = m.generate(month, gen)
    assert [c["memory_id"] for c in md.data["children"]] == ["mem_d"] and md.data["heat"] == heat([draft.data["heat"]], 1 / 30) and md.level == "month"
    assert month.label == inp.label  # 上卷的配料表 = 子节点的并集
    # 每一章都是立意 → 落笔 → 修正；修正之后还有去 AI 味的强信号才多一次定点改句（月的 mock 照抄了日的正文）
    assert [c for c in gen.calls if c != "writing.edit"] == ["life_timeline.style", "life_timeline.day", "life_timeline.revise",
                         "life_timeline.style", "life_timeline.rollup", "life_timeline.revise"]
    assert draft.notes["style"] == "work" and draft.notes["review"] == "pass"
    shown = m.present(day, lambda t: t.replace("{{me}}", "我"))
    assert "children" not in shown and shown["level"] == "day"


def test_life_timeline_day_lays_out_parallel_lines():
    """同一个 app 在手机和电脑上同时录音（两条素材线）+ 一条运动记录：先列素材线目录（是什么、来自哪里、怎么读），
    时间线里每段标明属于哪条线、和哪些段同时；同一条线前后相接的段不算同时。"""
    from dataclasses import replace as dc_replace
    from kristal.domain.memory.types.life_timeline.prompts import STYLE_DAY
    seen = {}

    class Gen(MockGenerator):
        def run(self, spec, payload, trace="-"):
            seen.setdefault(spec.stage, spec.render(payload))
            return super().run(spec, payload, trace=trace)

    def on(sid, obs, start, minutes, kind="conversation", subtype="transcript.ambient"):
        s = segment(sid, start, start + timedelta(minutes=minutes))
        return dc_replace(s, observation_id=obs, kind=kind, subtype=subtype, owner_app_id="wearable")

    phone = [on("a1", "obs_phone", T0, 15), on("a2", "obs_phone", T0 + timedelta(minutes=15), 15)]
    laptop = [on("b1", "obs_laptop", T0 + timedelta(minutes=20), 15)]
    run = [on("r1", "obs_watch", T0 - timedelta(hours=2), 40, "document", "note")]
    m, key = LifeTimelineModel(), UserKey("d", "u1")
    m.sources = ("*/*",)   # 这里测的是多条素材线的排布；线上人生叙事目前只读录音场景
    inp = m.gather(key, "day:2026-11-10", FakeReader([*phone, *laptop, *run]))
    assert set(inp.lines) == {"obs_phone", "obs_laptop", "obs_watch"}
    m.generate(inp, Gen())
    text = seen[STYLE_DAY.stage]
    assert "L1 笔记（document/note）" in text and "L2 环境录音转写" in text and "L3 环境录音转写" in text
    assert "怎么读：记下的不一定是对他说的" in text
    assert "[c1 · L1]" in text and "[c2 · L2] 10:00–10:15\n" in text      # a1 和电脑那条不重叠
    assert "[c3 · L2] 10:15–10:30（同时：c4）" in text and "[c4 · L3] 10:20–10:35（同时：c3）" in text


def test_life_timeline_prompt_parse_rejects_bad_output():
    from kristal.domain.memory.types.life_timeline.prompts import DAY
    payload = {"segments": [{"ref": "c1"}]}
    with pytest.raises(ValueError):
        DAY.parse({"title": "", "narrative": "x"}, payload)
    out = DAY.parse({"title": "一天", "narrative": "{{me}}的正文", "weights": {"c1": 3, "c9": 0.5, "c2": "x"},
                     "highlights": ["c1", "c7"], "moments": [{"text": "小事", "refs": ["c1", "zz"]}, {"text": ""}]},
                    payload)
    assert out["weights"] == {"c1": 1.0} and out["highlights"] == ["c1"]
    assert out["moments"] == [{"text": "小事", "refs": ["c1"]}] and out["mood"] == "" and out["themes"] == []


# ---------------- 组合规则、融合 ----------------

def test_recipes_resolve_and_validate():
    reg = MemoryModelRegistry([LifeTimelineModel()])
    r = resolve(None, None, {}, reg)
    assert r.name == "default" and [c.model.memory_type for c in r.types] == ["life_timeline"]
    assert r.types[0].limit == 20 and r.types[0].params.levels == ["day"]
    recipes = {"letter": {"memory_types": ["life_timeline"], "include_segments": True,
                          "types": {"life_timeline": {"limit": 5, "params": {"levels": ["month", "year"]}}}}}
    validate_recipes(recipes, reg)
    r = resolve("letter", None, recipes, reg)
    assert r.include_segments and r.types[0].limit == 5 and r.types[0].params.levels == ["month", "year"]
    for bad in ({"Bad-Name": {}}, {"x": {"memory_types": ["nope"]}}, {"x": {"types": {"life_timeline": {"limit": 0}}}},
                {"x": {"types": {"life_timeline": {"params": {"levels": ["week"]}}}}}):
        with pytest.raises(DomainError) as e:
            validate_recipes(bad, reg)
        assert e.value.code == "schema_invalid"
    for bad_call in (lambda: resolve("missing", None, {}, reg), lambda: resolve(None, ["nope"], {}, reg)):
        with pytest.raises(DomainError) as e:
            bad_call()
        assert e.value.code == "invalid_request"


def test_rrf_fusion():
    fused = RRF(k=60).fuse({"timeline": [Candidate("a", 1), Candidate("b", 2)], "vector": [Candidate("b", 1)]})
    assert [c.memory_id for c in fused] == ["b", "a"] and fused[0].rank == 1


def test_describe_material_merges_contexts():
    s = describe_material("media", "recording.meeting", [{"background": "眼镜 app"}, None,
                                                         {"description": "周会", "focus": ["决定", "决定"]}])
    assert s == "media/recording.meeting（眼镜 app；周会）；关注：决定"


def test_understand_parse_checks_points():
    from kristal.domain.observation.understanding import HARD_POINT_CHARS, HARD_POINTS, UNDERSTAND
    ok = {"title": "t", "summary": "s", "points": [" 一件事 ", "一件事", "", 3, "另一件事"], "tags": ["Kristal", "{{P1}}", "Kristal"]}
    assert UNDERSTAND.parse(ok, {}) == {"title": "t", "summary": "s", "points": ["一件事", "另一件事"], "tags": ["Kristal"]}
    for bad, why in (({"points": []}, "至少写一条"), ({"points": [f"事{i}" for i in range(HARD_POINTS + 1)]}, "最多"),
                     ({"points": ["长" * (HARD_POINT_CHARS + 1)]}, "太长"), ({"summary": ""}, "缺少")):
        with pytest.raises(ValueError, match=why):
            UNDERSTAND.parse({**ok, **bad}, {})


def test_understander_gives_source_and_background_and_decodes_points():
    from kristal.domain.observation.kinds.common import LlmUnderstander
    from kristal.domain.observation.model import RenderedSegment
    from kristal.domain.observation.strategies import UnderstandContext

    class Gen:
        def run(self, spec, payload, trace="-"):
            seen = spec.render(payload)
            assert "cwd=/w" in seen and "p_9" not in seen and "p_8" not in seen   # 模型只看短代号
            assert seen.index("【前情】") < seen.index("【这一段的正文】")
            return spec.parse({"title": "{{P1}}来了", "summary": "{{me}}和{{P1}}", "points": ["{{P1}}告诉{{P2}}要换工作"],
                               "tags": ["换工作"]}, payload)

    seg = RenderedSegment([], "[09:00:00] {{p_9}}：我要换工作", [], ["p_9"], {}, T0, T0, "+08:00", Label.of([]))
    und = LlmUnderstander(Gen(), "observation.understand.audio").understand(
        seg, UnderstandContext("m", "- 环境：cwd=/w", "[11-10 09:00–09:01] {{p_8}}先到了", {}, "-"))
    assert und.title == "{{p_9}}来了" and und.points == ("{{p_9}}告诉{{p_8}}要换工作",) and und.tags == ("换工作",)


def test_understand_parse_never_cuts_a_person_code():
    from kristal.domain.observation.understanding import UNDERSTAND
    out = UNDERSTAND.parse({"title": "t", "points": ["p"], "summary": "a" * 795 + "{{p_0mwap4p3rqxlaeuuuqh}}后面"}, {})
    assert out["summary"].endswith("……") and "{{" not in out["summary"]


def test_render_third_person_and_aliases():
    from kristal.domain.graph.persons import render

    class P:
        def __init__(self, name, confirmed=True, person_type="human"):
            self.name, self.confirmed, self.person_type, self.deleted = name, confirmed, person_type, False

    people = {"me": P("彼得", person_type="user"), "p_1": P("欧文"), "p_2": P(None, confirmed=False)}
    t = "{{me}}对{{p_1}}说，{{p_2}}也在。"
    assert render(t, people.get) == "我对欧文说，某人也在。"
    # 旁观者的第三人称：无论本人是否填了名字，对外统一显示“你”（concepts §6.6）
    assert render(t, people.get, True, {"p_2": "那位老同学"}) == "你对欧文说，那位老同学也在。"
    people["me"] = P(None, person_type="user")
    assert render(t, people.get, True).startswith("你对欧文说")


def test_narrative_style_is_left_to_the_prompt():
    """文风（名词清单、单章序章的长短和引语、主角写法）只由提示词约束，解析时不硬性打回（第 4 版）。"""
    from kristal.domain.memory.types.life_timeline.prompts import DAY, YEAR
    seg = {"ref": "c1", "time": "10:00", "material": "m", "title": "t", "summary": "s"}
    assert DAY.parse({"title": "t", "narrative": "青松把接口一页页过：鉴权、换票、文件上传、记忆写入。", "weights": {}},
                     {"segments": [seg]})["narrative"]
    assert YEAR.parse({"title": "t", "narrative": "{{me}}说“先做出来”。" + "长" * 500}, {"children": [{"ref": "d1"}]})


def test_style_choice_is_validated_and_clamped():
    """立意：写法只能选清单里的；主旨、话题、故事线、段落计划不能缺；定制化要求规整到上限。要素不再必填。"""
    from kristal.domain.memory.types.life_timeline.prompts import STYLE_DAY
    from kristal.domain.memory.types.life_timeline.styles import STYLE_BY_ID, STYLES
    payload = {"segments": [{"ref": "c1"}, {"ref": "c2"}]}
    assert "talk" in STYLE_BY_ID
    ok = {"template": "talk",
          "topics": [{"topic": "a", "refs": ["c1", "c9"], "weight": "主要"}, {"topic": "b", "weight": "随便"}],
          "storylines": [{"line": "线", "weight": "主线", "topics": ["a"]}],
          "plan": [{"role": "开篇", "content": "写 a", "mode": "场景", "length": 99999}, {"content": "写 b"}],
          "custom": {"theme": "主旨", "keep": ["x"] * 9}}
    out = STYLE_DAY.parse(ok, payload)
    assert out["topics"][0]["refs"] == ["c1"] and out["topics"][1]["weight"] == "次要"
    assert [x["mode"] for x in out["plan"]] == ["场景", "概述"] and out["plan"][0]["length"] == 1500
    assert out["custom"]["length"] == 1700 and len(out["custom"]["keep"]) == 5 and "elements" not in out
    for bad in ({**ok, "template": "nope"}, {**ok, "custom": {"theme": ""}}, {**ok, "plan": []}):
        with pytest.raises(ValueError):
            STYLE_DAY.parse(bad, payload)
    assert len({s.id for s in STYLES}) == len(STYLES)
    assert all(s.essence and s.skeleton and s.notice and s.skeleton[-1][0] == "事件结尾" for s in STYLES)
    assert all(f"`{s.id}`" in STYLE_DAY.system for s in STYLES)  # 清单随模板自动生成


def test_review_pass_edit_rewrite():
    from kristal.domain.memory.types.life_timeline.prompts import REVISE, apply_review
    text = "{{me}}开了会。会上定了先上线。他很高兴。"
    p = {"draft": {"title": "t", "narrative": text}}
    edit = REVISE.parse({"decision": "edit", "scores": {"重心": 4, "语言": 2},
                         "edits": [{"origin": "他很高兴。", "rewrite": ""}, {"origin": "不存在的句子。", "rewrite": "x"}]}, p)
    out, info = apply_review(text, edit)
    assert out == "{{me}}开了会。会上定了先上线。" and info == {"review": "edit", "score": 3.0, "edits": "1/2"}
    assert apply_review(text, REVISE.parse({"decision": "pass"}, p))[0] == text
    assert apply_review(text, REVISE.parse({"decision": "rewrite", "narrative": "新的正文"}, p))[0] == "新的正文"
    for bad in ({"decision": "maybe"}, {"decision": "edit", "edits": []}, {"decision": "rewrite", "narrative": ""}):
        with pytest.raises(ValueError):
            REVISE.parse(bad, p)


def test_codec_maps_short_names():
    from kristal.domain.graph.directory import PersonCodec
    codec = PersonCodec(["me", "p_9"], {"p_9": "青松(周明轩)"})
    assert codec.decode("青松说完，周明轩点头") == "{{p_9}}说完，{{p_9}}点头"
    # 转写里的泛称不是名字：人物表里按“身份未知”给，模型才会起身份标签
    generic = PersonCodec(["p_1", "p_2"], {"p_1": "其他", "p_2": "说话人 2"})
    assert all("身份未知" in line for line in generic.table().splitlines()[1:])


def test_rollup_keeps_people_from_child_cast():
    """月、年的人物表要有下级配角速写里的人：否则模型照着写的代号会被当成输入里没有的人，变成“某人”。"""
    from kristal.domain.memory.types.life_timeline.prompts import MONTH

    class Gen:
        def __init__(self):
            self.payloads = []

        def run(self, spec, payload, *, trace="-"):
            if spec is not MONTH:  # 立意、修正：用 mock 的结果
                return spec.parse(spec.mock(payload), payload)
            self.payloads.append(payload)
            return MONTH.parse({"title": "t", "narrative": "{{me}}和{{P1}}一起把事做完。",
                                "cast": [{"person": "{{P1}}", "call": "", "text": "{{P1}}在落代码"}]}, payload)

    m, key = LifeTimelineModel(), UserKey("d", "u")
    day = MemoryRecord("mem_d", "d", "u", "life_timeline", "day:2026-11-09", "day", "{{me}}开会。",
                       {"period": "2026-11-09", "title": "t", "heat": 0.5,
                        "cast": [{"person_id": "p_9", "call": "落代码的工程师", "text": "团队工程师"}]},
                       T0, T0 + timedelta(hours=1), "lbl", Label.of([]), [("seg_1", 0.5)], 1)
    gen = Gen()
    [md] = m.generate(m.gather(key, "month:2026-11", FakeReader([], [day])), gen)
    assert "{{P1}}" in gen.payloads[0]["persons"] and "落代码的工程师" in gen.payloads[0]["persons"]
    assert "p_9" not in str(gen.payloads[0])  # 下级的配角、正文里的长代号都换成了短代号
    assert md.content_template == "{{me}}和{{p_9}}一起把事做完。" and md.data["cast"][0]["person_id"] == "p_9"



def test_heat_is_comparable_between_days_months_years():
    """heat 0–1：看最重要的几项和素材量，不随段数无限增大；日、月、年同一把尺子。"""
    assert heat([], 0) == 0.0
    assert heat([1.0] * 3, 1.0) == 1.0
    assert heat([0.9, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1], 1.0) == heat([0.9, 0.1, 0.1], 1.0)  # 琐碎的段不抬高
    assert 0 <= heat([5, -1], 3) <= 1  # 越界的输入也落在 0–1


# ---------------- 人生叙事的检索规划与切块 ----------------

def test_life_timeline_plan_parse_and_periods():
    from kristal.domain.memory.types.life_timeline.model import paragraphs, units_of_periods
    from kristal.domain.memory.types.life_timeline.plan import parse_plan
    payload = {"today": "2026-11-12 星期四"}
    out = parse_plan({"periods": ["2026-11", "2026-11-08", "2026-12-01", "2026-13", "bad", "2026-11"],
                      "keywords": ["老朋友", "", "海边", "老朋友"], "levels": ["day", "week"]}, payload)
    assert out == {"periods": ["2026-11", "2026-11-08"], "keywords": ["老朋友", "海边"], "levels": ["day"]}
    assert parse_plan({"keywords": ["x"]}, payload)["levels"] == ["day"]  # 没给层级就是日
    with pytest.raises(ValueError):  # 没有可用的周期和关键词：规划失败，退回按时间
        parse_plan({"periods": ["2027-01"], "keywords": []}, payload)
    assert units_of_periods(["2026-11-08"], ["day", "month"]) == ["day:2026-11-08", "month:2026-11"]
    assert len(units_of_periods(["2026-02"], ["day"])) == 28
    assert units_of_periods(["2026"], ["month"])[0] == "month:2026-01" and units_of_periods(["2026"], ["day"]) == []
    parts = paragraphs("短。\n" + "长" * 1700 + "\n\n第三段" + "字" * 100 + "\n尾")
    assert all(len(p) <= 800 for p in parts) and parts[0].startswith("短。") and parts[-1].endswith("尾")


def test_life_timeline_chunks_and_rerank_text():
    from datetime import datetime, timezone
    from kristal.domain.access.labels import Label
    from kristal.domain.memory.model import MemoryRecord
    t = datetime(2026, 11, 10, tzinfo=timezone.utc)
    rec = MemoryRecord("mem_1", "d", "u", "life_timeline", "day:2026-11-10", "day",
                       "{{me}} 开了周会，定下检索方案。" * 10 + "\n晚上去海边散步，想起大学时的面包店梦想。" * 3,
                       {"period": "2026-11-10", "title": "定下方向的一天", "logline": "周会定方案", "mood": "笃定",
                        "themes": ["职业"]}, t, t, "lab", Label(frozenset()), [], 1)
    m = LifeTimelineModel()
    chunks = m.chunks(rec, lambda s: s.replace("{{me}}", "小雨"))
    assert chunks[0].startswith("2026-11-10；定下方向的一天") and len(chunks) >= 2 and "{{" not in "".join(chunks)
    txt = m.rerank_text(rec, lambda s: s, "2")
    assert txt.startswith("2026-11-10《定下方向的一天》") and "海边" in txt


def test_life_timeline_chunk_numbers_stable_across_renderers():
    """写索引（名字换成“某人”）和精排（换成真名）在同一份模板上切块：命中的块号指向同一段；长段落不切断人物代号。"""
    from datetime import datetime, timezone
    from kristal.domain.access.labels import Label
    from kristal.domain.memory.model import MemoryRecord
    from kristal.domain.memory.types.life_timeline.model import paragraphs
    t = datetime(2026, 11, 10, tzinfo=timezone.utc)
    body = "\n".join(["{{p_1}} 说话了。" * 4, "海边那天，{{p_1}} 和 {{me}} 聊起面包店。" * 3, "{{p_1}}" * 300])
    rec = MemoryRecord("mem_1", "d", "u", "life_timeline", "day:2026-11-10", "day", body,
                       {"period": "2026-11-10", "title": "t", "logline": "l"}, t, t, "lab", Label(frozenset()), [], 1)
    m = LifeTimelineModel()
    short = m.chunks(rec, lambda s: s.replace("{{p_1}}", "某人"))
    long_ = m.chunks(rec, lambda s: s.replace("{{p_1}}", "一个名字非常非常长的人"))
    assert len(short) == len(long_)
    hit = next(i for i, c in enumerate(short) if "海边" in c)  # 语义命中的块号（第 0 块是标题块）
    assert hit >= 1 and "海边" in long_[hit] and "海边" in m.rerank_text(rec, lambda s: s, str(hit))
    assert all(p.count("{{") == p.count("}}") for p in paragraphs(body))


# ---------------- 人物订正的纯规则 ----------------

def test_apply_attributions_codes_and_corrections():
    """说话人以归属表为准：写入时的归属只换代号（段身份不变）；用户订正的才改变段的身份；归属给本人的写成 me。"""
    from datetime import datetime, timezone
    from kristal.domain.access.labels import PermissionGroup
    from kristal.domain.graph.persons import AttributionRecord
    from kristal.domain.graph.reassign import apply_attributions, rewrite_items
    from kristal.domain.observation.model import Unit
    t = datetime(2026, 11, 10, tzinfo=timezone.utc)
    g = PermissionGroup("rec", "media", "recording.meeting", "app")

    def unit(loc, speaker):
        return Unit("itm_1", 1, loc, t, None, ({"type": "text", "text": "x"},), g, "+08:00", t, speaker=speaker,
                    speaker_name="说话人3" if speaker == "说话人3" else None)

    def attr(loc, pid, source):
        return AttributionRecord("a", "itm_1", loc, "speaker", pid, source, None, None, "d", "u", 1, "")

    units = [unit({"time_ms": [0, 4000]}, "p_3"), unit({"time_ms": [5000, 9000]}, "说话人3"),
             unit({"time_ms": [10000, 12000]}, "p_3"), unit({"time_ms": [13000, 15000]}, "p_3")]
    attrs = [attr({"time_ms": [0, 4000]}, "p_3", "imported"), attr({"time_ms": [5000, 9000]}, "p_x", "inferred"),
             attr({"time_ms": [10000, 12000]}, "p_lisi", "user"), attr({"time_ms": [13000, 15000]}, "p_me", "user")]
    out = apply_attributions(units, attrs, "p_me")
    assert [u.speaker for u in out] == ["p_3", "p_x", "p_lisi", "me"]
    assert [u.rev for u in out] == ["1", "1", "1@p_lisi", "1@me"]          # 只有订正过的改变身份
    assert out[1].speaker_name == "说话人3" and out[2].speaker_name is None   # 显示名留作线索
    assert out[3].role == "user"
    # 订正成和转写一样的人：身份不变
    same = apply_attributions([units[0]], [attr({"time_ms": [0, 4000]}, "p_3", "user")], "p_me")
    assert same[0].rev == "1"
    # 要重写的原文：被改的话所在的 + 同段合并的段的来源 + 调用方另给的
    moved = [attr({"time_ms": [0, 1]}, "p_3", "user")]
    assert rewrite_items(moved, {"seg_a": ["itm_2"]}, ["itm_3"]) == {"itm_1", "itm_2", "itm_3"}
