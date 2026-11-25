"""整理事件线 `life_timeline.tidy`（internals/life-events.md）：不是定时任务，归事件跑完顺带检查（tidy_due）。

先想、后改：判断（规则 + 一次模型调用）不持锁，读快照、记下每个事件的 version；应用时持归事件的那把用户锁，
涉及的事件 version 变了（期间被归事件改过）的那几条跳过，留到下次。护栏（may_demote、合并要求同类别）让模型判断的波动落不了库。
"""

from __future__ import annotations

import time

from mem_server.domain.graph.directory import PersonCodec
from mem_server.domain.memory.types.life_timeline_event_prompts import TIDY
from mem_server.domain.memory.types.life_timeline_events import (
    TIDY_MAX_EVENTS, TIDY_MAX_LOOSE, EventEntry, EventLink, LifeEvent, LooseTopic, TidyChanges, add_link, apply_link_op,
    apply_status, dormant_due,
    event_unit, from_ms, importance, link_key, may_demote, merge_entries, ms, refresh, relink, rule_demote)
from mem_server.domain.models import EventStatus, Lane, LinkStatus, LooseReason, MemoryType, Pool
from mem_server.domain.ports import Task
from mem_server.infrastructure.telemetry import trace as tracing
from mem_server.infrastructure.telemetry.logs import step

from ....pipeline.tasks import TaskHandler, TaskName

MT = MemoryType.LIFE_TIMELINE
LOCK_TTL = 300


class TidyEvents(TaskHandler):
    def fingerprint(self, task: Task) -> str | None:
        """上次整理到哪 + 之后又多了多少记录：没有新东西的重复投递不再调一次模型。"""
        repo = self.rt.life_events
        if repo is None:
            return None
        d, u = task.args["account_domain"], task.args["user_id"]
        tidied, _ = repo.tidy_state(d, u)
        return f"{tidied}:{':'.join(str(x) for x in repo.count_since(d, u, tidied))}"

    name = TaskName.TIDY
    pool = Pool.HEAVY

    def __init__(self, rt):
        self.rt = rt

    def run(self, task: Task) -> None:
        rt = self.rt
        d, u = task.args["account_domain"], task.args["user_id"]
        model, repo = rt.models.get(MT), rt.life_events
        if model is None or repo is None:
            step("1 读事件线", "人生叙事没有注册或没有事件仓储，结束")
            return
        now_ms = ms(rt.clock.now())
        batch = f"{time.strftime('%Y%m%d', time.gmtime(now_ms / 1000))}-{rt.ctx.ids.next('tidy')[-8:]}"
        # ---- 想（不持锁）----
        events = repo.list(d, u, [], [], None, None, "last_desc", None, 500)
        cards = {m.unit[len("event:"):]: m.data for m in rt.memories.of_units(d, u, MT, [event_unit(e.event_id) for e in events])}
        imp = {e.event_id: importance(e.attention, cards.get(e.event_id, {}).get("impact")) for e in events}
        events.sort(key=lambda e: -imp[e.event_id])
        shown = events[:TIDY_MAX_EVENTS]
        ids = [e.event_id for e in events]
        entries: dict[str, list[EventEntry]] = {}
        for x in repo.entries_of(d, u, ids):
            entries.setdefault(x.event_id, []).append(x)
        links = repo.links_of(d, u, ids)
        linked = {x for l in links for x in (l.from_event_id, l.to_event_id)}
        loose = repo.loose(d, u, consumed=False, limit=TIDY_MAX_LOOSE)
        out = {"merges": [], "demotes": [], "promotes": [], "links": [], "link_changes": [], "fixes": []}
        inp = None
        step("1 读事件线", f"整理批次 {batch}：{len(events)} 个事件（交给模型看最重要的 {len(shown)} 个）、{len(loose)} 个未归的话题、"
             f"{len(links)} 条关系", batch=batch, events=events, importance=imp, cards=cards, entries=entries, links=links,
             loose=loose)
        if len(shown) >= 2 or loose:
            inp = self._payload(d, u, shown, cards, imp, entries, links, loose)
            out = rt.generator.run(TIDY, inp["payload"], trace=task.trace)
            step("2 模型判断", f"模型建议：合并 {len(out['merges'])}、降级 {len(out['demotes'])}、提升话题 {len(out['promotes'])}、"
                 f"新关系 {len(out['links'])}、改关系 {len(out.get('link_changes', []))}、修正 {len(out['fixes'])}",
                 payload=inp["payload"], refs={k: v.event_id for k, v in inp["events"].items()}, output=out)
        else:
            step("2 模型判断", "事件少于 2 个、也没有未归的话题：不调模型，只按规则落库沉寂、降级")
        snapshot = {e.event_id: e.version for e in events}
        # ---- 改（持用户锁）----
        lock = rt.dispatcher.locker.acquire(f"lt-assign:{d}:{u}", LOCK_TTL)
        if lock is None:
            step("3 应用", "归事件正持着这个用户的锁：60 秒后再来应用")
            rt.submit_followup(self.name, d, u, task.lane, task.trace, 60)
            return
        try:
            counts = self._apply(d, u, now_ms, batch, events, cards, entries, links, linked, loose, out, inp, snapshot)
        finally:
            lock.release()
        step("4 完成", f"整理批次 {batch} 完成：{counts}", batch=batch, counts=counts, calls=1 if inp else 0)

    def _payload(self, d, u, shown, cards, imp, entries, links, loose) -> dict:
        refs = {f"E{i}": e for i, e in enumerate(shown, 1)}
        ref_of = {e.event_id: r for r, e in refs.items()}
        xref: dict[str, EventEntry] = {}
        lrefs: dict[str, EventLink] = {}
        ref_of_link: dict[str, str] = {}
        for l in links:
            if l.from_event_id in ref_of and l.to_event_id in ref_of and l.status is not LinkStatus.RETRACTED:
                ref_of_link[l.link_key] = f"R{len(lrefs) + 1}"
                lrefs[ref_of_link[l.link_key]] = l
        evs = []
        for r, e in refs.items():
            xs = []
            for x in entries.get(e.event_id, []):
                k = f"x{len(xref) + 1}"
                xref[k] = x
                xs.append({"ref": k, "day": x.local_day.isoformat(), "fact": x.fact})
            lk = []
            for l in links:
                other = l.to_event_id if l.from_event_id == e.event_id else l.from_event_id
                if e.event_id not in (l.from_event_id, l.to_event_id) or other not in ref_of or l.from_event_id != e.event_id \
                        and l.to_event_id != e.event_id:
                    continue
                arrow = f"{'→' if l.from_event_id == e.event_id else '←'}{l.kind.value} [{ref_of[other]}]"
                if l.status is LinkStatus.RETRACTED:
                    lk.append(f"{arrow}：已撤销（误判），没有新证据不要再建")
                else:
                    lk.append(f"[{ref_of_link[l.link_key]}] {arrow}：{l.reason}（{l.since_day} 起"
                              + (f"，{l.until_day} 已失效）" if l.status is LinkStatus.ENDED else "）"))
            evs.append({"ref": r, "title": e.title, "nature": e.nature,
                        "category": e.category, "status": e.status,
                        "first_day": from_ms(e.first_ms).date().isoformat() if e.first_ms else "",
                        "last_day": from_ms(e.last_ms).date().isoformat() if e.last_ms else "",
                        "importance": imp[e.event_id], "summary": cards.get(e.event_id, {}).get("summary", ""),
                        "entries": xs, "links": lk})
        lref = {f"L{i}": x for i, x in enumerate(loose, 1)}
        raw = {"events": evs, "loose": [{"ref": r, "day": x.local_day.isoformat(), "what": x.what} for r, x in lref.items()]}
        codec = PersonCodec(PersonCodec.codes_in(str(raw)), {}, self.rt.persons(d, u, PersonCodec.codes_in(str(raw))))
        payload = codec.encode_obj(raw)
        payload["persons"] = codec.table()
        payload["links"] = list(lrefs)
        return {"payload": payload, "events": refs, "entries": xref, "loose": lref, "codec": codec, "links": lrefs}

    def _apply(self, d, u, now_ms, batch, events, cards, entries, links, linked, loose, out, inp, snapshot) -> dict:
        rt, repo = self.rt, self.rt.life_events
        cur = repo.get_many(d, u, [e.event_id for e in events])
        fresh = {i: e for i, e in cur.items() if e.version == snapshot.get(i) and not e.deleted and not e.merged_into}
        ch = TidyChanges()
        rows: dict[str, LifeEvent] = {}
        touched: set[str] = set()
        merged: list[tuple[str, str]] = []
        counts = {"dormant": 0, "rule_demoted": 0, "merged": 0, "demoted": 0, "promoted": 0, "links": 0, "link_changes": 0,
                  "fixes": 0, "skipped": 0}
        existing = {l.link_key: l for l in links}
        ev_of = (lambda r: inp["events"][r].event_id) if inp else (lambda r: r)
        dec = inp["codec"].decode if inp else (lambda s: s)

        def row(eid: str) -> LifeEvent | None:
            if eid not in fresh:
                counts["skipped"] += 1
                return None
            return rows.setdefault(eid, fresh[eid])

        def demote(e: LifeEvent) -> None:
            for x in entries.get(e.event_id, []):
                ch.entries_delete.append((x.segment_id, x.event_id))
                ch.loose_upsert.append(_loose_of(x, -1 - len(ch.loose_upsert)))
            ch.links_delete += [l.link_key for l in links if e.event_id in (l.from_event_id, l.to_event_id)]
            ch.chapters_delete.append(e.event_id)
            e.deleted = True
            touched.add(e.event_id)

        # ① 落库沉寂 ② 规则降级
        for e in events:
            imp_ = cards.get(e.event_id, {}).get("impact")
            if rule_demote(e, imp_, e.event_id in linked, now_ms) and row(e.event_id):
                demote(rows[e.event_id])
                counts["rule_demoted"] += 1
            elif dormant_due(e, now_ms) and row(e.event_id):
                apply_status(rows[e.event_id], {"day": from_ms(now_ms).date().isoformat(), "status": EventStatus.DORMANT.value,
                                                "outcome": None, "segment_id": None})
                counts["dormant"] += 1
        # ③ 模型的判断（带护栏）
        for m in out["merges"]:
            keep = row(ev_of(m["keep"]))
            if keep is None or keep.deleted:
                continue
            for r in m["drop"]:
                drop = row(ev_of(r))
                if drop is None or drop.deleted or drop.category != keep.category:
                    continue
                kept = merge_entries(keep.event_id, entries.get(drop.event_id, []), entries.get(keep.event_id, []), ch)
                entries[keep.event_id], entries[drop.event_id] = kept, []
                relink(links, drop.event_id, keep.event_id, ch)
                keep.status_log = sorted([*keep.status_log, *drop.status_log], key=lambda x: x["day"])
                drop.merged_into, drop.deleted = keep.event_id, True
                ch.chapters_move.append((drop.event_id, keep.event_id))
                merged.append((drop.event_id, keep.event_id))
                touched |= {drop.event_id, keep.event_id}
                counts["merged"] += 1
            if m["title"]:
                keep.title = dec(m["title"])
        for x in out["demotes"]:
            e = row(ev_of(x["event"]))
            if e is None or e.deleted or not may_demote(e, cards.get(e.event_id, {}).get("impact")):
                continue
            demote(e)
            counts["demoted"] += 1
        for pr in out["promotes"]:
            topics = [inp["loose"][r] for r in pr["topics"]]
            if pr["into"]:
                target = row(ev_of(pr["into"]))
                if target is None or target.deleted:
                    continue
            else:
                target = LifeEvent(rt.ctx.ids.next("evt"), d, u, dec(pr["title"]), pr["nature"], pr["category"],
                                   EventStatus.ACTIVE, None, [{"day": min(x.local_day for x in topics).isoformat(),
                                                               "status": EventStatus.ACTIVE.value, "outcome": None,
                                                               "segment_id": topics[0].segment_id}],
                                   origin=f"tidy:{batch}", created_ms=now_ms, updated_ms=now_ms)
                rows[target.event_id] = target
            segs = {s.segment_id: s for s in rt.segments.get_many(d, u, [x.segment_id for x in topics], light=True)}
            for x in topics:
                s = segs.get(x.segment_id)
                if s is None or s.superseded:
                    continue
                e = EventEntry(x.segment_id, target.event_id, d, u, x.local_day, ms(s.start_at), x.what, "mentioned", 0.4,
                               False, 0.5, [x.topic_idx] if x.topic_idx >= 0 else [], s.label_id, created_ms=now_ms)
                ch.entries_upsert.append(e)
                entries.setdefault(target.event_id, []).append(e)
                ch.loose_delete.append((x.segment_id, x.topic_idx))
            touched.add(target.event_id)
            counts["promoted"] += 1
        for x in out["links"]:
            frm, to = ev_of(x["from"]), ev_of(x["to"])
            ev = inp["entries"][x["evidence"]]
            if frm not in fresh or to not in fresh or rows.get(frm, fresh[frm]).deleted or rows.get(to, fresh[to]).deleted:
                continue
            key, f2, t2 = link_key(d, u, frm, to, x["kind"])
            got = add_link(existing, EventLink(key, d, u, f2, t2, x["kind"], dec(x["reason"]), [ev.segment_id],
                                               f"tidy:{batch}", ev.local_day, now_ms), now_ms)
            if got is not None:
                ch.links_upsert.append(got)
                touched |= {frm, to}
                counts["links"] += 1
        today = from_ms(now_ms).date()
        for x in out.get("link_changes", []):
            l = inp["links"][x["link"]]
            if l.from_event_id not in fresh or l.to_event_id not in fresh:
                counts["skipped"] += 1  # 期间被归事件改过的事件：留到下次
                continue
            ev = inp["entries"].get(x["evidence"]) if x["evidence"] else None
            written, dropped = apply_link_op(existing, l, x["op"], ev.local_day if ev else today, dec(x["reason"]),
                                             f"tidy:{batch}", ev.segment_id if ev else None, x["kind"], now_ms)
            ch.links_upsert += written
            ch.links_delete += dropped
            if written or dropped:
                touched |= {l.from_event_id, l.to_event_id}
                counts["link_changes"] += 1
        for x in out["fixes"]:
            e = row(ev_of(x["event"]))
            if e is None or e.deleted:
                continue
            if x["title"]:
                e.title = dec(x["title"])
            if x["category"]:
                e.category = x["category"]
            if x["nature"]:
                e.nature = x["nature"]
            touched.add(e.event_id)
            counts["fixes"] += 1
        ch.links_upsert = list({x.link_key: x for x in ch.links_upsert}.values())
        ch.links_delete = [k for k in dict.fromkeys(ch.links_delete) if k not in {x.link_key for x in ch.links_upsert}]
        ch.loose_consumed = [(x.segment_id, x.topic_idx) for x in loose
                             if (x.segment_id, x.topic_idx) not in set(ch.loose_delete)]
        for eid, e in rows.items():
            if not e.deleted:
                refresh(e, entries.get(eid, []), now_ms)
            else:
                e.updated_ms = now_ms
            if eid in snapshot:
                e.version += 1
        ch.events = list(rows.values())
        step("3 应用", f"按护栏落库：{counts}（期间被归事件改过的 {counts['skipped']} 条跳过，留到下次）", counts=counts,
             changes=ch, merged=merged, touched=sorted(touched))
        repo.apply_tidy(d, u, ch)
        repo.set_tidy_state(d, u, now_ms, batch)
        units = {event_unit(eid): rt.segments.latest_revision(d, u) for eid in touched | set(rows)}
        if units:
            rt.dirty.mark(d, u, MT, units)
            for unit in units:
                rt.submit_build(d, u, MT, unit, Lane.BULK, tracing.trace_id() or "tidy",
                                delay=rt.models.get(MT).debounce(unit))
        for drop, keep in merged:
            rt.ctx.add_change(d, u, {a.app_id for a in rt.ctx.domain_apps(d)},
                              {"type": "life_event.merged", "event_id": drop, "merged_into": keep}, "memories")
        return counts


def _loose_of(x: EventEntry, idx: int) -> LooseTopic:
    return LooseTopic(x.segment_id, idx, x.account_domain, x.user_id, x.local_day, x.fact, "me", LooseReason.DEMOTED,
                      consumed=True, created_ms=x.created_ms)

