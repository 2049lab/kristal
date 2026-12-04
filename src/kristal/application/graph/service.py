"""人物服务：所有人物能力的唯一入口，web 和 worker 共用。

- 读：本人建档、按代号批量取（跟随合并）、给模型的人物卡片、按日期取画像快照、规划用的人物表、人物输出；
- 写入时归属（§4.4）：规则、不调模型，整批一次——一批原文只查一次人物表、一次批量写归属；
- 段的人物索引（T2 提交段时写）；注销。
接口用例（application/graph/persons.py）和生产链路都经它，不直接碰仓储。
"""

from __future__ import annotations

import json

import threading
import time
from datetime import date
from typing import Any, Callable, Iterable, Mapping, Sequence

from kristal.domain import timeutil
from kristal.domain.errors import conflict
from kristal.domain.graph import profile as prof
from kristal.domain.graph.bindings import ABSENT, SpeakerBinding, decide, declared_speakers
from kristal.domain.graph.directory import ME, PersonCard
from kristal.domain.graph.persons import (MODALITIES, AttributionRecord, PersonRecord, confirmed, stable_id)
from kristal.domain.graph.phonetic import Mentions
from kristal.domain.graph.reassign import rewrite_items
from kristal.domain.graph.repositories import BindingCache, PersonRepo, SegmentPerson
from kristal.domain.models import ItemRecord, Kind
from kristal.infrastructure.telemetry.logs import step

ME_CACHE_SECONDS = 300   # 本人建档的进程内缓存（可丢弃：丢了只是多查一次；注销时本进程立即失效）【初值】
MAX_HOPS = 4
SPOKEN_NAMES_LIMIT = 20
PHONETIC_MENTION_MIN = 3    # 按读音找“提到了谁”只对三个字以上的名字做：两个字的同音词太多（李想 / 理想）【初值】


def _now_iso() -> str:
    from kristal.domain import timeutil
    return timeutil.iso(timeutil.now())


def _restamp(a: AttributionRecord, ts: str) -> AttributionRecord:
    from dataclasses import replace
    return replace(a, updated_at=ts)


class PersonLookup:
    """一个请求内的人物查询缓存：先 prefetch 一批代号（一次查询），渲染时逐个取；没预取到的再单独查。"""

    def __init__(self, service: "PersonService", d: str, u: str):
        self.service, self.d, self.u = service, d, u
        self._cache: dict[str, PersonRecord | None] = {}

    def prefetch(self, codes: Iterable[str]) -> "PersonLookup":
        miss = [c for c in dict.fromkeys(codes) if c not in self._cache]
        if miss:
            self._cache.update(self.service.lookup(self.d, self.u, miss))
        return self

    def __call__(self, code: str) -> PersonRecord | None:
        if code not in self._cache:
            self.prefetch([code])
        return self._cache.get(code)


class PersonService:
    def __init__(self, repo: PersonRepo, emit: Callable[[str, str, dict[str, Any]], None] | None = None,
                 origin_name: Callable[[ItemRecord], str] | None = None,
                 regenerate: Callable[[str, str, Sequence[str], str], int] | None = None,
                 segment_items: Callable[[str, str, Sequence[str]], set[str]] | None = None,
                 identity_changed: Callable[[str, str, Sequence[str], str], None] | None = None,
                 binding_cache: BindingCache | None = None):
        """regenerate：原文重新生成（订正回刷，生产链路提供；没有生产链路时什么都不做）；
        segment_items：段 → 来源原文；identity_changed：两个人合并了，画像要用合并后的信号重新蒸馏。"""
        self.repo = repo
        self._emit = emit or (lambda d, u, change: None)
        self._origin_name = origin_name or (lambda item: item.owner_app_id)
        self._regenerate = regenerate or (lambda d, u, items, trace: 0)
        self._segment_items = segment_items or (lambda d, u, ids: set())
        self._identity_changed = identity_changed or (lambda d, u, persons, trace: None)
        self._merged_hooks: list[Callable[[str, str, str, str, str], None]] = []
        self._deleted_hooks: list[Callable[[str, str, str, str], None]] = []
        self._named_hooks: list[Callable[[str, str, str, str], None]] = []
        self.binding_cache = binding_cache
        self._me_seen: dict[tuple[str, str], float] = {}
        self._me_lock = threading.Lock()

    def emit(self, d: str, u: str, change: dict[str, Any]) -> None:
        self._emit(d, u, change)

    def on_identity_changed(self, fn: Callable[[str, str, Sequence[str], str], None]) -> None:
        """合并之后要做的事（画像重新蒸馏）：画像服务要模型，比人物服务晚组装，组装好再挂上。"""
        self._identity_changed = fn

    def on_person_merged(self, fn: Callable[[str, str, str, str, str], None]) -> None:
        """人物合并回调 fn(domain, user, src_id, dst_id, trace)：社交图谱记忆据此迁移线索并重算。"""
        self._merged_hooks.append(fn)

    def on_person_deleted(self, fn: Callable[[str, str, str, str], None]) -> None:
        """人物删除回调 fn(domain, user, person_id, trace)：社交图谱记忆据此清理该人物的线索与记忆。"""
        self._deleted_hooks.append(fn)

    def notify_person_deleted(self, d: str, u: str, person_id: str, trace: str = "-") -> None:
        for fn in self._deleted_hooks:
            fn(d, u, person_id, trace)

    def on_person_named(self, fn: Callable[[str, str, str, str], None]) -> None:
        """人物赋名或改名回调 fn(domain, user, person_id, trace)：用于触发声纹补标节点与记忆角色的查重合流。"""
        self._named_hooks.append(fn)

    def notify_person_named(self, d: str, u: str, person_id: str, trace: str = "-") -> None:
        for fn in self._named_hooks:
            fn(d, u, person_id, trace)

    # ---------------- 本人 ----------------
    def ensure_me(self, d: str, u: str) -> PersonRecord:
        """每个 (账号域, 用户) 有且只有一个本人，第一次出现时创建（多实例并发创建靠 me_key 唯一键）。"""
        hit = self.repo.me(d, u)
        if hit is not None:
            return hit
        ts = _now_iso()
        p = PersonRecord(stable_id("p", d, u, "me"), d, u, "user", "user", ts, ts)
        if self.repo.insert(p):
            step("本人建档", f"用户 {d}:{u} 第一次出现，自动建本人人物 {p.person_id}", person=p)
        return self.repo.me(d, u) or p

    def touch_me(self, d: str, u: str) -> None:
        """每个带用户的请求都调：进程内记一下最近确认过，避免每个请求都查一次库。"""
        key, now = (d, u), time.monotonic()
        with self._me_lock:
            if now - self._me_seen.get(key, -1e9) < ME_CACHE_SECONDS:
                return
        self.ensure_me(d, u)
        with self._me_lock:
            self._me_seen[key] = now

    def forget(self, d: str, u: str) -> None:
        with self._me_lock:
            self._me_seen.pop((d, u), None)

    # ---------------- 按代号取 ----------------
    def lookup(self, d: str, u: str, codes: Iterable[str]) -> dict[str, PersonRecord | None]:
        """代号 → 合并后保留的人物（不是这个用户的代号 → None）；me 是本人。一到两次查询。"""
        codes = list(dict.fromkeys(codes))
        raw = self.repo.get_many(d, u, [c for c in codes if c != ME])
        for _ in range(MAX_HOPS):
            want = {p.merged_into for p in raw.values() if p.merged_into and p.merged_into not in raw}
            if not want:
                break
            raw.update(self.repo.get_many(d, u, want))
        out: dict[str, PersonRecord | None] = {}
        for c in codes:
            if c == ME:
                out[c] = self.repo.me(d, u)
                continue
            p, hops = raw.get(c), 0
            while p is not None and p.merged_into and hops < MAX_HOPS:
                p, hops = raw.get(p.merged_into), hops + 1
            out[c] = p
        return out

    def person_lookup(self, d: str, u: str) -> PersonLookup:
        return PersonLookup(self, d, u)

    def with_merged(self, d: str, u: str, person_ids: Iterable[str]) -> dict[str, list[str]]:
        """每个人物 → 他自己 + 合并进他的代号（按人查样本、归属、段时一起带上）。"""
        ids = list(dict.fromkeys(person_ids))
        merged = self.repo.merged_into(d, u, ids)
        return {p: [p, *merged.get(p, [])] for p in ids}

    # ---------------- 给模型 ----------------
    @staticmethod
    def card(p: PersonRecord, code: str | None = None, profile: dict[str, Any] | None = None) -> PersonCard:
        return PersonCard(code or p.person_id, p.name if p.confirmed else None, p.description, p.relation_to_user,
                          p.person_type == "user", p.appearance, p.voice_traits, profile or {},
                          tuple(p.aliases) if p.confirmed else (),
                          spoken_names=tuple(p.spoken_names) if p.confirmed else ())

    def cards(self, d: str, u: str, codes: Iterable[str]) -> dict[str, PersonCard]:
        """代号 → 人物卡片（身份，不含画像）。卡片按调用方给的代号返回（合并过的旧代号显示保留的人）。"""
        out = {}
        for code, p in self.lookup(d, u, [c for c in codes if c]).items():
            if p is not None and not p.deleted:
                out[code] = self.card(p, code)
        return out

    def profiles(self, d: str, u: str, codes: Iterable[str], as_of: date,
                 dims: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """as_of 当天或之前最新的画像快照（concepts §8.7）：写旧日子时不用上之后才知道的事。
        dims 为空时取这类人物的全部维度；返回 代号 → {维度: 内容}。"""
        persons = {c: p for c, p in self.lookup(d, u, codes).items() if p is not None and not p.deleted}
        snaps = self.repo.snapshots_at(d, u, {p.person_id for p in persons.values()}, as_of.isoformat())
        out = {}
        for code, p in persons.items():
            s = snaps.get(p.person_id)
            if s is None:
                continue
            allowed = [x.key for x in prof.dims_for(p.person_type)]
            keys = [k for k in (dims or allowed) if k in allowed]
            values = prof.values_of(s.profile, keys)
            if values:
                out[code] = values
        return out

    def roster(self, d: str, u: str) -> list[PersonCard]:
        """规划用的人物表：有名字的人和本人，带最新画像的人物内核（回答的是现在的问题）。
        内核里提到别人存的是代号，这里渲染成名字（规划模型只看名字）。"""
        from kristal.domain.graph.persons import TOKEN, render
        people = [p for p in self.repo.list(d, u) if p.person_type == "user" or (p.name and p.confirmed)]
        cores = {p.person_id: str(prof.values_of(p.profile, ["core"]).get("core") or "") for p in people}
        lookup = self.person_lookup(d, u).prefetch({c for t in cores.values() for c in TOKEN.findall(t)})
        return [self.card(p, profile={"core": render(cores[p.person_id], lookup)} if cores[p.person_id] else {})
                for p in people]

    # ---------------- 输出 ----------------
    def person_outs(self, d: str, u: str, persons: Sequence[PersonRecord]) -> list[dict[str, Any]]:
        """一批人物的对外形状：出现次数和样本数各一次查询（合并进来的代号一起算）。"""
        if not persons:
            return []
        groups = self.with_merged(d, u, [p.person_id for p in persons])
        all_ids = [x for ids in groups.values() for x in ids]
        counts = self.repo.appearance_counts(d, u, all_ids)
        samples = self.repo.samples_of(d, u, all_ids)
        owner = {x: p for p, ids in groups.items() for x in ids}
        anchors: dict[str, dict[str, int]] = {p.person_id: {m: 0 for m in MODALITIES} for p in persons}
        detail: dict[str, dict[str, dict[str, int]]] = {
            p.person_id: {m: {"anchor": 0, "observed": 0} for m in MODALITIES} for p in persons}
        for s in samples:
            pid = owner.get(s.person_id)
            if pid is None or s.modality not in MODALITIES:
                continue
            detail[pid][s.modality][s.kind if s.kind in ("anchor", "observed") else "anchor"] += 1
            if s.usable:
                anchors[pid][s.modality] += 1
        # 画像里提到别人存的是代号：对外换成现在的名字（一次批量取），代号版另给 value_template
        from kristal.domain.graph.persons import TOKEN
        lookup = self.person_lookup(d, u).prefetch(
            {c for p in persons for v in (p.profile or {}).values() if isinstance(v, dict)
             for c in TOKEN.findall(str(v.get("value") or ""))})
        return [self._out(p, sum(counts.get(x, 0) for x in groups[p.person_id]), anchors[p.person_id],
                          detail[p.person_id], lookup) for p in persons]

    @staticmethod
    def _out(p: PersonRecord, appearances: int, anchors: dict[str, int], detail: dict[str, Any],
             lookup: Callable[[str], PersonRecord | None] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"person_id": p.person_id, "person_type": p.person_type}
        if p.name:
            out["name"] = p.name
        out["aliases"] = list(p.aliases)
        if p.spoken_names:
            out["spoken_names"] = list(p.spoken_names)
        for k in ("description", "relation_to_user", "appearance", "voice_traits"):
            if getattr(p, k):
                out[k] = getattr(p, k)
        profile = prof.visible(p.profile, p.person_type)
        if profile:
            out["profile"] = {k: (dict(v) if k == prof.META else _rendered(v, lookup)) for k, v in profile.items()}
        out["source"] = p.source
        if p.source == "inferred" and p.confidence is not None:
            out["confidence"] = round(p.confidence, 2)
        out.update({"samples": anchors, "sample_counts": detail, "appearance_count": appearances,
                    "created_at": p.created_at, "updated_at": p.updated_at})
        return out

    def profile_outs(self, d: str, u: str, profiles: Sequence[tuple[dict[str, Any], str]]) -> list[dict[str, Any]]:
        """一批画像（人生快照的某一版）的对外形状：和 GET /v1/person/{id} 的 profile 相同，代号换成现在的名字（一次批量取）。
        profiles：(画像, 人物类型)。"""
        from kristal.domain.graph.persons import TOKEN
        lookup = self.person_lookup(d, u).prefetch({c for pr, _ in profiles for c in TOKEN.findall(json.dumps(pr, ensure_ascii=False))})
        return [{k: (dict(v) if k == prof.META else _rendered(v, lookup)) for k, v in prof.visible(pr, typ).items()}
                for pr, typ in profiles]

    def current_interpretation(self, d: str, u: str, person_id: str) -> dict[str, dict[str, Any]]:
        """当前的解读（concepts §8.8）：每一项各自最近一次写出内容的那一版（三项可能来自不同的日子）。项 → 存储里的这一项。"""
        from kristal.domain.graph.interpretation.registry import KEYS
        return {k: r.interpretation[k] for k, r in self.repo.latest_interpretation_items(d, u, person_id, KEYS).items()}

    def interpretation_outs(self, d: str, u: str, groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """一批解读的对外形状：项 → {value, value_template?, updated_at, based_on}，按登记的顺序，没有内容的项不返回；
        代号换成现在的名字（一次批量取）。run_at、fingerprint、note 等内部字段不返回。都没有内容的返回 {}。"""
        from kristal.domain.graph.interpretation.registry import KEYS
        from kristal.domain.graph.persons import TOKEN
        lookup = self.person_lookup(d, u).prefetch(
            {c for g in groups for c in TOKEN.findall(json.dumps(g, ensure_ascii=False))})
        return [{k: {**_rendered({"value": g[k]["value"], "updated_at": g[k].get("updated_at", "")}, lookup),
                     "based_on": g[k].get("based_on", "")}
                 for k in KEYS if isinstance(g.get(k), dict) and g[k].get("value")} for g in groups]

    def attributions_out(self, items: Sequence[ItemRecord]) -> dict[str, list[dict[str, Any]]]:
        """一批原文的归属（读原文时随 Item 返回）：按用户分组，每组归属、人物各一次查询。"""
        out: dict[str, list[dict[str, Any]]] = {i.item_id: [] for i in items}
        by_user: dict[tuple[str, str], list[ItemRecord]] = {}
        for i in items:
            by_user.setdefault((i.account_domain, i.user_id), []).append(i)
        for (d, u), its in by_user.items():
            rows = self.repo.attributions_of_items(d, u, [i.item_id for i in its])
            people = self.lookup(d, u, {a.person_id for a in rows})
            hidden = {i.item_id: {m.get("id") for m in (i.payload or {}).get("messages", []) if m.get("withheld")}
                      for i in its}
            order = {i.item_id: {m.get("id"): n for n, m in enumerate((i.payload or {}).get("messages", []))}
                     for i in its}
            rank = {"speaker": 0, "mentioned": 1, "present": 2}

            def pos(a: AttributionRecord) -> tuple:
                # 按原文里的位置：消息的先后、转写的时间；同一处先说话人再提到的人（不依赖存储返回的顺序）
                tm = a.locator.get("time_ms") or [a.locator.get("segment", 0)]
                return (order[a.item_id].get(a.locator.get("message_id"), 0), tm[0], rank.get(a.role, 9))

            for a in sorted(rows, key=pos):
                if a.locator.get("message_id") in hidden.get(a.item_id, ()):
                    continue
                out[a.item_id].append(self._attribution_out(a, people.get(a.person_id)))
        return out

    @staticmethod
    def _attribution_out(a: AttributionRecord, p: PersonRecord | None) -> dict[str, Any]:
        out: dict[str, Any] = {"locator": a.locator, "role": a.role, "person_id": p.person_id if p else a.person_id}
        if p and not p.deleted and p.name and confirmed(a.source, a.confidence) and p.confirmed:
            out["name"] = "我" if p.person_type == "user" else p.name
        elif p and not p.deleted and p.person_type == "user":
            out["name"] = "我"
        out["source"] = a.source
        if a.source == "inferred" and a.confidence is not None:
            out["confidence"] = round(a.confidence, 2)
        return out

    # ---------------- 写入时归属 ----------------
    def attribute(self, items: Sequence[ItemRecord]) -> None:
        """写入时的说话人、提到的人（规则，不调模型）。
        同一个用户的一批原文：人物表一次查询、归属一次批量写；用户订正过的归属永不被覆盖。"""
        by_user: dict[tuple[str, str], list[ItemRecord]] = {}
        for i in items:
            if i.kind in (Kind.CONVERSATION, Kind.MEDIA):
                by_user.setdefault((i.account_domain, i.user_id), []).append(i)
        for (d, u), its in by_user.items():
            self._attribute_user(d, u, its)

    def _attribute_user(self, d: str, u: str, items: list[ItemRecord],
                        speaker_map: dict[str, dict[str, str | None]] | None = None) -> None:
        """speaker_map：原文 → 说话人标签 → 人物（素材线上记下的最新身份，bind_speakers 给）；给了就以它为准。"""
        me = self.ensure_me(d, u)
        roster = {p.person_id: p for p in self.repo.list(d, u)}
        created: list[PersonRecord] = []
        rows: list[AttributionRecord] = []
        ts = _now_iso()

        def new_person(pid: str, ptype: str, source: str, name: str | None, conf: float | None) -> PersonRecord:
            p = roster.get(pid)
            if p is None:
                p = PersonRecord(pid, d, u, ptype, source, ts, ts, name=name, confidence=conf)
                roster[pid] = p
                created.append(p)
            return p

        def by_name(name: str, ptype: str | None = None) -> PersonRecord | None:
            """先按字找；找不到再按读音（ASR 把名字写错），读音对上不止一个人时不归（宁可不认）。"""
            pool = [p for p in roster.values() if p.visible and (ptype is None or p.person_type == ptype)]
            hit = next((p for p in pool if p.matches_name(name)), None)
            if hit is not None:
                return hit
            heard = [p for p in pool if p.name and p.confirmed and p.sounds_like(name)]
            return heard[0] if len(heard) == 1 else None

        def speaker(item: ItemRecord, sender: dict, role: str) -> tuple[PersonRecord, str, float | None] | None:
            """本人、agent 照常归属；其他人只认调用方给的 person_id（素材线上有记下的最新身份时以它为准），
            没有就不归属、也不建人。"""
            if role == "user":
                return me, "imported", None
            if role in ("assistant", "system", "tool"):
                name = self._origin_name(item)
                hit = by_name(name, "agent")
                return (hit or new_person(stable_id("p", d, u, "agent", name), "agent", "imported", name, None),
                        "imported", None)
            mapped = maps.get(item.item_id)
            sid = sender.get("id")
            pid = mapped[str(sid)] if mapped is not None and sid is not None and str(sid) in mapped \
                else sender.get("person_id")
            if pid:
                hit = roster.get(pid) or self.lookup(d, u, [pid]).get(pid)
                if hit is not None:
                    return hit, "imported", None
                step("说话人归属", f"原文 {item.item_id} 里的人物代号 {pid} 不存在或不属于这个用户，按没有身份处理",
                     _level="WARNING", item_id=item.item_id, person_id=pid, sender=sender)
            return None

        def add(item: ItemRecord, locator: dict, role: str, p: PersonRecord, source: str, conf: float | None,
                cluster: str | None) -> None:
            a = AttributionRecord("", item.item_id, locator, role, p.person_id, source, cluster, conf, d, u,
                                  item.version, ts)
            a.attribution_id = stable_id("attr", a.where_key)
            rows.append(a)

        # 每条原文里每个说话人标签只有一个身份：这条原文里显式写的（多次取最后一次），没写的为空；
        # 素材线上记下的最新身份（speaker_map）优先。同一个标签不用每句都写 person_id
        maps: dict[str, dict[str, str | None]] = {}
        for item in items:
            own = {c: (None if v is ABSENT else v) for c, v in declared_speakers(str(item.kind), item.payload).items()}
            maps[item.item_id] = {**own, **(speaker_map or {}).get(item.item_id, {})}
        for item in items:
            slots: dict[str, tuple[PersonRecord, str, float | None] | None] = {}
            if item.kind is Kind.CONVERSATION:
                for m in item.payload.get("messages", []):
                    sender = m.get("sender") or {}
                    slot = str(sender.get("id") or m.get("role"))
                    if slot not in slots:
                        slots[slot] = speaker(item, sender, m.get("role", ""))
                    if slots[slot] is not None:
                        p, src, conf = slots[slot]
                        add(item, {"message_id": m["id"]}, "speaker", p, src, conf, f"{item.item_id}:{slot}")
                    text = " ".join(b.get("text", "") for b in m.get("content", []) if b.get("type") == "text")
                    heard = Mentions(text)
                    for other in roster.values():
                        if other.person_type == "user" or not other.visible:
                            continue
                        names = [n for n in [other.name, *other.aliases] if n]
                        # 转写会把名字写成同音的错别字（格兰 → 葛兰）：三个字以上的名字、确认过的人也按读音找
                        if any(n in text for n in names) or (other.confirmed and heard.has(
                                [n for n in names if len(n) >= PHONETIC_MENTION_MIN])):
                            add(item, {"message_id": m["id"]}, "mentioned", other, "inferred", 0.9, None)
            else:
                parts = {pt.get("id"): pt for pt in item.payload.get("participants", []) if isinstance(pt, dict)}
                for seg in (item.payload.get("transcript") or {}).get("segments", []):
                    sid = (seg.get("sender") or {}).get("id")
                    slot = str(sid)
                    if slot not in slots:
                        info = {**parts.get(sid, {}), **(seg.get("sender") or {})}
                        role = seg.get("role") or parts.get(sid, {}).get("role") or "participant"
                        slots[slot] = speaker(item, info, role)
                    if slots[slot] is None:
                        continue
                    p, src, conf = slots[slot]
                    if seg.get("time_ms"):
                        add(item, {"time_ms": [int(x) for x in seg["time_ms"]]}, "speaker", p, src, conf,
                            f"{item.item_id}:{slot}")
        for p in created:
            if self.repo.insert(p):
                self.emit(d, u, {"type": "person.created", "person_id": p.person_id})
        self._replace_item_attributions(d, u, items, rows)
        step("说话人归属", f"{len(items)} 条原文：写入 {len(rows)} 条归属（说话人 {sum(a.role == 'speaker' for a in rows)}、"
             f"提到的人 {sum(a.role == 'mentioned' for a in rows)}），新建人物 {len(created)} 个",
             items=[(i.item_id, i.version) for i in items], speaker_maps=maps, attributions=rows, created=created)
        seen = {a.person_id for a in rows if a.person_id != me.person_id}
        if seen:
            self.repo.touch_seen(d, u, seen, int(time.time() * 1000))

    def bind_speakers(self, item: ItemRecord, thread_items: Callable[[], list[ItemRecord]], trace: str = "-") -> list[str]:
        """T1 调，在素材线锁里（domain/graph/bindings.py）：比对这条原文声明的说话人身份和素材线上记下的最新身份。
        没变（绝大多数）：只读一次缓存；没带身份的句子沿用记下的身份。变了：以这次声明为准写回映射，
        把同一条素材线里之前这些标签的句子回填成新身份（用户订正过的不动），说话人真变了的原文按原文防抖重新生成。
        只对带 sender.id 的原文生效。返回要重新生成的原文。"""
        decl = declared_speakers(str(item.kind), item.payload)
        if not decl:
            return []
        d, u, app, thread = item.account_domain, item.user_id, item.owner_app_id, item.thread_id
        existing = self._bindings(d, u, app, thread)
        ms = lambda s: int(timeutil.parse(s).timestamp() * 1000) if s else 0  # noqa: E731
        dec = decide(d, u, app, thread, item.item_id, existing, decl, int(time.time() * 1000),
                     ms(item.occurred_at), ms(item.updated_at))
        current = {**existing, **{b.cluster: b for b in dec.upserts}}
        step("说话人映射", f"原文 {item.item_id} 声明了 {len(decl)} 个说话人标签：" +
             (f"{sorted(dec.changed)} 的身份变了，以这次为准写回映射" if dec.changed else "身份和素材线上记下的一样"),
             item_id=item.item_id, thread=thread, declared=decl, existing=existing, upserts=dec.upserts,
             changed=dec.changed)
        if dec.upserts:
            self.repo.put_bindings(dec.upserts)
            if self.binding_cache is not None:
                self._cache_put(d, u, app, thread, current)
        mapping = {c: b.person_id for c, b in current.items()}
        # 这条原文总是按当前映射重算：它的归属可能已经被别的文件回填过（多个 worker 处理顺序不定），
        # 不能因为“它自己声明的和映射一样”就跳过，否则会停在中间状态（实测）
        before_self = self._speakers_of(d, u, [item])
        self._attribute_user(d, u, [item], {item.item_id: mapping})
        if self._speakers_of(d, u, [item]) != before_self and item.observation_id:
            step("说话人映射", f"原文 {item.item_id} 按当前映射重算后说话人变了，重新生成", item_id=item.item_id, mapping=mapping)
            self._regenerate(d, u, [item.item_id], trace)
        if not dec.changed:
            return []
        others = [i for i in thread_items() if i.item_id != item.item_id and i.kind in (Kind.CONVERSATION, Kind.MEDIA)]
        others = [i for i in others if set(declared_speakers(str(i.kind), i.payload)) & dec.changed]
        if not others:
            return []
        before = self._speakers_of(d, u, others)
        self._attribute_user(d, u, others, {i.item_id: mapping for i in others})
        after = self._speakers_of(d, u, others)
        items = sorted(i.item_id for i in others if before.get(i.item_id) != after.get(i.item_id))
        for iid in items:
            self.emit(d, u, {"type": "attribution.updated", "item_id": iid})
        if items:
            self._regenerate(d, u, items, trace)
        step("说话人映射", f"说话人身份变了：回填同一条素材线上 {len(others)} 条原文之前的句子，其中 {len(items)} 条说话人真变了、重新生成",
             thread=thread, changed=sorted(dec.changed), mapping=mapping, others=[i.item_id for i in others],
             before=before, after=after, rewrite_items=items)
        return items

    def _bindings(self, d: str, u: str, app: str, thread: str) -> dict[str, SpeakerBinding]:
        if self.binding_cache is not None:
            try:
                hit = self.binding_cache.get(d, u, app, thread)
                if hit is not None:
                    return hit
            except Exception as e:  # noqa: BLE001  缓存不可用时直接读表，结果一样
                step("说话人映射", "映射缓存不可用，直接读表", _level="WARNING", thread=thread, error=f"{type(e).__name__}: {e}")
        rows = self.repo.bindings_of_thread(d, u, app, thread)
        if self.binding_cache is not None and rows:
            self._cache_put(d, u, app, thread, rows)
        return rows

    def _cache_put(self, d: str, u: str, app: str, thread: str, rows: dict[str, SpeakerBinding]) -> None:
        try:
            self.binding_cache.put(d, u, app, thread, rows)
        except Exception as e:  # noqa: BLE001
            step("说话人映射", "写映射缓存失败（下次从表加载）", _level="WARNING", thread=thread, error=f"{type(e).__name__}: {e}")

    def _speakers_of(self, d: str, u: str, items: Sequence[ItemRecord]) -> dict[str, set[tuple[str, str]]]:
        out: dict[str, set[tuple[str, str]]] = {}
        for a in self.repo.attributions_of_items(d, u, [i.item_id for i in items]):
            if a.role == "speaker":
                out.setdefault(a.item_id, set()).add((a.where_key, a.person_id))
        return out

    def _replace_item_attributions(self, d: str, u: str, items: Sequence[ItemRecord],
                                   rows: Sequence[AttributionRecord]) -> None:
        """这批原文的新归属：不在新结果里的自动归属删掉；用户订正过的，位置还在就保留（写入不覆盖它），没了就删。"""
        new = {a.where_key for a in rows}
        present = self._present_locations(items)
        stale = []
        for a in self.repo.attributions_of_items(d, u, [i.item_id for i in items]):
            if a.source == "user":
                if not self._located(a, present.get(a.item_id, ([], set()))):
                    stale.append(a.attribution_id)
            elif a.where_key not in new:
                stale.append(a.attribution_id)
        if stale:
            self.repo.delete_attributions(d, u, stale)
        if rows:
            self.repo.upsert_attributions(rows)

    @staticmethod
    def _present_locations(items: Sequence[ItemRecord]) -> dict[str, tuple[list[list[int]], set[str]]]:
        out = {}
        for i in items:
            ranges = [s["time_ms"] for s in (i.payload.get("transcript") or {}).get("segments", []) if s.get("time_ms")]
            mids = {m.get("id") for m in i.payload.get("messages", [])}
            out[i.item_id] = (ranges, mids)
        return out

    @staticmethod
    def _located(a: AttributionRecord, present: tuple[list[list[int]], set[str]]) -> bool:
        ranges, mids = present
        if "message_id" in a.locator:
            return a.locator["message_id"] in mids
        tm = a.locator.get("time_ms")
        return bool(tm) and any(r[0] < tm[1] and tm[0] < r[1] for r in ranges)

    def forget_items(self, d: str, u: str, item_ids: Iterable[str]) -> None:
        """原文删除时：它的归属一并删掉。"""
        self.repo.delete_attributions_of_items(d, u, item_ids)

    def speakers_of(self, d: str, u: str, item_ids: Iterable[str]) -> tuple[list[AttributionRecord], str | None]:
        """切段用：这些原文的归属（“谁说了哪句话”的唯一事实来源）和本人的代号。一次批量查询。"""
        attrs = self.repo.attributions_of_items(d, u, list(dict.fromkeys(item_ids)))
        me = self.repo.me(d, u) if attrs else None
        return attrs, me.person_id if me else None

    def segments_of(self, d: str, u: str, codes: Iterable[str], lo_ms: int | None = None,
                    hi_ms: int | None = None) -> list[str]:
        """这些人物代号出现过的、还没被替代的段 ID（按段的人物索引，[lo, hi) 按段的开始时间）。"""
        rows = self.repo.segments_of_persons(d, u, list(codes), lo_ms, hi_ms)
        return list(dict.fromkeys(r.segment_id for r in rows))

    # ---------------- 段的人物索引 ----------------
    def index_segments(self, d: str, u: str, rows: Sequence[SegmentPerson], superseded: Iterable[str] = ()) -> None:
        sup = list(superseded)
        if rows:
            self.repo.index_segments(d, u, rows)
        if sup:
            self.repo.supersede_segments(d, u, sup)

    # ---------------- 订正：把一组话改给一个人 ----------------
    def reassign(self, d: str, u: str, rows: Sequence[AttributionRecord], target: PersonRecord,
                 trace: str = "-") -> list[str]:
        """增删、合并、分离的统一原子操作（concepts §8.5）：这些归属改给 target（来源 user，
        写入永不覆盖）；说话人真正变了的原文按原文防抖重新生成，T2 只重写说话人变了的段。返回受影响的原文。"""
        if not rows:
            return []
        ts = _now_iso()
        self.repo.assign_attributions(d, u, [_restamp(a, ts) for a in rows], target.person_id)
        if target.merged_into:  # 合并错了：把话改回给已经被合并掉的人 = 把他“复活”
            self.repo.revive(d, u, target.person_id)
        moved = [a for a in rows if a.person_id != target.person_id or a.source != "user"]
        items = sorted(rewrite_items([a for a in moved if a.role == "speaker"]))
        for iid in sorted({a.item_id for a in rows}):
            self.emit(d, u, {"type": "attribution.updated", "item_id": iid})
        if items:
            self._regenerate(d, u, items, trace)
        # 画像不在这里动：说话人变了的那几天叙事重写完会带起画像更新（那天出场的人，和那天有信号的人）
        step("订正归属", f"{len(rows)} 条归属改给 {target.person_id}（来源 user）；说话人真变了的 {len(items)} 条原文重新生成",
             target=target, attributions=rows, rewrite_items=items)
        return items

    # ---------------- 合并 ----------------
    def merge(self, d: str, u: str, src: PersonRecord, dst: PersonRecord, trace: str = "-", by_service: bool = False,
              heard: Sequence[str] = ()) -> PersonRecord:
        """整体合并 src → dst（concepts §8.5 的合并表）。src 不删，变成指向 dst 的重定向，
        内容里的 {{src}} 读取时跟到 dst。只重写“当时写错了”的：两人同时出现过的段；合并进本人时 src 出现过的全部段。
        src 的归属改给 dst（来源 user）：以后这些原文因为任何原因重新生成，说话人都是对的。
        by_service：服务按上下文认出来的合并（段内认人），不是用户的订正——归属不改成 user（靠重定向照样读到 dst，
        调用方之后带着声音比对的结果重写转写时仍然以它为准）；src 的名字和 heard 是转写里听到的写法，
        不进别名（那是给用户看的），读音对不上的才追加到 spoken_names，dst 的名字、别名一律不动。"""
        ts = _now_iso()
        # 合并前算好要搬的东西（认领之后，并进 src 的代号就改指向 dst 了）
        src_ids = self.with_merged(d, u, [src.person_id])[src.person_id]
        dst_ids = self.with_merged(d, u, [dst.person_id])[dst.person_id]
        a_segs = {x.segment_id for x in self.repo.segments_of_persons(d, u, src_ids)}
        b_segs = {x.segment_id for x in self.repo.segments_of_persons(d, u, dst_ids)}
        rows = self.repo.attributions_of_persons(d, u, src_ids)
        # 先原子认领重定向，再搬内容：两个方向同时合并时只有一个能成，不会出现 A→B 又 B→A 的环，
        # 也不会把样本、归属搬了一半才发现合不了。认领之后 src 的样本、归属照样能找到（下面都按 src 的代号取）
        if not self.repo.redirect(d, u, src.person_id, dst.person_id):
            raise conflict("这两个人物正在被合并，或已经合并过了，请刷新后再试", person_id=src.person_id,
                           into_person_id=dst.person_id)
        keep = self.repo.get_many(d, u, [dst.person_id])[dst.person_id]
        gone = self.repo.get_many(d, u, [src.person_id])[src.person_id]
        names = [n for n in [gone.name, *gone.aliases] if n and n != keep.name]
        if by_service:
            extra = [n for n in [*names, *heard] if not keep.matches_name(n) and not keep.sounds_like(n)]
            keep.spoken_names = list(dict.fromkeys([*keep.spoken_names, *gone.spoken_names, *extra]))[
                :SPOKEN_NAMES_LIMIT]
        else:
            keep.aliases = list(dict.fromkeys([*keep.aliases, *names]))
            keep.spoken_names = list(dict.fromkeys([*keep.spoken_names, *gone.spoken_names]))
        from kristal.domain.graph.persons import ANCHOR_LIMIT, GENERIC_REL_TYPES
        for k in ("description", "relation_to_user"):
            if not getattr(keep, k) and getattr(gone, k):
                setattr(keep, k, getattr(gone, k))
        if (keep.relation_to_user in GENERIC_REL_TYPES and gone.relation_to_user
                and gone.relation_to_user not in GENERIC_REL_TYPES):
            keep.relation_to_user = gone.relation_to_user
        for k in ("appearance", "voice_traits"):
            if not getattr(keep, k) and getattr(gone, k):
                setattr(keep, k, getattr(gone, k))
                setattr(keep, f"{k}_source", getattr(gone, f"{k}_source"))
        if keep.person_type != "user":
            if "user" in (keep.source, gone.source):
                keep.source, keep.confidence = "user", None
            elif keep.source == "inferred" and gone.source == "imported":
                keep.source, keep.confidence = "imported", None
            elif keep.source == gone.source == "inferred":
                keep.confidence = max(keep.confidence or 0, gone.confidence or 0)
        keep.updated_at = ts
        self.repo.save(keep)
        # 样本改挂到保留的人；锚点超出上限的，质量最低的降为观察样本（不删）
        moved = self.repo.samples_of(d, u, [gone.person_id])
        for s in moved:
            s.person_id = keep.person_id
        everything = self.repo.samples_of(d, u, [keep.person_id]) + moved
        for m in MODALITIES:
            anchors = sorted((s for s in everything if s.modality == m and s.kind == "anchor"),
                             key=lambda s: (-s.quality, s.created_at))
            for s in anchors[ANCHOR_LIMIT:]:
                s.kind = "observed"
        self.repo.update_samples(d, u, [s for s in everything if s.person_id == keep.person_id])
        # 关系改指向保留的人并去重（user 来源优先）；两人之间的关系删掉
        self._repoint_relations(d, u, gone.person_id, keep.person_id)
        # 画像：两人的信号合在一起，两边锁定的项都保留；上层由画像任务用合并后的信号重新蒸馏
        for _ in range(3):
            cur = self.repo.get_many(d, u, [keep.person_id])[keep.person_id]
            merged, _ = prof.merge_two(cur.profile, gone.profile, ts)
            if self.repo.update_profile(d, u, keep.person_id, merged, cur.profile_version):
                break
        self.repo.delete_snapshots(d, u, gone.person_id)
        self.repo.delete_interpretations(d, u, gone.person_id)
        if rows and (not by_service or gone.source in ("user", "imported")):
            self.repo.assign_attributions(d, u, [_restamp(a, ts) for a in rows], keep.person_id)
        # 只重写写错了的：同段的两人（被写成两个人）；合并进本人（他做的事变成了用户自己的经历）
        rewrite = a_segs if keep.person_type == "user" else (a_segs & b_segs)
        items = sorted(self._segment_items(d, u, sorted(rewrite))) if rewrite else []
        if items:
            self._regenerate(d, u, items, trace)
        self._identity_changed(d, u, [keep.person_id], trace)
        for fn in self._merged_hooks:
            fn(d, u, gone.person_id, keep.person_id, trace)
        self.emit(d, u, {"type": "person.merged", "person_id": gone.person_id, "merged_into": keep.person_id})
        self.emit(d, u, {"type": "person.updated", "person_id": keep.person_id})
        step("合并人物", f"{gone.person_id} 并进 {keep.person_id}（{'服务按上下文认出' if by_service else '用户订正'}）：搬样本 {len(moved)} 个、"
             f"归属 {len(rows)} 条，重写 {len(rewrite)} 段（{len(items)} 条原文）", source=gone, kept=keep, by_service=by_service,
             heard=list(heard), moved_samples=moved, attributions=rows, rewrite_segments=sorted(rewrite), rewrite_items=items)
        return self.repo.get_many(d, u, [keep.person_id])[keep.person_id]

    def _repoint_relations(self, d: str, u: str, src: str, dst: str) -> None:
        from kristal.domain.graph.persons import RelationRecord, append_relation_desc, choose_relation_type
        rels = self.repo.relations_of(d, u, [src, dst], include_deleted=True)
        existing_exact = {(r.from_person_id, r.to_person_id, r.type): r for r in rels
                          if src not in (r.from_person_id, r.to_person_id)}
        existing_pair: dict[tuple[str, str], RelationRecord] = {}
        for r in rels:
            if src not in (r.from_person_id, r.to_person_id):
                pk = tuple(sorted((r.from_person_id, r.to_person_id)))
                if pk not in existing_pair or r.source in ("user", "imported"):
                    existing_pair[pk] = r
        drop = []
        for r in rels:
            if src not in (r.from_person_id, r.to_person_id):
                continue
            a = dst if r.from_person_id == src else r.from_person_id
            b = dst if r.to_person_id == src else r.to_person_id
            drop.append(r.relation_id)
            if a == b:
                continue  # 两人之间的关系：合并后没有意义
            pk = tuple(sorted((a, b)))
            # memory 边按无向人物对唯一归并，增量描述去重拼接；user 手动建的多条不同 type 边保留按精确键去重
            hit = existing_pair.get(pk) if r.source == "memory" else existing_exact.get((a, b, r.type))
            if hit is not None:
                if r.source == "user" and hit.source != "user":
                    hit.source, hit.confidence = "user", None
                    hit.description = append_relation_desc(hit.description, r.description)
                    self.repo.save_relation(hit)
                elif hit.source == "memory" and r.source == "memory" and not hit.deleted:
                    nf, nt, ntype = choose_relation_type(hit.from_person_id, hit.to_person_id, hit.type, a, b, r.type)
                    hit.from_person_id, hit.to_person_id, hit.type = nf, nt, ntype
                    hit.description = append_relation_desc(hit.description, r.description)
                    self.repo.save_relation(hit)
                continue
            moved = RelationRecord(r.relation_id, d, u, a, b, r.type, r.source, r.created_at, r.description,
                                   r.confidence, r.deleted)
            existing_exact[(a, b, r.type)] = moved
            existing_pair.setdefault(pk, moved)
            drop.remove(r.relation_id)
            self.repo.save_relation(moved)
        if drop:
            self.repo.delete_relations(d, u, drop)

    # ---------------- 社交图谱记忆协同（只经服务，不暴露 repo） ----------------
    def visible_humans(self, d: str, u: str) -> list[PersonRecord]:
        return [p for p in self.repo.list(d, u) if p.visible and p.person_type == "human"]

    def touch_seen(self, d: str, u: str, person_ids: Sequence[str], at_ms: int) -> None:
        if person_ids:
            self.repo.touch_seen(d, u, person_ids, at_ms)

    def upsert_memory_person(self, d: str, u: str, *, person_id: str | None, name: str | None,
                             relation_to_user: str | None, identity: str | None, aliases: Sequence[str] = (),
                             heard_names: Sequence[str] = (), prefer_new_name: bool = False) -> PersonRecord:
        """由 social_graph 记忆创建或补充人物基础骨架（source=memory）：绝不覆盖 source=user 已有的字段。"""
        ts = _now_iso()
        me = self.ensure_me(d, u)
        if person_id:
            cur = self.lookup(d, u, [person_id]).get(person_id)
            if cur is not None and not cur.deleted and cur.person_type == "human":
                changed = False
                is_user_src = cur.source == "user"
                if name and (not cur.name or (not is_user_src and prefer_new_name and cur.name != name)):
                    if cur.name and cur.name != name and cur.name not in cur.spoken_names:
                        cur.spoken_names = list(dict.fromkeys([*cur.spoken_names, cur.name]))[:SPOKEN_NAMES_LIMIT]
                    cur.name = name
                    changed = True
                elif name and cur.name and name != cur.name and name not in cur.aliases and name not in cur.spoken_names:
                    cur.spoken_names = list(dict.fromkeys([*cur.spoken_names, name]))[:SPOKEN_NAMES_LIMIT]
                    changed = True
                new_aliases = [a for a in aliases if a and a != cur.name and a not in cur.aliases]
                if new_aliases:
                    cur.aliases = list(dict.fromkeys([*cur.aliases, *new_aliases]))[:SPOKEN_NAMES_LIMIT]
                    changed = True
                new_heard = [h for h in heard_names if h and h != cur.name and h not in cur.aliases and h not in cur.spoken_names]
                if new_heard:
                    cur.spoken_names = list(dict.fromkeys([*cur.spoken_names, *new_heard]))[:SPOKEN_NAMES_LIMIT]
                    changed = True
                from kristal.domain.graph.persons import GENERIC_REL_TYPES
                if relation_to_user and (
                    not cur.relation_to_user
                    or (not is_user_src and (cur.source == "inferred" or cur.relation_to_user in GENERIC_REL_TYPES))
                ):
                    cur.relation_to_user = relation_to_user[:64]
                    changed = True
                if identity and not cur.description:
                    cur.description = identity[:500]
                    changed = True
                if cur.source == "inferred":
                    cur.source, cur.confidence = "memory", None
                    changed = True
                if changed:
                    cur.updated_at = ts
                    self.repo.save(cur)
                    self.emit(d, u, {"type": "person.updated", "person_id": cur.person_id})
                eff_rel = cur.relation_to_user or relation_to_user
                if eff_rel:
                    self.put_memory_relation(d, u, me.person_id, cur.person_id, eff_rel[:64], None)
                return cur
        pid = stable_id("p", d, u, "memory", (name or "").strip(), (relation_to_user or "").strip())
        existing = self.repo.get_many(d, u, [pid]).get(pid)
        if existing is not None:
            if existing.deleted:
                existing.deleted = False
            existing.name = existing.name or name
            existing.relation_to_user = existing.relation_to_user or (relation_to_user[:64] if relation_to_user else None)
            existing.description = existing.description or (identity[:500] if identity else None)
            existing.aliases = list(dict.fromkeys([*existing.aliases, *[a for a in aliases if a and a != existing.name]]))[:SPOKEN_NAMES_LIMIT]
            existing.spoken_names = list(dict.fromkeys([*existing.spoken_names, *[h for h in heard_names if h and h != existing.name]]))[:SPOKEN_NAMES_LIMIT]
            if existing.source != "user":
                existing.source = "memory"
            existing.updated_at = ts
            self.repo.save(existing)
            self.emit(d, u, {"type": "person.updated", "person_id": existing.person_id})
            p = existing
        else:
            p = PersonRecord(
                person_id=pid, account_domain=d, user_id=u, person_type="human", source="memory",
                created_at=ts, updated_at=ts, name=name,
                aliases=[a for a in dict.fromkeys(aliases) if a and a != name][:SPOKEN_NAMES_LIMIT],
                spoken_names=[h for h in dict.fromkeys(heard_names) if h and h != name][:SPOKEN_NAMES_LIMIT],
                description=identity[:500] if identity else None,
                relation_to_user=relation_to_user[:64] if relation_to_user else None,
            )
            self.repo.insert(p)
            self.emit(d, u, {"type": "person.created", "person_id": p.person_id})
        eff_rel = p.relation_to_user or relation_to_user
        if eff_rel:
            self.put_memory_relation(d, u, me.person_id, p.person_id, eff_rel[:64], None)
        return p

    def put_memory_relation(self, d: str, u: str, from_id: str, to_id: str, rel_type: str,
                            description: str | None) -> bool:
        """按无向人物对 {from_id, to_id} 唯一维护一条 source=memory 关系边：
        - 已有 user/imported 边或用户手动删除过（deleted=True）→ 绝不覆盖；
        - 已有 memory 边 → 增量 description 去重追加、具体 type 不被泛词降级（历史重复行自动收敛合并）；
        - 返回是否实际新增或更新了关系边。"""
        from kristal.domain.graph.persons import RelationRecord, append_relation_desc, choose_relation_type
        if not from_id or not to_id or from_id == to_id or not rel_type:
            return False
        me = self.ensure_me(d, u)
        if to_id == me.person_id:
            from_id, to_id = me.person_id, from_id
        pair_set = {from_id, to_id}
        pair_rows = [r for r in self.repo.relations_of(d, u, [from_id], include_deleted=True)
                     if {r.from_person_id, r.to_person_id} == pair_set]
        if any(r.deleted or r.source in ("user", "imported") for r in pair_rows):
            return False
        mem_rows = [r for r in pair_rows if r.source == "memory"]
        clean_desc = append_relation_desc(None, description)
        if mem_rows:
            r0 = mem_rows[0]
            merged_desc = r0.description
            cur_f, cur_t, cur_type = r0.from_person_id, r0.to_person_id, r0.type
            extras_to_drop = []
            for extra in mem_rows[1:]:
                cur_f, cur_t, cur_type = choose_relation_type(cur_f, cur_t, cur_type,
                                                              extra.from_person_id, extra.to_person_id, extra.type)
                merged_desc = append_relation_desc(merged_desc, extra.description)
                extras_to_drop.append(extra.relation_id)
            nf, nt, ntype = choose_relation_type(cur_f, cur_t, cur_type, from_id, to_id, rel_type[:64])
            if me.person_id in pair_set:
                nf, nt = me.person_id, (to_id if from_id == me.person_id else from_id)
            ndesc = append_relation_desc(merged_desc, clean_desc)
            if extras_to_drop:
                self.repo.delete_relations(d, u, extras_to_drop)
            if (nf, nt, ntype, ndesc) != (r0.from_person_id, r0.to_person_id, r0.type, r0.description):
                r0.from_person_id, r0.to_person_id, r0.type, r0.description = nf, nt, ntype, ndesc
                self.repo.save_relation(r0)
                return True
            return bool(extras_to_drop)
        ts = _now_iso()
        lo, hi = sorted((from_id, to_id))
        rid = stable_id("rel", d, u, "pair", lo, hi)
        self.repo.put_relation(RelationRecord(rid, d, u, from_id, to_id, rel_type[:64], "memory", ts, clean_desc))
        return True

    def retract_orphan_memory_person(self, d: str, u: str, person_id: str) -> bool:
        """当某个人物的社交线索归零时：若它是 source=memory 且没有任何说话人归属或锚点样本，自动软删除该人物及其 memory 关系边。"""
        p = self.repo.get_many(d, u, [person_id]).get(person_id)
        if p is None or p.deleted or p.merged_into or p.person_type != "human" or p.source != "memory":
            return False
        if any(a.role == "speaker" for a in self.repo.attributions_of_persons(d, u, [person_id])):
            return False
        if any(s.kind == "anchor" for s in self.repo.samples_of(d, u, [person_id])):
            return False
        p.deleted, p.updated_at = True, _now_iso()
        self.repo.save(p)
        drop_rels = [r.relation_id for r in self.repo.relations_of(d, u, [person_id])
                     if r.source == "memory"]
        if drop_rels:
            self.repo.delete_relations(d, u, drop_rels)
        self.emit(d, u, {"type": "person.deleted", "person_id": person_id})
        return True

    def peer_relations_of(self, d: str, u: str, person_id: str) -> list[dict[str, Any]]:
        """某个人物与其他非用户可见人物之间的有效关系边（每个关联人物唯一归并为一条，user 边优先）。"""
        from kristal.domain.graph.persons import append_relation_desc, choose_relation_type
        me = self.ensure_me(d, u)
        rels = self.repo.relations_of(d, u, [person_id])
        other_ids = {r.to_person_id if r.from_person_id == person_id else r.from_person_id for r in rels} - {me.person_id, person_id}
        if not other_ids:
            return []
        people = self.lookup(d, u, other_ids)
        by_target: dict[str, dict[str, Any]] = {}
        for r in rels:
            other = r.to_person_id if r.from_person_id == person_id else r.from_person_id
            if other in (me.person_id, person_id):
                continue
            target = people.get(other)
            if target is None or not target.visible or target.person_type != "human":
                continue
            tid = target.person_id
            direction = "out" if r.from_person_id == person_id else "in"
            item = {
                "person_id": tid,
                "direction": direction,
                "type": r.type,
                "description": r.description or "",
                "source": r.source,
            }
            if tid not in by_target:
                by_target[tid] = item
                continue
            cur = by_target[tid]
            if r.source in ("user", "imported") and cur["source"] not in ("user", "imported"):
                item["description"] = append_relation_desc(r.description, cur["description"]) or ""
                by_target[tid] = item
            elif cur["source"] not in ("user", "imported"):
                _, _, chosen_type = choose_relation_type("a", "b", cur["type"], "a", "b", r.type)
                if chosen_type != cur["type"]:
                    cur["type"], cur["direction"] = chosen_type, direction
                cur["description"] = append_relation_desc(cur["description"], r.description) or ""
        return list(by_target.values())

    def relation_edges(self, d: str, u: str) -> list[tuple[str, str, str]]:
        """全部可见人物之间的有效关系边 (from_person_id, to_person_id, type)。"""
        visible = {p.person_id for p in self.repo.list(d, u) if p.visible}
        return [(r.from_person_id, r.to_person_id, r.type) for r in self.repo.relations_of(d, u)
                if r.from_person_id in visible and r.to_person_id in visible]

    def all_relations(self, d: str, u: str) -> list:
        visible = {p.person_id for p in self.repo.list(d, u) if p.visible}
        return [r for r in self.repo.relations_of(d, u)
                if r.from_person_id in visible and r.to_person_id in visible]

    def sample_counts_of(self, d: str, u: str, person_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """批量统计每个人物各模态样本数（供跨子域整理与消歧使用，不暴露底层仓储）。"""
        out: dict[str, dict[str, int]] = {pid: {} for pid in person_ids}
        if not person_ids:
            return out
        for s in self.repo.samples_of(d, u, list(person_ids)):
            if s.person_id in out:
                out[s.person_id][s.modality] = out[s.person_id].get(s.modality, 0) + 1
        return out

    def segment_sets_of(self, d: str, u: str, person_ids: Sequence[str]) -> dict[str, set[str]]:
        """批量查询每个人物在观察层出场过的有效段 ID 集合（供同场对话共现判定）。"""
        out: dict[str, set[str]] = {pid: set() for pid in person_ids}
        if not person_ids:
            return out
        for r in self.repo.segments_of_persons(d, u, list(person_ids)):
            if r.person_id in out:
                out[r.person_id].add(r.segment_id)
        return out

    # ---------------- 注销 ----------------
    def delete_user(self, d: str, u: str, remove_sample: Callable[[Any], None] | None = None) -> list:
        """删掉这个用户的全部图谱数据；给定 remove_sample 时先删除外部样本对象再删库行。"""
        samples = self.repo.delete_user(d, u, remove_sample)
        self.forget(d, u)
        return samples


def _rendered(entry: dict[str, Any], lookup: Callable[[str], PersonRecord | None] | None) -> dict[str, Any]:
    """一个画像维度的对外形状：value 里的代号换成名字（本人是“我”，身份未确认的是“某人”）；
    原文有代号时另给 value_template（和记忆的 content_template 一样），调用方可以跟着改名、合并重新渲染。"""
    from kristal.domain.graph.persons import TOKEN, render
    value = entry.get("value")
    if isinstance(value, list) and value and isinstance(value[0], dict):
        # 一条条的结构化内容（signs 的 what、正在经历的事的 latest）：每个带代号的文本字段各自渲染，另给 <字段>_template
        if lookup is None:
            return dict(entry)

        def one(s: dict[str, Any]) -> dict[str, Any]:
            out = dict(s)
            for k, v in s.items():
                if isinstance(v, str) and TOKEN.search(v):
                    out[k], out[f"{k}_template"] = render(v, lookup, True), v
            return out
        return {**entry, "value": [one(s) for s in value]}
    if isinstance(value, dict):   # 结构化的一项（MBTI）：每个带代号的字符串各自渲染，代号版整体放 value_template
        import json as _json
        if lookup is None or not TOKEN.search(_json.dumps(value, ensure_ascii=False)):
            return dict(entry)

        def deep(v: Any) -> Any:
            if isinstance(v, str):
                return render(v, lookup, True) if TOKEN.search(v) else v
            if isinstance(v, dict):
                return {k: deep(x) for k, x in v.items()}
            return [deep(x) for x in v] if isinstance(v, list) else v
        return {**entry, "value": deep(value), "value_template": value}
    texts = value if isinstance(value, list) else [value]
    if lookup is None or not any(TOKEN.search(str(t or "")) for t in texts):
        return dict(entry)
    shown = [render(str(t), lookup, True) for t in texts]  # 和人生叙事一样：本人写名字，没有名字写“用户”
    return {**entry, "value": shown if isinstance(value, list) else shown[0], "value_template": value}
