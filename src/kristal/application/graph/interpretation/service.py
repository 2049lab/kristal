"""画像第二层（解读）的编排（concepts §8.8、internals/profile.md §7）：一种任务 person.interpret，同一人一张。

- 触发：第一层写成新的一版（画像服务写完快照后回调 profile_written）→ 投一张，按人去重、延迟 interpret_delay_seconds，
  期间第一层再更新合进同一张；执行时读最新一份快照。第一层的信号清空 → 解读一并删掉。第一层不认识这里，只调回调。
- 一次执行：按 after 分层，同一层的几项并行；每项 hold（频控）→ brief（取材）→ due（要不要跑）→ 调模型 → finish → 去 AI 味的定点改句。
  没跑的项从上一份带过来，合成完整的一份，写在依据的快照那一天（每人每天至多一份）。某一项模型失败：别的项照常写入，
  然后抛出交给任务重试（写过的项指纹没变，重试时跳过）。
- 不认识具体的记忆类型、具体是哪一项：取材经 Sources，各项经 InterpretationPiece 的几个方法。
- 单向：第一层的输入里永远没有这里写的东西（存在单独的表里，画像 JSON 里没有）。
"""

from __future__ import annotations

import json
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from kristal.domain import timeutil
from kristal.domain.graph import profile as prof
from kristal.domain.graph.directory import ME, PersonCodec
from kristal.domain.graph.interpretation.base import Brief, InterpretationPiece, PieceState, levels
from kristal.domain.graph.interpretation.moment import moment
from kristal.domain.graph.interpretation.registry import KEYS, PIECES
from kristal.domain.graph.persons import PersonRecord
from kristal.domain.graph.repositories import InterpretationRecord
from kristal.domain.models import Lane
from kristal.domain.ports import GenerationError, Task
from kristal.domain.writing import TASTE
from kristal.domain.writing_check import edit_spec, polish
from kristal.infrastructure.telemetry.logs import step
from kristal.infrastructure.telemetry.trace import carry

from ...pipeline.tasks import TaskName
from .sources import RepoSources

_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="interpret")
LATEST = "9999-12-31"


class PersonInterpretations:
    def __init__(self, ctx, generator, pieces=PIECES):
        self.ctx, self.generator, self.pieces = ctx, generator, tuple(pieces)

    @property
    def people(self):
        return self.ctx.people

    @property
    def rt(self):
        return self.ctx.pipeline

    def pieces_for(self, person_type: str) -> list[InterpretationPiece]:
        return [x for x in self.pieces if not (x.users_only and person_type != "user")]

    # ---------------- 投递 ----------------
    def profile_written(self, d: str, u: str, person_id: str, person_type: str, as_of: str | None, trace: str) -> None:
        """第一层写成新的一版（as_of 是快照日期）；as_of 为空表示第一层的内容清空了（信号一条不剩），解读一并删掉。"""
        if as_of is None:
            self.people.repo.delete_interpretations(d, u, person_id)
            step("解读", "画像清空了：解读一并删掉", person_id=person_id)
            return
        if not self.pieces_for(person_type):
            return
        args = {"account_domain": d, "user_id": u, "person_id": person_id}
        if self.rt is None:   # 没接生产链路（单测、pipeline=off）：就地执行
            self.run(d, u, person_id, trace)
            return
        self.rt.dispatcher.submit(Task(TaskName.INTERPRET, args, f"interpret:{d}:{u}:{person_id}", Lane.BULK, trace),
                                  self.rt.config.interpret_delay_seconds)

    # ---------------- 执行 ----------------
    def run(self, d: str, u: str, person_id: str, trace: str) -> bool:
        """返回这次有没有写出新内容。每一天的那一份只放当天写出内容的项；空串不覆盖已有的内容（见 _write）。"""
        p = self.people.lookup(d, u, [person_id]).get(person_id)
        pieces = self.pieces_for(p.person_type) if p is not None and not p.deleted else []
        if not pieces:
            return False
        snap = self.people.repo.snapshots_at(d, u, [p.person_id], LATEST).get(p.person_id)
        if snap is None:
            step("解读", "还没有画像快照：跳过", person_id=p.person_id)
            return False
        current = self.people.repo.latest_interpretation_items(d, u, p.person_id, KEYS)
        last = {k: PieceState.load(r.interpretation.get(k)) for k, r in current.items()}
        src, now = RepoSources(self.people, self.rt, d, u, p, snap), timeutil.now()
        step("解读 1 读画像", f"{p.person_id} 依据 {snap.as_of} 的画像；各项最近一次写出内容是 "
             + ("、".join(f"{k} {r.as_of}" for k, r in current.items()) or "没有"), person=p, as_of=snap.as_of)
        results: dict[str, tuple[str, PieceState | None]] = {}
        failed: list[str] = []
        for level in levels(pieces):
            # 声明了 after 依赖的解读项可以读前一层本轮或往期的结果
            done = {k: (st.value if kind == "new" and st else (last[k].value if last.get(k) else None))
                    for k, (kind, st) in results.items()}
            ready = []
            for x in level:
                if why := x.hold(last.get(x.key), p.created_at, snap.as_of, now):
                    results[x.key] = ("skip", None)
                    step("解读 1 频控", f"{x.label}：{why}，这次不写，等画像下次更新", piece=x.key, as_of=snap.as_of)
                else:
                    ready.append(x)
            futs = {x: _POOL.submit(carry(self._one), x, src, done, last.get(x.key), p, now, trace) for x in ready}
            for x, fut in futs.items():
                try:
                    results[x.key] = fut.result()
                except GenerationError as e:
                    failed.append(x.key)
                    results[x.key] = ("skip", None)
                    step("解读失败", f"{x.label}：模型调用失败，已有的内容不动，稍后重试", _level="ERROR", _exc=True,
                         piece=x.key, error=f"{type(e).__name__}: {e}")
        written = self._write(d, u, p, snap.as_of, results, current, now)
        if failed:
            raise GenerationError(f"解读 {failed} 生成失败")
        return written

    def _one(self, piece: InterpretationPiece, src: RepoSources, done: dict[str, str | None], last: PieceState | None,
             p: PersonRecord, now: datetime, trace: str) -> tuple[str, PieceState | None]:
        """一项这一次的结果：("new", 新内容) / ("ran", 这次调了模型但没写出新内容：最近一次的内容不变，只记下这次跑过) /
        ("skip", None) 没跑（证据不足、素材没变、没到最短间隔）。"""
        ts = timeutil.iso(now)
        brief = piece.brief(src, done)
        if brief is None:
            step("解读 2 取材", f"{piece.label}：证据不足，这次不写（已有的内容不动）", piece=piece.key)
            return "skip", None
        if not piece.due(brief, last, now):
            step("解读 2 取材", f"{piece.label}：素材没有新东西（或没到最短间隔），不写", piece=piece.key,
                 fingerprint=brief.fingerprint)
            return "skip", None
        step("解读 2 取材", f"{piece.label}：要写", piece=piece.key, payload=brief.payload, fingerprint=brief.fingerprint)
        out = self._generate(piece, brief, p, src, trace)
        value, note = piece.finish(out, brief)
        if value:
            fixed, info = polish(self.generator, edit_spec(piece.stage, TASTE), {"text": value}, trace, titles=())
            value = fixed.get("text") or value
            if info.get("polish"):
                step("解读 3 生成", f"{piece.label}：{info['polish']} 句命中去 AI 味的检查，已定点改句", **info)
        if not value:
            step("解读 3 生成", f"{piece.label}：模型这次没写出新内容，最近一次的内容不变", piece=piece.key, output=out)
            if last is None:
                return "skip", None
            return "ran", replace(last, run_at=ts, fingerprint=brief.fingerprint, marks=dict(brief.marks))
        step("解读 3 生成", f"{piece.label}：写好了", piece=piece.key, output=out, value=value)
        return "new", PieceState(value, ts, ts, brief.fingerprint, src.as_of.isoformat(), note, dict(brief.marks),
                                 str(out.get("outline") or "").strip())

    def _generate(self, piece: InterpretationPiece, brief: Brief, p: PersonRecord, src: RepoSources,
                  trace: str) -> dict[str, Any]:
        """输入里出现的人都进人物表（短代号）；输出的代号还原，指本人的 {{me}} 一律换成“你”（这一层是对他本人说话）。
        【此刻】是调模型这一刻、用户所在时区的时间（同一轮里后一层的项晚几分钟，各算各的）。"""
        subject = ME if p.person_type == "user" else p.person_id
        raw = dict(brief.payload)
        codes = PersonCodec.codes_in(json.dumps(raw, ensure_ascii=False))
        cards = self.people.cards(p.account_domain, p.user_id, [c for c in [subject, *codes] if c])
        codec = PersonCodec([subject, *codes], directory=cards)
        payload = codec.encode_obj(raw)
        payload["persons"] = codec.table()
        payload["now"] = moment(timeutil.local(timeutil.now(), src.offset))
        out = self.generator.run(piece.spec(), payload, trace=trace)
        fix: Callable[[str], str] = lambda x: prof.tidy(codec.decode(x), src.as_of.year).replace("{{" + ME + "}}", "你")  # noqa: E731
        return {k: (fix(v) if isinstance(v, str) else v) for k, v in out.items()}

    def _write(self, d: str, u: str, p: PersonRecord, as_of: str, results: dict[str, tuple[str, PieceState | None]],
               current: dict[str, InterpretationRecord], now: datetime) -> bool:
        """写入（concepts §8.8）：
        - 写出了新内容的项进 as_of 这一天的那一份：同一天后写的覆盖先写的；这一天以前写过、这次没写出的项原样留着。
          这一天一项都没写出内容就没有这一份；不把以前的内容抄进今天；
        - 调了模型但没写出新内容的项：内容不变，只在它最近一次有内容的那一份上记下这次跑过（run_at、素材指纹），
          下次素材没变就不再重复调模型。
        持着和画像同一把锁（任务的 lock_key），同一人的写入串行。"""
        ts = timeutil.iso(now)
        new = {k: st for k, (kind, st) in results.items() if kind == "new" and st is not None}
        ran = {k: st for k, (kind, st) in results.items() if kind == "ran" and st is not None}
        rows: dict[str, dict[str, Any]] = {}
        old_today = self.people.repo.interpretations(d, u, [p.person_id], as_of, as_of)
        if new or old_today:
            rows[as_of] = dict(old_today[0].interpretation) if old_today else {}
            rows[as_of].update({k: st.dump() for k, st in new.items()})
        for k, st in ran.items():
            day = current[k].as_of
            rows.setdefault(day, dict(rows.get(day) or current[k].interpretation))[k] = st.dump()
        for day, body in rows.items():
            before = old_today[0].interpretation if day == as_of and old_today else \
                next((r.interpretation for r in current.values() if r.as_of == day), None)
            if body != before:
                self.people.repo.put_interpretation(InterpretationRecord(p.person_id, day, d, u, body, ts, ts))
        if new:
            self.people.emit(d, u, {"type": "person.updated", "person_id": p.person_id})
        step("解读 4 写入", (f"{as_of} 写出了：{'、'.join(new)}" if new else "这次没有写出新内容")
             + (f"；没写出、内容不变的：{'、'.join(ran)}" if ran else ""), as_of=as_of,
             written={k: st.dump() for k, st in new.items()})
        return bool(new)
