"""认知透镜（Cognitive Lens，decisions/0002）：各记忆切面自声明关注边界，经 JEV 对观察段按需分档并统一投影。

核心职责（纯领域计算，零外部依赖）：
1. 切面声明（FacetFocus / FacetSpec）：定义每种记忆是什么、用途、关注的基本维度、忽略项与三档标准；
2. 联合判别编解码（render_segment_state / build_questions / parse_assessment_answers）：单次 JEV 请求并行判别所有启用切面；
3. 公共切面投影规则（ProjectedSegment / ObservationGroup / group_by_observation / directive_of）：
   - none 档直接滤除；index 档清空长原文只保留背景、标题、摘要、要点与阅读指引；full 档保留完整原文；
   - 多条素材线并存时按 observation_id 分组依次排列，不再跨线错落交织；
   - 同素材线跳过了前序段时，在组头补齐符合密级的前情（summary + points）并透传血缘段集合。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Callable, Iterable, Mapping, Sequence

from .. import timeutil
from ..access.labels import strictness
from ..graph.directory import ME, PersonCard
from ..graph.persons import TOKEN
from ..observation.model import Segment
from ..ports import QuestionSpec

ASSESS_CONSUMER = "memory.assess"       # 前哨评估游标名（kristal_consumer_cursors.consumer）
ASPECT_THRESHOLD = 0.5                  # noul >= 0.5 视为命中该关注维度【初值】
RESCUE_THRESHOLD = 0.78                 # choice=none 但某关注维度 noul >= 0.78 时抬升为 index 防漏【初值】
THREAD_CONTEXT_CHARS = 6000             # 单条素材线组头前情最大字数【初值】


class AttentionLevel(StrEnum):
    NONE = "none"
    INDEX = "index"
    FULL = "full"


@dataclass(frozen=True)
class FacetFocus:
    """记忆切面的一个基本关注维度，对应 JEV 的一道二元判别题（noul）。"""

    key: str            # 维度标识，如 "pursuit"、"identity"
    label: str          # 简短名称，用于拼装下游阅读指引与对外展示
    statement: str      # 给 JEV 判别是/否的完整肯定陈述句

    def to_public(self) -> dict[str, str]:
        return {"key": self.key, "label": self.label, "statement": self.statement}


@dataclass(frozen=True)
class FacetSpec:
    """一种记忆切面的认知声明（代码提供默认，部署配置 [memory_types.<name>] 可覆盖）。"""

    title: str
    what: str
    purpose: str
    focus: tuple[FacetFocus, ...]
    ignore: tuple[str, ...]
    criteria_full: str
    criteria_index: str
    criteria_none: str

    @property
    def spec_hash(self) -> str:
        raw = json.dumps(
            [
                self.title,
                self.what,
                self.purpose,
                [(f.key, f.label, f.statement) for f in self.focus],
                list(self.ignore),
                self.criteria_full,
                self.criteria_index,
                self.criteria_none,
            ],
            ensure_ascii=False,
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def to_public(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "what": self.what,
            "purpose": self.purpose,
            "focus": [f.to_public() for f in self.focus],
            "ignore": list(self.ignore),
        }

    def with_overrides(self, cfg: Mapping[str, Any]) -> "FacetSpec":
        """按部署配置局部覆盖切面声明字段。"""
        if not cfg:
            return self
        updates: dict[str, Any] = {}
        for k in ("title", "what", "purpose", "criteria_full", "criteria_index", "criteria_none"):
            if cfg.get(k) is not None:
                v = str(cfg[k]).strip()
                if not v:
                    raise ValueError(f"切面配置 {k} 不能为空字符串")
                updates[k] = v
        if cfg.get("ignore") is not None:
            ig = cfg["ignore"]
            if not isinstance(ig, (list, tuple)) or not all(isinstance(x, str) and x.strip() for x in ig):
                raise ValueError("切面配置 ignore 必须是非空字符串列表")
            updates["ignore"] = tuple(x.strip() for x in ig)
        if cfg.get("focus") is not None:
            raw_focus = cfg["focus"]
            if not isinstance(raw_focus, (list, tuple)) or not raw_focus:
                raise ValueError("切面配置 focus 必须是非空数组")
            parsed: list[FacetFocus] = []
            seen_keys: set[str] = set()
            for idx, item in enumerate(raw_focus):
                if isinstance(item, str) and item.strip():
                    s = item.strip()
                    fk = f"f{idx + 1}"
                    parsed.append(FacetFocus(fk, s[:32], f"这段切片涉及：{s}"))
                elif isinstance(item, Mapping):
                    fk = str(item.get("key") or f"f{idx + 1}").strip()
                    lb = str(item.get("label") or "").strip()
                    st = str(item.get("statement") or "").strip()
                    if not fk or not lb or not st or not re.match(r"^[a-zA-Z0-9_]+$", fk):
                        raise ValueError(f"切面配置 focus[{idx}] 需要合法的 key、label、statement")
                    if fk in seen_keys:
                        raise ValueError(f"切面配置 focus key 重复：{fk}")
                    seen_keys.add(fk)
                    parsed.append(FacetFocus(fk, lb, st))
                else:
                    raise ValueError(f"切面配置 focus[{idx}] 格式不合法")
            updates["focus"] = tuple(parsed)
        return replace(self, **updates) if updates else self

    @classmethod
    def from_config(cls, memory_type: str, cfg: Mapping[str, Any]) -> "FacetSpec":
        """为未内置 facet 的自定义记忆类型从配置构造 FacetSpec。"""
        base = cls(
            title=str(cfg.get("title") or memory_type).strip(),
            what=str(cfg.get("what") or "").strip(),
            purpose=str(cfg.get("purpose") or "提取与本记忆切面相关的关键信息").strip(),
            focus=(FacetFocus("core", "核心相关信息", f"这段切片包含与「{cfg.get('title') or memory_type}」直接相关的信息"),),
            ignore=(),
            criteria_full="直接包含需要保留细节与原文的核心信息",
            criteria_index="包含本切面关心的结论性信息，只需读取要点与摘要",
            criteria_none="与本切面定位无关的内容",
        )
        if not base.what:
            raise ValueError(f"记忆类型 {memory_type} 自定义切面必须提供非空 what")
        return base.with_overrides(cfg)


@dataclass(frozen=True)
class SegmentAttention:
    """kristal_segment_attention 表的一行：一个记忆切面对一段素材的关注档位与命中焦点。"""

    account_domain: str
    user_id: str
    memory_type: str
    segment_id: str
    level: AttentionLevel
    aspects: tuple[str, ...] = ()
    spec_hash: str = ""
    degraded: bool = False
    created_ms: int = 0


def directive_of(spec: FacetSpec | None, att: SegmentAttention | None) -> str:
    """由关注档位和命中的维度确定性拼出简短阅读指引（不调生成模型）。"""
    if spec is None or att is None or att.level is AttentionLevel.NONE:
        return ""
    by_key = {f.key: f.label for f in spec.focus}
    hit_labels = [by_key[k] for k in att.aspects if k in by_key]
    focus_part = f"重点关注{'、'.join(hit_labels)}" if hit_labels else f"围绕「{spec.title}」提取相关信息"
    if att.level is AttentionLevel.INDEX:
        ign = f"；忽略{spec.ignore[0]}" if spec.ignore else ""
        return f"{focus_part}（仅取要点级结论，无需展开过程细节{ign}）"
    return focus_part


# ---------------------------------------------------------------- JEV 单次联合判别请求构造与解析


def _render_tokens_for_jev(text: str, cards: Mapping[str, PersonCard], hints: Mapping[str, str]) -> str:
    """把段内代号换成易懂的称谓供 JEV 判别：{{me}} -> 我（用户本人），agent/人类角色写出名字或身份，不暴露内部哈希。"""
    if not text or "{{" not in text:
        return text or ""

    def sub(m: re.Match[str]) -> str:
        code = m.group(1)
        if code == ME:
            return "我（用户本人）"
        card = cards.get(code)
        if card is not None:
            if card.is_user:
                return "我（用户本人）"
            if card.name and card.relation_to_user:
                return f"{card.name}（{card.relation_to_user}）"
            if card.name:
                return card.name
            if card.relation_to_user:
                return f"熟人（{card.relation_to_user}）"
        hint = hints.get(code)
        return hint if hint else "在场熟人"

    return TOKEN.sub(sub, text)


def render_segment_state(
    seg: Segment,
    roster_specs: Sequence[tuple[str, FacetSpec]],
    *,
    app_name: str = "",
    cards: Mapping[str, PersonCard] | None = None,
) -> str:
    """构造单条 JEV user 消息（含全局启用切面分工参照 + 段客观背景与索引，不含长原文 text）。"""
    cards_map = cards or {}
    roster_lines = ["【当前启用的记忆切面分工参照】"]
    for mt, sp in roster_specs:
        ign = "；".join(sp.ignore[:2])
        roster_lines.append(f"- {mt}（{sp.title}）：{sp.what}。用途：{sp.purpose}。" + (f"不收：{ign}。" if ign else ""))

    codes = seg.person_codes(False)
    roles = list((seg.source_context or {}).get("roles") or ())
    has_me = (ME in codes) or ("user" in roles) or any(
        (c in cards_map and cards_map[c].is_user) for c in codes
    )
    people_bits: list[str] = []
    if has_me:
        people_bits.append("我（用户本人）")
    for c in codes:
        if c == ME:
            continue
        card = cards_map.get(c)
        if card is not None and card.is_user:
            continue
        if card is not None and card.name:
            tag = f"{card.name}（{card.relation_to_user}）" if card.relation_to_user else card.name
            people_bits.append(tag)
        elif seg.person_hints.get(c):
            people_bits.append(seg.person_hints[c])

    title = _render_tokens_for_jev(seg.title, cards_map, seg.person_hints)[:300]
    summary = _render_tokens_for_jev(seg.summary, cards_map, seg.person_hints)[:1200]
    points = [_render_tokens_for_jev(p, cards_map, seg.person_hints)[:400] for p in seg.points[:16]]
    if not points and summary:
        points = [summary[:400]]

    src_ctx = dict(seg.source_context or {})
    meta_lines = [
        "【待评估观察切片】",
        f"素材类型：{seg.kind}/{seg.subtype}",
        f"写入应用：{app_name or seg.owner_app_id}",
        f"来源语境：{json.dumps(src_ctx, ensure_ascii=False)}" if src_ctx else "来源语境：{}",
        f"用户本人是否参与或被提及：{'是' if has_me else '未显式出现'}",
    ]
    if people_bits:
        meta_lines.append(f"已识别角色：{'、'.join(dict.fromkeys(people_bits))}")
    meta_lines.append(f"标题：{title}")
    meta_lines.append(f"摘要：{summary}")
    meta_lines.append("要点：\n" + "\n".join(f"- {p}" for p in points))
    if seg.tags:
        meta_lines.append(f"标签：{'、'.join(seg.tags)}")
    return "\n\n".join(["\n".join(roster_lines), "\n".join(meta_lines)])


def level_question_id(memory_type: str) -> str:
    return f"{memory_type}__level"


def focus_question_id(memory_type: str, focus_key: str) -> str:
    return f"{memory_type}__f__{focus_key}"


def build_questions(targets: Sequence[tuple[str, FacetSpec]]) -> dict[str, QuestionSpec]:
    """为需要判别的记忆切面构造并行 JEV 问题集（每切面 1 道三档 choice + 各关注维度 noul）。"""
    out: dict[str, QuestionSpec] = {}
    for mt, spec in targets:
        ign_text = "；".join(spec.ignore)
        inst = (
            f"针对【{spec.title} ({mt})】（定位：{spec.what}；用途：{spec.purpose}"
            + (f"；明确忽略：{ign_text}" if ign_text else "")
            + "），这段切片应采用哪一档关注度？"
        )
        out[level_question_id(mt)] = QuestionSpec(
            type="choice",
            instructions=inst,
            criteria={
                AttentionLevel.FULL.value: spec.criteria_full,
                AttentionLevel.INDEX.value: spec.criteria_index,
                AttentionLevel.NONE.value: spec.criteria_none,
            },
        )
        for f in spec.focus:
            out[focus_question_id(mt, f.key)] = QuestionSpec(type="noul", instructions=f.statement)
    return out


def parse_assessment_answers(
    seg: Segment,
    targets: Sequence[tuple[str, FacetSpec]],
    answers: Mapping[str, Any],
    now_ms: int,
) -> list[SegmentAttention]:
    """解析 JEV 响应并执行防漏保护（choice=none 但单项焦点极高置信度时抬升为 index）。"""
    out: list[SegmentAttention] = []
    for mt, spec in targets:
        ans_lv = answers.get(level_question_id(mt))
        if not isinstance(ans_lv, Mapping):
            raise ValueError(f"JEV 响应缺少 {level_question_id(mt)}")
        raw_choice = str(ans_lv.get("choice") or "").strip().lower()
        if raw_choice not in (AttentionLevel.FULL.value, AttentionLevel.INDEX.value, AttentionLevel.NONE.value):
            raise ValueError(f"JEV 响应 {level_question_id(mt)} 的选项不合法：{raw_choice!r}")
        level = AttentionLevel(raw_choice)

        matched: list[str] = []
        max_noul = 0.0
        for f in spec.focus:
            ans_f = answers.get(focus_question_id(mt, f.key))
            if isinstance(ans_f, Mapping):
                raw_noul = ans_f.get("noul")
                if isinstance(raw_noul, (int, float)) and not isinstance(raw_noul, bool):
                    val = float(raw_noul)
                    if math.isfinite(val):
                        val = max(0.0, min(1.0, val))
                        max_noul = max(max_noul, val)
                        if val >= ASPECT_THRESHOLD:
                            matched.append(f.key)

        if level is AttentionLevel.NONE and max_noul >= RESCUE_THRESHOLD:
            level = AttentionLevel.INDEX
        if level is AttentionLevel.NONE:
            matched = []

        out.append(
            SegmentAttention(
                account_domain=seg.account_domain,
                user_id=seg.user_id,
                memory_type=mt,
                segment_id=seg.segment_id,
                level=level,
                aspects=tuple(matched),
                spec_hash=spec.spec_hash,
                degraded=False,
                created_ms=now_ms,
            )
        )
    return out


def degraded_attentions(
    seg: Segment,
    targets: Sequence[tuple[str, FacetSpec]],
    now_ms: int,
) -> list[SegmentAttention]:
    """JEV 连续重试仍失败时的安全降级结果：记为 index + degraded=True，保住要点不丢信息且不灌长原文。"""
    return [
        SegmentAttention(
            account_domain=seg.account_domain,
            user_id=seg.user_id,
            memory_type=mt,
            segment_id=seg.segment_id,
            level=AttentionLevel.INDEX,
            aspects=(),
            spec_hash=spec.spec_hash,
            degraded=True,
            created_ms=now_ms,
        )
        for mt, spec in targets
    ]


# ---------------------------------------------------------------- 公共切面投影、按素材线分组与同线前情


@dataclass(frozen=True)
class ProjectedSegment:
    """经认知透镜按目标记忆切面裁剪后的段视图：none 已剔除，index 段 text 为空，full 段带完整原文。"""

    segment: Segment                    # 裁剪后的 Segment（index 时 text=""）
    level: AttentionLevel               # INDEX 或 FULL
    aspects: tuple[str, ...] = ()
    directive: str = ""

    @property
    def segment_id(self) -> str:
        return self.segment.segment_id

    @property
    def observation_id(self) -> str:
        return self.segment.observation_id


@dataclass(frozen=True)
class ObservationGroup:
    """同一条 Observation 素材线下按序排列的一组投影段，附带该组开头被跳过的前序段前情（若有）。"""

    observation_id: str
    segments: tuple[ProjectedSegment, ...]
    thread_context: str = ""                        # 组头同会话前情（仅含密级不更严的前序段摘要与要点）
    context_segments: tuple[Segment, ...] = ()      # 参与生成 thread_context 的前序段（供计入血缘 Label 与 sources）

    @property
    def start_at(self) -> datetime:
        return self.segments[0].segment.start_at

    @property
    def end_at(self) -> datetime:
        return max(x.segment.end_at for x in self.segments)


@dataclass(frozen=True)
class ProjectedChanges:
    """增量日志经认知透镜过滤后的消费批次（供 T3、assign、extract、ExternalMemoryModel 统一使用）。"""

    changes: tuple[Any, ...]            # 对当前记忆切面有效的变化（含全部 REMOVE + 非 none 的 ADD）
    cursor_to: int                      # 本次可安全推进到的目标 revision（未追平时保持原 cursor）
    more: bool = False                  # 是否还有未读完的已评估日志


def format_thread_context(
    earlier: Sequence[Segment],
    max_visibility: str,
    limit: int = THREAD_CONTEXT_CHARS,
) -> tuple[str, tuple[Segment, ...]]:
    """构造同素材线被跳过前序段的只读前情（由近到远保留 summary + points，严守密级边界）。
    返回 (前情文本, 实际用到的前序段元组)。"""
    usable = [s for s in earlier if not s.superseded and strictness(s.visibility) >= strictness(max_visibility)]
    if not usable:
        return "", ()
    picked: list[tuple[str, Segment]] = []
    used = 0
    for s in reversed(usable):
        start = timeutil.local(s.start_at, s.utc_offset)
        head = f"[{start:%m-%d %H:%M}–{timeutil.hms(s.end_at, s.utc_offset)[:5]}] {s.title}"
        full_block = "\n".join([head, f"摘要：{s.summary}", *(f"- {p}" for p in s.points)])
        short_block = head
        blk = full_block if used + len(full_block) <= limit else (short_block if used + len(short_block) <= limit else "")
        if not blk:
            break
        picked.append((blk, s))
        used += len(blk)
    if not picked:
        return "", ()
    picked.reverse()
    omitted = len(usable) - len(picked)
    prefix = [f"（同素材线更早还有 {omitted} 段已略）"] if omitted > 0 else []
    return "\n\n".join([*prefix, *(b for b, _ in picked)]), tuple(s for _, s in picked)


def group_by_observation(
    projected: Iterable[ProjectedSegment],
    earlier_loader: Callable[[str, datetime, int], Sequence[Segment]] | None = None,
) -> list[ObservationGroup]:
    """将多条素材线的投影段按 observation_id 分组：
    - 组内严格按 (start_at, seq, segment_id) 升序排列；
    - 组间按各组首段的 (start_at, 首次出现序) 升序排列，彻底消除多线并发时的错落跳线；
    - 若某组存在被跳过的前序同线切片（如首段 seq > 0，或组内段号不连续），通过 earlier_loader 补齐同线前情。"""
    buckets: dict[str, list[ProjectedSegment]] = {}
    for ps in projected:
        buckets.setdefault(ps.observation_id, []).append(ps)
    if not buckets:
        return []

    ordered_oids = sorted(
        buckets,
        key=lambda oid: (min(x.segment.start_at for x in buckets[oid]), oid),
    )
    groups: list[ObservationGroup] = []
    for oid in ordered_oids:
        xs = sorted(buckets[oid], key=lambda x: (x.segment.start_at, x.segment.seq, x.segment_id))
        in_group_ids = {x.segment_id for x in xs}
        first = xs[0].segment
        # 判断是否存在不在本组里的同线前序段（首段 seq > 0，或组内 seq 有跳号）
        has_gap = first.seq > 0 or any(
            xs[i].segment.seq > xs[i - 1].segment.seq + 1 for i in range(1, len(xs))
        )
        ctx_text = ""
        ctx_segs: tuple[Segment, ...] = ()
        if has_gap and earlier_loader is not None:
            last_seg = xs[-1].segment
            candidates = [
                s for s in earlier_loader(oid, last_seg.start_at, last_seg.seq)
                if s.segment_id not in in_group_ids
                and (s.start_at, s.seq) < (last_seg.start_at, last_seg.seq)
            ]
            if candidates:
                # 整组共用前情时，只能引用对组内最宽密级也安全的段，绝不把严密级前情泄露进宽密级组
                widest_vis = max((x.segment.visibility for x in xs), key=strictness)
                ctx_text, ctx_segs = format_thread_context(candidates, widest_vis)
        groups.append(ObservationGroup(oid, tuple(xs), ctx_text, ctx_segs))
    return groups


# ---------------------------------------------------------------- Reader 兼容分发（支持测试桩 FakeReader 缺省投影方法时平滑回退）


def read_project_segments(reader: Any, key: Any, model: Any, segments: Sequence[Segment]) -> list[ProjectedSegment]:
    fn = getattr(reader, "project_segments", None)
    if fn is not None:
        return fn(key, model, segments)
    return [
        ProjectedSegment(s, AttentionLevel.FULL)
        for s in segments
        if not s.superseded and model.consumes(s.kind, s.subtype, s.owner_app_id)
    ]


def read_projected_on_day(reader: Any, key: Any, model: Any, day: Any) -> list[ProjectedSegment]:
    fn = getattr(reader, "projected_on_day", None)
    if fn is not None:
        return fn(key, model, day)
    return read_project_segments(reader, key, model, reader.segments_on_day(key, day))


def read_group_observations(reader: Any, key: Any, projected: Sequence[ProjectedSegment]) -> list[ObservationGroup]:
    fn = getattr(reader, "group_observations", None)
    if fn is not None:
        return fn(key, projected)
    return group_by_observation(projected)


# ---------------------------------------------------------------- 内置默认切面声明（从各记忆自身的基本属性出发）

LIFE_TIMELINE_FACET = FacetSpec(
    title="人生叙事与人生事件",
    what="以用户本人为主角的长期人生自传（日/月/年章节）与持续推进的人生事件线",
    purpose="记录用户真实经历的生活现场、正在推进的目标与项目进展、重大人生决定、处境变迁与真实心境",
    focus=(
        FacetFocus(
            "pursuit",
            "目标与项目推进",
            "这段切片记录了用户本人正在推进的工作项目、产品研发、学习创作或具体目标的行动与进展",
        ),
        FacetFocus(
            "milestone",
            "重要决定与人生境遇",
            "这段切片涉及用户本人或至亲家人的工作变动、搬家置业、财务大项、医疗健康或重要决定",
        ),
        FacetFocus(
            "scene",
            "生活现场与日常习惯",
            "这段切片记录了用户本人亲历的具体生活场景、聚会出游、居家事务或持续性的生活习惯",
        ),
        FacetFocus(
            "inner",
            "真实心境与价值思考",
            "这段切片反映了用户本人的真实情绪感受、压力状态、自我审视或人生态度",
        ),
    ),
    ignore=(
        "具体的代码修改细节、报错堆栈、命令行输出与底层技术参数过程",
        "无用户本人参与或处境关联的纯第三方技术文档、公开论文、他人独立会议录屏或压测报告",
    ),
    criteria_full=(
        "直接承载用户本人的个人生活现场、与亲友同事的深入交谈、人生重大决定、家庭健康事务、"
        "阶段心境感悟或第一手个人随笔，需要结合原文还原场景细节与原话质感"
    ),
    criteria_index=(
        "反映用户本人正在推进某项工作开发、技术任务或日常事务，只需读取标题、摘要与要点即可掌握"
        "用户推进了什么项目及结果，无需读取原文中的代码或操作过程细节"
    ),
    criteria_none=(
        "纯外部第三方参考文档/报告/压测图表，或完全不包含用户本人参与、行动、处境与想法的材料"
    ),
)

SOCIAL_GRAPH_FACET = FacetSpec(
    title="社交图谱记忆",
    what="以用户本人为中心的现实人际关系网络与人物关系记忆卡",
    purpose="识别用户现实生活中认识的具体人物（亲友、伴侣、同事、合作方），追踪彼此身份关系、共同经历、人物特点与亲疏演变",
    focus=(
        FacetFocus(
            "identity",
            "人物身份与关系定位",
            "这段切片出现了用户现实熟人（亲友、伴侣、同事、合作方）的姓名、称谓、职责分工或与用户的关系",
        ),
        FacetFocus(
            "interaction",
            "直接往来与共同经历",
            "这段切片包含用户与现实熟人的直接交谈、工作协作、聚餐出游、帮忙托付或具体日程约定",
        ),
        FacetFocus(
            "traits",
            "熟人特点与近况动态",
            "这段切片透露了用户现实熟人的性格作风、喜好习惯、身体状况或近期个人动态",
        ),
        FacetFocus(
            "rapport",
            "关系亲疏与人际网络",
            "这段切片体现了用户与熟人之间的信任、摩擦、态度变化，或熟人彼此之间的社会关系",
        ),
    ),
    ignore=(
        "仅用户与 AI 助手（如 Claude Code、智能助手）之间的纯技术问答且未提及任何现实他人",
        "无用户本人参与的纯外部文档署名作者、公众人物、虚构角色或一次性匿名陌生服务问答",
    ),
    criteria_full=(
        "包含用户与现实熟人的直接交谈互动，或用户在对话/笔记中实质提及现实熟人（亲友、伴侣、同事）的"
        "身份关系、具体约定、健康近况或态度信号，需结合原文提取完整人物线索"
    ),
    criteria_index=(
        "仅简短带过某位已知现实熟人的常规工作状态或客观日程，段要点已完整表达，无需读原文"
    ),
    criteria_none=(
        "未出现也未提及任何与用户有现实社会关系的具体他人（例如纯用户与 AI 助手的代码调试、"
        "无用户本人参与的外部技术文档/压测报告/第三方录屏、或无熟人身份的陌生问答）"
    ),
)

EXTERNAL_FACT_FACET = FacetSpec(
    title="通用事实与偏好记忆",
    what="面向外部记忆框架的关于用户本人的原子事实、偏好习惯与待办约定集合",
    purpose="提取长期可复用的用户背景属性、个人偏好规矩与明确计划，过滤寒暄与机械噪音以减轻外部框架抽取压力",
    focus=(
        FacetFocus(
            "fact",
            "个人背景与客观事实",
            "这段切片包含关于用户本人的职业项目、所在地、家庭情况、技能或工作环境等客观事实",
        ),
        FacetFocus(
            "preference",
            "偏好习惯与处事规则",
            "这段切片包含用户明确表达的个人喜好、生活习惯、工具偏好或明确立下的开发/行事规矩",
        ),
        FacetFocus(
            "plan",
            "待办计划与明确约定",
            "这段切片包含用户接下来的明确计划、待办事项、时间安排或对外的承诺约定",
        ),
    ),
    ignore=(
        "无实质事实的纯寒暄客套、重复测试输出、报错堆栈日志",
        "与用户本人无关的纯外部公开文档或第三方压测数据",
    ),
    criteria_full=(
        "包含高密度的用户个人偏好、立下的具体规矩、重要背景事实或多轮细腻意图，适合将完整对话交由外部框架抽取"
    ),
    criteria_index=(
        "长篇过程记录（如多轮调试对话）中夹带少量项目进展或计划事实，只需消费提炼好的干净要点即可，无需送入原始长对话"
    ),
    criteria_none=(
        "纯外部无关参考资料、纯系统报错日志，或不含任何可复用用户事实、偏好与计划的内容"
    ),
)
