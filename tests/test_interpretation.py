"""画像的第二层：解读（concepts §8.8、internals/profile.md §7）。

覆盖：抽象（分层、指纹、最短间隔、分指纹）；频控；来信的取材和证据不足时留空；真实使用链路（内存存储 + 假时钟 + mock 模型）：
画像写成 → 投解读任务 → 写在快照那一天、对本人说“你” → 第一层的输入里永远没有解读（单向）→ 人物接口、快照接口带解读 →
画像清空时解读一并删掉 → 一项模型失败时别的项照常写入、重试时写过的项跳过；记忆类型的供料。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from kristal.api.common import Caller
from kristal.api.graph.persons import SnapshotsListRequest
from kristal.domain.graph.interpretation.base import Brief, InterpretationPiece, PieceState, levels
from kristal.domain.graph.interpretation.letter import Letter
from kristal.domain.graph.interpretation.registry import PIECES, STAGES
from kristal.domain.graph.repositories import ProfileSnapshot
from kristal.domain.memory.base import InterpretationMaterial, ProfileSubject
from kristal.domain.memory.model import UserKey
from kristal.domain.ports import GenerationError

import test_profiles
from test_profiles import me_id, recording, repo, talk, write

env = test_profiles.env   # 复用画像测试的环境（内存存储 + 假时钟 + mock 模型）

AS = Caller("assistant", "demo", "u_alice", None, "aksk")
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def v(x):
    """Sources 给的是画像各项的内容本身（不带元数据）。"""
    return x


@dataclass
class FakeSources:
    """Sources 的假实现：直接给几版画像、信号和材料。"""
    as_of: date = date(2026, 11, 20)
    is_user: bool = True
    snaps: list = field(default_factory=list)            # [(日期, {项: 内容})]，最后一版是当前
    sign_rows: list = field(default_factory=list)
    materials: dict = field(default_factory=dict)
    past: dict = field(default_factory=dict)

    def profile(self, keys=None):
        cur = self.snaps[-1][1] if self.snaps else {}
        return {k: x for k, x in cur.items() if keys is None or k in keys}

    def versions(self, keys, months):
        return [(d, {k: x for k, x in vals.items() if k in keys}) for d, vals in self.snaps]

    def recent(self, keys, days):
        return []

    def signs(self, kinds=None):
        return [s for s in self.sign_rows if kinds is None or s["kind"] in kinds]

    def material(self, kind):
        return self.materials.get(kind, [])

    def history(self, key, n):
        return self.past.get(key, [])[:n]


# ---------------------------------------------------------------- 抽象

def test_pieces_are_layered_by_dependency():
    assert [[p.key for p in level] for level in levels(PIECES)] == [["letter"]]
    assert STAGES == ("person.interpret.letter",)

    class Dependent(InterpretationPiece):
        key, label, stage, after = "dep", "依赖项", "person.interpret.dep", ("letter",)

        def brief(self, src, done):
            return None

        def spec(self):
            return Letter().spec()

    assert [[p.key for p in level] for level in levels([*PIECES, Dependent()])] == [
        ["letter"], ["dep"]
    ]


def test_due_by_fingerprint_interval_and_marks():
    class Weekly(Letter):
        every = timedelta(days=7)

    g = Weekly()
    brief = Brief.of({"blocks": [["a", "x"]]}, marks={"events": ["e1"]})
    assert g.due(brief, None, NOW), "没跑过就跑"
    same = PieceState("旧", run_at="2026-11-19T12:00:00+00:00", fingerprint=brief.fingerprint, marks=dict(brief.marks))
    assert not g.due(brief, same, NOW), "素材没变不跑"
    other = Brief.of({"blocks": [["a", "y"]]}, marks={"events": ["e1"]})
    assert not g.due(other, same, NOW), "素材变了，但没到 7 天的最短间隔"
    assert g.due(other, same, NOW + timedelta(days=7)), "满 7 天就跑"
    urgent = Brief.of({"blocks": [["a", "y"]]}, marks={"events": ["e1", "e2"]})
    assert g.due(urgent, same, NOW), "分指纹变了，不用等满 7 天"
    assert Letter().due(Brief.of({"blocks": [["a", "z"]]}), same, NOW), "来信按素材判断没有间隔（频控在 hold）"


def test_letter_hold_is_off_by_default():
    fresh = PieceState("信", updated_at=NOW.isoformat(), based_on="2026-11-20")
    assert Letter().hold(None, NOW.isoformat(), "2026-11-20", NOW) == ""
    assert Letter().hold(fresh, NOW.isoformat(), "2026-11-20", NOW) == "", "不配就和以前一样：同一天可以重写"


def test_letter_hold_first_letter_and_interval():
    lt = Letter(12, 20)
    seen = "2026-11-20T21:00:00+08:00"   # 用户当地 21:00 第一次使用
    at = lambda s: datetime.fromisoformat(s)  # noqa: E731
    assert lt.hold(None, seen, "2026-11-20", at("2026-11-20T23:30:00+08:00")), "当晚只有一小时素材：不写"
    assert lt.hold(None, seen, "2026-11-21", at("2026-11-21T08:59:59+08:00"))
    assert not lt.hold(None, seen, "2026-11-21", at("2026-11-21T01:00:00+00:00")), "正好满 12 小时；按时刻比，和时区写法无关"
    last = PieceState("信", updated_at="2026-11-21T11:00:00+08:00", run_at="2026-11-22T06:00:00+08:00", based_on="2026-11-21")
    assert lt.hold(last, seen, "2026-11-22", at("2026-11-22T06:59:59+08:00"))
    assert not lt.hold(last, seen, "2026-11-22", at("2026-11-22T07:00:00+08:00")), "从写成的时间算，不从最近一次调模型算"
    assert lt.hold(last, seen, "2026-11-21", at("2026-11-23T11:00:00+08:00")), "补传让同一天的画像又更新：不覆盖已有的信"
    assert not Letter(12, 0).hold(last, "2026-11-21T10:00:00+08:00", "2026-11-21", at("2026-11-21T11:01:00+08:00")), \
        "写过信就不看首封门槛"


def test_piece_contract_is_generic():
    """加一项解读只要实现 brief 和 spec：编排对任何子类都一样。"""
    class Tiny(InterpretationPiece):
        key, label, stage = "tiny", "小", "person.interpret.tiny"

        def brief(self, src, done):
            return Brief.of({"blocks": [["x", "1"]]})

        def spec(self):
            return Letter().spec()

    t = Tiny()
    assert t.due(t.brief(None, {}), None, NOW) and t.finish({"text": " 你好 "}, None) == ("你好", "")


# ---------------------------------------------------------------- 取材

def test_moment_gives_natural_time_holidays_and_solar_terms():
    from kristal.domain.graph.interpretation.moment import moment
    m = moment(datetime(2026, 2, 18, 7, 5))
    assert "2026 年 2 月 18 日，星期三，农历正月初二" in m and "早上 7 点 5 分" in m
    assert "昨天是春节" in m and "距离元宵节还有一周多(3 月 3 日，星期二，13 天)" in m and "今天就是雨水" in m
    assert "情人节过去了 4 天" in m and "复活节" in m
    m = moment(datetime(2026, 10, 24, 21, 0))
    assert "星期六(周末)" in m and "晚上 9 点左右" in m and "距离万圣节还有一周(10 月 31 日，星期六，7 天)" in m
    assert "重阳节过去了 6 天" in m and "昨天是霜降" in m
    m = moment(datetime(2026, 2, 14, 23, 30))
    assert "今天就是情人节" in m and "距离除夕还有 2 天" in m and "深夜" in m


def test_piece_state_keeps_the_outline():
    st = PieceState("正文", outline="大纲", note="引文")
    assert PieceState.load(st.dump()) == st and "outline" not in PieceState("正文").dump()


def test_letter_reads_recent_days_and_people():
    lt = Letter()
    assert lt.brief(FakeSources(snaps=[("2026-11-20", {"core": v("A")})]), {}) is None, "画像太单薄：留空"
    mbti = {"type": "INTJ", "axes": [{"axis": "EI", "pick": "I"}, {"axis": "SN", "pick": "N"},
                                     {"axis": "TF", "pick": "T"}, {"axis": "JP", "pick": "J"}]}
    src = FakeSources(
        snaps=[("2026-11-20", {"core": v("内核"), "situation": v("处境"), "tension": v("张力"), "mbti": v(mbti),
                               "stress_index": v({"score": 70, "level": "压力较大"})})],
        materials={
            "recent_days": [InterpretationMaterial("recent_days", "最近几天的真实生活现场与细节", "[2026-11-20《加班夜》]\n- 生活瞬间：在工位热了盒饭")],
            "recent_people": [InterpretationMaterial("recent_people", "近期互动的身边人", "- {{p_3}}（同事）：一起核对方案")],
        },
        past={"letter": [PieceState("见字如面。昨天你……", based_on="2026-11-19", note="苏轼《定风波》一蓑烟雨任平生",
                                    outline="从加班那晚说起，落到别急")]},
    )
    b = lt.brief(src, {})
    blocks = dict(b.payload["blocks"])
    assert "在工位热了盒饭" in blocks["最近几天的真实生活现场与瞬间"]
    assert "一起核对方案" in blocks["近期互动的身边人"]
    assert "INTJ(EI=I、SN=N、TF=T、JP=J)" == blocks["MBTI(帮助你理解用户)"]
    used = blocks["最近几封信的大纲、引文和开头(内容、引文都不要重复，开头换一种方式)"]
    assert "一蓑烟雨任平生" in used and "从加班那晚说起" in used and "开头：见字如面。昨天你……" in used and "2026-11-19" in used
    assert b.fingerprint == lt.brief(replace(src, past={}), {}).fingerprint, "指纹不算往期的信"
    assert "70（压力较大）" in blocks["用户的当下处境和状态"]


def test_prompts_keep_the_output_protocol():
    """提示词的措辞改动要附评测结果（AGENTS.md §4.1），这里只守协议：输出示例是合法 JSON、字段和 parse / finish 对得上、
    称呼写“你”、没有破折号。"""
    import json
    fields = {"letter": ["outline", "quote", "text"]}
    for piece in PIECES:
        system = piece.spec().system
        example = json.loads(system[system.rfind("{"):system.rfind("}") + 1])
        assert list(example) == fields[piece.key], piece.key
        assert "反巴纳姆" in system and "\"你\"" in system and "——" not in system, piece.key
        assert "kristal" not in system.lower(), f"{piece.key} 不能写死平台品牌名，避免污染下游调用方"
        assert piece.spec().parse({"text": ""}, {})["text"] == "", "text 可以是空串：证据不足"


# ---------------------------------------------------------------- 真实使用链路

def interp(svc, pid):
    return repo(svc).latest_interpretation("demo", "u_alice", pid)


def test_profile_written_triggers_interpretation_on_the_snapshot_day(env):
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    me = me_id(svc)
    r = interp(svc, me)
    assert r is not None and r.as_of == "2026-11-10"
    assert gen.calls.count("person.interpret.letter") == 1, "画像写成后写一封信"
    assert r.interpretation["letter"]["value"].startswith("mock 人生来信：你") and "{{me}}" not in str(r.interpretation)
    assert r.interpretation["letter"]["note"] == "mock 引文" and r.interpretation["letter"]["based_on"] == "2026-11-10"
    payload = gen.of("person.interpret.letter")[0]
    assert payload["now"].startswith("今天是 ") and "节气：" in payload["now"], "调模型时给此刻（用户时区）"
    assert Letter().spec().render(payload).startswith("[此刻]\n今天是 ")
    assert interp(svc, "p_3") is None, "第一期只给本人写"
    assert [t for t, _ in queue.sent if t.name == "person.interpret"][0].dedup == f"interpret:demo:u_alice:{me}"


def test_first_layer_never_sees_the_second_layer(env):
    """单向：第一层（画像）的模型输入、叙事取画像当背景时，都没有解读的内容。"""
    svc, clock, queue, gen = env
    write(svc, recording("r1", 0, texts=talk("10 日")))
    queue.run_until_idle()
    assert interp(svc, me_id(svc)) is not None
    write(svc, recording("r2", 1, texts=talk("11 日")))
    queue.run_until_idle()
    later = [p for n, p in gen.payloads if n.startswith("person.profile") or n.startswith("life_timeline")]
    assert later and not any("人生来信" in str(p) for p in later)
    assert "letter" not in str(repo(svc).get_many("demo", "u_alice", [me_id(svc)])[me_id(svc)].profile)


def test_person_and_snapshot_apis_return_the_interpretation(env):
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    me = me_id(svc)
    person = svc.persons.get(AS, me)["person"]
    assert set(person["interpretation"]) == {"letter"}, "没有内容的项不返回；没有顶层的 as_of（各项来自哪天看 based_on）"
    assert person["interpretation"]["letter"]["based_on"] == "2026-11-10"
    assert person["interpretation"]["letter"]["value"].startswith("mock 人生来信") and "note" not in person["interpretation"]["letter"]
    snaps = svc.persons.snapshots_list(AS, SnapshotsListRequest(person_ids=[me]))["snapshots"]
    assert snaps[-1]["interpretation"]["letter"]["based_on"] == "2026-11-10"
    assert "interpretation" not in svc.persons.get(AS, "p_3")["person"]


def test_clearing_the_profile_clears_the_interpretation(env):
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    me = me_id(svc)
    svc.ctx.person_interpretations.profile_written("demo", "u_alice", me, "user", None, "t")
    assert interp(svc, me) is None


def test_unchanged_material_writes_nothing_and_failures_retry_only_the_failed_piece(env):
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    me, pi = me_id(svc), svc.ctx.person_interpretations
    n = gen.calls.count("person.interpret.letter")
    assert pi.run("demo", "u_alice", me, "t") is False and gen.calls.count("person.interpret.letter") == n, "画像没变：不重写"
    # 画像又出了一版（这里直接改快照），来信这一次失败：别的项照常写，抛出交给任务重试
    s = repo(svc).snapshots_at("demo", "u_alice", [me], "2026-11-10")[me]
    profile = {**s.profile, "core": {"value": "新的内核", "source": "inferred", "updated_at": "2026-11-11T00:00:00+08:00"}}
    repo(svc).put_snapshot(ProfileSnapshot(me, "2026-11-11", "demo", "u_alice", profile, "daily", None, "x"))
    orig = gen.run

    def broken(spec, payload, *, trace="-"):
        if spec.name == "person.interpret.letter":
            raise GenerationError("超时")
        return orig(spec, payload, trace=trace)
    gen.run = broken
    with pytest.raises(GenerationError):
        pi.run("demo", "u_alice", me, "t")
    gen.run = orig
    assert interp(svc, me).as_of == "2026-11-10", "全都没写成，不另存一份一样的"
    assert pi.run("demo", "u_alice", me, "t") is True
    assert interp(svc, me).as_of == "2026-11-11"


def test_letter_cadence_skips_before_reading_material_and_resumes_on_the_next_profile(env, monkeypatch):
    """频控在任务里生效：没满门槛 / 间隔时不取材、不调模型、不写库；条件满足后，画像下一次更新就写。"""
    from kristal.domain.graph.interpretation.registry import build_pieces
    svc, clock, queue, gen = env
    pi = svc.ctx.person_interpretations
    pi.pieces = build_pieces(12, 20)
    seen = repo(svc).me("demo", "u_alice").created_at
    now = {"t": datetime.fromisoformat(seen) + timedelta(hours=1)}
    monkeypatch.setattr("kristal.application.graph.interpretation.service.timeutil.now", lambda: now["t"])
    calls = lambda: gen.calls.count("person.interpret.letter")  # noqa: E731
    briefs = []
    orig = Letter.brief
    monkeypatch.setattr(Letter, "brief", lambda self, src, done: briefs.append(1) or orig(self, src, done))

    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    me = me_id(svc)
    assert [t for t, _ in queue.sent if t.name == "person.interpret"], "投递照旧"
    assert calls() == 0 and not briefs and interp(svc, me) is None, "首封没满 12 小时"

    now["t"] += timedelta(hours=13)
    _bump(svc, me, "2026-11-11", "第二天")
    assert pi.run("demo", "u_alice", me, "t") is True and calls() == 1
    first = interp(svc, me).interpretation["letter"]

    now["t"] += timedelta(hours=5)
    _bump(svc, me, "2026-11-11", "当天又更新")
    n = len(briefs)
    assert pi.run("demo", "u_alice", me, "t") is False and calls() == 1 and len(briefs) == n
    now["t"] += timedelta(hours=14)
    _bump(svc, me, "2026-11-12", "第三天早上")
    assert pi.run("demo", "u_alice", me, "t") is False and calls() == 1, "19 小时，没满 20"
    assert interp(svc, me).interpretation["letter"] == first, "跳过不动已有的信"

    now["t"] += timedelta(hours=1)
    assert pi.run("demo", "u_alice", me, "t") is True and calls() == 2
    assert [r.as_of for r in repo(svc).interpretations("demo", "u_alice", [me])] == ["2026-11-11", "2026-11-12"]


def test_letter_cadence_settings_reach_the_pieces():
    from pydantic import ValidationError
    from kristal.starter.config import Settings
    from kristal.starter.runtime import build_runtime
    from kristal.starter.infra import Infra
    base = dict(_env_file=None, storage="memory", llm_provider="mock", interpretation_enabled=True)
    s = Settings(**base)
    assert (s.letter_first_min_hours, s.letter_min_interval_hours) == (0, 0)
    rt = build_runtime(Settings(**base, letter_first_min_hours=12, letter_min_interval_hours=20), Infra(), "http://t")
    (piece,) = rt.services.ctx.person_interpretations.pieces
    assert (piece.first_min, piece.min_interval) == (timedelta(hours=12), timedelta(hours=20))
    with pytest.raises(ValidationError):
        Settings(**base, letter_min_interval_hours=-1)


# ---------------------------------------------------------------- 人生叙事的供料

def test_recent_days_and_recent_people_supply_grounded_slices():
    from kristal.domain.graph.directory import PersonCard
    from kristal.domain.memory.types.life_timeline.model import LifeTimelineModel
    from kristal.domain.memory.types.social_graph.clues import SocialClue
    from kristal.domain.memory.types.social_graph.model import SocialGraphModel
    from kristal.domain.models import ClueMode

    lt = object.__new__(LifeTimelineModel)
    lt.memory_type = "life_timeline"
    day_recs = [
        SimpleNamespace(
            unit="day:2026-11-19",
            content_template="正文",
            data={
                "period": "2026-11-19", "title": "加班调手表", "mood": "专注", "logline": "排查手表续航",
                "beats": [{"text": "上午排查手表 50 分钟掉电 13%"}],
                "moments": [{"text": "中午在工位和同事分热盒饭"}],
            },
        )
    ]
    lt_reader = SimpleNamespace(memories=lambda key, t, units: [r for r in day_recs if r.unit in units])
    got_days = lt.interpretation_material(UserKey("demo", "u_alice"), ProfileSubject("p_me", frozenset({"me"}), True),
                                          "recent_days", date(2026, 11, 20), lt_reader)
    assert got_days is not None and "上午排查手表 50 分钟掉电 13%" in got_days.text and "中午在工位和同事分热盒饭" in got_days.text

    sg = object.__new__(SocialGraphModel)
    sg.memory_type = "social_graph"
    clues = [
        SocialClue("seg_1", "p_3", "demo", "u_alice", date(2026, 11, 19), 1000, ClueMode.DIRECT,
                   "{{me}}与{{p_3}}核对合同条款", {"quotes": ["最多接受一小时"]}, 0.8, True, "lbl_1", 1000),
    ]
    sg_repo = SimpleNamespace(clues_of_user=lambda d, u: clues)
    sg_reader = SimpleNamespace(
        social_graph=lambda: sg_repo,
        persons=lambda key, pids: {"p_3": PersonCard("p_3", "妮娜", relation_to_user="同事")},
        memories=lambda key, t, units: [SimpleNamespace(data={"person_id": "p_3", "relation_to_user": "同事", "relation_status": "并肩攻坚"})],
    )
    got_people = sg.interpretation_material(UserKey("demo", "u_alice"), ProfileSubject("p_me", frozenset({"me"}), True),
                                            "recent_people", date(2026, 11, 20), sg_reader)
    assert got_people is not None and "{{p_3}}（同事 · 并肩攻坚，2026-11-19）" in got_people.text and "最多接受一小时" in got_people.text


def _bump(svc, me, day, core):
    """画像出了新的一版（直接写快照）：来信的素材变了，下一次会重新调模型。"""
    s = repo(svc).snapshots_at("demo", "u_alice", [me], "9999-12-31")[me]
    profile = {**s.profile, "core": {"value": core, "source": "inferred", "updated_at": f"{day}T20:00:00+08:00"}}
    repo(svc).put_snapshot(ProfileSnapshot(me, day, "demo", "u_alice", profile, "daily", None, "x"))


def _letter(gen, text):
    gen.overrides["person.interpret.letter"] = {"outline": "", "quote": "", "text": text}


def test_empty_never_overwrites_and_empty_days_leave_no_row(env):
    """同一天来信三次：空、有、空 → 这一天留的是第二次的；全是空的日子没有记录；GET 返回各项最近一次写出的；
    snapshots:list 每天只有当天写出的，往期不重复。"""
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    me, pi = me_id(svc), svc.ctx.person_interpretations
    first = interp(svc, me).interpretation["letter"]
    # 11-11：画像更新了，来信这次没写出新内容 → 11-11 没有记录，GET 还是 11-10 那封
    _bump(svc, me, "2026-11-11", "第一版")
    _letter(gen, "")
    assert pi.run("demo", "u_alice", me, "t") is False
    assert [r.as_of for r in repo(svc).interpretations("demo", "u_alice", [me])] == ["2026-11-10"]
    got = svc.persons.get(AS, me)["person"]["interpretation"]["letter"]
    assert got["based_on"] == "2026-11-10" and got["value"] == first["value"]
    # 素材没再变：不会因为上次没写出就反复调模型
    n = gen.calls.count("person.interpret.letter")
    pi.run("demo", "u_alice", me, "t")
    assert gen.calls.count("person.interpret.letter") == n
    # 同一天又更新两次：第二次写出了，第三次又没写出 → 11-11 留第二次的
    _bump(svc, me, "2026-11-11", "第二版")
    _letter(gen, "11 日写成的一封信")
    assert pi.run("demo", "u_alice", me, "t") is True
    written = interp(svc, me).interpretation["letter"]
    _bump(svc, me, "2026-11-11", "第三版")
    _letter(gen, "")
    pi.run("demo", "u_alice", me, "t")
    row = repo(svc).interpretations("demo", "u_alice", [me], "2026-11-11", "2026-11-11")[0]
    assert row.interpretation["letter"]["value"] == "11 日写成的一封信", "空串不覆盖有内容的"
    assert row.interpretation["letter"]["updated_at"] == written["updated_at"]
    assert svc.persons.get(AS, me)["person"]["interpretation"]["letter"]["value"] == "11 日写成的一封信"
    # 11-12：画像更新了，解读没写出 → 快照照常有，这一天没有 interpretation；GET 仍是 11-11 那封
    _bump(svc, me, "2026-11-12", "第四版")
    pi.run("demo", "u_alice", me, "t")
    snaps = {x["as_of"]: x for x in svc.persons.snapshots_list(AS, SnapshotsListRequest(person_ids=[me]))["snapshots"]}
    assert snaps["2026-11-10"]["interpretation"]["letter"]["value"] == first["value"]
    assert snaps["2026-11-11"]["interpretation"]["letter"]["value"] == "11 日写成的一封信"
    assert "interpretation" not in snaps["2026-11-12"], "画像更新了、解读没写出：这一天只有画像"
    assert all(x["interpretation"]["letter"]["based_on"] == d for d, x in snaps.items() if "interpretation" in x), \
        "每一天只出当天写成的，往期不重复"
    assert svc.persons.get(AS, me)["person"]["interpretation"]["letter"]["based_on"] == "2026-11-11"


def test_current_interpretation_takes_the_latest_day_and_ignores_retired_items(env):
    """GET 取最近一次写出内容的那一天；存量行里已下线的项（growth）不返回，也不影响读取。"""
    from kristal.domain.graph.repositories import InterpretationRecord
    svc, clock, queue, gen = env
    me = me_id(svc)
    item = lambda text, day: {"value": text, "updated_at": f"{day}T22:00:00+08:00", "run_at": "", "fingerprint": "f",  # noqa: E731
                              "based_on": day}
    repo(svc).put_interpretation(InterpretationRecord(me, "2026-11-15", "demo", "u_alice",
                                                      {"growth": item("15 日的成长", "2026-11-15"),
                                                       "letter": item("15 日的信", "2026-11-15")}, "x", "x"))
    repo(svc).put_interpretation(InterpretationRecord(me, "2026-11-20", "demo", "u_alice",
                                                      {"letter": item("20 日的信", "2026-11-20")}, "x", "x"))
    got = svc.persons.get(AS, me)["person"]["interpretation"]
    assert {k: (v["value"], v["based_on"]) for k, v in got.items()} == {
        "letter": ("20 日的信", "2026-11-20")}
    snaps = svc.persons.snapshots_list(AS, SnapshotsListRequest(person_ids=[me]))["snapshots"]
    assert "growth" not in str(snaps)
    assert all("fingerprint" not in v and "run_at" not in v for v in got.values()), "内部字段不对外返回"
