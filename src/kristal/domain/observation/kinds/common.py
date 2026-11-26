"""所有 kind 共用的策略实现（internals/pipeline.md §6.4）。新 kind 一般只要写自己的 UnitExtractor，其余直接复用。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Sequence

from ... import timeutil
from ...access.labels import strictness
from ...graph.directory import ME, PersonCodec, real_name, token
from ...models import ItemRecord
from ...ports import Generator
from ..identities import IDENTIFY, guard
from ..model import FILE_BLOCKS, ObservationState, RenderedSegment, Segment, SegmentDraft, SegmentPlan, TailState, \
    Understanding, Unit
from ..strategies import IdentityContext, IdentityResolver, IdentityVerdict, ObservationBuilder, SegmentationPolicy, \
    SegmentRenderer, SegmentUnderstander, ThreadResolver, UnderstandContext
from ..understanding import UNDERSTAND


def describe_material(kind: str, subtype: str, contexts: list[dict[str, Any] | None]) -> str:
    """给模型的“这是什么素材”：kind/subtype 加上各层 context 的说明（concepts §7：app < 类型 < Profile 类型配置 < 单条）。"""
    bits = [c.get("description") or c.get("background") for c in contexts if c]
    focus = [f for c in contexts if c for f in (c.get("focus") or [])]
    out = f"{kind}/{subtype}"
    if any(bits):
        out += "（" + "；".join(b for b in bits if b) + "）"
    if focus:
        out += f"；关注：{'、'.join(dict.fromkeys(focus))}"
    return out


class ItemThread(ThreadResolver):
    """直接用写入时补好的 thread_id。"""

    def thread_of(self, item: ItemRecord) -> str:
        return item.thread_id


@dataclass(frozen=True)
class GapDurationSegmentation(SegmentationPolicy):
    """按时间和长度切段，和文件边界、密级都无关（concepts §6.2）。数值都是【初值】，可按 kind 换一组。

    - 硬切：相邻单元间隔 > gap；
    - 软切：累计 ≥ max_duration 后，在下一个“停顿 ≥ pause 或换人”的地方切；强切：≥ 1.5 × max_duration；
    - 尾部闭合：素材线静默 silence 秒（以“最后一个单元的结束”和“最后到达”中较晚的为准），尾部才成段。
      存量导入时中间的段因为后面还有单元，立即被硬切 / 软切出来，只有最后一段要等。
    """

    gap: float = 300
    max_duration: float = 900
    silence: float = 600
    pause: float = 2

    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan:
        groups: list[list[Unit]] = []
        cur: list[Unit] = []
        for u in sorted(units, key=lambda u: (u.at, u.item_id, u.ref.locator)):
            if cur:
                prev_end = max(x.end for x in cur)
                gap = (u.at - prev_end).total_seconds()
                dur = (u.end - cur[0].at).total_seconds()
                soft = dur >= self.max_duration and (gap >= self.pause or u.speaker != cur[-1].speaker)
                if gap > self.gap or soft or dur >= 1.5 * self.max_duration:
                    groups.append(cur)
                    cur = []
            cur.append(u)
        if cur and self._silent(cur, tail, now):
            groups.append(cur)
            cur = []
        return SegmentPlan(tuple(SegmentDraft(tuple(g)) for g in groups), tuple(cur))

    def _quiet_since(self, tail: Sequence[Unit], state: TailState, now: datetime) -> datetime:
        # 未来的结束时间不参与（调用方时钟偏差、未来时间的数据）：否则尾部要一直等到那个时刻，此时只看到达时间
        ends = [u.end for u in tail if u.end <= now]
        arrivals = [u.arrived_at for u in tail] + ([state.last_arrival_at] if state.last_arrival_at else [])
        return max([*ends, *arrivals])

    def _silent(self, tail: Sequence[Unit], state: TailState, now: datetime) -> bool:
        return (now - self._quiet_since(tail, state, now)).total_seconds() >= self.silence

    def affected(self, closed: Sequence[Segment], new_units: Sequence[Unit]) -> list[Segment]:
        if not new_units:
            return []
        lo = min(u.at for u in new_units) - timedelta(seconds=self.gap)
        hi = max(u.end for u in new_units) + timedelta(seconds=self.gap)
        return [s for s in closed if not s.superseded and s.start_at <= hi and s.end_at >= lo]

    def wake_after(self, tail: Sequence[Unit], tail_state: TailState, now: datetime) -> float:
        due = self._quiet_since(tail, tail_state, now) + timedelta(seconds=self.silence)
        return max(1.0, (due - now).total_seconds() + 1)


@dataclass(frozen=True)
class MessageCountSegmentation(GapDurationSegmentation):
    """对话类（聊天、助手会话）的切段：一条消息就是一个单元，长短按条数而不是时长算（internals/pipeline.md §6.6）。

    - 硬切：相邻消息间隔 > gap；
    - 软切：攒满 max_messages 条后，在下一个“间隔 ≥ pause 或换人”的地方切；强切：≥ 1.5 × max_messages 条；
    - 尾部闭合、重切时找受影响的已闭合段，和 GapDurationSegmentation 一样。
    """

    gap: float = 1800          # 【初值】
    max_messages: int = 60     # 【初值】
    pause: float = 60          # 【初值】

    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan:
        groups: list[list[Unit]] = []
        cur: list[Unit] = []
        for u in sorted(units, key=lambda u: (u.at, u.item_id, u.ref.locator)):
            if cur:
                gap = (u.at - max(x.end for x in cur)).total_seconds()
                soft = len(cur) >= self.max_messages and (gap >= self.pause or u.speaker != cur[-1].speaker)
                if gap > self.gap or soft or len(cur) >= 1.5 * self.max_messages:
                    groups.append(cur)
                    cur = []
            cur.append(u)
        if cur and self._silent(cur, tail, now):
            groups.append(cur)
            cur = []
        return SegmentPlan(tuple(SegmentDraft(tuple(g)) for g in groups), tuple(cur))


class TimelineRenderer(SegmentRenderer):
    """通用渲染：条目按时间排列，人物用代号；纯文本每行 `[HH:MM:SS] {{p_3}}：文本`；每个来源文件一个附件。

    merge_speaker=True 时同一说话人连续的单元合并成一条（音视频的一句句话）；对话这类一条就是一条的设为 False。
    """

    def __init__(self, merge_speaker: bool = True):
        self.merge_speaker = merge_speaker

    def render(self, draft: SegmentDraft) -> RenderedSegment:
        units = sorted(draft.units, key=lambda u: (u.at, u.item_id, u.ref.locator))
        offset = units[0].utc_offset
        entries: list[dict[str, Any]] = []
        lines: list[str] = []
        for u in units:
            last = entries[-1] if entries else None
            if (self.merge_speaker and last is not None and last["speaker"] == u.speaker and last["role"] == u.role
                    and last["source"]["item_id"] == u.item_id):
                last["content"] = last["content"] + list(u.content)
                last["end_at"] = timeutil.iso(u.end)
                last["source"]["locator"] = _merge_locator(last["source"]["locator"], u.locator)
                lines[-1] = lines[-1] + u.text
                continue
            entries.append({"at": timeutil.iso(u.at), "end_at": timeutil.iso(u.end), "speaker": u.speaker,
                            "role": u.role, "content": list(u.content),
                            "source": {"item_id": u.item_id, "locator": dict(u.locator)}})
            who = _who(u)
            lines.append(f"[{timeutil.hms(u.at, offset)}] " + (f"{who}：" if who else "") + u.text)
        persons = list(dict.fromkeys(u.speaker for u in units if u.speaker and _is_code(u.speaker)))
        hints = {u.speaker: u.speaker_name for u in units if u.speaker and _is_code(u.speaker) and u.speaker_name}
        return RenderedSegment(entries=[{k: v for k, v in e.items() if v is not None} for e in entries],
                               text="\n".join(lines), data={}, attachments=_attachments(units),
                               sources=_sources(units), persons=persons, person_hints=hints, start=draft.start,
                               end=draft.end, utc_offset=offset, label=draft.label)


def _is_code(s: str) -> bool:
    return s == ME or s.startswith("p_")


def _who(u: Unit) -> str | None:
    if not u.speaker:
        return None
    return token(u.speaker) if _is_code(u.speaker) else u.speaker


def _merge_locator(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if "time_ms" in a and "time_ms" in b:
        return {"time_ms": [min(a["time_ms"][0], b["time_ms"][0]), max(a["time_ms"][1], b["time_ms"][1])]}
    return a


def _sources(units: list[Unit]) -> list[dict[str, Any]]:
    by_item: dict[str, dict[str, Any]] = {}
    for u in units:
        s = by_item.setdefault(u.item_id, {"item_id": u.item_id, "item_version": u.item_version,
                                           "owner_app_id": u.group.owner_app_id, "locator": dict(u.locator)})
        s["locator"] = _merge_locator(s["locator"], u.locator)
    return list(by_item.values())


def _attachments(units: list[Unit]) -> list[dict[str, Any]]:
    """段的附件（data-model SegmentAttachment）：音视频原文的片段（clip），加上消息里夹带的文件（inline）。
    只引用原文里的文件，不复制；理解只看文字和占位，附件留给需要多模态的记忆类型自己取用。"""
    out: dict[str, dict[str, Any]] = {}
    inline: list[dict[str, Any]] = []
    for u in units:
        for b in u.content:
            if b.get("type") in FILE_BLOCKS and b.get("ref"):
                inline.append({"type": b["type"], "ref": b["ref"], "item_id": u.item_id, "item_version": u.item_version,
                               "role": "inline", "anchor_at": timeutil.iso(u.at), "locator": dict(u.locator),
                               **{k: b[k] for k in ("mime_type", "name") if b.get(k)}})
        if not u.file:
            continue
        a = out.get(u.item_id)
        rng = u.locator.get("time_ms")
        if a is None:
            out[u.item_id] = {"type": u.file["type"], "ref": u.file["ref"], "item_id": u.item_id,
                              "item_version": u.item_version, "role": "clip", "anchor_at": timeutil.iso(u.at),
                              **({"range_ms": list(rng)} if rng else {})}
        elif rng and "range_ms" in a:
            a["range_ms"] = [min(a["range_ms"][0], rng[0]), max(a["range_ms"][1], rng[1])]
    return list(out.values()) + inline


class LlmUnderstander(SegmentUnderstander):
    """经 Generator 端口调模型理解一段；人物表由 PersonCodec 编码，输出里的代号校验后存成模板。
    stage 是这个清洗规则包声明的模型阶段（observation.understand.<profile>），模型配置按它选模型。"""

    def __init__(self, generator: Generator, stage: str, scene: str = ""):
        self.generator = generator
        self.spec = replace(UNDERSTAND, stage=stage)
        self.stages = (stage,)
        self.scene = scene   # 这类素材是什么场景（如“即时聊天”），拼在素材说明前面；提示词正文不变

    def understand(self, seg: RenderedSegment, ctx: UnderstandContext) -> Understanding:
        codec = PersonCodec(seg.persons, seg.person_hints, ctx.persons)
        offset = seg.utc_offset
        material = f"{self.scene}：{ctx.material}" if self.scene else ctx.material
        payload = {
            "material": material, "material_short": ctx.material.split("（")[0],
            "time_range": f"{timeutil.local(seg.start, offset):%Y-%m-%d %H:%M} – {timeutil.hms(seg.end, offset)[:5]}",
            "clock_range": f"{timeutil.hms(seg.start, offset)[:5]}–{timeutil.hms(seg.end, offset)[:5]}",
            # 模型只看短代号（P1、P2）：先编码输入，再生成人物表
            "progress": codec.encode(ctx.progress), "text": codec.encode(seg.text),
        }
        payload["persons"] = codec.table()
        out = self.generator.run(self.spec, payload, trace=ctx.trace)
        topics = tuple({**t, "what": codec.decode(t["what"]), "quote": codec.decode(t["quote"])}
                       for t in out.get("topics") or [])
        return Understanding(codec.decode(out["title"]), codec.decode(out["summary"]), tuple(out["tags"]),
                             codec.decode(out.get("scene") or ""), topics, out.get("mood") or "")


class LlmIdentityResolver(IdentityResolver):
    """经 Generator 端口让模型按上下文认人（提示词 observation/identities.py）：这一段里身份没定的人，
    是用户已经认识的哪一个、素材里怎么称呼他。模型只看短代号；已认识的人带名字和读音（转写里的名字常是同音错字）。
    stage 由清洗规则包声明（observation.identify.<profile>）。"""

    def __init__(self, generator: Generator, stage: str):
        self.generator = generator
        self.spec = replace(IDENTIFY, stage=stage)
        self.stages = (stage,)

    def resolve(self, seg: RenderedSegment, ctx: IdentityContext) -> list[IdentityVerdict]:
        todo = [c for c in ctx.unresolved if c in seg.persons]
        if not todo:
            return []
        codec = PersonCodec(seg.persons, seg.person_hints, {**ctx.persons, **{k.code: k for k in ctx.known}})
        text = codec.encode(seg.text)
        present = [codec.cards[ME].line(token(ME))]
        for code in seg.persons:
            if code == ME or codec.short(code) == ME:
                continue
            tok = token(codec.short(code))
            if code in todo:
                hint = real_name(seg.person_hints.get(code))
                present.append(f"- {tok}：身份未知" + (f"；转写里标的名字：{hint}" if hint else ""))
            else:
                present.append(codec.cards[code].line(tok))
        payload = {
            "material": ctx.material, "progress": codec.encode(ctx.progress), "text": text,
            "present": "\n".join(present), "unresolved": [codec.short(c) for c in todo],
            "hints": {codec.short(c): n for c in todo if (n := real_name(seg.person_hints.get(c)))},
            "known": "\n".join(k.line(token(codec.short(k.code))) for k in ctx.known),
            "known_names": [{"code": codec.short(k.code), "names": [k.name, *k.aliases, *k.spoken_names]}
                            for k in ctx.known],
        }
        out = self.generator.run(self.spec, payload, trace=ctx.trace)
        verdicts = [IdentityVerdict(codec.long(r["who"]) or "", codec.long(r["same_as"]) if r["same_as"] else None,
                                    r["name"], r["evidence"]) for r in out["persons"]]
        return guard(verdicts, todo, [k.code for k in ctx.known], [c for c in seg.persons if c not in todo])


class TieredSummaryBuilder(ObservationBuilder):
    """分档摘要：密级从严到宽编号 0–3，段的密级取段内最严；absorb 更新所有 v ≤ s 的档（只吸收不比 v 严的段）。
    每档保留最近几段的标题（进度线）和最后一段的摘要（最近进展）。"""

    def __init__(self, keep: int = 8):
        self.keep = keep

    def absorb(self, state: ObservationState, seg: Segment) -> ObservationState:
        s = strictness(seg.visibility)
        tiers = {k: dict(v) for k, v in state.tiers.items()}
        for v in range(0, s + 1):
            t = tiers.setdefault(v, {"progress": [], "recent": ""})
            t["progress"] = (list(t.get("progress", [])) + [seg.title])[-self.keep:]
            t["recent"] = seg.summary
        return ObservationState(tiers)

    def context_for(self, state: ObservationState, visibility: str) -> str:
        t = state.tiers.get(strictness(visibility))
        if not t or not t.get("progress"):
            return ""
        return "进度：" + " → ".join(t["progress"]) + (f"\n最近一段：{t['recent']}" if t.get("recent") else "")
