"""社交图谱的接口用例：人物、样本、关系、合并、订正归属、代号解析（docs/api.md §8）。

都经 PersonService（application/graph/service.py）读写共享存储；同账号域内的 app 都能读写（concepts §8.6）。
每个按代号的操作都校验人物属于调用方的用户（不是 = 404），这是用户隔离的铁律。
"""

from __future__ import annotations

from collections import deque
from datetime import timedelta
from typing import Any

from kristal.api.common import Caller
from kristal.api.graph.persons import (AssignRequest, MergeRequest, PersonCreateRequest, PersonPatchRequest,
                                          SamplesListRequest, SnapshotsListRequest,
                                          RelationCreateRequest, RelationPatchRequest, ResolveRequest, SampleInput,
                                          SamplesRequest)
from kristal.domain import timeutil
from kristal.domain.errors import DomainError, forbidden, invalid_request, not_found
from kristal.domain.graph import profile as prof
from kristal.domain.graph.directory import ME, real_name
from kristal.domain.graph.persons import (ANCHOR_LIMIT, AttributionRecord, PersonRecord, RelationRecord,
                                             SampleRecord, stable_id)
from kristal.infrastructure.telemetry import trace as tracing
from kristal.infrastructure.telemetry.logs import step

from ..support import AppContext, audit, clamp_limit, now_iso, page, require_scope, require_user


SAMPLE_URL_MINUTES = 60   # 样本下载地址的有效期，和文件下载地址一致【初值】


def _overlap(a: list[int], b: list[int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _slots(item: Any) -> list[tuple[dict[str, Any], str | None]]:
    """一条原文里每句话的位置和调用方给的说话人标识（sender.id，没给是 None）：
    没有身份的说话人不写归属，订正时“同一个说话人的全部话”从原文里找。"""
    payload = item.payload or {}
    out: list[tuple[dict[str, Any], str | None]] = []
    for m in payload.get("messages") or []:
        sid = (m.get("sender") or {}).get("id")
        out.append(({"message_id": m["id"]}, str(sid) if sid is not None else None))
    for seg in (payload.get("transcript") or {}).get("segments") or []:
        sid = (seg.get("sender") or {}).get("id")
        if seg.get("time_ms"):
            out.append(({"time_ms": [int(x) for x in seg["time_ms"]]}, str(sid) if sid is not None else None))
    return out


class PersonAppService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    @property
    def people(self):
        return self.ctx.people

    @property
    def repo(self):
        return self.ctx.people.repo

    # ---------- 公共 ----------
    def _du(self, caller: Caller) -> tuple[str, str]:
        domain, user = require_user(caller)
        self.people.touch_me(domain, user)
        return domain, user

    def _person(self, domain: str, user: str, person_id: str) -> PersonRecord:
        """按代号取这个用户的人物：me 是本人；被合并的返回 404 并给出保留的人物；别人的代号 = 不存在。"""
        if person_id == ME:
            return self.people.ensure_me(domain, user)
        raw = self.repo.get_many(domain, user, [person_id]).get(person_id)
        if raw is not None and raw.merged_into:
            target = self.people.lookup(domain, user, [person_id]).get(person_id)
            raise DomainError(404, "not_found", "人物已被合并", {"merged_into": target.person_id if target else None})
        if raw is None or raw.deleted:
            raise not_found("人物不存在")
        return raw

    def _out(self, domain: str, user: str, p: PersonRecord) -> dict:
        return self.people.person_outs(domain, user, [p])[0]

    def _emit(self, domain: str, user: str, change: dict[str, Any]) -> None:
        self.people.emit(domain, user, change)

    def _sample(self, domain: str, user: str, person_id: str, s: SampleInput) -> SampleRecord:
        """mock 的质量检测：照片看是不是图片，声音看时长（截取原文时）或文件大小。"""
        quality, reason, media = 0.9, None, "image" if s.modality in ("face", "body") else "audio"
        duration = None
        if s.ref is not None:
            bid = s.ref.get("blob_id")
            b = self.ctx.blobs.get(bid) if bid else None
            if b is None or b.status != "ready":
                raise DomainError(422, "schema_invalid", f"样本文件 {bid} 不存在或未上传完成", {"path": "$.samples"})
            if (b.account_domain, b.user_id) != (domain, user):
                raise forbidden("不能使用别的用户的文件")
            if b.mime_type.startswith("video/"):
                media = "video"
            if s.modality == "face" and not b.mime_type.startswith(("image/", "video/")):
                quality, reason = 0.3, "没有检测到人脸"
            elif s.modality == "voice" and b.size < 8:
                quality, reason = 0.4, "太短，至少要 3 秒"
        else:
            it = self.ctx.items.get(domain, user, s.from_.item_id)
            if it is None:
                raise DomainError(422, "schema_invalid", "样本的原文不存在", {"path": "$.samples.from.item_id"})
            tm = s.from_.locator.get("time_ms") or s.from_.locator.get("range_ms")
            if tm:
                duration = int(tm[1] - tm[0])
            if s.modality == "voice" and (not tm or tm[1] - tm[0] < 3000):
                quality, reason = 0.45, "太短，至少要 3 秒"
        # 上传的文件注册成样本：ID 由（人物, 模态, 文件）确定，重试、多实例并发注册同一个文件得到同一条（api §8）
        sid = stable_id("smp", domain, user, person_id, s.modality, s.ref["blob_id"]) if s.ref is not None \
            else self.ctx.ids.next("smp")
        return SampleRecord(sid, person_id, s.modality, quality, now_iso(), ref=s.ref,
                            from_=s.from_.model_dump() if s.from_ else None, account_domain=domain, user_id=user,
                            kind="anchor", media=media, duration_ms=duration, reason=reason, origin="register")

    def _check_anchor_limit(self, domain: str, user: str, person_id: str, new: list[SampleRecord]) -> None:
        have: dict[str, int] = {}
        for x in self.repo.samples_of(domain, user, [person_id]):
            if x.kind == "anchor":
                have[x.modality] = have.get(x.modality, 0) + 1
        for x in new:
            have[x.modality] = have.get(x.modality, 0) + 1
            if have[x.modality] > ANCHOR_LIMIT:
                raise DomainError(409, "conflict", f"{x.modality} 样本最多 {ANCHOR_LIMIT} 个，请先删掉旧的",
                                  {"modality": x.modality, "limit": ANCHOR_LIMIT})

    def _touch(self, p: PersonRecord, source_user: bool = True) -> PersonRecord:
        p.updated_at = now_iso()
        if source_user:
            p.source, p.confidence = "user", None
        self.repo.save(p)
        self._emit(p.account_domain, p.user_id, {"type": "person.updated", "person_id": p.person_id})
        return p

    def _apply_fields(self, p: PersonRecord, data: dict[str, Any]) -> None:
        for k in ("name", "aliases", "spoken_names", "description", "relation_to_user"):
            if k in data:
                setattr(p, k, data[k])
        for k in ("appearance", "voice_traits"):
            if k in data:
                setattr(p, k, data[k] or None)
                setattr(p, f"{k}_source", "user" if data[k] else None)

    @staticmethod
    def _check_dims(person_type: str, update: dict[str, Any] | None) -> None:
        """画像只能写登记过、适用于这类人物的维度。在写任何东西之前校验：不合格时整个请求不生效。"""
        unknown = [k for k in (update or {}) if k not in {d.key for d in prof.dims_for(person_type)}]
        if unknown:
            raise invalid_request(f"画像没有这些维度（或不适用于这类人物）：{unknown}")

    def _apply_profile(self, domain: str, user: str, p: PersonRecord, update: dict[str, Any] | None) -> PersonRecord:
        """用户写画像：给了的维度锁定；null 清空并解锁。和模型的更新靠乐观锁互不覆盖（重试一次）。"""
        if not update:
            return p
        self._check_dims(p.person_type, update)
        for _ in range(3):
            cur = self.repo.get_many(domain, user, [p.person_id])[p.person_id]
            new, changed = prof.apply_update(cur.profile, update, cur.person_type, "user", now_iso())
            if not changed or self.repo.update_profile(domain, user, p.person_id, new, cur.profile_version):
                return self.repo.get_many(domain, user, [p.person_id])[p.person_id]
        raise DomainError(409, "conflict", "画像正在被并发修改，请稍后重试")

    # ---------- 人物 ----------
    def create(self, caller: Caller, req: PersonCreateRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        if req.person_type == "user":
            raise invalid_request("用户本人由服务自动创建，用 PATCH /v1/person/me 补全")
        if not (req.name or req.description or req.samples):
            raise invalid_request("名字、描述、样本至少给一样")
        ts = now_iso()
        unnamed_sample_only = bool(real_name(req.name) is None and not req.description and req.samples)
        src = req.source or ("imported" if unnamed_sample_only else "user")
        # 未知说话人纯样本簇尚无身份，忽略调用方请求体可能附带的任意默认关系占位值，留待对话提取或用户确认填入真实关系
        rel_to_user = None if (unnamed_sample_only and src == "imported") else req.relation_to_user
        p = PersonRecord(self.ctx.ids.next("p"), domain, user, req.person_type, src, ts, ts, name=req.name,
                         aliases=list(req.aliases), description=req.description, relation_to_user=rel_to_user,
                         spoken_names=list(req.spoken_names))
        self._apply_fields(p, req.model_dump(include={"appearance", "voice_traits"}, exclude_none=True))
        samples = [self._sample(domain, user, p.person_id, s) for s in req.samples]
        self._check_anchor_limit(domain, user, p.person_id, samples)
        self._check_dims(p.person_type, req.profile)
        self.repo.insert(p)
        self.repo.add_samples(samples)
        p = self._apply_profile(domain, user, p, req.profile)
        self._emit(domain, user, {"type": "person.created", "person_id": p.person_id})
        if p.person_type == "human" and real_name(p.name):
            self.people.notify_person_named(domain, user, p.person_id, tracing.trace_id())
        audit(self.ctx, caller, "persons.create", "allow", [p.person_id] + [s.sample_id for s in samples])
        return {"person": self._out(domain, user, p), "samples": [s.to_dict() for s in samples]}

    def list(self, caller: Caller, person_type: list[str] | None, source: list[str] | None, q: str | None,
             limit: int, cursor: str | None) -> dict:
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        persons = [p for p in self.repo.list(domain, user)
                   if (not person_type or p.person_type in person_type) and (not source or p.source in source)
                   and (not q or any(q in (x or "") for x in [p.name, p.description, *p.all_names])
                        or p.sounds_like(q))]
        out = self.people.person_outs(domain, user, persons)
        out.sort(key=lambda x: (x["person_type"] != "user", -x["appearance_count"], x["person_id"]))
        chunk, nxt = page(out, clamp_limit(limit), cursor)
        return {"persons": chunk, "next_cursor": nxt}

    def graph(self, caller: Caller, center: str, depth: int, include_inferred: bool, min_confidence: float) -> dict:
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        if depth not in (1, 2):
            raise invalid_request("depth 只能是 1 或 2")
        start = self._person(domain, user, center)
        persons = {p.person_id: p for p in self.repo.list(domain, user)}
        persons[start.person_id] = start
        rels = [r for r in self.repo.relations_of(domain, user) if (include_inferred or r.source != "inferred")
                and (r.source != "inferred" or (r.confidence or 0) >= min_confidence)]
        seen, edges, queue = {start.person_id: 0}, {}, deque([start.person_id])
        while queue:
            cur = queue.popleft()
            if seen[cur] >= depth:
                continue
            for r in rels:
                if cur not in (r.from_person_id, r.to_person_id):
                    continue
                other = r.to_person_id if r.from_person_id == cur else r.from_person_id
                op = persons.get(other)
                if op is None or (not include_inferred and op.source == "inferred"):
                    continue
                edges[r.relation_id] = r
                if other not in seen:
                    seen[other] = seen[cur] + 1
                    queue.append(other)
        return {"nodes": self.people.person_outs(domain, user, [persons[pid] for pid in seen]),
                "edges": [r.to_dict() for r in edges.values()]}

    def get(self, caller: Caller, person_id: str) -> dict:
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        ids = self.people.with_merged(domain, user, [p.person_id])[p.person_id]
        samples = [s.to_dict() for s in self.repo.samples_of(domain, user, ids)]
        rels = [r.to_dict() for r in self.repo.relations_of(domain, user, [p.person_id])]
        out = self._out(domain, user, p)
        # 画像的解读：每一项各自最近一次写出内容的那一版
        shown = self.people.interpretation_outs(domain, user, [self.people.current_interpretation(domain, user, p.person_id)])[0]
        if shown:
            out["interpretation"] = shown
        return {"person": out, "samples": samples, "relations": rels}

    # ---------- 人生快照：画像的各个版本（每人每天一版，同一天覆盖；concepts §8.7） ----------
    def snapshots(self, caller: Caller, person_id: str, from_day: str | None, to_day: str | None, limit: int | None,
                  cursor: str | None) -> dict:
        """一个人有哪些版本：日期、由哪种记忆的哪个单元触发、改了哪几项，不带正文（正文用 snapshots:list 取）。"""
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        n = clamp_limit(limit, 50, 200)
        after = (p.person_id, _decode(cursor)) if cursor else None
        rows = self.repo.snapshots_page(domain, user, [p.person_id], from_day, to_day, after, n + 1)
        out = [{"as_of": s.as_of, "mode": s.mode, "trigger": (s.profile.get(prof.META) or {}).get("trigger"),
                "changed": (s.profile.get(prof.META) or {}).get("changed") or [], "created_at": s.created_at}
               for s in rows[:n]]
        return {"person_id": p.person_id, "versions": out, "next_cursor": _encode(rows[n - 1].as_of) if len(rows) > n else None}

    def snapshots_list(self, caller: Caller, req: SnapshotsListRequest) -> dict:
        """批量取快照（含历史，带正文）：按人、按日期范围；latest_only 时每人只要范围内最新的一版。"""
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        people = {p.person_id: p for p in (self._person(domain, user, x) for x in dict.fromkeys(req.person_ids))} \
            if req.person_ids else None
        n = clamp_limit(req.limit, 20, 100)
        after = tuple(_decode(req.cursor).split("|", 1)) if req.cursor else None
        if req.latest_only:
            ids = sorted(people) if people is not None else sorted(
                {s.person_id for s in self.repo.snapshots_page(domain, user, None, req.from_day, req.to_day, None, 100000)})
            ids = [i for i in ids if after is None or i > after[0]]
            rows = []
            for pid in ids[:n + 1]:
                snaps = self.repo.snapshots_page(domain, user, [pid], req.from_day, req.to_day, None, 100000)
                if snaps:
                    rows.append(snaps[-1])
        else:
            rows = self.repo.snapshots_page(domain, user, list(people) if people is not None else None, req.from_day,
                                            req.to_day, after, n + 1)
        page_rows, more = rows[:n], len(rows) > n
        types = {p.person_id: p.person_type for p in self.repo.get_many(domain, user, [s.person_id for s in page_rows]).values()}
        outs = self.people.profile_outs(domain, user, [(s.profile, types.get(s.person_id, "human")) for s in page_rows])
        # 同一天的解读（画像的第二层）：一次查出这一页涉及的人、日期范围里的，再按 (人, 日期) 对上
        days = [s.as_of for s in page_rows]
        found = {(r.person_id, r.as_of): r for r in self.repo.interpretations(
            domain, user, {s.person_id for s in page_rows}, min(days), max(days))} if page_rows else {}
        # 每一天只有当天写出内容的项（不把以前的内容抄进来），按日期翻下来每一版只出现一次
        shown = dict(zip(found, self.people.interpretation_outs(domain, user, [r.interpretation for r in found.values()])))
        snaps = [{"person_id": s.person_id, "as_of": s.as_of, "profile": o, "created_at": s.created_at,
                  **({"interpretation": shown[(s.person_id, s.as_of)]} if shown.get((s.person_id, s.as_of)) else {})}
                 for s, o in zip(page_rows, outs)]
        last = page_rows[-1] if page_rows else None
        return {"snapshots": snaps, "next_cursor": _encode(f"{last.person_id}|{last.as_of}") if more and last else None}

    def patch(self, caller: Caller, person_id: str, req: PersonPatchRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        data = req.model_dump(exclude_unset=True)
        if "person_type" in data and data["person_type"] is not None and \
                (p.person_type == "user" or data["person_type"] == "user"):
            raise invalid_request("用户本人不能改类型，也不能把别人改成用户本人")
        profile = data.pop("profile", None)
        data.pop("confirm", None)
        if data.get("person_type"):
            p.person_type = data.pop("person_type")
        had_name_change = any(k in data for k in ("name", "aliases", "spoken_names"))
        self._check_dims(p.person_type, profile)
        self._apply_fields(p, {k: v for k, v in data.items() if v is not None or k in ("appearance", "voice_traits")})
        self._touch(p, source_user=p.person_type != "user" or p.source != "user")
        p = self._apply_profile(domain, user, p, profile)
        if had_name_change and p.person_type == "human" and real_name(p.name):
            self.people.notify_person_named(domain, user, p.person_id, tracing.trace_id())
        audit(self.ctx, caller, "persons.update", "allow", [p.person_id])
        return self._out(domain, user, p)

    def delete(self, caller: Caller, person_id: str) -> None:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        if p.person_type == "user":
            raise invalid_request("不能删除用户本人")
        p.deleted = True  # 引用它的地方读取时显示“某人”，事实和归属保留，不重新生成
        self.repo.save(p)
        samples = self.repo.samples_of(domain, user, [p.person_id])
        rels = self.repo.relations_of(domain, user, [p.person_id], include_deleted=True)
        self.repo.delete_samples(domain, user, [s.sample_id for s in samples])
        self.repo.delete_relations(domain, user, [r.relation_id for r in rels])
        self.repo.delete_interpretations(domain, user, p.person_id)   # 解读是对这个人说的话，人删了就不留
        self.people.notify_person_deleted(domain, user, p.person_id, tracing.trace_id())
        step("删除人物", f"{p.person_id} 标记删除，删掉样本 {len(samples)} 个、关系 {len(rels)} 条（事实和归属保留，读取时显示“某人”）",
             person=p, samples=samples, relations=rels)
        self._emit(domain, user, {"type": "person.deleted", "person_id": p.person_id})
        audit(self.ctx, caller, "persons.delete", "allow", [p.person_id])

    # ---------- 样本 ----------
    def add_samples(self, caller: Caller, person_id: str, req: SamplesRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        # 幂等：这个人已经有同一种模态、同一个文件的锚点样本时返回原来那条，不再新增（调用方重试安全）
        ids = self.people.with_merged(domain, user, [p.person_id])[p.person_id]
        have = {(x.modality, x.ref["blob_id"]): x for x in self.repo.samples_of(domain, user, ids)
                if x.kind == "anchor" and x.ref and x.ref.get("blob_id")}
        out: list[SampleRecord] = []
        new: list[SampleRecord] = []
        for s in req.samples:
            key = (s.modality, (s.ref or {}).get("blob_id"))
            hit = have.get(key) if key[1] else None
            if hit is None:
                hit = self._sample(domain, user, p.person_id, s)
                new.append(hit)
                if key[1]:
                    have[key] = hit
            out.append(hit)
        if not new:
            audit(self.ctx, caller, "persons.samples", "allow", [p.person_id] + [s.sample_id for s in out])
            return {"samples": [s.to_dict() for s in out]}
        self._check_anchor_limit(domain, user, p.person_id, new)
        self.repo.add_samples(new)
        step("加样本", f"{p.person_id} 新增 {len(new)} 个样本（另 {len(out) - len(new)} 个是已有的锚点，幂等返回）", person_id=p.person_id,
             added=new, existing=[s for s in out if s not in new])
        for s in req.samples:
            if s.from_ is not None and s.modality == "voice":  # 从原文截的声音 = 告诉服务这段是他说的
                rows, _ = self._select(domain, user, AssignRequest(item_id=s.from_.item_id, locator=s.from_.locator,
                                                                   person_id=p.person_id, as_sample=False))
                step("加样本", f"样本来自原文 {s.from_.item_id} 的一段声音：这段话改给 {p.person_id}", sample=s, attributions=rows)
                self.people.reassign(domain, user, rows, p, trace=tracing.trace_id())
        self._touch(p, source_user=p.person_type != "user")
        audit(self.ctx, caller, "persons.samples", "allow", [p.person_id] + [s.sample_id for s in out])
        return {"samples": [s.to_dict() for s in out]}

    def list_samples(self, caller: Caller, person_id: str, modality: list[str] | None) -> dict:
        """这个人的锚点样本（注册或确认过的），上传的文件带临时下载地址：调用方拿本人的声音样本去做自己的识别（api §8）。
        观察样本只给服务自己比对用，不返回。"""
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        ids = self.people.with_merged(domain, user, [p.person_id])[p.person_id]
        samples = [s for s in self.repo.samples_of(domain, user, ids)
                   if s.kind == "anchor" and (not modality or s.modality in modality)]
        out = self._sample_rows(domain, user, samples)
        audit(self.ctx, caller, "persons.samples", "allow", [p.person_id] + [s.sample_id for s in samples])
        return {"samples": out}

    def _sample_rows(self, domain: str, user: str, samples) -> list[dict]:
        """样本的对外形状：上传的文件带临时下载地址与桶/对象键定位（只给这个用户自己的、已就绪的文件）。"""
        expires = timeutil.iso(timeutil.now() + timedelta(minutes=SAMPLE_URL_MINUTES))
        out = []
        for s in samples:
            row = s.to_dict()
            bid = (s.ref or {}).get("blob_id")
            b = self.ctx.blobs.get(bid) if bid else None
            if b is not None and b.status == "ready" and (b.account_domain, b.user_id) == (domain, user):
                row["download"] = {"url": self.ctx.blob_storage.download_url(b), "expires_at": expires,
                                   **self.ctx.blob_storage.location(b)}
            out.append(row)
        return out

    def samples_list(self, caller: Caller, req: SamplesListRequest) -> dict:
        """批量取锚点样本：调用方转写前一次拿到本人和周围固定角色的声纹，交给自己的 ASR 把说话人对上人物（api §8）。
        指定 person_ids 时按请求顺序返回每个人（没有样本的给空数组）；不指定时返回这个用户下有这类样本的全部人物，本人在前。
        按人物分页（offset / page_size），只给当页的样本签下载地址。"""
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        end = req.offset + req.page_size
        if req.person_ids:
            people = list({p.person_id: p for p in (self._person(domain, user, x) for x in req.person_ids)}.values())
            total, people = len(people), people[req.offset:end]
            mine = self._anchors(domain, user, people, req.modality)
        else:
            people = [p for p in self.repo.list(domain, user) if not p.deleted and not p.merged_into]
            mine = self._anchors(domain, user, people, req.modality)
            people = sorted((p for p in people if mine[p.person_id]),
                            key=lambda p: (p.person_type != "user", p.name or "", p.person_id))
            total, people = len(people), people[req.offset:end]
        out = [{"person_id": p.person_id, "person_type": p.person_type, "name": p.name, "relation_to_user": p.relation_to_user,
                "samples": self._sample_rows(domain, user, sorted(mine[p.person_id], key=lambda s: s.created_at))}
               for p in people]
        audit(self.ctx, caller, "persons.samples", "allow", [p.person_id for p in people])
        return {"persons": out, "total": total, "next_offset": end if end < total else None}

    def _anchors(self, domain: str, user: str, people: list[PersonRecord], modality: list[str] | None) -> dict[str, list]:
        """每个人物（连同并进来的人物）的锚点样本。"""
        groups = self.people.with_merged(domain, user, [p.person_id for p in people])
        owner = {x: pid for pid, xs in groups.items() for x in xs}
        mine: dict[str, list] = {p.person_id: [] for p in people}
        for s in self.repo.samples_of(domain, user, list(owner)):
            if s.kind == "anchor" and (not modality or s.modality in modality) and s.person_id in owner:
                mine[owner[s.person_id]].append(s)
        return mine

    def delete_sample(self, caller: Caller, person_id: str, sample_id: str) -> None:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        p = self._person(domain, user, person_id)
        s = self.repo.get_sample(domain, user, sample_id)
        ids = self.people.with_merged(domain, user, [p.person_id])[p.person_id]
        if s is None or s.person_id not in ids:
            raise not_found("样本不存在")
        self.repo.delete_samples(domain, user, [sample_id])
        self._touch(p, source_user=False)
        audit(self.ctx, caller, "persons.samples", "allow", [p.person_id, sample_id])

    # ---------- 合并 ----------
    def merge(self, caller: Caller, person_id: str, req: MergeRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        if person_id == ME:
            raise invalid_request("不能把用户本人合并进别人；反过来可以")
        src = self._person(domain, user, person_id)
        dst = self._person(domain, user, req.into_person_id)
        if src.person_id == dst.person_id:
            raise invalid_request("不能合并进自己")
        if src.person_type == "user":
            raise invalid_request("不能把用户本人合并进别人；反过来可以")
        kept = self.ctx.people.merge(domain, user, src, dst, trace=tracing.trace_id())
        audit(self.ctx, caller, "persons.merge", "allow", [src.person_id, dst.person_id])
        return self._out(domain, user, kept)

    # ---------- 关系 ----------
    def create_relation(self, caller: Caller, req: RelationCreateRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        a = self._person(domain, user, req.from_person_id)
        b = self._person(domain, user, req.to_person_id)
        if a.person_id == b.person_id:
            raise invalid_request("关系的两端不能是同一个人物")
        r = self.repo.put_relation(RelationRecord(self.ctx.ids.next("rel"), domain, user, a.person_id, b.person_id,
                                                  req.type, "user", now_iso(), req.description))
        self._emit(domain, user, {"type": "relation.updated", "relation_id": r.relation_id})
        audit(self.ctx, caller, "persons.relations", "allow", [r.relation_id])
        return r.to_dict()

    def _relation(self, domain: str, user: str, relation_id: str) -> RelationRecord:
        r = self.repo.get_relation(domain, user, relation_id)
        if r is None or r.deleted:
            raise not_found("关系不存在")
        return r

    def patch_relation(self, caller: Caller, relation_id: str, req: RelationPatchRequest) -> dict:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        r = self._relation(domain, user, relation_id)
        for k, v in req.model_dump(exclude_none=True).items():
            setattr(r, k, v)
        r.source, r.confidence = "user", None
        self.repo.save_relation(r)
        self._emit(domain, user, {"type": "relation.updated", "relation_id": r.relation_id})
        audit(self.ctx, caller, "persons.relations", "allow", [r.relation_id])
        return r.to_dict()

    def delete_relation(self, caller: Caller, relation_id: str) -> None:
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        r = self._relation(domain, user, relation_id)
        r.deleted = True  # 标删除：服务之后不再推断同一条关系
        self.repo.save_relation(r)
        self._emit(domain, user, {"type": "relation.deleted", "relation_id": r.relation_id})
        audit(self.ctx, caller, "persons.relations", "allow", [r.relation_id])

    # ---------- 订正归属：把一组话改给一个人 ----------
    def _select(self, domain: str, user: str, req: AssignRequest) -> tuple[list[AttributionRecord], dict | None]:
        """按请求选出要改的归属行（这个用户的）；返回 (行, 选中的原文)。位置上还没有归属的新建一行。"""
        if req.from_person_id is not None:
            if req.from_person_id == ME:
                raise invalid_request("不能把用户本人的全部话改走；改其中几句用 locators")
            src = self._person(domain, user, req.from_person_id)
            ids = self.people.with_merged(domain, user, [src.person_id])[src.person_id]
            return [a for a in self.repo.attributions_of_persons(domain, user, ids) if a.role == req.role], None
        item = self.ctx.items.get(domain, user, req.item_id)
        if item is None:
            raise not_found("原文不存在")
        rows = self.repo.attributions_of_items(domain, user, [item.item_id])
        taken = {a.where_key for a in rows}

        def blank(loc: dict, sid: str | None) -> AttributionRecord:
            """还没有归属的一处：新建一行（没有身份的说话人写入时不归属）；带上调用方的说话人标识，之后能按簇一起改。"""
            a = AttributionRecord("", item.item_id, dict(loc), req.role, "", "user",
                                  f"{item.item_id}:{sid}" if sid else None, None, domain, user, item.version, now_iso())
            a.attribution_id = stable_id("attr", a.where_key)
            return a

        def unattributed(cids: set[str]) -> list[AttributionRecord]:
            """原文里属于这些说话人簇、还没有归属的话。"""
            if req.role != "speaker":
                return []
            new = [blank(loc, sid) for loc, sid in _slots(item) if sid and f"{item.item_id}:{sid}" in cids]
            return [a for a in new if a.where_key not in taken]

        if req.cluster is not None:
            cid = f"{item.item_id}:{req.cluster}"
            hits = [a for a in rows if a.cluster_id == cid and a.role == req.role] + unattributed({cid})
            if not hits:
                raise DomainError(422, "schema_invalid", f"这条原文里没有说话人 {req.cluster}", {"path": "$.cluster"})
            return hits, item
        out: list[AttributionRecord] = []
        for loc in (req.locators or [req.locator]):
            mid, tm = loc.get("message_id"), loc.get("time_ms")
            if mid is not None:
                if not any(m.get("id") == mid for m in item.payload.get("messages", [])):
                    raise DomainError(422, "schema_invalid", "这条原文里没有这条消息", {"path": "$.locator.message_id"})
                hits = [a for a in rows if a.role == req.role and a.locator.get("message_id") == mid]
            elif tm:
                hits = [a for a in rows if a.role == req.role and a.locator.get("time_ms")
                        and _overlap(a.locator["time_ms"], tm)]
            else:
                raise DomainError(422, "schema_invalid", "locator 要给 message_id 或 time_ms", {"path": "$.locator"})
            if not hits:  # 这一处还没有归属：新建一条
                sid = None
                if req.role == "speaker":
                    sid = next((s for l, s in _slots(item) if (mid is not None and l.get("message_id") == mid)
                                or (mid is None and l.get("time_ms") and _overlap(l["time_ms"], tm))), None)
                hits = [blank(loc, sid)]
            out += hits
        if req.scope == "cluster":  # 默认：选中的话所在的整个说话人槽位一起改
            clusters = {a.cluster_id for a in out if a.cluster_id}
            have = {a.where_key for a in out}
            out += [a for a in self.repo.attributions_of_clusters(domain, user, clusters) if a.where_key not in have
                    and a.role == req.role]
            out += unattributed(clusters)
        return list({a.where_key: a for a in out}.values()), item

    def _target(self, caller: Caller, domain: str, user: str, req: AssignRequest) -> PersonRecord:
        if (req.person_id is None) == (req.new_person is None):
            raise invalid_request("person_id 和 new_person 二选一")
        if req.new_person is not None:
            pid = self.create(caller, req.new_person)["person"]["person_id"]
            return self.repo.get_many(domain, user, [pid])[pid]
        if req.person_id == ME:
            return self.people.ensure_me(domain, user)
        raw = self.repo.get_many(domain, user, [req.person_id]).get(req.person_id)
        if raw is None or raw.deleted:
            raise not_found("人物不存在")
        return raw  # 已经被合并掉的人也可以：把话改回给他 = 拆开合并（PersonService.reassign 会复活他）

    def assign(self, caller: Caller, req: AssignRequest) -> dict:
        """增删、合并、分离的统一入口：说话人变了的原文只重写受影响的段，其余读取时自动生效。"""
        require_scope(caller, "persons:write")
        domain, user = self._du(caller)
        rows, item = self._select(domain, user, req)
        target = self._target(caller, domain, user, req)
        if req.from_person_id is not None and target.person_id in \
                self.people.with_merged(domain, user, [req.from_person_id])[req.from_person_id]:
            raise invalid_request("不能改给自己")
        step("订正归属", f"选中 {len(rows)} 处归属（{req.role}）改给 {target.person_id}", request=req, selected=rows,
             item_id=item.item_id if item else None, target=target)
        items = self.people.reassign(domain, user, rows, target, trace=tracing.trace_id())
        self._fix_scenes(domain, user, rows, target)
        sample = None
        tm = (req.locator or {}).get("time_ms") if req.locator else None
        if req.as_sample and req.role == "speaker" and item is not None and tm and tm[1] - tm[0] >= 3000:
            sample = self._sample(domain, user, target.person_id, SampleInput(
                modality="voice", **{"from": {"item_id": item.item_id, "locator": req.locator}}))
            self.repo.add_samples([sample])
        target = self.repo.get_many(domain, user, [target.person_id])[target.person_id]
        self._touch(target, source_user=target.person_type != "user")
        touched = sorted({a.item_id for a in rows})
        audit(self.ctx, caller, "persons.assign", "allow", [target.person_id, *touched])
        out = {"person": self._out(domain, user, target), "updated_count": len(rows), "item_ids": touched,
               "rewrite_item_ids": items}
        if sample is not None and sample.usable:
            out["sample"] = sample.to_dict()
        return out

    # ---------- 代号解析 ----------
    def _fix_scenes(self, domain: str, user: str, rows, target: PersonRecord) -> None:
        """用户订正了某条原文里调用方的一个说话人（spk1）：这条原文所在场景（thread_id）里，后面的文件比对时
        也要用订正后的人——把场景里这个 key 改成订正的结果（只改已有的条目）。"""
        rec = self.ctx.recognition
        clusters = {a.cluster_id for a in rows if a.cluster_id and ":" in a.cluster_id}
        if rec is None or not clusters:
            return
        items = self.ctx.items.get_many(domain, user, [c.split(":", 1)[0] for c in clusters])
        by_thread: dict[str, set[str]] = {}
        for c in clusters:
            iid, key = c.split(":", 1)
            if items.get(iid) is not None and items[iid].thread_id:
                by_thread.setdefault(items[iid].thread_id, set()).add(key)
        for thread, keys in by_thread.items():
            scene = rec.ids_repo.scene_get(domain, user, thread)
            fixed = {k: {**v, "person_id": target.person_id, "status": "matched", "confidence": 1.0, "tries": 0,
                         "source": "user"} for k, v in scene.items() if k.split(":", 1)[1] in keys}
            if fixed:
                from .recognition import SCENE_TTL
                rec.ids_repo.scene_put(domain, user, thread, fixed, SCENE_TTL)
                step("订正归属", f"场景 {thread} 里 {sorted(fixed)} 改成订正后的 {target.person_id}，后面的文件比对沿用它",
                     thread=thread, fixed=fixed)

    def resolve(self, caller: Caller, req: ResolveRequest) -> dict:
        """代号 → 当前名字的对照表（api §8 :resolve）：合并过的给保留的人，
        删除的、身份未确认的不给名字，不是这个用户的代号 = unknown。"""
        require_scope(caller, "persons:read")
        domain, user = self._du(caller)
        codes = list(dict.fromkeys(req.person_ids))
        raw = self.repo.get_many(domain, user, [c for c in codes if c != ME])
        final = self.people.lookup(domain, user, codes)
        out: dict[str, Any] = {}
        for c in codes:
            p = final.get(c)
            if p is None:
                out[c] = {"person_id": c, "confirmed": False, "status": "unknown"}
                continue
            status = "deleted" if p.deleted else ("merged" if c != ME and raw.get(c) is not None
                                                  and raw[c].merged_into else "active")
            entry: dict[str, Any] = {"person_id": p.person_id, "person_type": p.person_type,
                                     "confirmed": p.confirmed and not p.deleted, "status": status}
            if not p.deleted and p.confirmed:
                name = p.name if p.person_type != "user" else (p.name or "我")
                if name:
                    entry["name"] = name
            out[c] = entry
        return {"persons": out}


def _encode(raw: str) -> str:
    import base64
    return "ps_" + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode(cursor: str) -> str:
    import base64
    try:
        if not cursor.startswith("ps_"):
            raise ValueError
        raw = cursor[3:]
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        raise invalid_request("cursor 无效")
