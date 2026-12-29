"""人物画像的生产（concepts §8.7、internals/profile.md）：一种调用，在任务 person.profile 里做。

画像服务只管“怎么认识一个人”：两层结构（底层信号、上层几项）、蒸馏、写入、快照。它不知道有哪些记忆类型：
- 触发：一种记忆类型的某个单元写成后，由它自己说要更新谁的画像（MemoryModel.profile_requests）；
- 材料：执行时向这种记忆类型要这个单元里和这个人有关的材料包（profile_material）和“这种材料怎么读”（profile_guide）。
一次调用：以前记下的全部信号 + 旧的上层 + 这包材料 → 这包材料的信号 + 重写后的上层。信号记在（记忆类型, 单元）名下，
这个单元重跑时整体替换，所以重复执行不会越积越多，不同记忆类型的信号互不覆盖。
- 这个单元已经没有他的材料了（他的话被订正给了别人）：这一组信号删掉，用剩下的信号重写上层；一条都不剩就把模型写的上层清掉。
  所以订正不用单独的链路：受影响的单元重写完，自然带起相关的人的画像更新，和过去了多少天无关。
- 只重新蒸馏：合并之后，用合并在一起的信号重写上层，没有新材料。
- 写入：条件更新（profile_version），用户锁定的项不动。快照按日期存：材料的日期不早于最新快照就存这一天的；
  更早（补传旧日子）就更新最新那份，不为旧日子单独存——写旧日子的记忆时不会用上之后才知道的事。
- 画像变化不触发任何记忆重写（不循环）。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Sequence

from kristal.domain.writing import TASTE
from kristal.domain.writing_check import edit_spec, polish
from kristal.domain import timeutil
from kristal.domain.graph import profile as prof
from kristal.domain.graph.directory import ME, PersonCodec, token
from kristal.domain.graph.persons import PersonRecord
from kristal.domain.graph.profile_prompts import spec_for
from kristal.domain.graph.repositories import ProfileSnapshot
from kristal.domain.memory.base import ProfileMaterial, ProfileRequest, ProfileSubject
from kristal.domain.memory.model import UserKey
from kristal.domain.models import Lane
from kristal.domain.ports import GenerationError, Task
from kristal.infrastructure.telemetry.logs import brief, step

from ..pipeline.tasks import TaskName

NOTABLE_DAYS = 2            # 没有名字的人，在几天里出现过才写画像（路人不写）【初值】
LOOKBACK_DAYS = 183         # 算“出现过几天”时往回看多久【初值】


class PersonProfiles:
    def __init__(self, ctx, generator):
        self.ctx, self.generator = ctx, generator
        self._written: list[Callable[..., None]] = []

    def on_written(self, fn: Callable[..., None]) -> None:
        """画像写成新的一版之后调 fn(d, u, person_id, person_type, as_of, trace)；as_of 为空表示模型写的内容清空了。
        画像的第二层（解读）挂在这里：画像服务只调回调，不认识它（单向，concepts §8.8）。"""
        self._written.append(fn)

    def _notify(self, d: str, u: str, p: PersonRecord, as_of: str | None, trace: str) -> None:
        for fn in self._written:
            try:
                fn(d, u, p.person_id, p.person_type, as_of, trace)
            except Exception as e:  # noqa: BLE001  画像已经写好了，下游失败不影响这一版
                step("画像写后", "通知下游失败（不影响画像本身）", _level="WARNING", _exc=True, person_id=p.person_id,
                     error=f"{type(e).__name__}: {e}")

    @property
    def people(self):
        return self.ctx.people

    @property
    def rt(self):
        return self.ctx.pipeline

    # ---------------- 投递 ----------------
    def request(self, d: str, u: str, source: str, requests: Sequence[ProfileRequest], trace: str) -> int:
        """一种记忆类型（source）的某个单元写成后：它点名的人，加上这个单元名下已经记过信号的人
        （他可能已经不在这个单元里了，比如话被订正走了，要把那一组信号清掉）。返回投了几张。"""
        n = 0
        for req in requests:
            persons = {p.person_id: p for p in self._resolve(d, u, req.codes)}
            for p in self.people.repo.list(d, u):
                if p.person_id not in persons and any(prof.of_unit(s, source, req.unit) for s in prof.signs_of(p.profile)):
                    persons[p.person_id] = p
            for p in persons.values():
                if self.notable(d, u, p):
                    n += self._submit(d, u, p.person_id, source, req.unit, trace)
        return n

    def identity_changed(self, d: str, u: str, person_ids: Sequence[str], trace: str) -> None:
        """合并之后：保留的人用合并在一起的信号重新蒸馏一次。"""
        for p in self._resolve(d, u, person_ids):
            if prof.signs_of(p.profile):
                self._submit(d, u, p.person_id, "", "", trace, delay=0)

    def _submit(self, d: str, u: str, pid: str, source: str, unit: str, trace: str, delay: float | None = None) -> int:
        args = {"account_domain": d, "user_id": u, "person_id": pid, "source": source, "unit": unit}
        if self.rt is None:  # 没接生产链路（单测、pipeline=off）：就地执行
            self.run(d, u, pid, source, unit, trace)
            return 1
        if delay is None:
            delay = self.rt.config.profile_delay_seconds
        # 去重：同一人、同一种记忆的同一个单元只一张（延迟期间这个单元再重写，合进去）；只重新蒸馏的同一人只一张
        dedup = f"profile:{d}:{u}:{pid}:{source}:{unit}" if source else f"profile:{d}:{u}:{pid}:distill"
        return int(self.rt.dispatcher.submit(Task(TaskName.PROFILE, args, dedup, Lane.BULK, trace), delay))

    def _resolve(self, d: str, u: str, codes: Sequence[str]) -> list[PersonRecord]:
        found = self.people.lookup(d, u, [c for c in codes if c])
        out: dict[str, PersonRecord] = {}
        for p in found.values():
            if p is not None and not p.deleted and p.person_type == "user":
                out.setdefault(p.person_id, p)
        return list(out.values())

    def notable(self, d: str, u: str, p: PersonRecord) -> bool:
        """深度心理画像仅面向用户本人（me）；身边其他角色由社交图谱记忆负责。"""
        return p.person_type == "user"

    def _offset(self, d: str, u: str) -> str:
        """用户现在的时区（concepts · 时间和时区）：“今天”“出现过几天”按用户当地的日期算。"""
        return self.rt.user_offset(d, u) if self.rt is not None else timeutil.DEFAULT_OFFSET

    def _days_seen(self, d: str, u: str, p: PersonRecord, until: date | None = None) -> set[date]:
        off = self._offset(d, u)
        until = until or timeutil.local_day(timeutil.now(), off)
        lo, _ = timeutil.day_window(until - timedelta(days=LOOKBACK_DAYS), off)
        _, hi = timeutil.day_window(until, off)
        codes = self.people.with_merged(d, u, [p.person_id])[p.person_id]
        rows = self.people.repo.segments_of_persons(d, u, codes, int(lo.timestamp() * 1000), int(hi.timestamp() * 1000))
        return {timeutil.local_day(datetime.fromtimestamp(r.start_ms / 1000, timezone.utc), off) for r in rows}

    # ---------------- 执行 ----------------
    def run(self, d: str, u: str, person_id: str, source: str = "", unit: str = "", trace: str = "-") -> bool:
        """执行一张画像任务；返回画像是否变了。source、unit 为空 = 只重新蒸馏。
        人已删除、没有材料也没有可改的信号时什么都不做。"""
        p = self.people.lookup(d, u, [person_id]).get(person_id)
        if p is None or p.deleted or p.person_type != "user":
            step("1 读人物", f"人物 {person_id} 不存在、已删除或不是用户本人，结束", person_id=person_id)
            return False
        step("1 读人物", f"更新 {p.person_id} 的画像：" + (f"材料来自 {source} 的 {unit}" if source else "只用已有的信号重新蒸馏"),
             person=p, source=source, unit=unit)
        try:
            return self._update(d, u, p, source, unit, trace)
        except GenerationError as e:
            step("画像生成失败", "模型调用失败，交给任务重试", _level="ERROR", _exc=True, person_id=p.person_id, source=source,
                 unit=unit, error=f"{type(e).__name__}: {e}")
            raise

    def input_fingerprint(self, d: str, u: str, source: str, unit: str) -> str | None:
        """快照任务的输入指纹（分发器据此跳过重复投递，application/pipeline/tasks.py）。"""
        model = self.rt.models.get(source) if self.rt is not None else None
        return model.profile_input_version(UserKey(d, u), unit, self.rt.reader_for(model)) if model is not None else None

    def _material(self, d: str, u: str, p: PersonRecord, source: str, unit: str):
        """模板方法的前几步，向供料的记忆类型要：材料包、读法说明（钩子 2、3）、它负责的几节（钩子 4）。
        类型没注册、没接生产链路时都没有。返回 (材料, 读法, 节, 这个人)。"""
        model = self.rt.models.get(source) if self.rt is not None and source else None
        if model is None:
            return None, "", [], None
        codes = set(self.people.with_merged(d, u, [p.person_id])[p.person_id])
        is_user = p.person_type == "user"
        subject = ProfileSubject(p.person_id, frozenset(codes | ({ME} if is_user else set())), is_user)
        material = model.profile_material(UserKey(d, u), unit, subject, self.rt.reader_for(model))
        all_sections = model.profile_sections(subject)
        sections = all_sections if material else [s for s in all_sections if s.by == "code"]
        return material, model.profile_guide, sections, subject

    def _update(self, d: str, u: str, p: PersonRecord, source: str, unit: str, trace: str) -> bool:
        origin = (source, unit) if source else None
        material, guide, sections, subject = self._material(d, u, p, source, unit) if origin else (None, "", [], None)
        signs = prof.signs_of(p.profile)
        others = [s for s in signs if not (origin and prof.of_unit(s, source, unit))]
        step("2 材料", (f"材料：{brief(material.title)}，{len(material.sections)} 节" if material else "没有材料") +
             f"；已有信号 {len(signs)} 条，其中别的单元的 {len(others)} 条", material=material, guide=guide, sections=sections,
             signs=signs)
        if material is None:
            if origin and len(others) == len(signs):
                step("2 材料", "这个单元没有够用的材料，也没有记过信号：跳过")
                return False
            if not others:  # 信号一条都不剩：模型写的上层也清掉，用户写的留着
                now = timeutil.iso(timeutil.now())
                new, _ = self._write(d, u, p.person_id, lambda cur: (prof.clear_inferred(cur.profile, now), ["all"]))
                if new is None:
                    return False
                self.people.repo.delete_snapshots(d, u, p.person_id)
                self.people.emit(d, u, {"type": "person.updated", "person_id": p.person_id})
                step("4 写入", "这个人的信号都没有了：模型写的上层清空（用户写的留着），删掉快照", profile=new)
                self._notify(d, u, p, None, trace)
                return True
        # 这种记忆类型负责的节：由模型写的进这一次调用（键带记忆类型前缀），由代码算的写完模型这一步再算
        model_dims = [prof.ProfileDimension(prof.section_key(source, s.key), prof.TEXT, s.label, s.guide)
                      for s in sections if s.by == "model"]
        # 用户当地的今天：只在没有材料（只重新蒸馏）时用得上，有材料时以材料的日期为准
        today = date.fromisoformat(material.day) if material else timeutil.local_day(timeutil.now(), self._offset(d, u))
        now = timeutil.iso(timeutil.now())
        snaps = self.people.repo.snapshots_of(d, u, p.person_id)
        latest = snaps[-1].as_of if snaps else None
        day = material.day if material else None
        late = bool(day and latest and day < latest)
        if late:
            # 补传的旧日子（方案 A）：单独生成那一天的版本。底稿是那天之前最近的一版，代码算的节也按那一天算，
            # 只用到那一天为止的信息；只存历史版本，不改当前快照、不发变更
            base = self.people.repo.snapshots_at(d, u, [p.person_id],
                                                 (date.fromisoformat(day) - timedelta(days=1)).isoformat()).get(p.person_id)
            hist = dict(base.profile) if base else {}
            hist_signs = [s for s in prof.signs_of(hist) if not (origin and prof.of_unit(s, source, unit))]
            hv, hs = self._distill(replace(p, profile=hist), hist_signs, material, guide, model_dims, source, unit, trace,
                                   {"material_day": day, "base_day": base.as_of if base else None})
            hnew, _ = prof.apply_distilled(hist, hv, hs, origin, [*prof.dims_for(p.person_type), *model_dims], now,
                                           self._derived(d, u, unit, subject, sections, source, day))
            self.people.repo.put_snapshot(ProfileSnapshot(p.person_id, day, d, u, hnew, "daily", None, now))
            step("3 补传旧日子", f"材料的日期 {day} 早于最新快照 {latest}：底稿用 {base.as_of if base else '空'}，单独存了 {day} 的快照",
                 as_of=day, base_day=base.as_of if base else None, values=hv, signs=hs, profile=hnew)
        # 当前快照：在最新一版上更新。补传的旧日子要告诉模型材料比底稿早、不是最近的事（_render 的【时间】）
        timing = {"material_day": day, "base_day": latest, "late": late} if material else None
        values, new_signs = self._distill(p, others, material, guide, model_dims, source, unit, trace, timing)
        # 快照：材料的日期不早于最新快照 → 存这一天的；更早（补传旧日子）或没有材料 → 更新最新那份
        as_of = day if day and not late else (latest or today.isoformat())
        # 钩子 4 里由代码算的节：只用 as_of 当天为止的数据（补传旧日子时按最新那一版的日期算）
        derived = self._derived(d, u, unit, subject, sections, source, as_of)
        new, changed = self._write(d, u, p.person_id, lambda cur: prof.apply_distilled(
            cur.profile, values, new_signs, origin, [*prof.dims_for(cur.person_type), *model_dims], now, derived))
        if new is None:
            return False
        step("3 蒸馏", f"模型写了 {len(values)} 项、这次的信号 {len(new_signs)} 条，代码算的节 {len(derived)} 个；改动 {changed or '无'}",
             values=values, signs=new_signs, derived=derived, changed=changed, timing=timing)
        if not changed:  # 模型说没有值得改的、信号没变、代码算的节也没变：不产生新的一版
            step("4 写入", "这次没有值得更新的：不产生新的一版")
            return False
        self.people.repo.put_snapshot(ProfileSnapshot(p.person_id, as_of, d, u, new, "daily" if material else "distill",
                                                      None, now))
        self.people.emit(d, u, {"type": "person.updated", "person_id": p.person_id})
        step("4 写入", f"画像已更新，快照日期 {as_of}，共 {len(prof.signs_of(new))} 条信号", as_of=as_of, profile=new)
        self._notify(d, u, p, as_of, trace)
        return True

    def _distill(self, p: PersonRecord, signs: list[dict[str, Any]], material: ProfileMaterial | None, guide: str,
                 model_dims: list, source: str, unit: str, trace: str, timing: dict | None):
        """调一次模型（必要时补一次漏写的空项），返回 (要写的项, 这次的信号)；人物代号、年份已还原。"""
        out, codec = self._generate(p, signs, material, guide, model_dims, trace, timing)
        today = date.fromisoformat(material.day) if material else timeutil.local_day(timeutil.now(),
                                                                                   self._offset(p.account_domain, p.user_id))
        fix = lambda x: prof.tidy(codec.decode(x), today.year)  # noqa: E731
        values = {k: _deep(v, fix) for k, v in out["values"].items()}   # MBTI 是对象：依据里的代号同样还原
        values.update({k: "" for k in out.get("unknown", []) if k not in values})   # 给了空串：清掉这一项（prof.apply_distilled）
        new_signs = prof.clean_signs([{**s, "what": fix(s["what"])} for s in out["signs"]], material.day, source, unit) \
            if material is not None else []
        return values, new_signs

    def _derived(self, d: str, u: str, unit: str, subject, sections, source: str, as_of: str) -> dict[str, Any]:
        if not sections or self.rt is None:
            return {}
        model = self.rt.models.get(source) if source else None
        rd = self.rt.reader_for(model) if model is not None else self.rt.reader
        return {prof.section_key(source, s.key): s.compute(UserKey(d, u), unit, subject, rd,
                                                           date.fromisoformat(as_of))
                for s in sections if s.by == "code" and s.compute is not None}

    def _write(self, d: str, u: str, pid: str, compute):
        """条件更新：期间用户改了画像（版本变了）就重读、重算一次，用户锁定的项以用户为准。"""
        for _ in range(3):
            cur = self.people.repo.get_many(d, u, [pid]).get(pid)
            if cur is None or cur.deleted:
                return None, []
            new, changed = compute(cur)
            if self.people.repo.update_profile(d, u, pid, new, cur.profile_version, clear_since=True):
                return new, changed
        step("4 写入", f"{pid} 的画像写入冲突三次（期间被改过），放弃这一次", _level="WARNING", person_id=pid)
        return None, []

    def _generate(self, p: PersonRecord, signs: list[dict[str, Any]], material: ProfileMaterial | None, guide: str,
                  model_dims: list, trace: str, timing: dict | None = None) -> tuple[dict[str, Any], PersonCodec]:
        is_user = p.person_type == "user"
        locked = prof.locked_values(p.profile)
        dims = [x for x in [*prof.dims_for(p.person_type), *model_dims] if x.key not in locked]
        current = prof.values_of(p.profile)
        # 别的记忆类型负责的节（含代码算的）：给模型对照，只读、不改
        mine = {x.key for x in dims} | set(locked)
        readonly = {k: v for k, v in current.items() if prof.is_section(k) and k not in mine}
        # 这次要写的项：代码逐项标好“必写”（还空着）/“可选”（上一版写过，带上上一版），模型不用自己判断（_render）
        raw = {"dims": [{"key": x.key, "label": x.label, "guide": x.guide, "previous": current.get(x.key)} for x in dims],
               "readonly": readonly, "timing": timing,
               "locked": {prof.BY_KEY[k].label: v for k, v in locked.items() if k in prof.BY_KEY},
               "signs": [{"day": s.get("day"), "kind": s.get("kind"), "what": s.get("what")} for s in signs],
               "material": {"title": material.title, "sections": [list(x) for x in material.sections]} if material else None}
        # 输入里出现的人都进人物表（短代号）；人物表只给身份，不给画像（这一步就是在写画像）
        codes = PersonCodec.codes_in(json.dumps(raw, ensure_ascii=False))
        subject = ME if is_user else p.person_id
        cards = self.people.cards(p.account_domain, p.user_id, [c for c in [subject, *codes] if c])
        codec = PersonCodec([subject, *codes], directory=cards)
        payload = codec.encode_obj(raw)
        payload.update({"subject": token(codec.short(subject)), "is_user": is_user})
        payload["persons"] = codec.table()
        sections = tuple((x.key, f"{x.label}：{x.guide}") for x in model_dims if x.key not in locked)
        spec = spec_for(is_user, guide if material else "", sections)
        out = self.generator.run(spec, payload, trace=trace)
        # 兜底：还空着的项模型这次没写（偶发，提示词强调了也会漏），只针对漏掉的项再调一次；信号以第一次为准
        # 明确给了空串的（unknown）是“材料不足、还看不出来”，不是漏写，不追问
        missing = [x for x in dims if material is not None and not current.get(x.key) and x.key not in out["values"]
                   and x.key not in out.get("unknown", [])]
        if missing:
            step("3 蒸馏", f"模型漏写了还空着的 {len(missing)} 项，只针对它们再调一次", missing=[x.key for x in missing],
                 first_output=out)
            keys = {x.key for x in missing}
            again = self.generator.run(spec, {**payload, "dims": [x for x in payload["dims"] if x["key"] in keys]}, trace=trace)
            out["values"].update({k: v for k, v in again["values"].items() if k in {x.key for x in missing}})
        # 去 AI 味的定点改句：各项里还有强信号的句子，交给同一阶段的模型只改那几句；改不好就保留原文
        texts = {k: v for k, v in out["values"].items() if isinstance(v, str)}   # 只改一段话的项；MBTI 这类结构化的不动
        fixed, info = polish(self.generator, edit_spec(spec.stage, TASTE), texts, trace, titles=())
        out["values"] = {**out["values"], **{k: v for k, v in fixed.items() if v}}
        if info.get("polish"):
            step("3 蒸馏", f"画像里有 {info['polish']} 句命中去 AI 味的检查，已定点改句", **info)
        return out, codec


def _deep(v: Any, f: Callable[[str], str]) -> Any:
    """对一项里所有字符串做同样的处理（一段话本身、MBTI 每个维度的依据）。"""
    if isinstance(v, str):
        return f(v)
    if isinstance(v, dict):
        return {k: _deep(x, f) for k, x in v.items()}
    if isinstance(v, list):
        return [_deep(x, f) for x in v]
    return v
