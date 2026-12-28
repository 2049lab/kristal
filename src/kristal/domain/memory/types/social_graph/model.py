# PROMPT_FLAG: 1（社交图谱记忆模型）
"""社交图谱记忆 social_graph（concepts §6.4.2、internals/social-graph.md）：以用户为中心的人际关系图谱记忆。

生产：
- T3 消费 revision 日志后投递后续任务 social_graph.extract（按用户串行：对齐/新建角色、写 kristal_social_clues、标脏 person:<id>）；
- T4 按 person:<person_id> 收集角色骨架 + 全量历史线索 + 重点出处段原文，生成自然语言正文与结构化 SocialGraphData。
消费：
- context:query：支持不带问题（最近活跃与亲密角色）及带问题（人物/关系精确匹配 + 1-hop 图邻居扩展 + 语义向量检索，RRF 融合后精排）；
- 专属接口：/v1/memories/social_graph:{list,get,graph}。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Literal, Sequence

from pydantic import BaseModel, Field

from .... import timeutil
from ....graph.directory import ME, PersonCodec, token
from ....graph.phonetic import sounds_like
from ....models import MemoryType, TieStrength
from ....observation.model import SegmentChange
from ....ports import Generator
from ....writing_check import polish
from ...base import (RRF, InterpretationMaterial, MemoryModel, MemoryQuery, MemoryReader, ProfileSubject,
                     RecallQuery, RecallRoute, RecallScope)
from ...lens import SOCIAL_GRAPH_FACET, read_project_segments
from ...model import BuildInput, Candidate, InputSegment, MemoryDraft, MemoryRecord, UserKey
from .clues import (CLUE_RAW_BUDGET, CONSUMER, TIE_ORDER, SocialClue, person_of_unit, person_unit)
from .prompts import EDIT_SOCIAL, PLAN, STAGES, write_spec

SEMANTIC_FANOUT = 3


class SocialGraphParams(BaseModel):
    tie_strengths: list[Literal["core", "close", "familiar", "distant"]] | None = Field(None, min_length=1)


def _from_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def _clock(s: InputSegment) -> str:
    return f"{timeutil.hms(s.start_at, s.utc_offset)[:5]}–{timeutil.hms(s.end_at, s.utc_offset)[:5]}"


class RecentSocialRoute(RecallRoute):
    """不带问题或兜底时：按最近有线索互动的时间与亲疏层级返回活跃角色记忆。"""

    name = "recent_social"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        recs = store.by_time(q.key, q.memory_type, scope.label_ids, q.time_lo, q.time_hi, ["person"],
                             max(q.limit * 2, 30), scope.exclude)
        ties = set(q.params.get("tie_strengths") or [])
        if ties:
            recs = [r for r in recs if r.data.get("tie_strength") in ties]
        recs.sort(key=lambda r: (
            TIE_ORDER.get(TieStrength(r.data["tie_strength"]), 2) if r.data.get("tie_strength") in tuple(TieStrength) else 2,
            -int(r.end_at.timestamp() * 1000),
            r.memory_id,
        ))
        return [Candidate(r.memory_id, i + 1) for i, r in enumerate(recs)]


class PersonGraphRoute(RecallRoute):
    """人物与关系精确图召回路：匹配问题提及的人物姓名/别名/同音读音/关系词，并沿 1-hop 图边扩展直接关联邻居。"""

    name = "person_graph"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        roster = [p for p in store.persons(q.key) if not p.is_user and p.code]
        if not roster:
            return []
        q_text = (q.query or "").strip()
        plan_names = [str(x).strip() for x in (q.params.get("person_names") or []) if str(x).strip()]
        plan_rels = [str(x).strip() for x in (q.params.get("relation_terms") or []) if str(x).strip()]
        direct_hits: list[str] = []
        for p in roster:
            names = [n for n in [p.name, *p.aliases, *p.spoken_names] if n]
            rel = p.relation_to_user or ""
            desc = p.description or ""
            hit_name = any(n in q_text for n in names if len(n) >= 2) or any(
                (n in names or sounds_like(n, names)) for n in plan_names)
            hit_rel = bool(rel and (rel in q_text or any(rt in rel or rel in rt for rt in plan_rels))) or any(
                rt in desc for rt in plan_rels if len(rt) >= 2)
            if hit_name or hit_rel:
                direct_hits.append(p.code)
        if not direct_hits:
            return []
        # 1-hop 图边扩展：顺着非用户人物之间的边带出紧邻角色（排名排在直接命中之后）
        me_codes = {p.code for p in store.persons(q.key) if p.is_user} | {ME}
        neighbors: list[str] = []
        hit_set = set(direct_hits)
        for src, dst, _ in store.person_edges(q.key):
            if src in me_codes or dst in me_codes:
                continue
            if src in hit_set and dst not in hit_set and dst not in neighbors:
                neighbors.append(dst)
            elif dst in hit_set and src not in hit_set and src not in neighbors:
                neighbors.append(src)
        ordered_pids = [*direct_hits, *neighbors[:10]]
        units = [person_unit(pid) for pid in ordered_pids]
        by_unit = {r.unit: r for r in store.of_units(q.key, q.memory_type, units)}
        allowed = set(scope.label_ids)
        excluded = set(scope.exclude)
        out: list[Candidate] = []
        for pid in ordered_pids:
            rec = by_unit.get(person_unit(pid))
            if rec is None or rec.label_id not in allowed or rec.memory_id in excluded:
                continue
            if q.time_lo and rec.end_at < q.time_lo:
                continue
            if q.time_hi and rec.start_at >= q.time_hi:
                continue
            out.append(Candidate(rec.memory_id, len(out) + 1))
        return out


class SocialSemanticRoute(RecallRoute):
    """语义向量召回路：按规划出的关键词检索角色社交记忆块。"""

    name = "semantic"

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        kws = [str(x).strip() for x in (q.params.get("keywords") or []) if str(x).strip()]
        text = "；".join(kws) if kws else (q.query or "").strip()
        if not text:
            return []
        hits = store.semantic(q.key, q.memory_type, text, scope.label_ids, ["person"],
                              q.limit * SEMANTIC_FANOUT, q.time_lo, q.time_hi)
        best: dict[str, Any] = {}
        for h in hits:
            if h.memory_id not in scope.exclude and (h.memory_id not in best or h.score > best[h.memory_id].score):
                best[h.memory_id] = h
        ordered = sorted(best.values(), key=lambda h: -h.score)
        return [Candidate(h.memory_id, i + 1, h.score, str(h.chunk)) for i, h in enumerate(ordered)]


class SocialGraphModel(MemoryModel):
    narration = "third"
    memory_type = MemoryType.SOCIAL_GRAPH
    sources = ("*/*",)
    facet = SOCIAL_GRAPH_FACET
    params_model = SocialGraphParams
    default_limit = 15
    debounce_seconds = 1800
    stages = STAGES
    retrieval_task = "Given a question about someone's relationships, acquaintances or social interactions, retrieve character memories that answer it"
    extract_delay = 900.0  # 段闭合后多久提取社交线索（15 分钟批量合并闭合段，早于日叙事 30 分钟重建窗口完成）【初值】

    def __init__(self, debounce_seconds: float | None = None, extract_delay: float | None = None):
        if debounce_seconds is not None:
            self.debounce_seconds = debounce_seconds
            self.extract_delay = 0.0 if debounce_seconds <= 0 else max(1.0, debounce_seconds * 0.5)
        if extract_delay is not None:
            self.extract_delay = extract_delay
        self.followups = {CONSUMER: self.extract_delay}

    # ---------------- 生产 ----------------
    def affected_units(self, changes: Sequence[SegmentChange]) -> set[str]:
        """T3 不直接标脏 person:<id>（T3 不调模型，由后续任务 social_graph.extract 认人写线索后精确标脏）。"""
        return set()

    def gather(self, key: UserKey, unit: str, reader: MemoryReader) -> BuildInput:
        pid = person_of_unit(unit)
        repo = reader.social_graph()
        if not pid or repo is None:
            return BuildInput(key, unit)
        cards = reader.persons(key, [pid, ME])
        target_card = cards.get(pid)
        # 人物已被删除、被合并或变为本人时：返回空输入，T4 自动删除旧记忆
        if target_card is None or target_card.is_user or target_card.code != pid:
            return BuildInput(key, unit)
        clues: list[SocialClue] = repo.clues_of(key.account_domain, key.user_id, [pid])
        if not clues:
            return BuildInput(key, unit)
        seg_ids = list(dict.fromkeys(c.segment_id for c in clues))
        raw_segs = [s for s in reader.segments_by_ids(key, seg_ids) if not s.superseded]
        proj_by_id = {ps.segment_id: ps for ps in read_project_segments(reader, key, self, raw_segs)}
        segs_all = {sid: ps.segment for sid, ps in proj_by_id.items()}
        valid_clues = [c for c in clues if c.segment_id in segs_all]
        if not valid_clues:
            return BuildInput(key, unit)
        # 挑选附带原文的重点段（仅对认知透镜保留了 text 的 full 段生效）
        ranked_clues = sorted(valid_clues, key=lambda c: (int(c.milestone), c.weight, c.start_ms), reverse=True)
        raw_keep: set[str] = set()
        budget = CLUE_RAW_BUDGET
        for c in ranked_clues:
            txt = segs_all[c.segment_id].text or ""
            if not txt:
                continue
            if not raw_keep or len(txt) <= budget:
                raw_keep.add(c.segment_id)
                budget -= len(txt)
            if budget <= 0:
                break
        ordered_segs = sorted((segs_all[sid] for sid in dict.fromkeys(c.segment_id for c in valid_clues)),
                              key=lambda s: (s.start_at, s.seq, s.segment_id))
        primary = [
            InputSegment.of(
                f"s{i}",
                s,
                reader.material(s),
                s.text if s.segment_id in raw_keep else "",
                attention=str(proj_by_id[s.segment_id].level),
                directive=proj_by_id[s.segment_id].directive,
            )
            for i, s in enumerate(ordered_segs, 1)
        ]
        peers = reader.peer_relations(key, pid)
        peer_codes = [x["person_id"] for x in peers]
        co_codes = [cp for c in valid_clues for cp in c.co_persons]
        clue_codes = [code for c in valid_clues
                      for txt in (c.summary, c.relation_signal, *(str(v) for v in c.attributes.values()))
                      for code in PersonCodec.codes_in(txt)]
        peer_desc_codes = [code for pr in peers for code in PersonCodec.codes_in(pr.get("description") or "")]
        all_codes = list(dict.fromkeys([ME, pid, *peer_codes, *co_codes, *clue_codes, *peer_desc_codes,
                                        *(cp for s in primary for cp in s.persons)]))
        extra = {
            "person_id": pid,
            "relation_to_user": target_card.relation_to_user or "",
            "aliases": list(target_card.aliases),
            "clues": valid_clues,
            "peers": peers,
            "seg_refs": {s.segment_id: p.ref for s, p in zip(ordered_segs, primary)},
        }
        return BuildInput(key, unit, primary=tuple(primary), persons=reader.persons(key, all_codes), extra=extra)

    def generate(self, inp: BuildInput, gen: Generator, trace: str = "-") -> list[MemoryDraft]:
        clues: list[SocialClue] = inp.extra.get("clues") or []
        pid: str | None = inp.extra.get("person_id")
        if inp.empty or not clues or not pid:
            return []
        codec = PersonCodec(list(inp.persons), directory=inp.persons)
        target_tok = token(codec.short(pid))
        seg_refs: dict[str, str] = inp.extra.get("seg_refs") or {}
        by_seg = {s.segment_id: s for s in inp.primary}
        clue_refs = {f"x{i}": c for i, c in enumerate(clues, 1)}
        peer_lines = []
        for pr in inp.extra.get("peers") or []:
            other_tok = token(pr["person_id"])
            desc = f"（{pr['description']}）" if pr.get("description") else ""
            if pr.get("direction") == "out":
                peer_lines.append(f"{token(pid)} → {other_tok}：{pr['type']}{desc}")
            else:
                peer_lines.append(f"{other_tok} → {token(pid)}：{pr['type']}{desc}")
        raw_payload = {
            "target": token(pid),
            "relation_to_user": inp.extra.get("relation_to_user") or "",
            "peer_edges": peer_lines,
            "clues": [
                {
                    "ref": ref,
                    "seg": seg_refs.get(c.segment_id, ""),
                    "day": c.local_day.isoformat(),
                    "mode": str(c.mode),
                    "weight": round(c.weight, 2),
                    "milestone": c.milestone,
                    "summary": c.summary,
                    "relation_signal": c.relation_signal,
                    "attributes": dict(c.attributes),
                    "quotes": c.quotes,
                }
                for ref, c in clue_refs.items()
            ],
            "raw_segments": [
                {
                    "seg_ref": s.ref,
                    "day": timeutil.local_day(s.start_at, s.utc_offset).isoformat(),
                    "time": _clock(s),
                    "title": s.title,
                    "text": s.text,
                }
                for s in inp.primary if s.text
            ],
        }
        payload = codec.encode_obj(raw_payload)
        payload["persons"] = codec.table()
        spec = write_spec(target_tok)
        out = gen.run(spec, payload, trace=trace)
        fixed, notes = polish(gen, EDIT_SOCIAL, {"narrative": out["narrative"], "dynamics": out["dynamics"]}, trace)
        out = {**out, **{k: v for k, v in fixed.items() if v}}

        weights: dict[str, float] = {}
        for c in clues:
            weights[c.segment_id] = max(weights.get(c.segment_id, 0.0), c.weight)
        for s in inp.primary:
            weights.setdefault(s.segment_id, 0.1)

        shared = []
        for item in out["shared_experiences"]:
            matched_clues = [clue_refs[r] for r in item["refs"] if r in clue_refs]
            if not matched_clues:
                continue
            day = min(c.local_day for c in matched_clues).isoformat()
            sids = list(dict.fromkeys(c.segment_id for c in matched_clues))
            shared.append({
                "day": day,
                "text": codec.decode(item["text"]),
                "milestone": item["milestone"],
                "segment_ids": sids,
            })
        shared.sort(key=lambda x: x["day"])

        peers_data = [
            {"person_id": pr["person_id"], "type": pr["type"], "description": codec.decode(pr.get("description") or "")}
            for pr in (inp.extra.get("peers") or [])
        ]
        days = sorted(c.local_day.isoformat() for c in clues)
        card = inp.persons.get(pid)
        narrative = codec.decode(out["narrative"])
        data = {
            "person_id": pid,
            "period": days[-1],  # 向量索引 period 列使用最近互动日期
            "aliases": list(card.aliases) if card else [],
            "relation_to_user": (card.relation_to_user if card and card.relation_to_user else inp.extra.get("relation_to_user")) or "熟识的人",
            "tie_strength": out["tie_strength"],
            "relation_status": codec.decode(out["relation_status"]),
            "identity": codec.decode(out["identity"]),
            "traits": codec.decode(out["traits"]),
            "dynamics": codec.decode(out["dynamics"]),
            "shared_experiences": shared,
            "related_persons": peers_data,
            "clue_count": len(clues),
            "first_day": days[0],
            "last_day": days[-1],
        }
        start_at = min((by_seg[c.segment_id].start_at for c in clues if c.segment_id in by_seg),
                       default=_from_ms(clues[0].start_ms))
        end_at = max((by_seg[c.segment_id].end_at for c in clues if c.segment_id in by_seg),
                     default=_from_ms(clues[-1].start_ms))
        sources = tuple(sorted(weights.items(), key=lambda x: -x[1]))
        return [MemoryDraft(narrative, data, start_at, end_at, sources, level="person", notes=notes)]

    # ---------------- 消费 ----------------
    def routes(self) -> list[RecallRoute]:
        return [RecentSocialRoute()]

    def plan(self, q: RecallQuery, store: MemoryQuery) -> dict[str, Any]:
        params = dict(q.params)
        if not q.query:
            return params
        roster = [{"name": p.name or "", "relation": p.relation_to_user or "", "description": p.description or ""}
                  for p in store.persons(q.key) if not p.is_user and p.name]
        payload = {"query": q.query, "conversation": [list(t) for t in q.conversation], "persons": roster}
        out = store.plan(PLAN, payload, q.trace)
        if out is None:
            return params
        return {**params, **out, "planned": True}

    def recall(self, q: RecallQuery, scope: RecallScope, store: MemoryQuery) -> list[Candidate]:
        if not scope.label_ids:
            return []
        if q.query:
            routes: tuple[RecallRoute, ...] = (PersonGraphRoute(), SocialSemanticRoute(), RecentSocialRoute())
            fused = RRF().fuse({r.name: r.recall(q, scope, store) for r in routes})
            if fused:
                return fused
        return RecentSocialRoute().recall(q, scope, store)

    def chunks(self, record: MemoryRecord, render: Callable[[str], str]) -> list[str]:
        d = record.data
        name = render("{{" + d.get("person_id", "") + "}}")
        head = "；".join(x for x in (
            name, d.get("relation_to_user", ""), d.get("relation_status", ""),
            render(d.get("identity", "")), render(d.get("traits", "")),
        ) if x)
        body = render(record.content_template).strip()
        exp = "；".join(f"{x.get('day', '')} {render(x.get('text', ''))}" for x in (d.get("shared_experiences") or []))
        return [x for x in (f"{head}\n{body}".strip(), exp.strip()) if x]

    def rerank_text(self, record: MemoryRecord, render: Callable[[str], str], hint: str = "") -> str:
        d = record.data
        name = render("{{" + d.get("person_id", "") + "}}")
        rel = d.get("relation_to_user", "")
        status = d.get("relation_status", "")
        body = render(record.content_template)
        return f"{name}（{rel} · {status}）\n{body[:800]}"

    def order(self, records: list[MemoryRecord]) -> list[MemoryRecord]:
        return sorted(records, key=lambda r: (
            TIE_ORDER.get(TieStrength(r.data["tie_strength"]), 2) if r.data.get("tie_strength") in tuple(TieStrength) else 2,
            -int(r.end_at.timestamp() * 1000),
            r.memory_id,
        ))

    def present(self, record: MemoryRecord, render: Callable[[str], str]) -> dict[str, Any]:
        d = dict(record.data)
        pid = d.get("person_id", "")
        name = render("{{" + pid + "}}") if pid else None
        out: dict[str, Any] = {
            "person_id": pid,
            "aliases": list(d.get("aliases") or []),
            "relation_to_user": d.get("relation_to_user", ""),
            "tie_strength": d.get("tie_strength", "familiar"),
            "relation_status": render(d.get("relation_status", "")),
            "identity": render(d.get("identity", "")),
            "traits": render(d.get("traits", "")),
            "dynamics": render(d.get("dynamics", "")),
            "shared_experiences": [
                {**x, "text": render(x.get("text", ""))} for x in (d.get("shared_experiences") or [])
            ],
            "related_persons": [
                {"person_id": r["person_id"], "name": render("{{" + r["person_id"] + "}}"),
                 "type": r["type"], "description": render(r.get("description", ""))}
                for r in (d.get("related_persons") or [])
            ],
            "clue_count": int(d.get("clue_count", 0)),
            "first_day": d.get("first_day", ""),
            "last_day": d.get("last_day", ""),
        }
        if name and name != "某人":
            out["name"] = name
        return out

    # ---------------- 给画像的第二层（解读）供料 ----------------
    RECENT_PEOPLE_DAYS = 7    # 给来信看最近多少天内有互动的身边人【初值】
    RECENT_PEOPLE_MAX = 6     # 给来信最多带几位近期互动的身边人【初值】

    def interpretation_material(self, key: UserKey, subject: ProfileSubject, kind: str, as_of: date,
                                reader: MemoryReader) -> InterpretationMaterial | None:
        """给解读（如人生来信）提供最近几天与用户本人有真实互动的身边人及互动现场。"""
        if not subject.is_user or kind != "recent_people":
            return None
        repo = reader.social_graph()
        if repo is None:
            return None
        lo_day = as_of - timedelta(days=self.RECENT_PEOPLE_DAYS)
        recent_clues = [c for c in repo.clues_of_user(key.account_domain, key.user_id)
                        if lo_day <= c.local_day <= as_of]
        if not recent_clues:
            return None
        by_pid: dict[str, list[SocialClue]] = {}
        for c in recent_clues:
            by_pid.setdefault(c.person_id, []).append(c)
        ranked = sorted(
            by_pid.items(),
            key=lambda kv: (max(c.local_day for c in kv[1]), round(sum(c.weight for c in kv[1]), 3)),
            reverse=True,
        )[:self.RECENT_PEOPLE_MAX * 2]
        cand_pids = [pid for pid, _ in ranked]
        cards = reader.persons(key, cand_pids)
        mems = {m.data.get("person_id"): m.data
                for m in reader.memories(key, self.memory_type, [person_unit(p) for p in cand_pids])}
        lines: list[str] = []
        for pid, p_clues in ranked:
            card = cards.get(pid)
            if card is None or card.is_user or card.code != pid:
                continue
            mem = mems.get(pid) or {}
            rel = mem.get("relation_to_user") or card.relation_to_user or "熟识的人"
            status = mem.get("relation_status") or ""
            latest = max(p_clues, key=lambda c: (c.local_day, c.weight, c.start_ms))
            meta = f"{rel} · {status}" if status else rel
            line = f"- {token(pid)}（{meta}，{latest.local_day.isoformat()}）：{latest.summary}"
            if latest.quotes:
                line += f"（原话：“{latest.quotes[0]}”）"
            lines.append(line)
            if len(lines) >= self.RECENT_PEOPLE_MAX:
                break
        if not lines:
            return None
        return InterpretationMaterial(
            "recent_people",
            "近期互动的身边人",
            "\n".join(lines),
            "最近几天在用户真实生活里出现或互动过的人物、关系与具体往来，写信时可自然融入，不必强行点名所有人",
        )
