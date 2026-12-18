"""所有 kind 共用的策略实现（internals/pipeline.md §6.4）。新 kind 一般只要写自己的 UnitExtractor，其余直接复用。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Sequence

from ... import timeutil
from ...access.labels import strictness
from ...graph.directory import ME, PersonCodec, token
from ...models import ItemRecord
from ...ports import Generator
from ..model import ObservationState, RenderedSegment, Segment, SegmentDraft, SegmentPlan, TailState, \
    Understanding, Unit
from ..strategies import ObservationBuilder, SegmentationPolicy, \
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
        for u in sorted(units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator)):
            if cur:
                prev_end = max(x.end for x in cur)
                gap = (u.at - prev_end).total_seconds()
                dur = (u.end - cur[0].at).total_seconds()
                speaker_changed = (u.speaker, u.speaker_tag) != (cur[-1].speaker, cur[-1].speaker_tag)
                soft = dur >= self.max_duration and (gap >= self.pause or speaker_changed)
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
    """对话类（聊天、助手会话）的切段：一条消息就是一个单元，支持消息条数与正文字符数双重阈值（internals/pipeline.md §6.6）。

    - 硬切：相邻消息间隔 > gap；
    - 软切：累计满 max_messages 条或满 max_chars 字符后：
      - align_user_turn=True（agent.session）：在下一轮 `role == "user"` 提问开始前切开，保证每组 User→Assistant QA 不被劈成两半；
      - align_user_turn=False：在下一个“间隔 ≥ pause 或换说话人”处切；
    - 强切：≥ 1.5 × max_messages 条或 ≥ 1.5 × max_chars 字符；
    - 尾部闭合、重切时找受影响的已闭合段，和 GapDurationSegmentation 一样。
    """

    gap: float = 1800               # 【初值】
    max_messages: int = 60          # 【初值】
    max_chars: int = 30000          # 【初值】0 表示不限制字符数
    pause: float = 60               # 【初值】
    align_user_turn: bool = False   # True：对齐完整 QA 轮次（在新的 user 轮前切开）

    def plan(self, units: Sequence[Unit], tail: TailState, now: datetime) -> SegmentPlan:
        groups: list[list[Unit]] = []
        cur: list[Unit] = []
        cur_chars = 0
        hard_msgs = max(1, int(1.5 * self.max_messages))
        hard_chars = int(1.5 * self.max_chars) if self.max_chars > 0 else 0
        for u in sorted(units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator)):
            u_len = len(u.text)
            if cur:
                gap = (u.at - max(x.end for x in cur)).total_seconds()
                over_soft = len(cur) >= self.max_messages or (self.max_chars > 0 and cur_chars >= self.max_chars)
                over_hard = len(cur) >= hard_msgs or (hard_chars > 0 and cur_chars >= hard_chars)
                if self.align_user_turn:
                    soft = over_soft and u.role == "user"
                else:
                    soft = over_soft and (gap >= self.pause or u.speaker != cur[-1].speaker)
                if gap > self.gap or soft or over_hard:
                    groups.append(cur)
                    cur = []
                    cur_chars = 0
            cur.append(u)
            cur_chars += u_len
        if cur and self._silent(cur, tail, now):
            groups.append(cur)
            cur = []
        return SegmentPlan(tuple(SegmentDraft(tuple(g)) for g in groups), tuple(cur))


class TimelineRenderer(SegmentRenderer):
    """通用渲染：条目按时间与序号排列，人物用代号；有说话人时纯文本每行 `[HH:MM:SS] {{p_3}}：文本`，无说话人时直接输出内容文本。

    merge_speaker=True 时同一说话人连续的单元合并成一条（音视频的一句句话，连续同源音频块自动合并毫秒区间与描述）；
    对话这类一条就是一条的设为 False。
    """

    def __init__(self, merge_speaker: bool = True):
        self.merge_speaker = merge_speaker

    def render(self, draft: SegmentDraft) -> RenderedSegment:
        units = sorted(draft.units, key=lambda u: (u.at, u.item_id, u.seq, u.ref.locator))
        offset = units[0].utc_offset
        entries: list[dict[str, Any]] = []
        entry_tags: list[str | None] = []
        lines: list[str] = []
        for u in units:
            last = entries[-1] if entries else None
            last_tag = entry_tags[-1] if entry_tags else None
            same_file = (last["source"].get("locator") or {}).get("file_index") == u.locator.get("file_index") if last else False
            if (self.merge_speaker and last is not None and last.get("speaker") == u.speaker
                    and last_tag == u.speaker_tag and last.get("role") == u.role
                    and last["source"]["item_id"] == u.item_id and same_file):
                last["content"] = _merge_blocks(last["content"], u.content)
                if u.end_at is not None or last.get("end_at") is not None:
                    last["end_at"] = timeutil.iso(u.end)
                merged_loc = _merge_locator(last["source"].get("locator") or {}, u.locator)
                last["source"] = {"item_id": u.item_id, **({"locator": merged_loc} if merged_loc else {})}
                lines[-1] = _join_utterances(lines[-1], u.text)
                continue
            src = {"item_id": u.item_id, **({"locator": dict(u.locator)} if u.locator else {})}
            entry: dict[str, Any] = {"at": timeutil.iso(u.at)}
            if u.end_at is not None or u.speaker:
                entry["end_at"] = timeutil.iso(u.end)
            if u.speaker:
                entry["speaker"] = u.speaker
            if u.role:
                entry["role"] = u.role
            entry["content"] = [dict(b) for b in u.content]
            entry["source"] = src
            entries.append(entry)
            entry_tags.append(u.speaker_tag)
            who = _who(u)
            lines.append((f"[{timeutil.hms(u.at, offset)}] {who}：" if who else "") + u.text)
        persons = list(dict.fromkeys(u.speaker for u in units if u.speaker and _is_code(u.speaker)))
        hints = {u.speaker: u.speaker_name for u in units if u.speaker and _is_code(u.speaker) and u.speaker_name}
        return RenderedSegment(entries=entries, text="\n".join(x for x in lines if x),
                               sources=_sources(units), persons=persons, person_hints=hints, start=draft.start,
                               end=draft.end, utc_offset=offset, label=draft.label)


def _is_code(s: str) -> bool:
    return s == ME or s.startswith("p_")


def _who(u: Unit) -> str | None:
    if not u.speaker:
        return None
    return token(u.speaker) if _is_code(u.speaker) else u.speaker


def _join_utterances(a: str, b: str) -> str:
    """连续短句合并：前句末与后句首均为 ASCII 字母数字（如无标点英文分句）时补单空格，中文或带标点分句保持原样衔接。"""
    if not a:
        return b
    if not b:
        return a
    if a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum():
        return f"{a} {b}"
    return f"{a}{b}"


def _merge_blocks(prev: list[dict[str, Any]], incoming: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    out = [dict(b) for b in prev]
    for b in incoming:
        cur = dict(b)
        if (out and out[-1].get("type") == "audio" and cur.get("type") == "audio"
                and out[-1].get("ref") and out[-1].get("ref") == cur.get("ref")):
            a = out[-1]
            if a.get("time_ms") and cur.get("time_ms"):
                a["time_ms"] = [min(a["time_ms"][0], cur["time_ms"][0]), max(a["time_ms"][1], cur["time_ms"][1])]
            if cur.get("description"):
                a["description"] = _join_utterances(a.get("description") or "", cur["description"])
            continue
        out.append(cur)
    return out


def _msg_bounds(loc: dict[str, Any]) -> tuple[str, str] | None:
    if "message_ids" in loc and isinstance(loc["message_ids"], list) and len(loc["message_ids"]) == 2:
        return str(loc["message_ids"][0]), str(loc["message_ids"][1])
    if "message_id" in loc:
        mid = str(loc["message_id"])
        return mid, mid
    return None


def _merge_locator(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if not a:
        return dict(b)
    if not b:
        return dict(a)
    same_fidx = a.get("file_index") if "file_index" in a and a.get("file_index") == b.get("file_index") else None
    prefix = {"file_index": same_fidx} if same_fidx is not None else {}
    if "time_ms" in a and "time_ms" in b and ("file_index" not in a or same_fidx is not None):
        return {**prefix, "time_ms": [min(a["time_ms"][0], b["time_ms"][0]), max(a["time_ms"][1], b["time_ms"][1])]}
    if "pages" in a and "pages" in b:
        return {**prefix, "pages": [min(a["pages"][0], b["pages"][0]), max(a["pages"][1], b["pages"][1])]}
    ma, mb = _msg_bounds(a), _msg_bounds(b)
    if ma and mb:
        first, last = ma[0], mb[1]
        return {"message_id": first} if first == last else {"message_ids": [first, last]}
    if "file_index" in a or "file_index" in b:
        return dict(prefix)
    return dict(a)


def _sources(units: list[Unit]) -> list[dict[str, Any]]:
    by_item: dict[str, dict[str, Any]] = {}
    for u in units:
        if u.item_id not in by_item:
            by_item[u.item_id] = {"item_id": u.item_id, "item_version": u.item_version,
                                  "owner_app_id": u.group.owner_app_id, "locator": dict(u.locator)}
        else:
            by_item[u.item_id]["locator"] = _merge_locator(by_item[u.item_id]["locator"], u.locator)
    out: list[dict[str, Any]] = []
    for s in by_item.values():
        loc = s.pop("locator", None)
        if loc:
            s["locator"] = loc
        out.append(s)
    return out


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
            "time_range": f"{timeutil.local(seg.start, offset):%Y-%m-%d (%a) %H:%M} – {timeutil.hms(seg.end, offset)[:5]}",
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
        return ObservationState(tiers, dict(state.media_cache))

    def context_for(self, state: ObservationState, visibility: str) -> str:
        t = state.tiers.get(strictness(visibility))
        if not t or not t.get("progress"):
            return ""
        return "进度：" + " → ".join(t["progress"]) + (f"\n最近一段：{t['recent']}" if t.get("recent") else "")
