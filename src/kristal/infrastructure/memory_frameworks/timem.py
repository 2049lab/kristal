"""TiMem 适配器（https://github.com/2049lab/timem，PyPI: `timem-core==0.6.1`）：
将多模态时序演化记忆引擎 TiMem 作为按需可选外部记忆类型 `timem` 接入 Kristal（docs/internals/external-memory.md）。

核心设计：
- 按需隔离：`default_enabled = False`，仅在安装 `pip install "kristal[timem]"` 且配置 `[memory_types.timem] enabled = true` 时加载；
- 物理分库隔离：每个权限命名空间（`用户 × 配料表`）对应独立 SQLite 文件 `{data_dir}/timem/{namespace}.db`，与 Kristal 主库完全解耦；
  密级收紧或用户注销调用 `drop(namespace)` 时直接物理删除对应 `.db / -wal / -shm` 文件，确保零残留撤回；
- 线程安全：通过命名空间级互斥锁与短生命周期 `with Memory(...)` 连接句柄访问，天然兼容 Kristal 多工作线程池并发读写；
- JEV 认知透镜联动：自动继承 `ExternalMemoryModel` 默认原子事实与计划切面（`none` 垃圾段零写入，`index` 静态段只写精炼要点，`full` 保留原貌）；
- 可选模型桥接：默认零外部 API 开销（本地 BM25 + 线索图 + 时序演化）；也可按需开启 `use_kristal_similarity`（复用 Kristal 向量模型算余弦相似度）
  与 `use_kristal_model`（复用阶段 `timem.link` 辅助跨天 Episode 关联判定）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from kristal.domain import timeutil
from kristal.domain.graph.directory import ME, OTHERS
from kristal.domain.memory.external import (
    USER_LABEL,
    ExternalChange,
    ExternalHit,
    ExternalMemoryModel,
    ExternalUnit,
    Ledger,
)
from kristal.domain.ports import Embedder, Generator, PromptSpec
from kristal.infrastructure.telemetry.logs import step

STAGE = "timem.link"
VERSION = "0.6.1"
_SAFE_NS_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_FAR_FUTURE = datetime(2200, 1, 1, tzinfo=timezone.utc)
_STANDARD_STREAMS = frozenset({
    "conversation/transcript.ambient",
    "conversation/agent.session",
    "document/note",
    "document/doc",
    "media/image",
    "media/audio",
    "media/video",
    "media/file",
})
_CHUNK_TURN_STREAMS = frozenset({
    "conversation/transcript.ambient",
    "media/audio",
    "media/video",
    "audio",
    "transcript",
    "video",
})


class TiMemOptions(BaseModel):
    """[memory_types.timem.options]。"""

    model_config = ConfigDict(extra="forbid")
    top_k: int = 20
    budget: int = 2400                    # recall 摘录预算字符数
    gap_seconds: int = 7200               # Episode 时间聚合间隔（默认 2 小时）
    use_kristal_similarity: bool = False  # True：桥接 Kristal 配置的 Embedder 为候选段落做语义重打分
    use_kristal_model: bool = False       # True：桥接 Kristal 的 Generator（阶段 timem.link）辅助跨时段关联判定


def _link_spec() -> PromptSpec:
    return PromptSpec(
        name=STAGE,
        stage=STAGE,
        system="You are a concise timeline linking judge. Follow the user prompt strictly and return JSON only.",
        render=lambda p: p["prompt"],
        parse=lambda out, p: out if isinstance(out, dict) else {"previous": 0, "state": "ongoing"},
        mock=lambda p: {"previous": 0, "state": "ongoing"},
        temperature=0.0,
        max_tokens=256,
    )


def _clean_label(raw: Any) -> str:
    """过滤控制字符与 TiMem 保留通配符 '*'，保证可安全写入 TiMem label 校验字段。"""
    if not isinstance(raw, str):
        return ""
    s = raw.replace("\x00", "").strip()
    return "" if s == "*" else s


def _stream_of_unit(u: ExternalUnit) -> str:
    """优先映射为 TiMem 原生识别的 8 种标准 kind/subtype 流（使 document/doc、media/file 自动启用 REFERENCES 隔离），
    其余自定义子类型按 kind 归入对应基础模态流，无需动态变更 Stream 策略签名。"""
    if u.kind and u.subtype:
        scope = f"{u.kind}/{u.subtype}"
        if scope in _STANDARD_STREAMS:
            return scope
    if u.kind == "conversation" or u.role in ("user", "assistant", "participant") or u.speaker:
        return "chat"
    if u.kind == "document":
        return "document"
    if u.kind == "event":
        return "event"
    media_types = {b.get("type") for b in u.content if b.get("type") in ("image", "audio", "video")}
    if len(media_types) == 1:
        return next(iter(media_types))
    return "notes"


def _turn_identity(u: ExternalUnit) -> tuple[str | None, str | None, str | None, str | None]:
    """解析单元的 (role, turn_speaker, meta_speaker, person_id)：
    - 严禁把 participant 强转为 user；
    - assistant 轮保持原生 role='assistant'，不把兜底 '其他人' 误当成助手显示名；
    - user 轮在已知真实姓名时透传 speaker，仅默认 '用户' 占位时不重复拼前缀。"""
    raw_role = _clean_label(u.role)
    raw_spk_code = _clean_label(u.speaker)
    raw_name = _clean_label(u.speaker_name)
    role: str | None = raw_role or (
        "user" if raw_spk_code == ME else ("participant" if raw_spk_code else None)
    )
    person_id: str | None = (
        ME if raw_spk_code == ME else (raw_spk_code if raw_spk_code.startswith("p_") else None)
    )
    if role == "assistant":
        agent_name = raw_name if (person_id and raw_name and raw_name != OTHERS) else None
        return "assistant", None, agent_name, person_id
    if role == "user":
        user_name = raw_name if (raw_name and raw_name != USER_LABEL) else None
        return "user", None, user_name, person_id or ME
    if role == "participant":
        part_name = raw_name if (raw_name and raw_name != "unknown") else None
        return "participant", part_name, part_name, person_id
    return None, None, None, person_id


def _unit_meta(u: ExternalUnit, role: str | None, speaker: str | None, person_id: str | None) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "kristal_ref": u.ref,
        "kristal_segment": u.segment_id,
        "segment_id": u.segment_id,
    }
    if u.observation_id:
        meta["observation_id"] = u.observation_id
    if u.seq:
        meta["seq"] = u.seq
    if u.owner_app_id:
        meta["owner_app_id"] = u.owner_app_id
    if u.kind:
        meta["kind"] = u.kind
    if u.subtype:
        meta["subtype"] = u.subtype
    if u.origin:
        meta["origin"] = u.origin
    if u.utc_offset:
        meta["utc_offset"] = u.utc_offset
    if role:
        meta["role"] = role
    if speaker:
        meta["speaker"] = speaker
    if person_id:
        meta["person_id"] = person_id
    for key in ("title", "author"):
        val = _clean_label((u.source_context or {}).get(key))
        if val:
            meta[key] = val
    media_blocks = [
        b for b in u.content
        if isinstance(b, dict) and b.get("type") in ("audio", "video", "image", "file")
    ]
    if len(media_blocks) == 1:
        blk = media_blocks[0]
        tms = blk.get("time_ms")
        if isinstance(tms, (list, tuple)) and len(tms) == 2:
            meta["time_ms"] = [int(tms[0]), int(tms[1])]
        bid = _clean_label((blk.get("ref") or {}).get("blob_id") if isinstance(blk.get("ref"), dict) else "")
        if bid:
            meta["blob_id"] = bid
    return meta


def _source_id_of(u: ExternalUnit) -> str:
    h = hashlib.sha1(f"{u.ref}\n{u.rev}".encode("utf-8")).hexdigest()[:20]
    return f"u_{h}"


def _segment_full_text(seg: Any) -> str:
    """直接检索 Segment 兜底时展开完整轮次文本，避免取到 preview 截断（100 字）或附加的 stage 标签。"""
    if seg.points and seg.locator in ("$.messages", "$.chunks", "$.sections"):
        return " · ".join(p.text for p in seg.points)
    return str(seg.text or "")


def _encode_ext_id(stream: str, source: str, version: int) -> str:
    return f"{stream}|{source}|{version}"


def _decode_ext_id(ext_id: str) -> tuple[str, str, int] | None:
    parts = ext_id.rsplit("|", 2)
    if len(parts) != 3 or not parts[0] or not parts[1]:
        return None
    try:
        return parts[0], parts[1], int(parts[2])
    except ValueError:
        return None


class TiMemModel(ExternalMemoryModel):
    memory_type = "timem"
    config_model = TiMemOptions
    rewrite_replaces = True

    def __init__(self, data_dir: Path, generator: Generator | None = None, embedder: Embedder | None = None,
                 shared: bool = False):
        super().__init__()
        self.data_dir = Path(data_dir)
        self.generator = generator
        self.embedder = embedder
        self.shared = shared
        self._guard = threading.Lock()
        self._ns_locks: dict[str, threading.Lock] = {}

    @property
    def stages(self) -> tuple[str, ...]:
        o: TiMemOptions | None = getattr(self, "options", None)
        return (STAGE,) if (o is not None and o.use_kristal_model) else ()

    def configure(self, options) -> None:
        super().configure(options)
        o: TiMemOptions = self.options  # type: ignore[assignment]
        if o.top_k < 1 or o.top_k > 1000:
            raise ValueError("memory_types.timem.options.top_k 必须在 1..1000 之间")
        if o.budget < 64:
            raise ValueError("memory_types.timem.options.budget 至少为 64")
        if o.gap_seconds < 1:
            raise ValueError("memory_types.timem.options.gap_seconds 必须大于 0")
        if importlib.util.find_spec("timem") is None:
            raise ValueError(f'启用 timem 需要安装可选依赖：pip install "kristal[timem]"（timem-core=={VERSION}）')
        if self.shared:
            raise ValueError("多实例部署下本地 SQLite 模式的 timem 无法跨副本共享文件存储；请使用单实例模式或共享挂载卷")
        if o.use_kristal_similarity and self.embedder is None and self.generator is not None:
            raise ValueError("memory_types.timem.options.use_kristal_similarity=true 需要配置 Kristal 的 [embedding] 模型")

    def _ns_lock(self, namespace: str) -> threading.Lock:
        with self._guard:
            lk = self._ns_locks.get(namespace)
            if lk is None:
                lk = threading.Lock()
                self._ns_locks[namespace] = lk
            return lk

    def _db_path(self, namespace: str) -> Path:
        safe = _SAFE_NS_RE.sub("_", namespace).strip("._") or "default"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir / f"{safe}.db"

    def _make_similarity(self):
        o: TiMemOptions = self.options  # type: ignore[assignment]
        if not o.use_kristal_similarity or self.embedder is None:
            return None
        emb = self.embedder

        def _score(query: str, texts: tuple[str, ...]) -> list[float]:
            if not texts:
                return []
            vecs = emb.embed([query, *texts], query=True)
            qv = vecs[0]
            qn = math.sqrt(sum(x * x for x in qv)) or 1.0
            scores: list[float] = []
            for dv in vecs[1:]:
                dn = math.sqrt(sum(x * x for x in dv)) or 1.0
                scores.append(sum(a * b for a, b in zip(qv, dv)) / (qn * dn))
            return scores

        return _score

    def _make_model(self):
        o: TiMemOptions = self.options  # type: ignore[assignment]
        if not o.use_kristal_model or self.generator is None:
            return None
        from timem import Model
        gen = self.generator
        spec = _link_spec()

        def _complete(prompt: str, image: bytes | None = None) -> str:
            if image is not None:
                return ""
            out = gen.run(spec, {"prompt": prompt})
            return json.dumps(out, ensure_ascii=False)

        return Model("kristal-link-v1", _complete)

    def _new_memory(self, db_path: Path, namespace: str, *, rebuild: bool = False) -> Any:
        from timem import Conflict, Memory
        kwargs = {
            "user": namespace,
            "similarity": self._make_similarity(),
            "model": self._make_model(),
        }
        try:
            return Memory(db_path, rebuild=rebuild, **kwargs)
        except Conflict as exc:
            if not rebuild and "stream policies differ" in str(exc):
                return Memory(db_path, rebuild=True, **kwargs)
            raise

    @contextmanager
    def _open_ns(self, namespace: str, *, create: bool = True, rebuild: bool = False) -> Iterator[Any]:
        db_path = self._db_path(namespace)
        if not create and not db_path.exists():
            yield None
            return
        with self._ns_lock(namespace):
            mem = self._new_memory(db_path, namespace, rebuild=rebuild)
            try:
                yield mem
            finally:
                mem.close()

    # ---------------- ExternalMemoryModel ----------------

    def _add_unit(self, mem: Any, u: ExternalUnit, obs_dt: datetime) -> Any:
        from timem import Conflict
        body = (u.text or "").strip()
        if not body:
            return None
        stream = _stream_of_unit(u)
        role, turn_speaker, meta_speaker, person_id = _turn_identity(u)
        meta = _unit_meta(u, role, meta_speaker, person_id)
        at_dt = u.at if isinstance(u.at, datetime) else timeutil.parse(str(u.at))
        raw_end = u.end if isinstance(u.end, datetime) else at_dt
        end_dt = raw_end if raw_end >= at_dt else at_dt
        base_source = _source_id_of(u)

        def _do_add(src_id: str) -> Any:
            if stream == "media/file":
                return mem.add(
                    "",
                    stream=stream,
                    source=src_id,
                    at=at_dt,
                    end=end_dt,
                    observed_at=obs_dt,
                    data={**meta, "blocks": [{"type": "text", "text": body}]},
                )
            if role is not None and stream in _CHUNK_TURN_STREAMS:
                chunk: dict[str, Any] = {"role": role, "text": body}
                if turn_speaker:
                    chunk["speaker"] = turn_speaker
                return mem.add(
                    "",
                    stream=stream,
                    source=src_id,
                    at=at_dt,
                    end=end_dt,
                    observed_at=obs_dt,
                    data={**meta, "chunks": [chunk]},
                )
            if role is not None:
                msg: dict[str, Any] = {"role": role, "content": body}
                if turn_speaker:
                    msg["speaker"] = turn_speaker
                return mem.add(
                    messages=[msg],
                    stream=stream,
                    source=src_id,
                    at=at_dt,
                    end=end_dt,
                    observed_at=obs_dt,
                    data=meta,
                )
            return mem.add(
                body,
                stream=stream,
                source=src_id,
                at=at_dt,
                end=end_dt,
                observed_at=obs_dt,
                data=meta,
            )

        try:
            return _do_add(base_source)
        except Conflict as exc:
            if "stream policies differ" in str(exc):
                raise
            return _do_add(f"{base_source}_{uuid4().hex[:8]}")

    def apply(self, namespace: str, changes: Sequence[ExternalChange], ledger: Ledger) -> dict[str, list[str]]:
        if not changes:
            return {}
        from timem import Conflict
        for rebuild in (False, True):
            out: dict[str, list[str]] = {}
            base_obs = datetime.now(timezone.utc)
            try:
                with self._open_ns(namespace, create=True, rebuild=rebuild) as mem:
                    for idx, c in enumerate(changes):
                        u = c.new
                        if u is None:
                            continue
                        prev_entry = ledger.units.get(c.ref)
                        if prev_entry and prev_entry.get("rev") == u.rev and prev_entry.get("ids"):
                            out[u.ref] = list(prev_entry["ids"])
                            continue
                        obs_dt = base_obs + timedelta(microseconds=idx)
                        ref_obj = self._add_unit(mem, u, obs_dt)
                        out[u.ref] = (
                            [_encode_ext_id(ref_obj.stream, ref_obj.source, ref_obj.version)]
                            if ref_obj is not None
                            else []
                        )
                step("timem", f"写入命名空间 {namespace}：{len(changes)} 个单元", namespace=namespace, units=len(changes))
                return out
            except Conflict as exc:
                if not rebuild and "stream policies differ" in str(exc):
                    continue
                raise
        return {}

    def delete_ids(self, namespace: str, ids: Sequence[str]) -> bool:
        if not ids:
            return True
        from timem import Conflict, Ref
        for rebuild in (False, True):
            now_utc = datetime.now(timezone.utc)
            try:
                with self._open_ns(namespace, create=False, rebuild=rebuild) as mem:
                    if mem is None:
                        return True
                    for raw_id in dict.fromkeys(ids):
                        parsed = _decode_ext_id(raw_id)
                        if parsed is None:
                            return False
                        stream, source, ver = parsed
                        ref_obj = Ref(namespace, stream, source, ver)
                        try:
                            cur = mem.get(ref_obj, as_of=_FAR_FUTURE)
                            obs_dt = max(now_utc, cur.observed_at + timedelta(microseconds=1))
                            mem.delete(ref_obj, observed_at=obs_dt)
                        except KeyError:
                            continue
                        except Conflict as exc:
                            if "stream policies differ" in str(exc):
                                raise
                            continue
                return True
            except Conflict as exc:
                if not rebuild and "stream policies differ" in str(exc):
                    continue
                raise
        return True

    def drop(self, namespace: str) -> None:
        """物理删除该权限命名空间的独立 SQLite 文件（含 WAL / SHM），彻底擦除历史版本。"""
        with self._ns_lock(namespace):
            base = self.data_dir / f"{_SAFE_NS_RE.sub('_', namespace).strip('._') or 'default'}.db"
            for suffix in ("", "-wal", "-shm", "-journal"):
                p = Path(str(base) + suffix)
                if p.exists():
                    p.unlink(missing_ok=True)

    def search(self, namespace: str, query: str, limit: int, *,
               time_range: tuple[datetime | None, datetime | None] = (None, None)) -> list[ExternalHit]:
        if not query.strip():
            return []
        o: TiMemOptions = self.options  # type: ignore[assignment]
        lo, hi = time_range
        want = min(1000, max(1, limit, o.top_k))
        gap = timedelta(seconds=o.gap_seconds)
        with self._open_ns(namespace, create=False) as mem:
            if mem is None:
                return []
            story = mem.recall(
                query,
                start=lo,
                end=hi,
                as_of=_FAR_FUTURE,
                limit=want,
                gap=gap,
                budget=o.budget,
            )
            candidates_raw: list[tuple[Any, datetime, str, list[str], bool]] = [
                (p.link.ref, p.at, p.text, list(p.locators), p.truncated)
                for p in story.passages
            ]
            if not candidates_raw:
                # 小样本命名空间（如新用户仅有数条同主题记录，词项 df==N 导致 BM25 IDF<=0）自动回退字面/线索直查兜底
                direct_segs = mem.search(query, start=lo, end=hi, as_of=_FAR_FUTURE, limit=want)
                if not direct_segs:
                    for term in [t for t in re.split(r"\s+", query.strip()) if t][:6]:
                        for seg in mem.search(term, start=lo, end=hi, as_of=_FAR_FUTURE, limit=want):
                            if seg not in direct_segs:
                                direct_segs.append(seg)
                candidates_raw = [
                    (seg.ref, seg.at, _segment_full_text(seg), [seg.locator] if seg.locator else [], False)
                    for seg in direct_segs
                ]
            if not candidates_raw:
                return []
            total = len(candidates_raw)
            hits: list[ExternalHit] = []
            for idx, (ref, p_at, p_text, p_locs, p_trunc) in enumerate(candidates_raw[:limit]):
                ext_id = _encode_ext_id(ref.stream, ref.source, ref.version)
                k_refs: tuple[str, ...] = ()
                seg_id = ""
                ev_end_iso: str | None = None
                ev_meta: dict[str, Any] = {}
                try:
                    ev = mem.get(ref, as_of=_FAR_FUTURE)
                    ev_end_iso = ev.end.isoformat()
                    if isinstance(ev.data, dict):
                        ev_meta = ev.data
                        kr = ev.data.get("kristal_ref")
                        if isinstance(kr, str) and kr:
                            k_refs = (kr,)
                        seg_id = str(ev.data.get("segment_id") or ev.data.get("kristal_segment") or "")
                except KeyError:
                    pass
                text = p_text.strip()
                is_ref = False
                if text.startswith("[reference] "):
                    is_ref = True
                    text = text[len("[reference] "):].strip()
                for prefix in ("user: ", "assistant: "):
                    if text.startswith(prefix):
                        text = text[len(prefix):].strip()
                        break
                # 保留 TiMem recall 排序信号（1.0 -> 0.5 递减），若外层配置了 Kristal Rerank 会由统一精排重打分
                rank_score = round(max(0.1, 1.0 - (0.5 * idx / max(1, total))), 4)
                extra: dict[str, Any] = {
                    "at": p_at.isoformat(),
                    "end": ev_end_iso or p_at.isoformat(),
                    "stream": ref.stream,
                    "locators": p_locs,
                    "truncated": p_trunc,
                }
                if is_ref:
                    extra["reference"] = True
                if seg_id:
                    extra["segment_id"] = seg_id
                for k in ("observation_id", "kind", "subtype", "origin", "owner_app_id", "role", "speaker"):
                    val = ev_meta.get(k)
                    if isinstance(val, str) and val:
                        extra[k] = val
                if idx == 0 and story.overview:
                    extra["overview"] = story.overview
                hits.append(ExternalHit(text=text, score=rank_score, id=ext_id, refs=k_refs, data=extra))
            return hits
