"""外部记忆框架的接入（domain/memory/external.py）：用一个内存版的假外部框架测基类的编排。
覆盖：默认不启用、options 校验；写入同步进命名空间、续写只追加、重切不重复写、覆盖产生更正、密级收紧真正删掉
（按 ID 删、退回重建两条路）、重复投递不重复写；读取只查能读的命名空间、命中能溯源到段；注销清空；app 级路由。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Sequence

import pytest
from pydantic import BaseModel

from kristal.api.capture.items import ItemsBatchRequest, SetVisibilityRequest
from kristal.api.common import Caller
from kristal.api.objects import AppProfile
from kristal.application.container import build_services, default_registries
from kristal.domain.memory.external import (ADDED, REWRITTEN, ExternalChange, ExternalHit, ExternalMemoryModel, Ledger)
from kristal.domain.observation.kinds.common import GapDurationSegmentation
from kristal.infrastructure.llm.mock import MockGenerator
from kristal.infrastructure.tasks.local import LocalTaskQueue, ManualClock

from test_conversation_profiles import ROOT, START, _item, _msg, _settle

ASSIST = Caller("assistant", "demo", "u_alice", None, "aksk")
REC = Caller("recorder", "demo", "u_alice", None, "aksk")


class FakeOptions(BaseModel):
    model_config = {"extra": "forbid"}
    supports_delete: bool = True
    batch: bool = False          # True：像 mem0 一样按段批量写，一次写入的结果记在这一批的每个单元上


class FakeExternalModel(ExternalMemoryModel):
    """假外部框架：命名空间是字典；写入每个单元记一条；检索按关键词。"""

    memory_type = "fake_ext"
    sources = ("conversation/*",)
    config_model = FakeOptions

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[str, dict[str, dict[str, Any]]] = {}
        self.writes: list[tuple[str, str, str]] = []   # (命名空间, 变化类型, 单元)
        self.dropped: list[str] = []
        self._n = 0

    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        out = {}
        if self.options.batch:
            groups: dict[str, list[ExternalChange]] = {}
            for c in changes:
                groups.setdefault(c.new.segment_id, []).append(c)
            for seg, cs in groups.items():
                self._n += 1
                mid = f"b{self._n}"
                self.store.setdefault(namespace, {})[mid] = {
                    "text": " | ".join(m["content"] for c in cs for m in self.to_messages(c.new)), "refs": [c.ref for c in cs]}
                for c in cs:
                    self.writes.append((namespace, c.kind, c.ref))
                    out[c.ref] = [mid]
            return out
        for c in changes:
            self._n += 1
            mid = f"m{self._n}"
            text = " ".join(m["content"] for m in self.to_messages(c.new))
            if c.kind == REWRITTEN:
                text = f"更正：原来记的“{c.old.text if c.old else ''}”改为 {text}"
            self.store.setdefault(namespace, {})[mid] = {"text": text, "refs": [c.ref]}
            self.writes.append((namespace, c.kind, c.ref))
            out[c.ref] = [mid]
        return out

    def search(self, namespace, query, limit, *, time_range=(None, None)):
        hits = [ExternalHit(v["text"], float(sum(t in v["text"] for t in query.split())), tuple(v["refs"]), mid)
                for mid, v in self.store.get(namespace, {}).items() if any(t in v["text"] for t in query.split())]
        return sorted(hits, key=lambda h: -h.score)[:limit]

    def drop(self, namespace):
        self.dropped.append(namespace)
        self.store.pop(namespace, None)

    def delete_ids(self, namespace, ids):
        if not self.options.supports_delete:
            return False
        for i in ids:
            self.store.get(namespace, {}).pop(i, None)
        return True


def _env(fake_cls=None, **options):
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    fake = (fake_cls or FakeExternalModel)()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
                         memory_types={"fake_ext": {"enabled": True, "options": options}}, extra_models=[fake])
    return svc, clock, queue, svc.ctx.pipeline.models.get("fake_ext")


def _write(svc, caller, *items):
    return svc.items.write_batch(caller, ItemsBatchRequest(items=list(items)))["results"]


def _run(clock, queue, hours: float = 1):
    clock.advance(timedelta(hours=hours).total_seconds())
    _settle(clock, queue, minutes=10)


def _texts(fake):
    return sorted(v["text"] for ns in fake.store.values() for v in ns.values())


# ---------------- 注册和配置 ----------------

def test_external_types_are_off_by_default_and_options_are_validated():
    names = default_registries(MockGenerator(), extra_models=[FakeExternalModel()])[1].types()
    assert names == ["life_timeline", "social_graph"]                    # 外部框架默认不启用
    on = default_registries(MockGenerator(), memory_types={"fake_ext": {"enabled": True}},
                            extra_models=[FakeExternalModel()])[1]
    assert on.types() == ["life_timeline", "social_graph", "fake_ext"]
    with pytest.raises(ValueError, match="options 不对"):
        default_registries(MockGenerator(), memory_types={"fake_ext": {"enabled": True, "options": {"x": 1}}},
                           extra_models=[FakeExternalModel()])
    with pytest.raises(ValueError, match="没有 options"):
        default_registries(MockGenerator(), memory_types={"life_timeline": {"options": {"x": 1}}})


# ---------------- 写入同步 ----------------

def test_sync_appends_new_units_and_ignores_recuts():
    svc, clock, queue, fake = _env()
    msgs = [_msg("a", "user", 0, "周五发布新版本"), _msg("b", "participant", 1, "好", sender={"id": "s1", "person_id": "p_3"})]
    _write(svc, ASSIST, _item("agent.session", "c1", msgs, thread="dm"))
    _run(clock, queue)
    assert [k for _, k, _ in fake.writes] == [ADDED, ADDED]
    [ns] = fake.store
    assert all("p_3" not in t and "{{" not in t for t in _texts(fake))     # 说话人换成名字交给外部框架
    # 同一个聊天窗口晚到的后半段：旧段作废、重切成一段；旧的两条只是重切，不再写
    _write(svc, ASSIST, _item("agent.session", "c2", [_msg("c", "user", 3, "我来写发布说明")], thread="dm"))
    _run(clock, queue)
    assert [k for _, k, _ in fake.writes] == [ADDED, ADDED, ADDED] and len(fake.store[ns]) == 3
    [seg] = [x for x in svc.ctx.pipeline.segments.on_day("demo", "u_alice", START.date()) if not x.superseded]
    rec = svc.ctx.pipeline.memories.get("demo", "u_alice", "fake_ext", f"ns:{seg.label_id}")   # 账本记录
    assert len(rec.data["units"]) == 3 and rec.level == "namespace" and rec.content_template == ""
    # 重复投递 / 巡检补投：账本已经是最新，不重复写
    _run(clock, queue, hours=2)
    assert len(fake.writes) == 3


def test_overwrite_is_a_rewrite_with_the_old_text():
    svc, clock, queue, fake = _env()
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "我喜欢吃香菜")]))
    _run(clock, queue)
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "我不喜欢吃香菜")]))   # 同一个 external_id：覆盖
    _run(clock, queue)
    assert [k for _, k, _ in fake.writes] == [ADDED, REWRITTEN]
    assert any(t.startswith("更正：原来记的“我喜欢吃香菜”") and "我不喜欢吃香菜" in t for t in _texts(fake))


@pytest.mark.parametrize("supports_delete", [True, False])
def test_tightened_visibility_really_removes_from_the_old_namespace(supports_delete):
    svc, clock, queue, fake = _env(supports_delete=supports_delete)
    [r] = _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "密码是 1234")]))
    _write(svc, ASSIST, _item("agent.session", "c2", [_msg("a", "user", 0, "明天开会")], thread="other"))
    _run(clock, queue)
    before = {ns: dict(v) for ns, v in fake.store.items()}
    assert len(before) == 1 and len(next(iter(before.values()))) == 2
    svc.items.set_visibility(ASSIST, r["item_id"], SetVisibilityRequest(visibility="once"))   # 收紧：换配料表
    _run(clock, queue)
    [old_ns] = before
    assert all("1234" not in v["text"] for v in fake.store.get(old_ns, {}).values())   # 旧命名空间里真的没了
    assert any("明天开会" in v["text"] for v in fake.store.get(old_ns, {}).values())  # 仍然有效的还在
    assert any("1234" in v["text"] for ns, vs in fake.store.items() if ns != old_ns for v in vs.values())
    assert (old_ns in fake.dropped) is (not supports_delete)             # 不能按 ID 删时退回重建


# ---------------- 读取 ----------------

def _query(svc, caller, q):
    from kristal.api.memory.context import ContextQueryRequest
    return svc.context.query(caller, ContextQueryRequest.model_validate({"query": q, "recipe": "default"}))


def test_reading_only_searches_readable_namespaces_and_traces_to_segments():
    svc, clock, queue, fake = _env()
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "周五 发布 新版本")]))
    _run(clock, queue)
    pkg = _query(svc, ASSIST, "发布")
    [sec] = [s for s in pkg["sections"] if s["memory_type"] == "fake_ext"]
    [m] = sec["memories"]
    assert "发布" in m["content"] and m["data"]["hits"][0]["segments"]
    assert m["sources"] and m["sources"][0]["segment_id"] == m["data"]["hits"][0]["segments"][0]   # 溯源到段
    other = _query(svc, REC, "发布")                                       # 别的 app 没有授权：查不到内容
    assert all(not s["memories"] for s in other["sections"] if s["memory_type"] == "fake_ext")


# ---------------- 注销、路由 ----------------

def test_user_deletion_drops_the_namespaces():
    from kristal.api.platform.admin import UserDeleteRequest
    svc, clock, queue, fake = _env()
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "周五发布")]))
    _run(clock, queue)
    assert fake.store
    svc.admin.delete_user(UserDeleteRequest(account_domain="demo", user_id="u_alice"))
    assert not any(fake.store.values())


def test_app_level_routing_keeps_data_out_of_the_external_type():
    svc, clock, queue, fake = _env()
    svc.config.put_profile(ASSIST, AppProfile(memory_types=["life_timeline"]))
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "周五发布")]))
    _run(clock, queue)
    assert fake.writes == []


# ---------------- 变化分类（领域规则） ----------------

def _u(ref, seg, rev="r1", text="x"):
    from kristal.domain.memory.external import ExternalUnit
    return ExternalUnit(ref, seg, START, "+08:00", "me", "用户", "user", text, ({"type": "text", "text": text},), rev)


def _c(rev, seg, op):
    from kristal.domain.observation.model import SegmentChange
    return SegmentChange(rev, seg, op, START, "+08:00", "conversation", "chat.im", "assistant", "lbl_1")


def test_classify_covers_recut_rewrite_withdraw_and_transient_units():
    from kristal.domain.memory.external import RECUT, WITHDRAWN, classify
    ledger = Ledger("ns", 10, {"a": {"rev": "r1", "ids": ["m1"], "seg": "s_old"},
                               "b": {"rev": "r1", "ids": ["m2"], "seg": "s_old"},
                               "c": {"rev": "r1", "ids": ["m3"], "seg": "s_old"}})
    segs = {"s_old": [_u("a", "s_old"), _u("b", "s_old"), _u("c", "s_old")],
            "s_new": [_u("a", "s_new"), _u("b", "s_new", rev="r2", text="改了"), _u("d", "s_new")],
            "s_tmp": [_u("e", "s_tmp")]}
    changes = [_c(11, "s_new", "add"), _c(12, "s_old", "remove"), _c(13, "s_tmp", "add"), _c(14, "s_tmp", "remove")]
    out, alive, recut = classify(ledger, changes, segs, {u.ref: u for u in segs["s_old"]})
    got = {c.ref: c.kind for c in out}
    assert got == {"b": REWRITTEN, "c": WITHDRAWN, "d": ADDED}         # e 来了又走：不交给外部框架
    assert recut == ["a"] and RECUT == "recut" and set(alive) == {"a", "b", "d"}
    assert next(c for c in out if c.ref == "b").old.text == "x" and next(c for c in out if c.ref == "c").old_ids == ("m3",)
    assert {c.ref for c in out if c.kind == WITHDRAWN} == {"c"}


class ReplacingFake(FakeExternalModel):
    rewrite_replaces = True


def test_batched_writes_are_rewritten_together_after_a_delete():
    """按段批量写、改写时先删旧版：同一批里没变的单元跟着被删，基类把它们和新版一起补写回来。"""
    svc, clock, queue, fake = _env(ReplacingFake, batch=True)
    msgs = [_msg("a", "user", 0, "我喜欢吃香菜"), _msg("b", "user", 1, "我住在杭州")]
    _write(svc, ASSIST, _item("agent.session", "c1", msgs))
    _run(clock, queue)
    [ns] = fake.store
    assert len(fake.store[ns]) == 1                                       # 一批一条
    _write(svc, ASSIST, _item("agent.session", "c1", [_msg("a", "user", 0, "我不喜欢吃香菜"), msgs[1]]))
    _run(clock, queue)
    texts = _texts(fake)
    assert len(texts) == 1 and "我不喜欢吃香菜" in texts[0] and "我住在杭州" in texts[0]   # 旧版删了，同批的补写了
    assert "我喜欢吃香菜" not in texts[0].replace("我不喜欢吃香菜", "")
    assert [k for _, k, _ in fake.writes].count(ADDED) == 4               # 第一次 2 个，删后补写 2 个


# ---------------- 多框架单条命中级精排、截断与多人转写映射 ----------------

class SecondFakeModel(FakeExternalModel):
    memory_type = "fake_ext_2"


class SpyReranker:
    """按给定的关键词权重打分，并记录批量调用次数（多框架应合并成单次请求）。"""

    def __init__(self, weights: dict[str, float]):
        self.weights = weights
        self.calls: list[list[str]] = []

    def score(self, query: str, documents: list[str]) -> list[float]:
        self.calls.append(list(documents))
        return [max((v for k, v in self.weights.items() if k in d), default=0.05) for d in documents]


def test_hit_level_reranking_across_multiple_frameworks_and_segment_convergence():
    """多外部框架并存时：各框架的单条命中一起进入单次精排，按 limit 截断、去重，且 include_segments 只拉取胜出命中的段。"""
    from kristal.api.memory.context import ContextQueryRequest
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    f1, f2 = FakeExternalModel(), SecondFakeModel()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
                         memory_types={"fake_ext": {"enabled": True}, "fake_ext_2": {"enabled": True}},
                         extra_models=[f1, f2])
    reranker = SpyReranker({"西湖": 0.96, "高铁": 0.88, "预算": 0.75})
    svc.ctx.retrieval.reranker = reranker
    svc.config.put_profile(ASSIST, AppProfile.model_validate({"context_recipes": {
        "bench": {"memory_types": ["fake_ext", "fake_ext_2"], "include_segments": True,
                  "types": {"fake_ext": {"limit": 2}, "fake_ext_2": {"limit": 1}}}}}))

    # 两条不同会话产生两个独立的段：s_trip（含答案）和 s_noise（含干扰词“出差”）
    _write(svc, ASSIST, _item("agent.session", "trip", [
        _msg("m1", "user", 0, "出差 顺便 逛逛"),
        _msg("m2", "user", 1, "出差 住 西湖 旁边"),
        _msg("m3", "user", 2, "出差 坐 高铁 过去"),
        _msg("m4", "user", 1, "出差 住 西湖 旁边"),  # 同一事实重复抽取：精排后应按文本去重
    ], thread="t_trip"))
    _write(svc, ASSIST, _item("agent.session", "noise", [
        _msg("n1", "user", 5, "出差 出差 报销 流程 很慢"),  # 词频高（原始检索分更高），但精排分低
    ], thread="t_noise"))
    _run(clock, queue)

    pkg = svc.context.query(ASSIST, ContextQueryRequest.model_validate({"query": "出差", "recipe": "bench"}))
    assert len(reranker.calls) == 1 and len(reranker.calls[0]) == 10       # 两个外部框架各召回 5 条，合并成 1 次精排调用
    secs = {s["memory_type"]: s["memories"] for s in pkg["sections"]}
    [m1] = secs["fake_ext"]
    [m2] = secs["fake_ext_2"]
    hits1 = m1["data"]["hits"]
    assert len(hits1) == 2                                                 # 按 recipe 的 limit=2 截断，且“西湖”重复项已去重
    assert "西湖" in hits1[0]["text"] and "高铁" in hits1[1]["text"]
    assert hits1[0]["score"] == 0.96 and hits1[0]["data"]["retrieval_score"] == 1.0
    assert len(m2["data"]["hits"]) == 1 and "西湖" in m2["data"]["hits"][0]["text"]

    # include_segments 只返回胜出命中所在的 s_trip 段，干扰项所在的 s_noise 段已被排除
    seg_texts = [s["text"] for s in pkg["segments"]]
    assert len(seg_texts) == 1 and "西湖" in seg_texts[0] and "报销" not in seg_texts[0]


def test_limit_truncates_hits_across_namespaces_without_reranker():
    """未配置精排时，外部框架返回的命中总数也严格受组合规则 limit 约束（跨可读命名空间取最高分）。"""
    from kristal.api.memory.context import ContextQueryRequest
    svc, clock, queue, _ = _env()
    svc.ctx.retrieval.reranker = None
    svc.config.put_profile(ASSIST, AppProfile.model_validate({"context_recipes": {
        "top2": {"memory_types": ["fake_ext"], "types": {"fake_ext": {"limit": 2}}}}}))
    [r] = _write(svc, ASSIST, _item("agent.session", "c1", [
        _msg("a", "user", 0, "项目 进度 正常"),
        _msg("b", "user", 1, "项目 风险 已解除"),
    ], thread="t1"))
    _write(svc, ASSIST, _item("agent.session", "c2", [
        _msg("c", "user", 2, "项目 项目 里程碑 提前完成"),
    ], thread="t2"))
    _run(clock, queue)
    # 把 c1 改成 domain 密级（ASSIST 仍可读），形成两个可读命名空间
    svc.items.set_visibility(ASSIST, r["item_id"], SetVisibilityRequest(visibility="domain"))
    _run(clock, queue)

    pkg = svc.context.query(ASSIST, ContextQueryRequest.model_validate({"query": "项目", "recipe": "top2"}))
    [sec] = pkg["sections"]
    all_hits = [h for m in sec["memories"] for h in m["data"]["hits"]]
    assert len(all_hits) == 2 and "里程碑" in all_hits[0]["text"]


def test_multi_speaker_transcript_never_leaks_codes_or_bare_colons():
    """多人会议转写进入外部框架时：已命名、仅有关系的未命名人物、无关系未命名人物、匿名参会者都有干净称呼，不漏代号或裸冒号。"""
    from kristal.api.graph.persons import PersonCreateRequest
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    fake = FakeExternalModel()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
                         memory_types={"fake_ext": {"enabled": True, "sources": ["conversation/*"]}},
                         extra_models=[fake])
    p_rel = svc.persons.create(ASSIST, PersonCreateRequest(
        description="负责客户端产品", relation_to_user="产品负责人"))["person"]["person_id"]
    p_shell = svc.persons.create(ASSIST, PersonCreateRequest(description="会场男声样本"))["person"]["person_id"]
    msgs = [
        _msg("u1", "user", 0, "今天评审下周上线计划"),
        _msg("u2", "participant", 1, "接口联调已经完成", sender={"id": "s_rel", "person_id": p_rel}),
        _msg("u3", "participant", 2, "压测报告今晚发", sender={"id": "s_shell", "person_id": p_shell}),
        _msg("u4", "participant", 3, "收到", sender={"id": "s_anon"}),
        _msg("u5", "participant", 4, "明白"),
    ]
    _write(svc, ASSIST, _item("transcript.ambient", "mtg1", msgs, thread="room1"))
    _run(clock, queue)
    texts = _texts(fake)
    assert len(texts) == 5
    assert all("p_" not in t and "{{" not in t and "] ：" not in t for t in texts)
    assert any("产品负责人：接口联调已经完成" in t for t in texts)
    assert any("参会者：压测报告今晚发" in t for t in texts)
    assert any("s_anon：收到" in t for t in texts)
    assert any("其他人：明白" in t for t in texts)


def test_cross_channel_global_competition_bilingual_dedup_and_guardrail():
    """跨渠道全局竞争（dedup + max_hits）：
    1. 字面包含去重（中英文复读合并，保留更高分项并合并来源段）；
    2. 多语言向量余弦去重（跨语言同义重复合并）；
    3. 数字与否定词硬护栏（预算从 3000 改到 4500、喜欢 vs 不喜欢绝不误删）；
    4. ContextPackage.fusion 探针完整统计各环节合并数。
    """
    from kristal.domain.memory.dedup import fuse_external_sections
    from kristal.domain.memory.model import MemoryRecord
    from kristal.domain.access.labels import Label

    lbl = Label(())

    def _ns_rec(mid: str, mtype: str, hits: list[dict[str, Any]]) -> MemoryRecord:
        return MemoryRecord(
            memory_id=mid, account_domain="demo", user_id="u_alice", memory_type=mtype,
            unit="ns:lbl_1", level="namespace", content_template="\n".join(h["text"] for h in hits),
            data={"namespace": "ns1", "hits": hits}, start_at=START, end_at=START,
            label_id="lbl_1", label=lbl,
            sources=[(s, 1.0) for h in hits for s in h.get("segments", [])],
            built_revision=1, version=1, created_at=START.isoformat(), updated_at=START.isoformat(),
        )

    r_mem0 = _ns_rec("m_mem0", "mem0", [
        {"text": "The venue budget cap for the Q4 launch is $4,500 (noted on December 1, 2026).",
         "score": 0.96, "segments": ["seg_a"]},
        {"text": "我喜欢吃香菜。", "score": 0.70, "segments": ["seg_c"]},
    ])
    r_hs = _ns_rec("m_hs", "hindsight", [
        # 字面被 m_mem0[0] 完全覆盖 -> 第一级字面去重，seg_b 合并进 m_mem0[0]
        {"text": "The venue budget cap is $4,500 | Constraint for venue selection",
         "score": 0.88, "segments": ["seg_b"]},
        # 跨语言同义 -> 第二级向量去重
        {"text": "Q4 发布活动场地预算上限为 4500 美元。", "score": 0.85, "segments": ["seg_b"]},
    ])
    r_gr = _ns_rec("m_gr", "graphiti", [
        # 含新数字 3000 -> 数字硬护栏生效，即使向量接近也必须保留！
        {"text": "The venue budget cap was raised from $3,000 to $4,500. [valid since 2026-12-01]",
         "score": 0.82, "segments": ["seg_d"]},
        # 否定极性相反 -> 极性硬护栏生效，绝不与“我喜欢吃香菜”合并！
        {"text": "我不喜欢吃香菜。", "score": 0.68, "segments": ["seg_e"]},
    ])

    def fake_bilingual_embed(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            if "4,500" in t or "4500" in t:
                out.append([1.0, 0.0])   # 预算相关的中英文与历史变迁在向量空间高度接近
            elif "香菜" in t:
                out.append([0.0, 1.0])   # 正反两句“香菜”向量也高度接近，靠否定护栏区分
            else:
                out.append([0.5, 0.5])
        return out

    scores = {"m_mem0": 0.96, "m_hs": 0.88, "m_gr": 0.82}
    picked = [("mem0", [r_mem0], True), ("hindsight", [r_hs], True), ("graphiti", [r_gr], True)]
    fused_picked, fused_used, fusion = fuse_external_sections(
        picked, scores, dedup=True, max_hits=3, embed_fn=fake_bilingual_embed,
    )

    assert fusion["raw_hits"] == 6
    assert fusion["lexical_merged"] == 1
    assert fusion["semantic_merged"] == 1
    assert fusion["guardrail_kept"] >= 2
    assert fusion["selected_hits"] == 3                                    # 去重后剩 4 条独立事实，再按 max_hits=3 取前 3
    assert fusion["by_type"]["hindsight"] == {"before": 2, "after": 0}     # hindsight 两条均为重复，名额让给其他渠道

    by_type = {t: ms for t, ms, _ in fused_picked}
    assert by_type["hindsight"] == []
    kept_mem0_hits = by_type["mem0"][0].data["hits"]
    assert kept_mem0_hits[0]["segments"] == ["seg_a", "seg_b"]             # 被合并条目的出处段已并入保留项
    assert kept_mem0_hits[0]["corroborated_by"] == ["mem0", "hindsight"]   # 合并后自动累加多源共识票数

    # 验证同段脑裂检测（两条高相似记忆指向同一个 segment_id 却有不同数字）
    r_split_a = _ns_rec("m_sa", "hindsight", [
        {"text": "Caroline joined the activist group on July 18, 2023.", "score": 0.95, "segments": ["seg_same"]},
    ])
    r_split_b = _ns_rec("m_sb", "mem0", [
        {"text": "Caroline joined the activist group on July 11, 2023.", "score": 0.92, "segments": ["seg_same"]},
    ])
    _, _, split_stats = fuse_external_sections(
        [("hindsight", [r_split_a], True), ("mem0", [r_split_b], True)],
        {"m_sa": 0.95, "m_sb": 0.92}, dedup=True, max_hits=5,
    )
    assert split_stats["same_segment_conflicts"] == 1
    assert split_stats["conflict_segment_ids"] == ["seg_same"]

    # 验证英文月份与数字前导零归一化：'July 12, 2023' 与 '2023-07-12' 同构，不误触发数字护栏或同段冲突
    r_date_a = _ns_rec("m_da", "mem0", [
        {"text": "Melanie adopted a dog on July 12, 2023.", "score": 0.94, "segments": ["seg_d1"]},
    ])
    r_date_b = _ns_rec("m_db", "hindsight", [
        {"text": "Melanie adopted a dog on 2023-07-12.", "score": 0.91, "segments": ["seg_d1"]},
    ])
    _, _, date_stats = fuse_external_sections(
        [("mem0", [r_date_a], True), ("hindsight", [r_date_b], True)],
        {"m_da": 0.94, "m_db": 0.91}, dedup=True, max_hits=5,
        embed_fn=lambda ts: [[1.0, 0.0] for _ in ts],
    )
    assert date_stats["same_segment_conflicts"] == 0
    assert date_stats["lexical_merged"] + date_stats["semantic_merged"] == 1

    # 同时验证端到端通过 ContextRecipe 开启 dedup + max_hits 时 ContextPackage 返回 fusion 探针字段
    from kristal.api.memory.context import ContextQueryRequest
    clock = ManualClock(START + timedelta(hours=1))
    queue = LocalTaskQueue(clock)
    f1, f2 = FakeExternalModel(), SecondFakeModel()
    svc = build_services(ROOT / "tests" / "fixtures" / "mock_data", "http://test", pipeline=True, clock=clock,
                         queue=queue, generator=MockGenerator(), segmentation=GapDurationSegmentation(silence=600),
                         debounce_seconds=60, assign_delay=60, event_debounce=30, story_debounce=30,
                         memory_types={"fake_ext": {"enabled": True}, "fake_ext_2": {"enabled": True}},
                         extra_models=[f1, f2])
    svc.config.put_profile(ASSIST, AppProfile.model_validate({"context_recipes": {
        "global_top": {"memory_types": ["fake_ext", "fake_ext_2"], "dedup": True, "max_hits": 2,
                       "types": {"fake_ext": {"limit": 10}, "fake_ext_2": {"limit": 10}}}}}))
    _write(svc, ASSIST, _item("agent.session", "g1", [
        _msg("1", "user", 0, "周三 预算 4500 确定"),
        _msg("2", "user", 1, "周三 地点 东京 确定"),
        _msg("3", "user", 2, "周三 嘉宾 名单 确定"),
    ]))
    _run(clock, queue)
    pkg = svc.context.query(ASSIST, ContextQueryRequest.model_validate({"query": "周三", "recipe": "global_top"}))
    assert "fusion" in pkg
    assert pkg["fusion"]["raw_hits"] == 6 and pkg["fusion"]["lexical_merged"] == 3
    assert pkg["fusion"]["selected_hits"] == 2


def test_units_of_preserves_observation_origin_end_time_and_neutral_index_points():
    """ExternalUnit 完整透传 observation_id、kind、subtype、origin、精确 end_at；
    end_at 修正会触发版本变化；index 档静态切片不伪造为 user 发言。"""
    from kristal.domain.access.labels import Label
    from kristal.domain.graph.directory import PersonCard
    from kristal.domain.memory.external import _rev, units_of
    from kristal.domain.observation.model import Segment

    lbl = Label(())
    entry_a = {
        "at": "2026-11-10T02:00:05+00:00",
        "end_at": "2026-11-10T02:00:14+00:00",
        "speaker": "p_3",
        "role": "participant",
        "content": [{"type": "audio", "ref": {"blob_id": "blob_a1"}, "time_ms": [5000, 14000], "description": "这周定下检索方案"}],
        "source": {"item_id": "itm_aud_1", "locator": {"time_ms": [5000, 14000]}},
    }
    seg_audio = Segment(
        segment_id="seg_aud_1", segment_key="k1", account_domain="demo", user_id="u_alice",
        observation_id="obs_meeting_1", owner_app_id="recorder", kind="media", subtype="audio",
        start_at=START + timedelta(seconds=5), end_at=START + timedelta(seconds=14), utc_offset="+08:00",
        entries=[entry_a], text="[10:00:05] {{p_3}}：这周定下检索方案", title="会议", summary="会议", tags=[],
        sources=[{"item_id": "itm_aud_1", "item_version": 1, "owner_app_id": "recorder"}],
        persons=["p_3"], label_id="lbl_1", label=lbl, unit_refs=[],
        source_context={"origin": "glasses", "roles": ["participant"]}, seq=2,
    )
    cards = {"p_3": PersonCard("p_3", "陈明", None, "同事", False, True)}
    [u] = units_of(seg_audio, cards)
    assert u.role == "participant" and u.speaker == "p_3" and u.speaker_name == "陈明"
    assert u.observation_id == "obs_meeting_1" and u.seq == 2
    assert u.kind == "media" and u.subtype == "audio" and u.owner_app_id == "recorder" and u.origin == "glasses"
    assert (u.end - u.at).total_seconds() == 9.0

    # 仅修正结束时间 end_at 时，_rev 哈希必须变化以触发外部框架更新；无 end_at 时保持与存量哈希一致
    entry_b = {**entry_a, "end_at": "2026-11-10T02:00:19+00:00"}
    assert _rev(entry_a, "glasses") != _rev(entry_b, "glasses")
    plain_entry = {"at": "2026-11-10T02:00:00+00:00", "speaker": "me", "role": "user", "content": [{"type": "text", "text": "hi"}]}
    assert _rev(plain_entry) == _rev({**plain_entry, "end_at": "2026-11-10T02:00:00+00:00"})

    # index 档静态段（entries 与 text 已清空，只留 points）不应伪造 role='user' 或 speaker='me'
    seg_idx = Segment(
        segment_id="seg_doc_idx", segment_key="k2", account_domain="demo", user_id="u_alice",
        observation_id="obs_doc_1", owner_app_id="assistant", kind="document", subtype="doc",
        start_at=START, end_at=START + timedelta(minutes=5), utc_offset="+08:00",
        entries=[], text="", title="方案", summary="方案", tags=[],
        sources=[{"item_id": "itm_doc_1", "item_version": 1, "owner_app_id": "assistant"}],
        persons=["p_3"], label_id="lbl_1", label=lbl, unit_refs=[],
        points=["{{p_3}}负责后端迁移"], source_context={"origin": "notion"}, seq=0,
    )
    [u_idx] = units_of(seg_idx, cards)
    assert u_idx.role is None and u_idx.speaker is None and u_idx.speaker_name == ""
    assert "陈明负责后端迁移" in u_idx.text
    assert u_idx.observation_id == "obs_doc_1" and u_idx.origin == "notion"
    assert (u_idx.end - u_idx.at).total_seconds() == 300.0



