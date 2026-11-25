"""身份比对和外貌声音描述的编排（concepts §8.4、decisions/0011）。

比对单异步执行（任务 person.identify，heavy 池，同一用户串行）：
1. 截代表片段（MediaClipper）存成样本小文件 → 选候选人（本人、有锚点的、最近出现的）→ 签 URL（内网域名）；
2. Identifier 判断（模型；失败时退回只看线索的 HintIdentifier，宁可新建也不认错）；
3. 按三档落地：matched / created 的代表片段存成观察样本（不当锚点，按上限淘汰）；candidate 不留样本；
   created 新建一个没有名字的未知人物（代号由比对单 + key 确定，重试不会多建）；
4. 比对单写结果、发 person.identified；新增了样本的人物投 person.describe（防抖）。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Sequence

from mem_server.domain import timeutil
from mem_server.domain.errors import DomainError, forbidden
from mem_server.domain.graph.directory import real_name
from mem_server.domain.graph.identifiers import HintIdentifier
from mem_server.domain.graph import profile as prof
from mem_server.domain.graph.identify import (CLIPS_PER_CANDIDATE, CLIPS_PER_SUBJECT, MATERIAL_MAX_MS, MAX_CANDIDATES,
                                              MEDIA_BUDGET, Candidate, Identification, IdentificationRepo, Identifier,
                                              Material, Media, MediaClipper, Subject, Verdict, scene_key,
                                              status_of)
from mem_server.domain.graph.identify_prompts import DESCRIBE
from mem_server.domain.graph.phonetic import Mentions, spoken_hint
from mem_server.domain.graph.persons import (OBSERVED_LIMIT, OBSERVED_PER_ITEM, PersonRecord, SampleRecord, stable_id)
from mem_server.domain.models import BlobRecord
from mem_server.domain.ports import GenerationError, Generator
from mem_server.infrastructure.telemetry import trace as tracing
from mem_server.infrastructure.telemetry.logs import step

CLIP_PARALLEL = 6  # 截代表片段最多几路并行（每路一个 ffmpeg 进程）【初值】
SCENE_TTL = 7 * 24 * 3600   # 场景（thread_id）里认出来的人保留多久【初值】
SCENE_TRIES = 3   # 场景里没定下来的 key（中档、认不出）最多再比几次，之后沿用最后一次的结果【初值】
RECENT_DAYS = 14   # 候选人排序看最近几天常出现的人【初值】
CLUE_ITEMS = 50    # 找“同一段素材里出现过的人”最多看几条原文【初值】
PERSONA_DIMS = ("core", "with_user")   # 认人时给模型的画像：他是什么样的人、和用户之间
IDENTIFY_TTL = 24 * 3600     # 比对单保留多久【初值】
DESCRIBE_DELAY = 600         # 新增样本后多久写外貌、声音描述（防抖）【初值】
_MEDIA_OF_MODALITY = {"voice": "audio", "face": "image", "body": "image"}


def _quality(modality: str, duration_ms: int | None) -> tuple[float, str | None]:
    """样本质量（第一版按时长和类型粗估；以后接声纹、人脸检测时换掉）。"""
    if modality == "voice":
        if duration_ms is None or duration_ms >= 3000:
            return 0.8, None
        if duration_ms >= 1500:
            return 0.5, "偏短，最好 3 秒以上"
        return 0.3, "太短，至少要 3 秒"
    return 0.8, None


class PersonRecognition:
    def __init__(self, ctx, identifications: IdentificationRepo, media_store, clipper: MediaClipper,
                 identifier: Identifier, generator: Generator):
        self.ctx, self.ids_repo, self.media, self.clipper = ctx, identifications, media_store, clipper
        self.identifier, self.generator = identifier, generator
        self.fallback = HintIdentifier()

    @property
    def people(self):
        return self.ctx.people

    @property
    def repo(self):
        return self.ctx.people.repo

    # ---------------- 提交 ----------------
    def submit(self, d: str, u: str, app_id: str, req: dict[str, Any]) -> Identification:
        """校验文件、原文都属于这个用户（用户隔离），存比对单，返回 pending。执行由调用方投任务。"""
        for s in req["subjects"]:
            for x in s["samples"]:
                self._source_of(d, u, x)
        mat = req.get("material") or {}
        if mat.get("ref"):
            self._blob(d, u, mat["ref"])
        now = timeutil.iso(timeutil.now())
        x = Identification(self.ctx.ids.next("idn"), d, u, app_id, req, "pending", [], None, now, now)
        self.ids_repo.save(x, IDENTIFY_TTL)
        step("提交比对单", f"比对单 {x.identification_id} 已保存（pending）：{len(req['subjects'])} 个对象", identification=x)
        return x

    def _blob(self, d: str, u: str, ref: dict[str, Any]) -> BlobRecord:
        bid = (ref or {}).get("blob_id")
        b = self.ctx.blobs.get(bid) if bid else None
        if b is None or b.status != "ready":
            raise DomainError(422, "schema_invalid", f"文件 {bid} 不存在或未上传完成", {"path": "$.ref"})
        if (b.account_domain, b.user_id) != (d, u):
            raise forbidden("不能使用别的用户的文件")
        return b

    def _source_of(self, d: str, u: str, x: dict[str, Any]) -> tuple[BlobRecord, list[int] | None, dict | None]:
        """一段片段 → (原文件, 区间, 画框)。from 指向已写入的原文：取它的文件，区间取 locator 的 time_ms / range_ms。"""
        if x.get("ref"):
            return self._blob(d, u, x["ref"]), x.get("range_ms"), x.get("region")
        frm = x.get("from") or {}
        item = self.ctx.items.get(d, u, frm.get("item_id", ""))
        if item is None:
            raise DomainError(422, "schema_invalid", "片段的原文不存在", {"path": "$.from.item_id"})
        ref = (item.payload or {}).get("ref")
        if not isinstance(ref, dict):
            raise DomainError(422, "schema_invalid", "这条原文没有文件，截不了片段", {"path": "$.from"})
        loc = frm.get("locator") or {}
        return self._blob(d, u, ref), loc.get("time_ms") or loc.get("range_ms"), loc.get("region")

    # ---------------- 执行 ----------------
    def run(self, d: str, u: str, identification_id: str, trace: str = "-") -> Identification | None:
        x = self.ids_repo.get(d, u, identification_id)
        if x is None or x.status != "pending":
            step("1 读比对单", f"比对单 {identification_id} " + ("不存在（过期？）" if x is None else f"已是 {x.status}") + "，结束",
                 identification_id=identification_id)
            return x
        step("1 读比对单", f"开始比对 {identification_id}：{len(x.request['subjects'])} 个对象", identification=x)
        try:
            self._run(x, trace)
        except DomainError as e:  # 文件在提交后被删了之类：这张单失败，调用方可以重提
            x.status, x.error = "failed", e.message
            step("比对失败", f"比对单 {identification_id} 失败：{e.message}（调用方可以重提）", _level="WARNING",
                 error=e.to_error())
        x.updated_at = timeutil.iso(timeutil.now())
        self.ids_repo.save(x, IDENTIFY_TTL)
        self.people.emit(d, u, {"type": "person.identified", "identification_id": x.identification_id,
                                "status": x.status})
        return x

    def _run(self, x: Identification, trace: str) -> None:
        """有 thread_id 时按场景增量比对：这个场景里已经认出来的 key 直接沿用（不截片段、不调模型），
        只比新出现的 key；mode=full 时全部重新比对。没有 thread_id 和以前一样每次全量。"""
        d, u, req = x.account_domain, x.user_id, x.request
        me = self.people.ensure_me(d, u)
        thread = req.get("thread_id")
        scene = self.ids_repo.scene_get(d, u, thread) if thread else {}
        reused = self._reuse(d, u, req, scene) if thread and req.get("mode") != "full" else {}
        todo = [s for s in req["subjects"] if s["key"] not in reused]
        step("2 场景沿用", f"场景 {thread or '-'}：沿用已认出的 {sorted(reused)}，要比对 {[s['key'] for s in todo]}",
             thread=thread, mode=req.get("mode"), scene=scene, reused=reused)
        fresh: dict[str, dict[str, Any]] = {}
        if todo:
            known = "；".join(f"{k} 是{r['name']}" for k, r in reused.items() if r.get("name"))
            out = self._identify(x, {**req, "subjects": todo}, me, known, trace)
            fresh = {r["key"]: r for r in out}
        x.results = [reused.get(s["key"]) or fresh[s["key"]] for s in req["subjects"]]
        x.status = "done"
        if thread:
            entries = {}
            for s in todo:
                r, k = fresh[s["key"]], scene_key(self._modality(req, s), s["key"])
                settled = r["status"] in ("matched", "created")
                entries[k] = {"person_id": r.get("person_id"), "status": r["status"],
                              "confidence": r.get("confidence"), "identification_id": x.identification_id,
                              "tries": 0 if settled else int((scene.get(k) or {}).get("tries", 0)) + 1}
            self.ids_repo.scene_put(d, u, thread, entries, SCENE_TTL)
        step("7 完成", f"比对单 {x.identification_id} 完成：" + "，".join(f"{r['key']}={r['status']}" for r in x.results),
             thread=thread, results=x.results)

    @staticmethod
    def _modality(req: dict[str, Any], s: dict[str, Any]) -> str:
        return next((smp.get("modality") for smp in s["samples"] if smp.get("modality")), None) \
            or req.get("modality") or "voice"

    def _reuse(self, d: str, u: str, req: dict[str, Any], scene: dict[str, dict[str, Any]]) -> dict[str, dict]:
        """场景里已经认出来的 key（认出 / 新建；没定下来的重试满 SCENE_TRIES 次也沿用）→ 直接给结果。
        人物被合并过的跟到保留的人；被删了的、不存在的重新比对。用户在这个场景里订正过的以订正为准（订正时已写回场景）。"""
        out: dict[str, dict] = {}
        for s in req["subjects"]:
            e = scene.get(scene_key(self._modality(req, s), s["key"]))
            if not e or not (e["status"] in ("matched", "created") or int(e.get("tries", 0)) >= SCENE_TRIES):
                continue
            p = self.people.lookup(d, u, [e["person_id"]]).get(e["person_id"]) if e.get("person_id") else None
            if e.get("person_id") and (p is None or p.deleted):
                continue
            r: dict[str, Any] = {"key": s["key"], "reused": True}
            if p is None:
                r["status"] = "unknown"
            else:
                r.update({"status": "matched" if e["status"] in ("matched", "created") else e["status"],
                          "person_id": p.person_id, "person_type": str(p.person_type)})
                if e.get("confidence") is not None:
                    r["confidence"] = e["confidence"]
                if r["status"] == "matched" and p.confirmed and (p.name or p.person_type == "user"):
                    r["name"] = p.name or "我"
            out[s["key"]] = r
        return out

    def _identify(self, x: Identification, req: dict[str, Any], me: PersonRecord, known: str,
                  trace: str) -> list[dict[str, Any]]:
        """比对一批对象（完整链路）。known：这个场景里已经认出的 key 和名字，放进素材说明里给模型当上下文
        （转写里 spk1 在叫谁）。已经对应了别的 key 的人照样在候选里：新的 key 可能就是他（decisions/0014）。"""
        d, u = x.account_domain, x.user_id
        default_modality = req.get("modality")
        # 1. 截代表片段，存成样本小文件（全部截，交给模型的每个对象最多 CLIPS_PER_SUBJECT 段）
        clipped: dict[str, list[tuple[SampleRecord, Media]]] = {}
        subjects: list[Subject] = []
        budget = MEDIA_BUDGET
        # 每段都要从原文件读一段、转码、传 OSS，彼此独立：并行截（一张单子十来段时，串行要十几秒）
        jobs = [(s["key"], i, smp) for s in req["subjects"] for i, smp in enumerate(s["samples"])]
        with ThreadPoolExecutor(max_workers=max(1, min(CLIP_PARALLEL, len(jobs)))) as ex:
            done = list(ex.map(tracing.carry(lambda j: self._clip(d, u, j[2], j[2].get("modality") or default_modality,
                                                                   f"{x.identification_id}:{j[0]}:{j[1]}")), jobs))
        for (key, _, _), row in zip(jobs, done):
            clipped.setdefault(key, []).append(row)
        for s in req["subjects"]:
            rows = clipped.setdefault(s["key"], [])
            use = [m for _, m in rows][:min(CLIPS_PER_SUBJECT, max(1, budget))]
            budget -= len(use)
            hint = s.get("hint") or {}
            subjects.append(Subject(s["key"], rows[0][0].modality if rows else (default_modality or "voice"),
                                    tuple(use), hint.get("name"), hint.get("role")))
        # 2. 整段素材：音视频只截前 5 分钟；转写全文给（文字便宜）
        material = self._material(d, u, req.get("material") or {}, budget)
        if material is not None and material.media is not None:
            budget -= 1
        if known:
            material = replace(material or Material(), caption="；".join(
                t for t in [(material.caption if material else ""), f"这一场里已经认出的人：{known}（新的对象也可能是他们中的一个）"] if t))
        # 3. 候选人：本人 → 有线索的（名字对得上、同一段素材里出现过）→ 有锚点的 → 最近常出现的；样本按剩余名额给
        step("3 截片段和素材", f"{len(jobs)} 段代表片段已截取存成样本小文件，交给模型 {sum(len(s.clips) for s in subjects)} 段；"
             f"整段素材{'有' if material is not None else '没有'}", clipped={k: [r for r, _ in v] for k, v in clipped.items()},
             subjects=subjects, material=material, media_budget_left=budget)
        clues = self._clues(d, u, req, subjects, material)
        candidates = self._candidates(d, u, me, budget, {s.modality for s in subjects}, clues)
        step("4 候选人", f"候选人 {len(candidates)} 个（本人 → 有线索的 → 最近出现的 → 有锚点的）", clues=clues,
             candidates=candidates)
        try:
            verdicts = self.identifier.identify(subjects, material, candidates, trace)
        except GenerationError as e:
            step("5 判断", "身份比对模型失败，退回只看线索（宁可新建也不认错）", _level="WARNING", _exc=True,
                 error=f"{type(e).__name__}: {e}")
            verdicts = self.fallback.identify(subjects, material, candidates, trace)
        step("5 判断", f"{len(verdicts)} 个判断", verdicts=verdicts)
        return self._apply(d, u, x, verdicts, clipped, req.get("create_unknown", True))

    def _clip(self, d: str, u: str, smp: dict[str, Any], modality: str, name: str) -> tuple[SampleRecord, Media]:
        blob, rng, region = self._source_of(d, u, smp)
        # 声音：从音频或视频里截一段音频；人脸、身形：图片裁框，视频有区间时截一段视频、没有区间时抽一帧
        if modality == "voice":
            media = "audio"
        else:
            media = "video" if blob.mime_type.startswith("video/") and rng else "image"
        try:
            data, mime, duration = self.clipper.clip(self.media.source(blob), media, rng, region)
        except (RuntimeError, OSError) as e:  # 文件不是可识别的音视频、区间超出：这张比对单失败并说明原因
            raise DomainError(422, "schema_invalid", f"片段截取失败（文件 {blob.blob_id}）：请确认是音频、视频或图片，"
                                                     f"区间在文件长度以内", {"blob_id": blob.blob_id}) from e
        ref = self.media.put(d, u, stable_id("clip", d, u, name), data, mime)
        quality, reason = _quality(modality, duration)
        frm = smp.get("from") or {"item_id": None, "locator": {k: v for k, v in (("range_ms", rng), ("region", region))
                                                                 if v}}
        rec = SampleRecord(stable_id("smp", d, u, name), "", modality, quality, timeutil.iso(timeutil.now()), ref,
                           frm if frm.get("item_id") else None, d, u, "observed",
                           "audio" if mime.startswith("audio/") else ("video" if mime.startswith("video/") else "image"),
                           duration, reason, None)
        return rec, Media(rec.media, self.media.sign(ref), "wav" if mime == "audio/wav" else mime.split("/")[-1])

    def _material(self, d: str, u: str, mat: dict[str, Any], budget: int) -> Material | None:
        if not mat:
            return None
        media = None
        if mat.get("ref") and budget > 0:
            blob = self._blob(d, u, mat["ref"])
            kind = "image" if blob.mime_type.startswith("image/") else ("video" if blob.mime_type.startswith("video/")
                                                                        else "audio")
            rng = [0, MATERIAL_MAX_MS] if kind != "image" else None
            try:
                data, mime, _ = self.clipper.clip(self.media.source(blob), kind, rng, None)
            except (RuntimeError, OSError) as e:  # 整段素材只是上下文：截不了就不给，比对照常
                step("3 截片段和素材", f"整段素材 {blob.blob_id} 截取失败，比对不带素材", _level="WARNING",
                     blob=blob, error=f"{type(e).__name__}: {e}")
                return Material(None, "", mat.get("caption") or "")
            ref = self.media.put(d, u, stable_id("material", d, u, blob.blob_id), data, mime)
            media = Media(kind, self.media.sign(ref), "wav" if mime == "audio/wav" else mime.split("/")[-1])
        lines = []
        for seg in ((mat.get("transcript") or {}).get("segments") or []):
            who = (seg.get("sender") or {}).get("id") or seg.get("speaker") or "?"
            tm = seg.get("time_ms") or [0]
            lines.append(f"[{int(tm[0]) // 60000:02d}:{int(tm[0]) // 1000 % 60:02d}] {who}：{seg.get('text', '')}")
        return Material(media, "\n".join(lines), mat.get("caption") or "")

    def _clues(self, d: str, u: str, req: dict[str, Any], subjects: Sequence[Subject],
               material: Material | None) -> dict[str, tuple[int, int]]:
        """人物 → (线索强度, 最近出现的段数)，给候选人排序（本人 → 名字对得上 → 同一段素材 → 最近见过 → 有锚点）。
        认识的人多（上百个）时，前 15 个名额先给最可能在场的：
        2 = 名字对得上（调用方的名字线索，或素材的转写、说明里提到了他的名字 / 别名）；
        1 = 同一段素材里出现过（引用了同一个文件的原文、样本来自的原文里有他的归属）；
        最近出现的段数：最近 RECENT_DAYS 天里出现在多少段里，常一起出现的人排前面。只看这个用户自己的数据。"""
        persons = [p for p in self.repo.list(d, u) if p.person_type == "human" and not p.deleted]
        text = Mentions(" ".join([material.transcript, material.caption] if material is not None else []))
        hints = [h for h in (real_name(s.hint_name) for s in subjects) if h]
        strength: dict[str, int] = {}
        for p in persons:
            if not p.confirmed:
                continue
            # 名字按字或按读音对得上（ASR 常把名字写错：“格兰”写成“格蓝”）
            if any(p.matches_name(h) or p.sounds_like(h) for h in hints) or text.has(p.all_names):
                strength[p.person_id] = 2
        items: set[str] = set()
        for s in req["subjects"]:
            for smp in s["samples"]:
                if (smp.get("from") or {}).get("item_id"):
                    items.add(smp["from"]["item_id"])
                elif (smp.get("ref") or {}).get("blob_id"):
                    items.update(i.item_id for i in self.ctx.items.referencing_blob(d, u, smp["ref"]["blob_id"]))
        if (req.get("material") or {}).get("ref", {}).get("blob_id"):
            items.update(i.item_id for i in self.ctx.items.referencing_blob(d, u, req["material"]["ref"]["blob_id"]))
        if items:
            for a in self.repo.attributions_of_items(d, u, sorted(items)[:CLUE_ITEMS]):
                strength.setdefault(a.person_id, 1)
        since = int((timeutil.now().timestamp() - RECENT_DAYS * 86400) * 1000)
        seen: dict[str, int] = {}
        for r in self.repo.segments_of_persons(d, u, [p.person_id for p in persons], since):
            seen[r.person_id] = seen.get(r.person_id, 0) + 1
        return {pid: (strength.get(pid, 0), seen.get(pid, 0)) for pid in {*strength, *seen}}

    def _candidates(self, d: str, u: str, me: PersonRecord, budget: int, modalities: set[str],
                    clues: dict[str, tuple[int, int]] | None = None) -> list[Candidate]:
        clues = clues or {}
        persons = [p for p in self.repo.list(d, u) if p.person_type != "agent"]
        groups = self.people.with_merged(d, u, [p.person_id for p in persons])
        samples = self.repo.samples_of(d, u, [x for ids in groups.values() for x in ids])
        owner = {x: pid for pid, ids in groups.items() for x in ids}
        by_person: dict[str, list[SampleRecord]] = {}
        for s in samples:
            if s.modality in modalities and (s.ref or s.from_):
                by_person.setdefault(owner.get(s.person_id, s.person_id), []).append(s)
        anchored = {pid for pid, ss in by_person.items() if any(s.kind == "anchor" for s in ss)}
        # 排序也决定谁先分到样本名额（媒体最多 16 段）：最近见过的人（昨天比对新建的陌生人、这两周常出现的人）
        # 比注册了样本却很久没出现的人更可能在场，所以“最近”排在“有锚点”前面
        recent_ms = int((timeutil.now().timestamp() - RECENT_DAYS * 86400) * 1000)

        def rank(p: PersonRecord) -> tuple:
            strength, seen = clues.get(p.person_id, (0, 0))
            recent = seen > 0 or (p.last_seen_ms or 0) >= recent_ms
            return (p.person_type != "user", -strength, not recent, -seen, -(p.last_seen_ms or 0),
                    p.person_id not in anchored, p.person_id)
        persons.sort(key=rank)
        if len(persons) > MAX_CANDIDATES:
            step("4 候选人", f"认识的人 {len(persons)} 个，超过上限：按线索取前 {MAX_CANDIDATES} 个", total=len(persons),
                 kept=[p.person_id for p in persons[:MAX_CANDIDATES]],
                 dropped=[p.person_id for p in persons[MAX_CANDIDATES:]])
        persons = persons[:MAX_CANDIDATES]
        # 媒体名额先保证每人一段，剩下的再给第二段（锚点优先，再按质量）
        ordered = {p.person_id: sorted(by_person.get(p.person_id, []), key=lambda s: (s.kind != "anchor", -s.quality,
                                                                                      s.created_at))
                   for p in persons}
        clips: dict[str, list[Media]] = {p.person_id: [] for p in persons}
        for rnd in range(CLIPS_PER_CANDIDATE):
            for p in persons:
                if budget <= 0:
                    break
                ss = ordered[p.person_id]
                if len(ss) > rnd and (m := self.sample_media(d, u, ss[rnd])) is not None:
                    clips[p.person_id].append(m)
                    budget -= 1
        # 候选人带人设（画像里最能认出一个人的几项）：模型要判断“他说的话像不像这个人会说的”
        return [Candidate(replace(self.people.card(p, profile=prof.values_of(p.profile, PERSONA_DIMS)),
                                  spoken=spoken_hint(p.name, p.spoken_names) if p.name and p.confirmed else ""),
                          tuple(clips[p.person_id]), p.person_id in anchored) for p in persons]

    def sample_media(self, d: str, u: str, s: SampleRecord) -> Media | None:
        """一个已有样本 → 给模型的媒体。只有原文位置、还没截过的（订正时留下的）现在截，并把小文件记回样本。"""
        try:
            ref = s.ref
            if ref and ref.get("blob_id"):     # 注册时上传的整个文件（照片、一段声音）
                blob = self._blob(d, u, ref)
                return Media(_MEDIA_OF_MODALITY.get(s.modality, "image"), self.media.sign(ref, blob))
            if not ref:
                rec, media = self._clip(d, u, {"from": s.from_}, s.modality, f"sample:{s.sample_id}")
                self.repo.update_samples(d, u, [replace(s, ref=rec.ref, media=rec.media, duration_ms=rec.duration_ms)])
                return media
            fmt = "wav" if ref.get("mime") == "audio/wav" else (ref.get("mime") or "").split("/")[-1] or "wav"
            return Media(s.media, self.media.sign(ref), fmt)
        except (DomainError, RuntimeError) as e:  # 原文件没了、截取失败：这个样本这次不用
            step("样本", f"样本 {s.sample_id} 取不到，这次不用", _level="WARNING", sample=s, error=f"{type(e).__name__}: {e}")
            return None

    # ---------------- 落地 ----------------
    def _apply(self, d: str, u: str, x: Identification, verdicts: Sequence[Verdict],
               clipped: dict[str, list[tuple[SampleRecord, Media]]], create_unknown: bool) -> list[dict[str, Any]]:
        results, touched = [], set()
        hints = {s["key"]: (s.get("hint") or {}) for s in x.request["subjects"]}
        ts = timeutil.iso(timeutil.now())
        for v in verdicts:
            status = status_of(v, create_unknown)
            person: PersonRecord | None = None
            if status in ("matched", "candidate"):
                person = self.people.lookup(d, u, [v.person_id]).get(v.person_id)
                if person is None:  # 判断给了一个已经不存在的人：当作认不出
                    status = "created" if create_unknown else "unknown"
            if status == "created":
                pid = stable_id("p", d, u, "identify", x.identification_id, v.key)
                person = PersonRecord(pid, d, u, "human", "inferred", ts, ts, name=real_name(hints[v.key].get("name")),
                                      confidence=0.55)
                if self.repo.insert(person):
                    self.people.emit(d, u, {"type": "person.created", "person_id": pid})
                person = self.repo.get_many(d, u, [pid])[pid]
            out: dict[str, Any] = {"key": v.key, "status": status}
            if person is not None and status != "unknown":
                out["person_id"] = person.person_id
                out["person_type"] = str(person.person_type)
                if status == "matched" and person.confirmed and (person.name or person.person_type == "user"):
                    out["name"] = person.name or "我"
            if status in ("matched", "candidate"):
                out["confidence"] = round(v.confidence, 2)
            if status in ("matched", "created") and person is not None:   # 中档不留样本，免得认错越学越错
                added = [replace(rec, person_id=person.person_id, origin=f"identify:{x.identification_id}")
                         for rec, _ in clipped.get(v.key, [])]
                self.repo.add_samples(added)
                self.enforce_limits(d, u, person.person_id)
                kept = {s.sample_id for s in self.repo.samples_of(d, u, [person.person_id])}
                out["samples_added"] = [s.sample_id for s in added if s.sample_id in kept]
                touched.add(person.person_id)
            results.append(out)
            step("6 落地", f"{v.key}：{status}" + (f" → {person.person_id}" if person is not None and status != "unknown" else ""),
                 verdict=v, result=out, person=person)
        if touched:
            self.repo.touch_seen(d, u, touched, int(timeutil.now().timestamp() * 1000))
            for pid in touched:
                self.schedule_describe(d, u, pid, tracing.trace_id() or "identify")
        return results

    def enforce_limits(self, d: str, u: str, person_id: str) -> None:
        """观察样本按上限淘汰：每种模态最多 OBSERVED_LIMIT 个，同一条原文最多 OBSERVED_PER_ITEM 段；
        质量低的、旧的先淘汰。锚点不动（用户的操作）。"""
        gone: list[SampleRecord] = []
        samples = self.repo.samples_of(d, u, [person_id])
        for m in {s.modality for s in samples}:
            obs = sorted((s for s in samples if s.modality == m and s.kind == "observed"),
                         key=lambda s: (-s.quality, -_ts(s.created_at)))
            keep, per_item = [], {}
            for s in obs:
                item = (s.from_ or {}).get("item_id") or s.origin or s.sample_id
                if len(keep) < OBSERVED_LIMIT and per_item.get(item, 0) < OBSERVED_PER_ITEM:
                    keep.append(s)
                    per_item[item] = per_item.get(item, 0) + 1
                else:
                    gone.append(s)
        if gone:
            step("样本上限", f"{person_id} 的观察样本超过上限，淘汰 {len(gone)} 个（质量低的、旧的先淘汰）", person_id=person_id,
                 removed=gone)
            self.repo.delete_samples(d, u, [s.sample_id for s in gone])
            for s in gone:
                if s.ref and s.ref.get("key"):
                    self.media.delete(s.ref)

    def schedule_describe(self, d: str, u: str, person_id: str, trace: str) -> None:
        rt = self.ctx.pipeline
        if rt is None:
            self.describe(d, u, person_id, trace)
            return
        from mem_server.domain.models import Lane
        from mem_server.domain.ports import Task

        from ..pipeline.tasks import TaskName
        rt.dispatcher.submit(Task(TaskName.DESCRIBE, {"account_domain": d, "user_id": u, "person_id": person_id},
                                  f"describe:{person_id}", Lane.BULK, trace), DESCRIBE_DELAY)

    # ---------------- 外貌、声音描述 ----------------
    def describe(self, d: str, u: str, person_id: str, trace: str = "-") -> PersonRecord | None:
        """从样本写外貌、声音特点（§4.7）：用户写过的不覆盖；没有对应模态的样本就不写。"""
        p = self.people.lookup(d, u, [person_id]).get(person_id)
        if p is None or p.deleted:
            step("1 读人物", f"人物 {person_id} 不存在或已删除，结束", person_id=person_id)
            return None
        ids = self.people.with_merged(d, u, [p.person_id])[p.person_id]
        samples = sorted(self.repo.samples_of(d, u, ids), key=lambda s: (s.kind != "anchor", -s.quality))
        clips = [m for s in [x for x in samples if x.modality == "voice"][:3] + [x for x in samples if x.modality != "voice"][:2]
                 if (m := self.sample_media(d, u, s)) is not None]
        if not clips:
            step("1 读人物", f"{person_id} 没有可用的样本，不写描述", person=p, samples=samples)
            return p
        who = "；".join(b for b in (p.name if p.confirmed else None, p.relation_to_user, p.description) if b)
        step("1 读人物", f"{person_id}：{len(samples)} 个样本，交给模型 {len(clips)} 段", person=p, samples=samples, clips=clips,
             who=who)
        try:
            out = self.generator.run(DESCRIBE, {"who": who, "clips": [vars(m) for m in clips]}, trace=trace)
        except GenerationError as e:
            step("2 描述", "外貌声音描述失败（不影响人物本身）", _level="WARNING", _exc=True, error=f"{type(e).__name__}: {e}")
            return p
        changed = False
        for field, source_field in (("appearance", "appearance_source"), ("voice_traits", "voice_traits_source")):
            if out.get(field) and getattr(p, source_field) != "user":
                setattr(p, field, out[field])
                setattr(p, source_field, "inferred")
                changed = True
        if changed:
            p.updated_at = timeutil.iso(timeutil.now())
            self.repo.save(p)
            self.people.emit(d, u, {"type": "person.updated", "person_id": p.person_id})
        step("2 描述", f"{person_id} 的外貌、声音描述" + ("已更新" if changed else "没变（或用户写过的不覆盖）"), output=out,
             changed=changed, appearance=p.appearance, voice_traits=p.voice_traits)
        return p


def _ts(iso: str) -> float:
    try:
        return timeutil.parse(iso).timestamp()
    except Exception:  # noqa: BLE001
        return 0.0
