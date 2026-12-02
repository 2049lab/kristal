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
        return f"{st.tidied_ms}:{repo.count_clues_since(d, u, st.tidied_ms)}"

    def run(self, task: Task) -> None:
        rt = self.rt
        d, u = task.args["account_domain"], task.args["user_id"]
        model, repo = rt.models.get(MT), rt.social_graph
        if model is None or repo is None:
            return
        people = rt.ctx.people
        humans = sorted(people.visible_humans(d, u), key=lambda p: -(p.last_seen_ms or 0))[:MAX_TIDY_CANDIDATES]
        now_ms = int(rt.clock.now().timestamp() * 1000)
        batch_id = f"sgt_{uuid.uuid4().hex[:12]}"
        if len(humans) < 2 or not any(p.source == "memory" for p in humans):
            repo.mark_tidied(d, u, batch_id, now_ms)
            return

        codes = [ME, *[p.person_id for p in humans]]
        cards = people.cards(d, u, codes)
        codec = PersonCodec(codes, directory=cards)
        mems = {m.unit: m for m in rt.memories.of_units(d, u, MT, [person_unit(p.person_id) for p in humans])}
        candidates = []
        by_short = {}
        for p in humans:
            sh = codec.short(p.person_id)
            by_short[sh] = p
            m = mems.get(person_unit(p.person_id))
            candidates.append({
                "short": sh,
                "tok": token(sh),
                "source": p.source,
                "name": p.name or "",
                "aliases": [*p.aliases, *p.spoken_names],
                "relation": p.relation_to_user or "",
                "summary": codec.encode(m.content_template[:200]) if m else (p.description or ""),
            })

        out = rt.generator.run(TIDY, {"candidates": candidates}, trace=task.trace)
        merged_count = 0
        for item in out["merges"]:
            src = by_short.get(item["drop"])
            dst = by_short.get(item["into"])
            if src is None or dst is None or src.source == "user":
                continue
            try:
                people.merge(d, u, src, dst, task.trace, by_service=True)
                merged_count += 1
            except DomainError:
                continue

        repo.mark_tidied(d, u, batch_id, now_ms)
        step("整理完成", f"社交图谱跨角色整理完成：检查 {len(humans)} 个角色，自动合并 {merged_count} 对",
             checked=len(humans), merged=merged_count, lane=Lane.BULK)
