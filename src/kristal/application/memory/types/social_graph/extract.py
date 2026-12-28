"""社交线索提取任务 `social_graph.extract`（internals/social-graph.md）：消费 revision 日志，识别人物、消歧对齐并记入线索台账。

由 T3 消费完日志后延迟投递（MemoryModel.followups，按用户去重）；同一用户串行（锁 sg-extract:{域}:{用户}，整理共用此锁）；进耗时池。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from kristal.domain import timeutil
from kristal.domain.graph.directory import ME, PersonCodec, token
from kristal.domain.graph.persons import PersonRecord, to_template
from kristal.domain.graph.phonetic import spoken_hint
from kristal.domain.memory.model import UserKey
from kristal.domain.memory.types.social_graph.clues import (
    CONSUMER,
    MAX_BATCH_SEGMENTS,
    SocialClue,
    clean_call_name,
    match_existing_person,
    meets_three_elements,
    person_unit,
    tidy_due,
)
from kristal.domain.memory.types.social_graph.prompts import EXTRACT
from kristal.domain.models import ClueMode, Lane, MemoryType, Pool
from kristal.domain.observation.model import Segment, SegmentChange
from kristal.domain.ports import Task
from kristal.infrastructure.telemetry.logs import step

from ....pipeline.tasks import TaskHandler, TaskName

LOG_BATCH = 500
MAX_ROSTER_FOR_EXTRACT = 60
SEG_TEXT_LIMIT = 4000
MT = MemoryType.SOCIAL_GRAPH


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _is_typed_source(segs: list[Segment]) -> bool:
    """文字对话（chat / agent.session）里的人名拼写通常比语音转写更准确。"""
    return any(s.kind == "conversation" and not s.subtype.startswith("transcript.") for s in segs)


class ExtractSocialGraph(TaskHandler):
    name = TaskName.SOCIAL_EXTRACT
    pool = Pool.HEAVY

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"sg-extract:{a['account_domain']}:{a['user_id']}"

    def run(self, task: Task) -> None:
        rt = self.rt
        d, u = task.args["account_domain"], task.args["user_id"]
        model, repo = rt.models.get(MT), rt.social_graph
        if model is None or repo is None:
            step("1 读变化", "社交图谱记忆未启用或无仓储，结束", registered=model is not None, repo=repo is not None)
            return
        cursor = rt.cursors.get(d, u, CONSUMER)
        key = UserKey(d, u)
        proj = rt.reader.projected_changes(key, model, cursor, LOG_BATCH)
        if proj.cursor_to <= cursor:
            step("1 读变化", f"游标 {cursor} 之后暂无已评估的新段变化，结束", cursor=cursor)
            return
        changes = list(proj.changes)
        if not changes:
            rt.cursors.advance(d, u, CONSUMER, cursor, proj.cursor_to)
            step("1 读变化", f"游标 {cursor} → {proj.cursor_to}：本批全部新段经认知透镜判为 none，0 模型调用推进游标",
                 cursor=cursor, cursor_to=proj.cursor_to)
            if proj.more:
                rt.submit_followup(self.name, d, u, task.lane, task.trace, 0)
            return

        state = repo.state(d, u)
        taken: list[SegmentChange] = []
        adds = 0
        for c in changes:
            if c.op == SegmentChange.ADD:
                if c.revision > state.extracted_rev and adds >= MAX_BATCH_SEGMENTS:
                    break
                if c.revision > state.extracted_rev:
                    adds += 1
            taken.append(c)
        hit_all = len(taken) == len(changes)
        more = (not hit_all) or proj.more
        new_rev = proj.cursor_to if hit_all else taken[-1].revision

        fresh_changes = [c for c in taken if c.revision > state.extracted_rev]
        removed = list(dict.fromkeys(c.segment_id for c in fresh_changes if c.op == SegmentChange.REMOVE))
        add_ids = list(dict.fromkeys(c.segment_id for c in fresh_changes if c.op == SegmentChange.ADD))
        raw_segs = [s for s in rt.segments.get_many(d, u, add_ids) if not s.superseded] if add_ids else []
        projected = rt.reader.project_segments(key, model, raw_segs) if raw_segs else []
        groups = rt.reader.group_observations(key, projected) if projected else []
        ordered_ps = [ps for g in groups for ps in g.segments]
        segs = [ps.segment for ps in ordered_ps]
        directives = {ps.segment_id: ps.directive for ps in ordered_ps if ps.directive}
        thread_contexts = {g.segments[0].segment_id: g.thread_context for g in groups if g.thread_context}

        now_ms = _ms(rt.clock.now())
        removed_clues = repo.clues_of_segments(d, u, removed) if removed else []
        affected_pids: set[str] = {c.person_id for c in removed_clues}

        upserts: list[SocialClue] = []
        created_count = 0
        if segs:
            upserts, touched_by_add, created_count = self._extract(
                d, u, segs, now_ms, task.trace, directives=directives, thread_contexts=thread_contexts
            )
            affected_pids |= touched_by_add

        if fresh_changes:
            repo.apply_extract(d, u, removed, upserts, new_rev, now_ms)

        # 段作废后若某个 source=memory 的角色已无任何有效线索，自动软删除该角色
        retracted: list[str] = []
        if removed_clues:
            for pid in sorted({c.person_id for c in removed_clues}):
                if not repo.clues_of(d, u, [pid]):
                    if rt.ctx.people.retract_orphan_memory_person(d, u, pid):
                        retracted.append(pid)

        rt.cursors.advance(d, u, CONSUMER, cursor, new_rev)

        units = {person_unit(pid): new_rev for pid in affected_pids}
        if units:
            rt.dirty.mark(d, u, MT, units)
            for unit in units:
                rt.submit_build(d, u, MT, unit, task.lane, task.trace, delay=model.debounce(unit))

        step("4 完成", f"游标 {cursor} → {new_rev}：新段 {len(segs)} 段提取线索 {len(upserts)} 条（新建角色 {created_count} 个），"
             f"作废 {len(removed)} 段（撤回孤立角色 {retracted}），标脏 {len(units)} 个人物单元",
             cursor_to=new_rev, upserts=len(upserts), created=created_count, retracted=retracted,
             dirty_units=sorted(units), more=more)

        if more:
            rt.submit_followup(self.name, d, u, task.lane, task.trace, 0)
            return
        cur_state = repo.state(d, u)
        if tidy_due(cur_state.tidied_ms, now_ms, repo.count_clues_since(d, u, cur_state.tidied_ms)):
            rt.submit_followup(TaskName.SOCIAL_TIDY, d, u, Lane.BULK, task.trace)

    def _extract(self, d: str, u: str, segs: list[Segment], now_ms: int,
                 trace: str, *, directives: dict[str, str] | None = None,
                 thread_contexts: dict[str, str] | None = None) -> tuple[list[SocialClue], set[str], int]:
        people = self.rt.ctx.people
        ctx_codes = [
            c for tc in (thread_contexts or {}).values() for c in PersonCodec.codes_in(tc) if c != ME
        ]
        seg_codes = list(dict.fromkeys([*(c for s in segs for c in s.person_codes() if c and c != ME), *ctx_codes]))
        seg_set = set(seg_codes)
        humans = sorted(people.visible_humans(d, u),
                        key=lambda p: (0 if p.person_id in seg_set else 1, -(p.last_seen_ms or 0)))[:MAX_ROSTER_FOR_EXTRACT]
        me = people.ensure_me(d, u)
        all_codes = list(dict.fromkeys([ME, *[p.person_id for p in humans], *seg_codes]))
        cards = people.cards(d, u, all_codes)
        # 给已知人物（含用户本人）附上拼音提示，方便模型做同音错字对齐并避免把本人当成外部角色
        by_id = {p.person_id: p for p in humans}
        for cid, card in list(cards.items()):
            p = me if cid == ME else by_id.get(cid)
            if p and p.all_names:
                cards[cid] = replace(card, spoken=spoken_hint(p.name or (p.aliases[0] if p.aliases else None),
                                                              [*p.aliases, *p.spoken_names]))
        codec = PersonCodec(all_codes, directory=cards)

        roster_lines = []
        if me.all_names and cards.get(ME):
            roster_lines.append(cards[ME].line(token(ME)))
        roster_items = []
        for p in humans:
            sh = codec.short(p.person_id)
            card = cards.get(p.person_id)
            if card:
                roster_lines.append(card.line(token(sh)))
            roster_items.append({
                "short": sh, "person_id": p.person_id, "name": p.name,
                "aliases": list(p.aliases), "spoken_names": list(p.spoken_names),
                "relation": p.relation_to_user, "description": p.description,
            })

        seg_by_ref = {f"s{i}": s for i, s in enumerate(segs, 1)}
        line_map: dict[str, str] = {}
        seg_payload = []
        for ref, s in seg_by_ref.items():
            day = (s.local_day or timeutil.local_day(s.start_at, s.utc_offset)).isoformat()
            tm = f"{timeutil.hms(s.start_at, s.utc_offset)[:5]}–{timeutil.hms(s.end_at, s.utc_offset)[:5]}"
            txt = s.text or ""
            if len(txt) > SEG_TEXT_LIMIT:
                txt = txt[:SEG_TEXT_LIMIT] + "\n……"
            line_ref = line_map.setdefault(s.observation_id, f"L{len(line_map) + 1}")
            raw_tc = (thread_contexts or {}).get(s.segment_id, "")
            seg_payload.append({
                "ref": ref, "line": line_ref, "day": day, "time": tm, "material": self.rt.material_of(None, s),
                "title": codec.encode(s.title), "summary": codec.encode(s.summary),
                "source": s.source_brief,
                "directive": (directives or {}).get(s.segment_id, ""),
                "thread_context": codec.encode(raw_tc) if raw_tc else "",
                "points": [codec.encode(x) for x in s.points], "text": codec.encode(txt),
            })

        roster_ids = {p.person_id for p in humans}
        peer_lines: list[str] = []
        seen_known_pairs: set[tuple[str, str]] = set()
        for rel in people.all_relations(d, u):
            if rel.from_person_id in roster_ids and rel.to_person_id in roster_ids and rel.from_person_id != rel.to_person_id:
                pair_k = tuple(sorted((rel.from_person_id, rel.to_person_id)))
                if pair_k in seen_known_pairs:
                    continue
                seen_known_pairs.add(pair_k)
                f_tok = token(codec.short(rel.from_person_id))
                t_tok = token(codec.short(rel.to_person_id))
                desc_enc = codec.encode(rel.description) if rel.description else ""
                tail = f"（{desc_enc}）" if desc_enc else ""
                peer_lines.append(f"- {f_tok} → {t_tok}：{rel.type}{tail}")

        out = self.rt.generator.run(EXTRACT, {
            "roster_text": "\n".join(roster_lines),
            "known_peers_text": "\n".join(peer_lines),
            "roster_items": roster_items,
            "me_names": list(me.all_names),
            "segments": seg_payload,
        }, trace=trace)

        typed = _is_typed_source(segs)
        current_humans = list(people.visible_humans(d, u))
        resolved_actors: list[tuple[dict, PersonRecord]] = []
        actor_by_key: dict[str, PersonRecord] = {}
        actor_by_name: dict[str, PersonRecord] = {}
        created_count = 0

        from kristal.domain.graph.persons import render as render_person

        # 先把模型写的短代号解码回真实名字再入 PersonRecord.description（人物表 description 列是纯文本）
        def _plain_identity(raw: str) -> str:
            if not raw:
                return ""
            decoded = codec.decode(raw)
            if "{{" not in decoded:
                return decoded
            lk = people.person_lookup(d, u)
            return render_person(decoded, lk, third_person=True) or decoded

        for act in out["actors"]:
            target_short = act["target"]
            cleaned_name = clean_call_name(act["name"])
            if target_short == ME or (codec.long(target_short) == ME if target_short != "new" else False):
                actor_by_key[act["key"]] = me
                if cleaned_name:
                    actor_by_name[cleaned_name] = me
                continue
            matched: PersonRecord | None = None
            if target_short != "new":
                long_id = codec.long(target_short)
                if long_id and long_id != ME:
                    got = people.lookup(d, u, [long_id]).get(long_id)
                    if got is not None and got.visible and got.person_type == "human":
                        matched = got
            if matched is None:
                matched = match_existing_person(act["name"], act["relation_to_user"], None, current_humans)

            # 若未命中已有外部角色，且名字/读音指向已具名的用户本人 {{me}}，拦截误建并映射回本人
            if matched is None and me.all_names and cleaned_name and (
                    me.matches_name(cleaned_name) or me.sounds_like(cleaned_name)):
                actor_by_key[act["key"]] = me
                actor_by_name[cleaned_name] = me
                step("3 本人跳过", f"候选角色 {cleaned_name} 与用户本人姓名/读音一致，归为本人跳过新建", candidate=act)
                continue

            clean_id_desc = _plain_identity(act["identity"])
            if matched is not None:
                person = people.upsert_memory_person(
                    d, u, person_id=matched.person_id, name=cleaned_name,
                    relation_to_user=act["relation_to_user"], identity=clean_id_desc,
                    aliases=act["aliases"], heard_names=act["heard_names"],
                    prefer_new_name=typed and bool(cleaned_name),
                )
            elif meets_three_elements(cleaned_name, act["relation_to_user"], clean_id_desc):
                before_ids = {p.person_id for p in current_humans}
                person = people.upsert_memory_person(
                    d, u, person_id=None, name=cleaned_name,
                    relation_to_user=act["relation_to_user"], identity=clean_id_desc,
                    aliases=act["aliases"], heard_names=act["heard_names"],
                )
                if person.person_id not in before_ids:
                    current_humans.append(person)
                    created_count += 1
            else:
                step("3 准入跳过", f"角色候选不满足三要素准入且未对上已有角色，跳过：{act.get('name')} / {act.get('relation_to_user')}",
                     candidate=act)
                continue

            resolved_actors.append((act, person))
            actor_by_key[act["key"]] = person
            if person.name:
                actor_by_name[person.name] = person
            if cleaned_name:
                actor_by_name[cleaned_name] = person

        all_known_persons = [me, *current_humans]
        clues_by_pair: dict[tuple[str, str], SocialClue] = {}
        touched_pids: set[str] = set()
        # 同批次新建角色的占位符需在 codec.decode 前先换成真实长代号（否则 decode 会把未注册代号替换成“某人”）
        extra_codec = PersonCodec([ME, *(p.person_id for p in current_humans)],
                                  directory=people.cards(d, u, [ME, *(p.person_id for p in current_humans)]))

        def _decode_clue_text(raw: str) -> str:
            if not raw:
                return ""
            txt = raw
            for k_act, p_act in actor_by_key.items():
                rep = "{{" + (ME if p_act.person_type == "user" else p_act.person_id) + "}}"
                txt = txt.replace("{{" + f"NEW_{k_act}" + "}}", rep).replace("{{" + k_act + "}}", rep)
            for sc, lid in codec._long.items():
                txt = txt.replace("{{" + sc + "}}", "{{" + lid + "}}")
            txt = extra_codec.decode(txt)
            return to_template(txt, all_known_persons)

        from kristal.domain.graph.persons import append_relation_desc, choose_relation_type
        batch_peer_edges: dict[tuple[str, str], tuple[str, str, str, str | None]] = {}

        for act, person in resolved_actors:
            touched_pids.add(person.person_id)
            for c in act["clues"]:
                seg = seg_by_ref[c["seg"]]
                day = seg.local_day or timeutil.local_day(seg.start_at, seg.utc_offset)
                summary = _decode_clue_text(c["summary"])

                co_ids = []
                for sc in c["co_persons"]:
                    sc_clean = sc.removeprefix("{{").removesuffix("}}").removeprefix("NEW_").strip()
                    lid = codec.long(sc_clean) or (actor_by_key[sc_clean].person_id if sc_clean in actor_by_key else None)
                    if lid and lid not in (ME, person.person_id):
                        co_ids.append(lid)

                peer_rels = []
                for pr in c["peer_relations"]:
                    other_raw = pr["other"].removeprefix("{{").removesuffix("}}").removeprefix("NEW_").strip()
                    other_id = codec.long(other_raw)
                    if not other_id and other_raw in actor_by_key:
                        other_id = actor_by_key[other_raw].person_id
                    if not other_id and other_raw in actor_by_name:
                        other_id = actor_by_name[other_raw].person_id
                    if other_id and other_id not in (ME, me.person_id, person.person_id):
                        desc = _decode_clue_text(pr["description"])
                        pk = tuple(sorted((person.person_id, other_id)))
                        if pk in batch_peer_edges:
                            of, ot, otype, odesc = batch_peer_edges[pk]
                            nf, nt, ntype = choose_relation_type(of, ot, otype, person.person_id, other_id, pr["type"])
                            batch_peer_edges[pk] = (nf, nt, ntype, append_relation_desc(odesc, desc))
                        else:
                            batch_peer_edges[pk] = (person.person_id, other_id, pr["type"], desc or None)
                        peer_rels.append({"to_person_id": other_id, "type": pr["type"], "description": desc})

                if c["attributes"].get("appearance") and not person.appearance:
                    people.upsert_memory_person(d, u, person_id=person.person_id, name=None,
                                                relation_to_user=None, identity=None)

                attrs = {k: (_decode_clue_text(v) if isinstance(v, str) else v) for k, v in c["attributes"].items()}
                clue = SocialClue(
                    segment_id=seg.segment_id,
                    person_id=person.person_id,
                    account_domain=d,
                    user_id=u,
                    local_day=day,
                    start_ms=int(seg.start_at.timestamp() * 1000),
                    mode=ClueMode(c["mode"]),
                    summary=summary,
                    detail={
                        "attributes": attrs,
                        "relation_signal": _decode_clue_text(c["relation_signal"]),
                        "quotes": c["quotes"],
                        "co_persons": list(dict.fromkeys(co_ids)),
                        "peer_relations": peer_rels,
                    },
                    weight=c["weight"],
                    milestone=c["milestone"],
                    label_id=seg.label_id,
                    created_ms=now_ms,
                )
                key = (seg.segment_id, person.person_id)
                if key in clues_by_pair:
                    from kristal.domain.memory.types.social_graph.clues import merge_clue_pair
                    clues_by_pair[key] = merge_clue_pair(clues_by_pair[key], clue, person.person_id)
                else:
                    clues_by_pair[key] = clue

        for pf, pt, ptype, pdesc in batch_peer_edges.values():
            if people.put_memory_relation(d, u, pf, pt, ptype, pdesc):
                touched_pids.update({pf, pt})

        if touched_pids:
            people.touch_seen(d, u, sorted(touched_pids), max(int(s.end_at.timestamp() * 1000) for s in segs))
        return list(clues_by_pair.values()), touched_pids, created_count
