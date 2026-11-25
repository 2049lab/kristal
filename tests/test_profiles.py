"""人物画像（concepts §8.7）：两层——底层信号、上层几项；一种调用。

覆盖：提示词（写法、解析、长短代号）；信号的规则（按天替换、封顶、合并）；
真实使用链路（内存存储 + 假时钟 + mock 模型）：录音 → 日叙事 → 本人和说话够多的配角更新画像（材料是叙事全文 + 他在场的段的
现场记录）→ 同一天重跑不重复 → 隔天叙事用前一天的画像当背景 → 补传更早的日子不用之后的画像 → 说话太少的人、路人不写 →
用户改过的项不被覆盖（含生成期间用户改了的竞态）→ 订正后那天的信号跟着改（话被改走的人清掉）→ 合并后重新蒸馏 → 用户隔离。
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mem_server.api.capture.items import ItemsBatchRequest
from mem_server.api.common import Caller
from mem_server.api.graph.persons import MergeRequest, PersonPatchRequest
from mem_server.application.container import build_services
from mem_server.domain.graph import profile as prof
from mem_server.domain.graph.directory import PersonCard, PersonCodec
from mem_server.domain.graph.profile_prompts import spec_for
from mem_server.domain.observation.kinds.common import GapDurationSegmentation
from mem_server.infrastructure.llm.mock import MockGenerator
from mem_server.infrastructure.tasks.local import LocalTaskQueue, ManualClock

BEIJING = timezone(timedelta(hours=8))  # 发生时间写成用户当地（北京）的偏移，不用 Z
ROOT = Path(__file__).resolve().parents[1]
REC = Caller("recorder", "demo", "u_alice", None, "aksk")
AS = Caller("assistant", "demo", "u_alice", None, "aksk")
REC_BOB = Caller("recorder", "demo", "u_bob", None, "aksk")
START = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)   # 新加坡 10:00


class Spy(MockGenerator):
    """mock 模型 + 记下每次调用的 (提示词名, 输入)。"""

    def __init__(self):
        super().__init__()
        self.payloads: list[tuple[str, dict]] = []
        self.before = None   # 生成前的钩子：模拟生成期间别的请求改了数据

    def run(self, spec, payload, *, trace="-"):
        self.payloads.append((spec.name, payload))
        if self.before is not None:
            self.before(spec, payload)
        return super().run(spec, payload, trace=trace)

    def of(self, prefix):
        return [p for n, p in self.payloads if n.startswith(prefix)]


@pytest.fixture()
def env():
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    gen = Spy()
    svc = build_services(ROOT / "mock_data", "http://test", pipeline=True, clock=clock, queue=queue, generator=gen,
                         segmentation=GapDurationSegmentation(gap=300, max_duration=900, silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30)
    return svc, clock, queue, gen


def recording(ext, day_offset=0, minute=0, speakers=(("s1", {"person_id": "p_3", "name": "张三"}),),
              texts=("这周把检索方案定下来。", "我倾向混合检索。"), user="u_alice"):
    at = (START + timedelta(days=day_offset, minutes=minute)).astimezone(BEIJING).isoformat()
    ids = [s for s, _ in speakers] + ["me"]
    segs = [{"time_ms": [i * 5000, i * 5000 + 4000], "sender": {"id": ids[i % len(ids)]}, "text": t}
            for i, t in enumerate(texts)]
    return {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "recording.meeting",
            "external_id": ext, "thread_id": f"t-{ext}", "occurred_at": at, "payload": {
                "media_type": "audio", "ref": {"blob_id": "blob_101" if user == "u_alice" else "blob_201"},
                "participants": [{"id": s, **p} for s, p in speakers] + [{"id": "me", "role": "user"}],
                "transcript": {"segments": segs}}}


def write(svc, *items, caller=REC):
    return svc.items.write_batch(caller, ItemsBatchRequest(items=list(items)))["results"]


def repo(svc):
    return svc.ctx.people.repo


def me_id(svc, user="u_alice"):
    return svc.ctx.people.ensure_me("demo", user).person_id


def three_texts(day):
    return (f"{day} 我们把检索方案定下来。", f"{day} 我倾向混合检索。", f"{day} 那就先做关键词召回。")


# ---------------------------------------------------------------- 纯规则

def test_prompt_parse_keeps_registered_dims_and_signs():
    spec = spec_for(False)
    p = {"dims": [{"key": "core"}, {"key": "arc"}]}
    out = spec.parse({"signs": [{"kind": "选择", "what": "{{P1}}当面说排期排不下"}, "坏的"], "core": "一段话",
                      "tension": "锁定的，不在 dims 里", "nope": "未登记", "check": "…"}, p)
    # 只认给了的项：没给的 arc 照旧（不改也是一种选择）
    assert out == {"values": {"core": "一段话"}, "signs": [{"kind": "选择", "what": "{{P1}}当面说排期排不下"}], "unknown": []}
    with pytest.raises(ValueError):
        spec.parse({"core": "没有 signs"}, p)
    assert spec.parse({"signs": []}, p) == {"values": {}, "signs": [], "unknown": []}   # 这次没有值得改的：一项都不给
    # 材料撑不起的项给空串：当成没有这一项（不存、不返回），不会把“看不出来”这类说明当成画像
    got = spec.parse({"signs": [], "core": "", "situation": "  "}, p)
    assert "core" not in got["values"] and "core" in got["unknown"]   # 明确给空串：记为还看不出来，不追问


def test_prompt_is_top_down_and_material_guide_is_plugged_in():
    """基础提示词只讲“怎么认识一个人”（分三步想、五种信号、三道检验、变化、怎么写），不提任何记忆类型的材料；
    供料的记忆类型写的“这种材料怎么读”接在后面。输出先底层后上层；上层不限字数，信号限 60 字。"""
    s = spec_for(False).system   # 措辞以手调的提示词为准，这里只查结构：输出字段、顺序、材料说明接在哪
    for must in ('"signs"', '"with_user"', '"situation"', '"disposition"', '"pursuits"', '"core"', '"arc"', "只输出一个 JSON 对象"):
        assert must in s, must
    me = spec_for(True)
    assert '"with_user"' not in me.system and me.stage == "person.profile.user" and spec_for(False).stage == "person.profile"
    assert s.index('"signs"') < s.index('"core"'), "先底层后上层"
    from mem_server.domain.memory.types.life_timeline import LifeTimelineModel
    guided = spec_for(False, LifeTimelineModel.profile_guide).system
    assert "【这次的材料怎么读】" in guided and "现场记录" in guided and "说起" in guided
    assert guided.index("【这次的材料怎么读】") < guided.index("只输出一个 JSON 对象")


def test_codec_table_encodes_codes_inside_profiles():
    """人物表里的画像提到别人时也是短代号，那个人一并进表（模型不会看到长代号）。"""
    cards = {"p_a": PersonCard("p_a", "张三", profile={"with_user": "和 {{p_b}} 一起带 {{me}} 入职"})}
    codec = PersonCodec(["p_a"], directory=cards)
    table = codec.table()
    assert "p_a" not in table and "p_b" not in table and "{{P2}}" in table and "人物和主角的关系" in table


def test_sign_rules():
    """信号：模型写的中文类别存成英文、不认识的丢掉、一包材料最多 6 条；记在（来源, 单元）名下，同一个单元整体替换，
    别的记忆类型、别的单元的不动；总数封顶去掉最早的；蒸馏结果写入时锁定的项不动、给了空的去掉；合并两人时信号合在一起、去重。"""
    LT, D10 = "life_timeline", "day:2026-11-10"
    got = prof.clean_signs([{"kind": "选择", "what": "a"}, {"kind": "言行之差", "what": "b"}, {"kind": "瞎写", "what": "c"},
                            {"kind": "反复", "what": ""}] + [{"kind": "没说的", "what": f"r{i}"} for i in range(9)],
                           "2026-11-10", LT, D10)
    assert [(x["kind"], x["what"]) for x in got[:3]] == [("choice", "a"), ("gap", "b"), ("unsaid", "r0")]
    assert len(got) == prof.SIGNS_PER_UNIT and all((x["day"], x["source"], x["unit"]) == ("2026-11-10", LT, D10) for x in got)
    now = "2026-11-12T00:00:00+08:00"
    sign = lambda day, what, src=LT: {"day": day, "kind": "choice", "what": what, "source": src, "unit": f"day:{day}"}  # noqa: E731
    old = {"core": {"value": "旧", "source": "inferred"}, "tension": {"value": "用户写的", "source": "user", "locked": True},
           "arc": {"value": "撑不住了", "source": "inferred"},
           "signs": {"value": [sign("2026-11-09", "九日"), sign("2026-11-10", "十日旧的"),
                               sign("2026-11-10", "别的记忆类型在同一天记的", "goals")]}}
    new, changed = prof.apply_distilled(old, {"core": "新", "arc": "", "tension": "模型想改"},
                                        [sign("2026-11-10", "十日新的")], (LT, D10), prof.dims_for("human"), now,
                                        {"life_timeline_ongoing": [{"title": "一件事"}]})
    # 没给的项照旧，给了空串的去掉（还看不出来），锁定的不动；代码算的节整项写入、来源 derived；这一版的来路记在 _meta
    assert new["core"]["value"] == "新" and "arc" not in new and new["tension"]["value"] == "用户写的"
    assert new["life_timeline_ongoing"] == {"value": [{"title": "一件事"}], "source": "derived", "updated_at": now}
    assert [x["what"] for x in prof.signs_of(new)] == ["九日", "别的记忆类型在同一天记的", "十日新的"]
    assert set(changed) == {"core", "arc", "signs", "life_timeline_ongoing"}
    assert new["_meta"] == {"trigger": {"memory_type": LT, "unit": D10}, "changed": changed}
    same, nothing = prof.apply_distilled(new, {}, [sign("2026-11-10", "十日新的")], (LT, D10), prof.dims_for("human"), now,
                                         {"life_timeline_ongoing": [{"title": "一件事"}]})
    assert nothing == [] and same == new   # 什么都没变：不产生新的一版
    many = [sign(f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", str(i)) for i in range(60)]
    kept = prof.signs_of(prof.with_signs({}, many, now))
    assert len(kept) == prof.SIGNS_MAX and kept[0]["what"] == "20"
    merged, _ = prof.merge_two(new, {"signs": {"value": [sign("2026-11-09", "九日"), sign("2026-11-08", "八日")]},
                                     "arc": {"value": "被并的人写的", "source": "user", "locked": True}}, now)
    assert [x["what"] for x in prof.signs_of(merged)] == ["八日", "九日", "别的记忆类型在同一天记的", "十日新的"]
    assert merged["arc"]["locked"]
    assert prof.visible(merged, "human")["signs"]["value"] and "signs" not in prof.values_of(merged)
    assert prof.clear_inferred(merged, now).keys() == {"tension", "arc"}


# ---------------------------------------------------------------- 生产链路

LONG = "我觉得这件事还是要先把方案想清楚再动手，不然返工的成本比现在多花两天要高得多，上次就是这样吃的亏。"   # 约 50 字


def talk(day, n=8):
    """一段够长的对话：张三说 n 句（每句约 50 字，过说话量的门槛），我接话。"""
    return tuple(x for i in range(n) for x in (f"{day} {LONG}", f"{day} 嗯，我明白。"))


def test_day_narrative_writes_profiles_for_user_and_cast(env):
    """录音 → 日叙事 → 本人（本人阶段）和配角（配角阶段）各更新一次；两层都写了；存的是长代号；快照按那一天存。"""
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    assert gen.calls.count("person.profile.user") == 1 and gen.calls.count("person.profile") == 1
    me = me_id(svc)
    people = repo(svc).get_many("demo", "u_alice", [me, "p_3"])
    p3 = people["p_3"].profile
    assert "{{p_3}}" in p3["core"]["value"] and "11 月 10 日" in p3["core"]["value"] and p3["with_user"]["value"]
    assert [(s["day"], s["kind"]) for s in p3["signs"]["value"]] == [("2026-11-10", "choice")]
    assert "{{me}}" in people[me].profile["core"]["value"] and "with_user" not in people[me].profile
    snaps = repo(svc).snapshots_at("demo", "u_alice", [me, "p_3"], "2026-11-10")
    assert snaps["p_3"].as_of == "2026-11-10" and snaps["p_3"].profile == p3
    assert "{{P" not in str(p3)


def test_material_is_the_days_narrative_plus_full_record_of_his_segments(env):
    """给模型的材料：这一天的叙事全文 + 他在场的段的完整现场记录（双方的话都在，不截断、不抽样）；全是短代号。"""
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    p3 = next(p for p in gen.of("person.profile") if not p["is_user"])
    m = p3["material"]
    names = [n for n, _ in m["sections"]]
    # 事件只是额外的结构化材料：叙事和现场记录照旧给，事件和写“人生经历”的素材夹在中间（internals/life-events.md）
    assert names[0] == "叙事（别人写的转述）" and names[1] == "涉及的事（系统整理的事件线）"
    assert names[-1] == "现场记录（语音转写的原话）"
    assert m["title"].startswith("11 月 10 日") and "今天涉及的事" in dict(m["sections"])["涉及的事（系统整理的事件线）"]
    raw = dict(m["sections"])["现场记录（语音转写的原话）"]
    assert raw.count(LONG) == 8 and "嗯，我明白。" in raw, "他的话一句不少，对方的话也在"
    assert p3["signs"] == [] and "{{p_" not in str(p3) and p3["subject"] == "{{P1}}"
    # 基础部分 + 人生叙事要模型写的节（配角是“和用户一起经历的事”）
    assert {d["key"] for d in p3["dims"]} == {"situation", "disposition", "pursuits", "core", "self_story", "tension", "arc",
                                              "with_user", "mbti", "emotional_state", "stress_index", "flaws", "life_timeline_shared"}


def test_rerun_of_the_same_day_replaces_that_days_signs(env):
    """同一天的叙事重写（又来了一段录音）→ 画像再更新一次：这一天的信号整体替换，不会越积越多；隔天的信号追加。"""
    svc, clock, queue, gen = env
    write(svc, recording("a", 0, texts=talk("10 日")))
    queue.run_until_idle()
    write(svc, recording("b", 0, minute=30, texts=talk("10 日下午")))
    queue.run_until_idle()
    signs = prof.signs_of(repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile)
    assert [s["day"] for s in signs] == ["2026-11-10"] and gen.calls.count("person.profile") == 2
    write(svc, recording("c", 1, texts=talk("11 日")))
    queue.run_until_idle()
    signs = prof.signs_of(repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile)
    assert [s["day"] for s in signs] == ["2026-11-10", "2026-11-11"]
    last = [p for p in gen.of("person.profile") if not p["is_user"]][-1]
    assert [s["day"] for s in last["signs"]] == ["2026-11-10"] and any(x.get("previous") for x in last["dims"]), "以前的信号和旧的小传都给了模型"


def test_next_day_narrative_uses_previous_days_profile_and_backfill_uses_none(env):
    """叙事按日期取画像：11 日的叙事用 10 日为止的画像；补传 5 日的录音，写 5 日的叙事时没有更早的画像（不用“未来”的）；
    5 日的信号补进画像，快照更新在最新那一天上，不为 5 日单独存。"""
    svc, clock, queue, gen = env
    write(svc, recording("d10", 0, texts=talk("10 日")))
    queue.run_until_idle()
    write(svc, recording("d11", 1, texts=talk("11 日")))
    queue.run_until_idle()
    day11 = [p for n, p in gen.payloads if n == "life_timeline.style" and "2026-11-11" in p["period"]][-1]
    assert "到 11 月 10 日" in day11["persons"] and "到 11 月 11 日" not in day11["persons"]
    write(svc, recording("d05", -5, texts=talk("5 日")))
    queue.run_until_idle()
    day05 = [p for n, p in gen.payloads if n == "life_timeline.style" and "2026-11-05" in p["period"]][-1]
    assert "mock 人物内核" not in day05["persons"], "写旧日子不能用上之后才知道的事"
    after = repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"]
    assert [s["day"] for s in prof.signs_of(after.profile)] == ["2026-11-05", "2026-11-10", "2026-11-11"]
    snaps = repo(svc).snapshots_of("demo", "u_alice", "p_3")
    assert [s.as_of for s in snaps] == ["2026-11-05", "2026-11-10", "2026-11-11"], "补传的旧日子单独存那一天的快照"
    old = snaps[0].profile
    assert [s["day"] for s in prof.signs_of(old)] == ["2026-11-05"], "那一天的版本只用到那一天为止的信息"
    assert [s["day"] for s in prof.signs_of(snaps[-1].profile)] == ["2026-11-05", "2026-11-10", "2026-11-11"]
    calls = [p for p in gen.of("person.profile") if not p["is_user"] and (p.get("timing") or {}).get("material_day") == "2026-11-05"]
    hist, cur = calls[-2:]
    assert hist["timing"] == {"material_day": "2026-11-05", "base_day": None} and not any(x.get("previous") for x in hist["dims"])
    assert cur["timing"] == {"material_day": "2026-11-05", "base_day": "2026-11-11", "late": True}
    from mem_server.domain.graph.profile_prompts import spec_for as _spec
    text = _spec(False).render(cur)
    assert "更早的 2026-11-05" in text and "不是最近发生的事" in text and "以上一版（2026-11-11）为准" in text
    assert repo(svc).snapshots_at("demo", "u_alice", ["p_3"], "2026-11-11")["p_3"].profile == after.profile


def test_people_who_barely_spoke_and_passersby_get_no_profile(env):
    """说话太少的人不写（只说了一句“对的”的人，模型会把主角的事写到他头上）；没名字的人只出现一天不写，第二天又出现才写。"""
    svc, clock, queue, gen = env
    write(svc, recording("q1", 0, texts=("对的。", "那就这么定。")))
    queue.run_until_idle()
    assert not repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile and gen.calls.count("person.profile") == 0
    # 没名字、没确认过的人：服务自己不建人（decisions/0016），这里是身份比对建出来、调用方按代号写进转写的
    from mem_server.domain.graph.persons import PersonRecord
    ts = "2026-11-10T10:00:00+08:00"
    repo(svc).insert(PersonRecord("p_passerby", "demo", "u_alice", "human", "inferred", ts, ts, confidence=0.55))
    stranger = (("s9", {"person_id": "p_passerby"}),)
    item = write(svc, recording("x1", 0, minute=40, speakers=stranger, texts=talk("10 日")))[0]["item_id"]
    queue.run_until_idle()
    pid = next(a.person_id for a in repo(svc).attributions_of_items("demo", "u_alice", [item])
               if a.role == "speaker" and a.person_id != me_id(svc))
    assert not repo(svc).get_many("demo", "u_alice", [pid])[pid].profile
    write(svc, recording("x2", 1, speakers=stranger, texts=talk("11 日")))
    queue.run_until_idle()
    assert repo(svc).get_many("demo", "u_alice", [pid])[pid].profile


def test_user_written_dimension_is_never_overwritten_even_mid_generation(env):
    """用户改过的项锁定：模型不再改（提示词里也不让写这一项）；生成期间用户改了另一项，以用户为准。"""
    svc, clock, queue, gen = env
    svc.persons.patch(AS, "p_3", PersonPatchRequest(profile={"core": "用户写的内核"}))

    def user_edits(spec, payload):
        if spec.name == "person.profile" and not user_edits.done:
            user_edits.done = True
            svc.persons.patch(AS, "p_3", PersonPatchRequest(profile={"tension": "用户刚写的"}))
    user_edits.done = False
    gen.before = user_edits
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    p3 = [p for p in gen.of("person.profile") if not p["is_user"]][0]
    assert "core" not in {d["key"] for d in p3["dims"]} and p3["locked"]["人物内核"] == "用户写的内核"
    prof3 = repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile
    assert prof3["core"]["value"] == "用户写的内核" and prof3["core"]["locked"]
    assert prof3["tension"]["value"] == "用户刚写的" and prof3["tension"]["locked"]
    assert prof3["arc"]["source"] == "inferred" and prof3["signs"]["value"]


def test_correction_moves_the_days_signs_with_the_speaker(env):
    """订正联动：10 日的话其实是李四说的。订正后那天的叙事重写，画像跟着改——张三那天没有材料了，那天的信号删掉、
    只剩这一天的话就整页清空（用户写的项留着）；李四拿到那天的信号。不需要单独的校准，也不用从那天起逐天重放。"""
    svc, clock, queue, gen = env
    svc.persons.patch(AS, "p_3", PersonPatchRequest(profile={"tension": "用户写的"}))
    item = write(svc, recording("d10", 0, texts=talk("10 日")))[0]["item_id"]
    queue.run_until_idle()
    assert prof.signs_of(repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile)
    from mem_server.api.graph.persons import AssignRequest
    svc.persons.assign(AS, AssignRequest(item_id=item, cluster="s1", person_id="p_4"))
    clock.advance(600)
    queue.run_until_idle()
    people = repo(svc).get_many("demo", "u_alice", ["p_3", "p_4"])
    assert set(people["p_3"].profile) == {"tension"}, "张三：模型写的都清掉，用户写的留着"
    assert not repo(svc).snapshots_of("demo", "u_alice", "p_3")
    assert [s["day"] for s in prof.signs_of(people["p_4"].profile)] == ["2026-11-10"] and people["p_4"].profile["core"]


def test_correction_on_one_day_keeps_other_days_and_redistills(env):
    """张三两天都有信号，10 日的话被订正走：只删 10 日的信号，用 11 日的信号把上层重写一次（这次没有新材料）。"""
    svc, clock, queue, gen = env
    item = write(svc, recording("d10", 0, texts=talk("10 日")))[0]["item_id"]
    queue.run_until_idle()
    write(svc, recording("d11", 1, texts=talk("11 日")))
    queue.run_until_idle()
    n = gen.calls.count("person.profile")
    from mem_server.api.graph.persons import AssignRequest
    svc.persons.assign(AS, AssignRequest(item_id=item, cluster="s1", person_id="p_4"))
    clock.advance(600)
    queue.run_until_idle()
    p3 = repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile
    assert [s["day"] for s in prof.signs_of(p3)] == ["2026-11-11"] and p3["core"]["value"]
    calls = [p for p in gen.of("person.profile") if not p["is_user"]][n:]
    redo = next(p for p in calls if p["material"] is None)
    assert [s["day"] for s in redo["signs"]] == ["2026-11-11"], "张三：只用剩下的信号重新蒸馏"
    assert gen.calls.count("person.profile") - n == 2, "一次订正两次调用：被改走的人、接收的人"


def test_merge_combines_signs_and_redistills(env):
    """合并之后：两人的信号合在一起，保留的人用合并后的信号重新蒸馏一次（没有新材料）；两边用户写的项都保留。"""
    svc, clock, queue, gen = env
    write(svc, recording("d10", 0, texts=talk("10 日")))
    queue.run_until_idle()
    write(svc, recording("d11", 1, speakers=(("s1", {"person_id": "p_4", "name": "李四"}),), texts=talk("11 日")))
    queue.run_until_idle()
    svc.persons.patch(AS, "p_4", PersonPatchRequest(profile={"arc": "用户给李四写的"}))
    svc.persons.merge(AS, "p_4", MergeRequest(into_person_id="p_3"))
    queue.run_until_idle()
    p3 = repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile
    assert [s["day"] for s in prof.signs_of(p3)] == ["2026-11-10", "2026-11-11"]
    assert p3["arc"]["value"] == "用户给李四写的" and p3["arc"]["locked"] and "共 2 条信号" in p3["core"]["value"]


def test_another_memory_type_feeds_profiles_without_touching_the_profile_service(env):
    """解耦：新增一种记忆类型，只要实现 profile_requests / profile_material / profile_guide 就能给画像供料，
    画像服务一行不改——它不认识任何记忆类型。两种记忆的信号各记在自己的（类型, 单元）名下，互不覆盖；
    这种记忆的单元没有材料了，只清它自己那一组。"""
    from mem_server.domain.memory.base import MemoryModel, ProfileMaterial, ProfileRequest
    import mem_server.application.graph.profiles as profiles_module
    src = Path(profiles_module.__file__).read_text(encoding="utf-8")
    for word in ("life_timeline", "LifeLevel", "rt.segments", "rt.memories", "content_template"):
        assert word not in src, f"画像服务不认识具体的记忆类型，也不自己去读段和记忆：{word}"

    class Goals(MemoryModel):
        memory_type = "goals"
        profile_guide = "这次的材料是他自己列的目标清单：只说明他想要什么，不说明他做了什么。"
        gone = False

        def affected_units(self, changes): return set()
        def gather(self, key, unit, reader): raise NotImplementedError
        def generate(self, inp, gen, trace="-"): return []
        def order(self, records): return records
        def present(self, record, render): return {}

        def profile_requests(self, unit, record):
            return [ProfileRequest(("p_3",), unit)]

        def profile_material(self, key, unit, subject, reader):
            assert subject.person_id == "p_3" and not subject.is_user and "{{p_3}}" in subject.tokens
            return None if self.gone else ProfileMaterial("2026-11-10", "11 月的目标", (("目标清单", "{{p_3}}想年底前带新人"),))

    svc, clock, queue, gen = env
    write(svc, recording("d10", 0, texts=talk("10 日")))
    queue.run_until_idle()
    goals = Goals()
    svc.ctx.pipeline.models.register(goals)
    svc.ctx.pipeline.request_profiles("demo", "u_alice", "goals", goals.profile_requests("month:2026-11", None), "t")
    clock.advance(600)
    queue.run_until_idle()
    call = [p for p in gen.of("person.profile") if not p["is_user"]][-1]
    assert call["material"]["sections"] == [["目标清单", "{{P1}}想年底前带新人"]] and len(call["signs"]) == 1
    system = [n for n, _ in gen.payloads if n == "person.profile"]
    assert system and "目标清单" in spec_for(False, goals.profile_guide).system
    signs = prof.signs_of(repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile)
    assert sorted((x["source"], x["unit"]) for x in signs) == [("goals", "month:2026-11"), ("life_timeline", "day:2026-11-10")]
    goals.gone = True   # 这个单元里没有他的材料了：只清 goals 这一组，人生叙事记的那一条还在
    svc.ctx.pipeline.request_profiles("demo", "u_alice", "goals", [ProfileRequest((), "month:2026-11")], "t")
    clock.advance(600)
    queue.run_until_idle()
    signs = prof.signs_of(repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile)
    assert [(x["source"], x["unit"]) for x in signs] == [("life_timeline", "day:2026-11-10")]


def test_month_and_year_narratives_do_not_touch_profiles():
    """月、年叙事不触发画像（没有校准这种调用了）；基类默认也不触发。"""
    from mem_server.domain.memory.base import MemoryModel
    from mem_server.domain.memory.model import MemoryRecord
    from mem_server.domain.memory.types.life_timeline import LifeTimelineModel
    assert MemoryModel.profile_requests(object(), "x", None) == []  # type: ignore[arg-type]
    rec = MemoryRecord.__new__(MemoryRecord)
    rec.data = {"cast": [{"person_id": "p_3"}]}
    m = LifeTimelineModel.__new__(LifeTimelineModel)
    assert m.profile_requests("month:2026-11", rec) == [] and m.profile_requests("year:2026", rec) == []
    day = m.profile_requests("day:2026-11-10", rec)
    assert [(r.codes, r.unit) for r in day] == [(("me", "p_3"), "day:2026-11-10")]


def test_profile_isolation(env):
    """别的用户的代号：画像任务什么都不做；bob 的录音只写 bob 的画像，alice 的人物和快照不变。"""
    svc, clock, queue, gen = env
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    before = {p.person_id: p.profile for p in repo(svc).list("demo", "u_alice")}
    snaps = len(repo(svc).snapshots_of("demo", "u_alice", "p_3"))
    assert svc.ctx.person_profiles.run("demo", "u_bob", "p_3", "life_timeline", "day:2026-11-10") is False
    from mem_server.domain.models import BlobRecord
    svc.ctx.blobs.save(BlobRecord("blob_201", "demo", "u_bob", "recorder", "0" * 64, 10, "audio/mp4", "ready", None, ""))
    assert write(svc, recording("b1", speakers=(("s1", {"name": "周同事"}),), texts=talk("10 日"), user="u_bob"),
                 caller=REC_BOB)[0]["status"] == "accepted"
    queue.run_until_idle()
    assert repo(svc).get_many("demo", "u_bob", ["p_101"])["p_101"].profile   # bob 本人（周小北）
    assert {p.person_id: p.profile for p in repo(svc).list("demo", "u_alice")} == before
    assert len(repo(svc).snapshots_of("demo", "u_alice", "p_3")) == snaps
    bob_calls = [p for p in gen.of("person.profile") if "周小北" in p.get("persons", "")]
    assert bob_calls and all("张三" not in p["persons"] and "林小雨" not in p["persons"] for p in bob_calls)


def test_concurrent_profile_runs_for_one_person_lose_nothing(env):
    """同一人两天的画像同时执行（锁是任务层的；这里绕过锁直接并发调）：条件更新保证不报错，两天的信号最后都在。"""
    svc, clock, queue, gen = env
    write(svc, recording("d10", 0, texts=talk("10 日")), recording("d11", 1, texts=talk("11 日")))
    queue.run_until_idle()
    pp = svc.ctx.person_profiles
    errors = []

    def go(day):
        try:
            pp.run("demo", "u_alice", "p_3", "life_timeline", f"day:{day.isoformat()}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=go, args=(date(2026, 11, 10 + i % 2),)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    days = {s["day"] for s in prof.signs_of(repo(svc).get_many("demo", "u_alice", ["p_3"])["p_3"].profile)}
    assert days == {"2026-11-10", "2026-11-11"}


def test_clip_never_cuts_inside_a_code_or_mid_sentence():
    """超长时截在句读处，不会把 {{p_x}} 截成半个（实测模型写超了时截出过“指给{”）。"""
    text = "带着一个组做检索方案，11 月初压下一周的期限要结论。中午和{{me}}吃饭时问起当年骑车遇雨的事，指给{{p_abc}}看"
    out = prof.clip(text, 56)   # 上限落在 {{p_abc}} 中间：退到最后一个完整的句子
    assert out == "带着一个组做检索方案，11 月初压下一周的期限要结论。"
    said = "他应得干脆：“好，我今晚拉排期，周五前发给大家。”当天傍晚，在便利店门口说起想学画画"
    assert prof.clip(said, 40) == "他应得干脆：“好，我今晚拉排期，周五前发给大家。”"   # 带上右引号，不留半句
    assert prof.clip(text, 1000) == text                     # 不超长的原样返回
    assert prof.clip("和{{p_abcdef}}一起", 4) == "和"           # 截点落在代号里：退到代号前面
    assert prof.clip("一二三四五六七八九十", 4) == "一二三四"      # 没有句读：硬截
    assert prof.clip("一二三，四五六七八", 6) == "一二三"            # 没有完整的句子：退到逗号


def test_tidy_unifies_dates_and_code_spacing():
    """收尾：日期统一写法、代号两边不留空格（否则渲染成“我 讲”）。"""
    assert prof.tidy("2026年11月8日和2026-11-09都在加班", 2026) == "11 月 8 日和11 月 9 日都在加班"
    assert prof.tidy("2025-3-2 第一次见面", 2026) == "2025 年 3 月 2 日 第一次见面"   # 不是这一年的保留年份
    assert prof.tidy("11月10日 中午", 2026) == "11 月 10 日 中午"
    assert prof.tidy("{{me}} 讲完，{{P2}} 接着说", 2026) == "{{me}}讲完，{{P2}}接着说"
    assert prof.tidy("和 {{P2}} 吃饭") == "和{{P2}}吃饭"
    assert prof.tidy("版本 v2026-1-2 和 id-2026-01-02 不动") == "版本 v2026-1-2 和 id-2026-01-02 不动"
    assert prof.tidy("Mike {{P2}} 一起") == "Mike {{P2}}一起"   # 英文和代号之间的空格是正常的
    assert prof.tidy("") == "" and prof.tidy(None) == ""   # type: ignore[arg-type]


def test_profile_lifecycle_through_the_person_api(env):
    """从调用方看到的整个生命周期（读人物的接口）：第一天写出画像（上层 + 信号，对外是名字）→ 用户改内核（锁定）→
    第二天模型重写别的项、内核不动 → 用户清空内核（解锁）→ 第三天模型重新写内核 → 删除后不再更新。"""
    svc, clock, queue, gen = env
    get = lambda pid: svc.persons.get(AS, pid)["person"]  # noqa: E731
    write(svc, recording("d10", 0, texts=talk("10 日")))
    queue.run_until_idle()
    p = get("p_3")["profile"]
    assert p["core"]["source"] == "inferred" and "张三" in p["core"]["value"] and "{{" not in p["core"]["value"], "对外是名字"
    assert "{{p_3}}" in p["core"]["value_template"], "代号版另给，调用方能跟着改名、合并重新渲染"
    sign = p["signs"]["value"][0]
    assert sign["day"] == "2026-11-10" and sign["kind"] == "choice" and "张三" in sign["what"] and "{{p_3}}" in sign["what_template"]
    assert list(p) == ["situation", "disposition", "emotional_state", "stress_index", "pursuits", "core", "self_story", "flaws", "tension", "arc", "with_user",
                       "life_timeline_shared", "signs", "_meta"], "基础部分在前，记忆类型的节其次，信号和来路在最后"
    assert (sign["source"], sign["unit"]) == ("life_timeline", "day:2026-11-10"), "信号带来路：哪种记忆的哪个单元"
    svc.persons.patch(AS, "p_3", PersonPatchRequest(profile={"core": "带组做检索方案的上级"}))
    write(svc, recording("d11", 1, texts=talk("11 日")))
    queue.run_until_idle()
    p = get("p_3")["profile"]
    assert p["core"] == {**p["core"], "value": "带组做检索方案的上级", "source": "user", "locked": True}
    assert "到 11 月 11 日" in p["arc"]["value"], "没锁的项照常重写"
    svc.persons.patch(AS, "p_3", PersonPatchRequest(profile={"core": None}))
    assert "core" not in get("p_3").get("profile", {})
    write(svc, recording("d12", 2, texts=talk("12 日")))
    queue.run_until_idle()
    p = get("p_3")["profile"]
    assert p["core"]["source"] == "inferred" and "到 11 月 12 日" in p["core"]["value"], "解锁后交还给模型"
    svc.persons.delete(AS, "p_3")
    n = gen.calls.count("person.profile")
    write(svc, recording("d13", 3, texts=talk("13 日")))
    queue.run_until_idle()
    assert gen.calls.count("person.profile") == n


def test_parse_accepts_section_key_variants():
    """记忆类型的节键名带前缀：模型只写后半截（experience）或写成标题（人生经历）也认，不然第一次写快照时这一节会丢（SIT 实测）。"""
    spec = spec_for(True, "", (("life_timeline_experience", "人生经历：…"),))
    p = {"dims": [{"key": "core", "label": "人物内核"}, {"key": "life_timeline_experience", "label": "人生经历"}]}
    assert spec.parse({"signs": [], "experience": "走过的路"}, p)["values"] == {"life_timeline_experience": "走过的路"}
    assert spec.parse({"signs": [], "人生经历": "走过的路", "core": "内核"}, p)["values"] == \
        {"core": "内核", "life_timeline_experience": "走过的路"}
    assert spec.parse({"signs": [], "life_timeline_experience": "全名"}, p)["values"] == {"life_timeline_experience": "全名"}
    # 模型把带点的键当成路径、写成嵌套对象（SIT 实测最常见的写法）
    assert spec.parse({"signs": [], "life_timeline": {"experience": "嵌套"}}, p)["values"] == {"life_timeline_experience": "嵌套"}


def test_empty_section_skipped_by_model_is_retried_once(env):
    """模型偶尔漏写还空着的项（SIT 实测第一次写本人时漏了“人生经历”）：只针对漏掉的项再调一次，补上。"""
    svc, clock, queue, gen = env
    orig = Spy.run

    def flaky(self, spec, payload, *, trace="-"):
        out = orig(self, spec, payload, trace=trace)
        dims = [d["key"] for d in payload.get("dims", [])]
        if spec.name.startswith("person.profile") and payload.get("is_user") and len(dims) > 1:
            out["values"].pop("life_timeline_experience", None)   # 第一次（全部项一起写）漏掉这一节
        return out

    gen.run = flaky.__get__(gen, Spy)
    write(svc, recording("r1", texts=talk("10 日")))
    queue.run_until_idle()
    calls = [p for p in gen.of("person.profile") if p["is_user"]]
    assert [d["key"] for d in calls[-1]["dims"]] == ["life_timeline_experience"]     # 补的那次只要漏掉的项
    me = me_id(svc)
    assert repo(svc).get_many("demo", "u_alice", [me])[me].profile.get("life_timeline_experience", {}).get("value")


def test_items_to_write_are_marked_must_or_optional_in_one_place():
    """“写不写”只在一处说：用户消息里逐项标“必写”（还空着）/“可选”（带上一版）；各节的写法说明里不再出现“不输出”。"""
    from mem_server.domain.memory.types.life_timeline import LifeTimelineModel
    p = {"subject": "{{P1}}", "persons": "", "signs": [], "material": None, "is_user": True,
         "dims": [{"key": "core", "label": "人物内核", "previous": "他在把自己活成……"},
                  {"key": "life_timeline_experience", "label": "人生经历", "previous": None}]}
    text = spec_for(True).render(p)
    assert "- 人物内核（core）：可选。上一版写的是：他在把自己活成……" in text
    assert "- 人生经历（life_timeline_experience）：必写。这一项现在是空的。" in text
    from mem_server.domain.memory.base import ProfileSubject
    for is_user in (True, False):
        for s in LifeTimelineModel().profile_sections(ProfileSubject("p_1", frozenset({"p_1"}), is_user)):
            assert "不输出" not in (s.guide or ""), s.key


def test_empty_value_clears_an_inferred_item_but_not_a_locked_one():
    """可选项给空串 = 材料撑不起、还看不出来：模型写的这一项去掉（上一版可能只是一句“目前只看到……”）；用户锁定的不动。"""
    from mem_server.domain.graph import profile as prof

    old = {"core": {"value": "目前只看到一件事……", "source": "inferred", "updated_at": "t0"},
           "situation": {"value": "在一家公司上班", "source": "user", "locked": True, "updated_at": "t0"}}
    new, changed = prof.apply_distilled(old, {"core": "", "situation": ""}, None, None, prof.dims_for("user"), "t1")
    assert "core" not in new and "core" in changed
    assert new["situation"]["value"] == "在一家公司上班" and "situation" not in changed


def test_mbti_for_everyone_and_needs_all_four_axes():
    """MBTI（data-model MbtiType）：本人、配角都有（配角另加一句判断的是这个配角）；四个维度都判断得出来才写，有一个缺、字母不对、给空串都当“还看不出来”；
    类型名、分组、特点、每个字母的含义由代码查表附上，模型只给 pick 和依据。"""
    from mem_server.domain.graph import profile as prof
    assert '"mbti"' in spec_for(True).system and '"mbti"' in spec_for(False).system
    assert "_MBTI_OTHERS" and spec_for(False).system != spec_for(True).system   # 配角另有一段说明（措辞以手调的为准）
    assert "{{me}}" in spec_for(True).system   # 本人画像的称呼规则（措辞以手调的为准）
    assert "\n【输出】只输出一个 JSON 对象" in spec_for(True).system   # 插入的说明不能把“【输出】”和它那一行拆开
    full = {"EI": {"pick": "I", "why": "先想清楚再说"}, "SN": {"pick": "N", "why": "x"}, "TF": {"pick": "T", "why": "x"},
            "JP": {"pick": "J", "why": "x"}}
    v = prof.clean_mbti(full)
    assert v["type"] == "INTJ" and v["name"] == "架构师" and v["group"] == "分析家"
    assert v["axes"][0] == {"axis": "EI", "pick": "I", "word": "Introversion", "name": "内向", "meaning": prof.MBTI_AXES[0][1][1][3],
                            "why": "先想清楚再说"}
    assert prof.clean_mbti(v) == v   # 上一版的值再规整一次不变
    for bad in ({**full, "JP": {"pick": "X"}}, {k: x for k, x in full.items() if k != "SN"}, "", "INTJ"):
        assert prof.clean_mbti(bad) is None
    spec = spec_for(True)
    p = {"dims": [{"key": "mbti", "label": "MBTI 人格类型"}, {"key": "core", "label": "人物内核"}]}
    assert spec.parse({"signs": [], "mbti": full}, p)["values"]["mbti"] == full
    assert spec.parse({"signs": [], "mbti": {**full, "TF": {"pick": ""}}}, p)["unknown"] == ["mbti"]
    assert spec.parse({"signs": [], "mbti": ""}, p)["unknown"] == ["mbti"]
    assert len(prof.MBTI_TYPES) == 16 and all(prof.mbti_group(t) for t in prof.MBTI_TYPES)


def test_stress_index_is_a_score_with_a_level():
    """压力指数（data-model）：模型给 0–100 的整数，档位名由代码按锚点换算；0 也是有效分数；不是数、超出范围、空串都不要。"""
    from mem_server.domain.graph import profile as prof
    name = {lo: n for lo, _, n, _ in prof.STRESS_LEVELS}   # 档位名以 STRESS_LEVELS 为准（措辞手调）
    assert prof.clean_score(63) == {"score": 63, "level": name[61]} and prof.clean_score("0") == {"score": 0, "level": name[0]}
    assert prof.clean_score({"score": 85, "level": "x"}) == {"score": 85, "level": name[81]}
    assert all(prof.clean_score(v) is None for v in ("", "高", 101, -1, None))
    spec = spec_for(True)
    p = {"dims": [{"key": "stress_index", "label": "压力指数"}]}
    assert spec.parse({"signs": [], "stress_index": 0}, p)["values"] == {"stress_index": 0}
    assert spec.parse({"signs": [], "stress_index": ""}, p)["unknown"] == ["stress_index"]
