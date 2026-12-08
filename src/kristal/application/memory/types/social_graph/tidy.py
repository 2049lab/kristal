"""跨角色查重合并整理任务 `social_graph.tidy`（internals/social-graph.md）：合并重复的 memory 角色节点。"""

from __future__ import annotations

import uuid

from kristal.domain.errors import DomainError
from kristal.domain.graph.directory import ME, PersonCodec, token
from kristal.domain.memory.types.social_graph.clues import person_unit
from kristal.domain.memory.types.social_graph.prompts import TIDY
from kristal.domain.models import Lane, MemoryType, Pool
from kristal.domain.ports import Task
from kristal.infrastructure.telemetry.logs import step

from ....pipeline.tasks import TaskHandler, TaskName

MAX_TIDY_CANDIDATES = 40
MT = MemoryType.SOCIAL_GRAPH


class TidySocialGraph(TaskHandler):
    name = TaskName.SOCIAL_TIDY
    pool = Pool.HEAVY

    def __init__(self, rt):
        self.rt = rt

    def lock_key(self, task: Task) -> str | None:
        a = task.args
        return f"sg-extract:{a['account_domain']}:{a['user_id']}"

    def fingerprint(self, task: Task) -> str | None:
        repo = self.rt.social_graph
        if repo is None:
            return None
        d, u = task.args["account_domain"], task.args["user_id"]
        st = repo.state(d, u)
        me = self.rt.ctx.people.ensure_me(d, u)
        latest_p = max([me.updated_at, *(p.updated_at for p in self.rt.ctx.people.visible_humans(d, u))], default="")
        return f"{st.tidied_ms}:{repo.count_clues_since(d, u, st.tidied_ms)}:{latest_p}"

    def run(self, task: Task) -> None:
        rt = self.rt
        d, u = task.args["account_domain"], task.args["user_id"]
        model, repo = rt.models.get(MT), rt.social_graph
        if model is None or repo is None:
            return
        people = rt.ctx.people
        me = people.ensure_me(d, u)
        all_humans = people.visible_humans(d, u)
        now_ms = int(rt.clock.now().timestamp() * 1000)
        batch_id = f"sgt_{uuid.uuid4().hex[:12]}"

        me_colliding_ids = {
            p.person_id for p in all_humans
            if me.all_names and p.source != "user" and p.all_names and (
                any(p.matches_name(n) or p.sounds_like(n) for n in me.all_names)
                or any(me.matches_name(n) or me.sounds_like(n) for n in p.all_names)
            )
        }
        if len(all_humans) < 2 and not me_colliding_ids:
            repo.mark_tidied(d, u, batch_id, now_ms)
            return

        # 优先把存在重名/同音碰撞（含与用户本人碰撞）的角色对放进候选集，避免超 40 人时被截断
        colliding: set[str] = set(me_colliding_ids)
        for i, a in enumerate(all_humans):
            if not a.all_names:
                continue
            for b in all_humans[i + 1:]:
                if b.all_names and (any(b.matches_name(n) or b.sounds_like(n) for n in a.all_names)
                                    or any(a.matches_name(n) or a.sounds_like(n) for n in b.all_names)):
                    colliding.update({a.person_id, b.person_id})
        humans = sorted(all_humans, key=lambda p: (0 if p.person_id in colliding else 1, -(p.last_seen_ms or 0), p.created_at))[
            :MAX_TIDY_CANDIDATES]

        pids = [p.person_id for p in humans]
        sample_counts = people.sample_counts_of(d, u, pids)
        clue_segs: dict[str, set[str]] = {pid: set() for pid in pids}
        clues_by_pid: dict[str, list] = {pid: [] for pid in pids}
        for c in repo.clues_of(d, u, pids):
            if c.person_id in clue_segs:
                clue_segs[c.person_id].add(c.segment_id)
                clues_by_pid[c.person_id].append(c)
        person_segs = people.segment_sets_of(d, u, pids)
        active_segs = {pid: clue_segs[pid] | person_segs[pid] for pid in pids}
        shell_ids = {
            p.person_id for p in humans
            if (sample_counts[p.person_id] or person_segs[p.person_id])
            and not clue_segs[p.person_id] and not p.description
        }
        if not any(p.source != "user" or p.person_id in shell_ids for p in humans):
            repo.mark_tidied(d, u, batch_id, now_ms)
            return

        codes = [ME, *pids]
        cards = people.cards(d, u, codes)
        codec = PersonCodec(codes, directory=cards)
        mems = {m.unit: m for m in rt.memories.of_units(d, u, MT, [person_unit(pid) for pid in pids])}
        candidates = []
        by_short = {ME: me}
        for p in humans:
            sh = codec.short(p.person_id)
            by_short[sh] = p
        for p in humans:
            sh = codec.short(p.person_id)
            m = mems.get(person_unit(p.person_id))
            co_peers = [
                token(codec.short(o.person_id))
                for o in humans
                if o.person_id != p.person_id and (active_segs[p.person_id] & active_segs[o.person_id])
            ]
            raw_clue = ""
            if p.person_id in colliding and clues_by_pid[p.person_id]:
                c0 = clues_by_pid[p.person_id][-1]
                q_part = f"（原话：{' / '.join(c0.quotes[:2])}）" if c0.quotes else ""
                raw_clue = codec.encode((c0.summary[:120] + q_part)[:200])
            candidates.append({
                "short": sh,
                "tok": token(sh),
                "source": p.source,
                "name": p.name or "",
                "aliases": [*p.aliases, *p.spoken_names],
                "relation": p.relation_to_user or "",
                "summary": codec.encode(m.content_template[:200]) if m else (p.description or ""),
                "raw_clue": raw_clue,
                "samples": sample_counts[p.person_id],
                "clue_count": len(clue_segs[p.person_id]),
                "sample_shell": p.person_id in shell_ids,
                "co_peers": co_peers,
            })

        me_payload = None
        if me.all_names:
            today = rt.clock.now().date()
            me_prof = people.profiles(d, u, [ME], today, dims=("situation",)).get(ME) or {}
            me_sum = codec.encode(str(me_prof.get("situation") or me.description or "")[:200])
            me_payload = {
                "name": me.name or "",
                "aliases": [*me.aliases, *me.spoken_names],
                "summary": me_sum,
            }

        out = rt.generator.run(TIDY, {"candidates": candidates, "me": me_payload}, trace=task.trace)
        merged_count = 0
        for item in out["merges"]:
            src = by_short.get(item["drop"])
            dst = by_short.get(item["into"])
            if src is None or dst is None or src.person_type == "user":
                continue
            if src.source == "user" and (dst.person_type == "user" or src.person_id not in shell_ids):
                continue
            try:
                people.merge(d, u, src, dst, task.trace, by_service=True)
                merged_count += 1
            except DomainError:
                continue

        repo.mark_tidied(d, u, batch_id, now_ms)
        step("整理完成", f"社交图谱跨角色整理完成：检查 {len(humans)} 个角色，自动合并 {merged_count} 对",
             checked=len(humans), merged=merged_count, lane=Lane.BULK)
