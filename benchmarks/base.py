"""统一评测底座：面向开源复现的多切面预设配方、SQLite 持久化会话、断点续跑、限流并发与融合探针统计。

所有数据集适配器继承 `BenchmarkHarness`（模板方法模式）：
- 底座负责：Kristal 实例生命周期（固定 SQLite 落盘）、AppProfile 组合规则注册、跨切面上下文渲染、
  融合去重探针（`fusion`）收集、逐题 JSONL 断点续跑、并发控制与指标汇总；
- 子类只负责：数据集下载/解析、防底稿泄露的写入映射（`ingest_case`）、以及对齐官方协议的作答/评分（可覆盖）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from benchmarks.common import ANSWER_STAGE, f1, judge as default_judge, save
from kristal import Kristal
from kristal.api.objects import AppProfile
from kristal.domain.ports import Generator, PromptSpec
from kristal.infrastructure.llm.openai_compat import Rejected
from kristal.infrastructure.llm.router import ModelRouter, StageEntry

BENCH_ROOT = Path(__file__).resolve().parent
DATA_DIR = BENCH_ROOT / "data"
RESULTS_DIR = BENCH_ROOT / "results"


@dataclass(frozen=True)
class QuestionItem:
    qid: str
    category: str
    question: str
    gold: str
    query_override: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    user_id: str
    payload: Any
    questions: Sequence[QuestionItem]


@dataclass(frozen=True)
class Preset:
    """一套可复现的记忆切面组合策略。"""

    name: str
    memory_types: tuple[str, ...]
    include_segments: bool = False
    feed_segments_to_answerer: bool = False
    conflict_segments: bool = False
    dedup: bool = False
    max_hits: int | None = None
    min_score: float = 0.0
    per_type_limit: int = 15
    include_user_profile: bool = False


def build_presets() -> dict[str, Preset]:
    return {
        "mem0": Preset("mem0", ("mem0",), per_type_limit=15),
        "hindsight": Preset("hindsight", ("hindsight",), per_type_limit=15),
        "graphiti": Preset("graphiti", ("graphiti",), per_type_limit=15),
        "fast_fusion": Preset("fast_fusion", ("mem0", "hindsight"), dedup=True, conflict_segments=True,
                              max_hits=15, min_score=0.05, per_type_limit=15),
        "fast_fusion_segments": Preset("fast_fusion_segments", ("mem0", "hindsight"),
                                       include_segments=True, feed_segments_to_answerer=True, conflict_segments=True,
                                       dedup=True, max_hits=15, min_score=0.05, per_type_limit=15),
        "zh_fast_fusion_segments": Preset("zh_fast_fusion_segments", ("mem0", "hindsight"),
                                          include_segments=True, feed_segments_to_answerer=True, conflict_segments=True,
                                          dedup=True, max_hits=15, min_score=0.05,
                                          per_type_limit=15, include_user_profile=True),
        "fusion": Preset("fusion", ("mem0", "hindsight", "graphiti"), dedup=True, conflict_segments=True,
                         max_hits=15, min_score=0.05, per_type_limit=15),
        "fusion_segments": Preset("fusion_segments", ("mem0", "hindsight", "graphiti"),
                                  include_segments=True, feed_segments_to_answerer=True,
                                  dedup=True, max_hits=15, min_score=0.05, per_type_limit=15),
        "full": Preset("full", ("life_timeline", "social_graph", "mem0", "hindsight", "graphiti"),
                       include_segments=True, feed_segments_to_answerer=False, conflict_segments=True,
                       dedup=True, max_hits=15, min_score=0.05,
                       per_type_limit=15, include_user_profile=True),
        "full_segments": Preset("full_segments", ("life_timeline", "social_graph", "mem0", "hindsight", "graphiti"),
                                include_segments=True, feed_segments_to_answerer=True, conflict_segments=True,
                                dedup=True, max_hits=15, min_score=0.05,
                                per_type_limit=15, include_user_profile=True),
        "full_zh": Preset("full_zh", ("life_timeline", "social_graph", "mem0", "hindsight", "graphiti"),
                          include_segments=True, feed_segments_to_answerer=False, conflict_segments=True,
                          dedup=True, max_hits=15, min_score=0.05,
                          per_type_limit=15, include_user_profile=True),
        "zh_hybrid_segments": Preset("zh_hybrid_segments", ("life_timeline", "social_graph", "mem0", "hindsight"),
                                     include_segments=True, feed_segments_to_answerer=True, conflict_segments=True,
                                     dedup=True, max_hits=15, min_score=0.05,
                                     per_type_limit=15, include_user_profile=True),
        "native_zh": Preset("native_zh", ("life_timeline", "social_graph"),
                            include_segments=True, feed_segments_to_answerer=False,
                            per_type_limit=8, include_user_profile=True),
    }


PRESETS = build_presets()


def memory_types_config(preset: Preset, *, mock: bool = False) -> dict[str, dict[str, Any]]:
    """根据预设生成 Kristal 的 [memory_types] 配置；外部服务连接信息从公开环境变量读取并带本地默认值。"""
    active = set(preset.memory_types)
    sources = ["conversation/*", "media/recording.*"]
    cfg: dict[str, dict[str, Any]] = {
        "life_timeline": {"enabled": "life_timeline" in active, "sources": sources},
        "social_graph": {"enabled": "social_graph" in active, "sources": sources},
    }
    if "mem0" in active:
        cfg["mem0"] = {
            "enabled": True,
            "sources": sources,
            "options": {"infer": not mock, "top_k": 20, "search_threshold": 0.0 if mock else 0.05},
        }
    if "hindsight" in active:
        cfg["hindsight"] = {
            "enabled": True,
            "sources": sources,
            "options": {
                "base_url": os.environ.get("HINDSIGHT_BASE_URL", "http://127.0.0.1:8888"),
                "api_key_env": os.environ.get("HINDSIGHT_API_KEY_ENV", ""),
                "budget": os.environ.get("HINDSIGHT_BUDGET", "mid"),
            },
        }
    if "graphiti" in active:
        cfg["graphiti"] = {
            "enabled": True,
            "sources": sources,
            "options": {
                "provider": "falkordb",
                "host": os.environ.get("FALKORDB_HOST", "127.0.0.1"),
                "port": int(os.environ.get("FALKORDB_PORT", "6379")),
                "top_k": 20,
                "max_coroutines": 2,
            },
        }
    return cfg


def recipe_config(preset: Preset) -> dict[str, Any]:
    types_cfg: dict[str, Any] = {}
    for t in preset.memory_types:
        if t in ("mem0", "hindsight", "graphiti"):
            types_cfg[t] = {"limit": preset.per_type_limit, "params": {"min_score": preset.min_score}}
        elif t == "life_timeline":
            types_cfg[t] = {"limit": 6, "params": {"levels": ["day", "event"]}}
        else:
            types_cfg[t] = {"limit": 8}
    recipe: dict[str, Any] = {
        "memory_types": list(preset.memory_types),
        "include_segments": preset.include_segments,
        "dedup": preset.dedup,
        "conflict_segments": preset.conflict_segments,
        "types": types_cfg,
    }
    if preset.max_hits is not None:
        recipe["max_hits"] = preset.max_hits
    return recipe


def _excerpt_segment_text(text: str, query: str, max_chars: int) -> str:
    """长对话段按查询关键词定位高相关窗口截取，避免长会话后半段的助手表格/细节被头部寒暄截断。"""
    if len(text) <= max_chars or not query:
        return text[:max_chars]
    terms = [w.lower() for w in re.findall(r"[A-Za-z0-9\u4e00-\u9fff]{3,}", query)
             if w.lower() not in {"what", "when", "where", "which", "who", "how", "many", "much", "did", "was",
                                  "were", "have", "has", "had", "can", "you", "the", "for", "with", "from",
                                  "that", "this", "about", "previous", "chat", "conversation", "remind", "last"}]
    if not terms:
        return text[:max_chars]
    lines = text.splitlines(keepends=True)
    best_pos, best_hits = 0, -1
    offset = 0
    for ln in lines:
        ln_low = ln.lower()
        hits = sum(1 for t in terms if t in ln_low)
        if hits > best_hits:
            best_hits, best_pos = hits, offset
        offset += len(ln)
    if best_hits <= 0:
        return text[:max_chars]
    half = max_chars // 2
    start = max(0, min(len(text) - max_chars, best_pos - half))
    prefix = "...\n" if start > 0 else ""
    suffix = "\n..." if start + max_chars < len(text) else ""
    return f"{prefix}{text[start:start + max_chars].strip()}{suffix}"


def _rank_package_segments(pkg: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """按引用该 Segment 的命中最高精排分降序排列（ContextPackage.segments 默认按时间升序，直接截前 K 条会漏掉近期高分会话）。"""
    seg_score: dict[str, tuple[float, int]] = {}
    for sec in pkg.get("sections") or []:
        for m in sec.get("memories") or []:
            m_sc = float(m.get("score") or 0.0)
            hits = (m.get("data") or {}).get("hits")
            if isinstance(hits, list):
                for h in hits:
                    hsc = float(h.get("score") or 0.0)
                    corr_n = len(h.get("corroborated_by") or ())
                    for sid in h.get("segments") or ():
                        prev = seg_score.get(sid, (-1.0, -1))
                        if (hsc, corr_n) > prev:
                            seg_score[sid] = (hsc, corr_n)
            else:
                for src in m.get("sources") or ():
                    sid = src.get("segment_id") if isinstance(src, Mapping) else None
                    if sid:
                        prev = seg_score.get(sid, (-1.0, -1))
                        if (m_sc, 0) > prev:
                            seg_score[sid] = (m_sc, 0)
    raw_segs = list(pkg.get("segments") or [])
    return sorted(raw_segs, key=lambda s: (-seg_score.get(str(s.get("segment_id") or ""), (0.0, 0))[0],
                                           -seg_score.get(str(s.get("segment_id") or ""), (0.0, 0))[1]))


def render_context_package(pkg: Mapping[str, Any], user_profile: Mapping[str, Any] | None = None,
                           *, include_segments: bool = False, query: str = "",
                           max_segments: int = 4, max_segment_chars: int = 2000) -> str:
    """将 Kristal 返回的 ContextPackage（含用户画像、原生叙事/图谱记忆、外部框架细粒度命中）格式化为结构化作答上下文。
    默认不向作答模型提供底层 segments 原文（include_segments=False），仅保留在 ContextPackage 中供溯源和问题定位。
    """
    blocks: list[str] = []
    if user_profile:
        p = user_profile.get("person") or user_profile
        prof_parts = []
        if p.get("name"):
            prof_parts.append(f"Primary User Name: {p['name']} (Note: '你' / '我' in Chinese narratives refers to {p['name']})")
        if p.get("description"):
            prof_parts.append(f"Bio: {p['description']}")
        if p.get("profile"):
            prof_parts.append(f"Synthesized User Profile: {json.dumps(p['profile'], ensure_ascii=False)[:1800]}")
        if prof_parts:
            blocks.append("## 1. User Profile\n" + "\n".join(prof_parts))

    timeline_lines: list[str] = []
    social_lines: list[str] = []
    ext_hits: list[tuple[float, str, str, str | None, list[str]]] = []
    for sec in pkg.get("sections") or []:
        mtype = sec["memory_type"]
        for m in sec.get("memories") or []:
            hits = (m.get("data") or {}).get("hits")
            if isinstance(hits, list):
                for h in hits:
                    when = (h.get("data") or {}).get("created_at") or ""
                    corr = list(h.get("corroborated_by") or [mtype])
                    ext_hits.append((float(h.get("score") or 0.0), mtype, str(h.get("text") or ""),
                                     str(when)[:19], corr))
            elif m.get("content"):
                tr = m.get("time_range") or ["", ""]
                d = m.get("data") or {}
                if mtype == "life_timeline":
                    lvl = d.get("level") or "chapter"
                    period = d.get("period") or str(tr[0])[:10]
                    title = d.get("title") or ""
                    timeline_lines.append(f"[{lvl} | {period}] {title}\n{m['content']}")
                elif mtype == "social_graph":
                    pname = d.get("name") or ""
                    rel = d.get("relation_to_user") or ""
                    social_lines.append(f"[Person: {pname} ({rel})]\n{m['content']}")
                else:
                    timeline_lines.append(f"[{mtype} | {str(tr[0])[:10]}] {m['content']}")

    if timeline_lines:
        blocks.append("## 2. Life Timeline Narratives & Events (Chronological Macro Context)\n"
                      + "\n\n".join(timeline_lines))
    if social_lines:
        blocks.append("## 3. Social Graph & Interpersonal Memories (People & Relationships)\n"
                      + "\n\n".join(social_lines))
    if ext_hits:
        ext_hits.sort(key=lambda x: (-x[0], -len(x[4])))
        lines = []
        for sc, mtype, txt, w, corr in ext_hits:
            corr_tag = f", corroborated_by={'+'.join(corr)}" if len(corr) > 1 else ""
            lines.append(f"- [{w or 'unknown time'}] ({mtype}, relevance={sc:.3f}{corr_tag}) {txt}")
        blocks.append("## 4. Atomic Facts & Bi-Temporal Episodes (Ranked by Relevance)\n" + "\n".join(lines))

    # 仅在发生同段跨切面冲突时按需挂载有争议的 Segment 原话做仲裁（平时无冲突时不提供原文）
    conflict_segs = list(pkg.get("conflict_segments") or [])[:2]
    if conflict_segs and not include_segments:
        c_lines = []
        for s in conflict_segs:
            tr = s.get("time_range") or ["", ""]
            title = s.get("title") or s.get("subtype") or "segment"
            body = _excerpt_segment_text(str(s.get("text") or ""), query, max_segment_chars)
            c_lines.append(f"### Disputed Segment [{str(tr[0])[:16]}] {title}\n{body}")
        blocks.append("## 5. Disputed-Fact Source Verification (Ground-Truth Tiebreaker)\n" + "\n\n".join(c_lines))

    if include_segments:
        segs = _rank_package_segments(pkg)[:max_segments]
        if segs:
            seg_lines = []
            for s in segs:
                tr = s.get("time_range") or ["", ""]
                title = s.get("title") or s.get("subtype") or "segment"
                body = _excerpt_segment_text(str(s.get("text") or ""), query, max_segment_chars)
                seg_lines.append(f"### Evidence [{str(tr[0])[:16]}] {title}\n{body}")
            blocks.append("## 5. Source Transcript Segments\n" + "\n\n".join(seg_lines))

    return "\n\n".join(blocks) if blocks else "(no relevant memories retrieved)"


# 参考 EverMemOS 高分评测提示词，结合 Kristal 多切面共识、双轨时间锚点与同段冲突仲裁机制
DEFAULT_CONTEXT_ANSWER_SYSTEM = """You are an intelligent memory assistant answering questions from multi-faceted structured memories.

# MEMORY STRUCTURE PROVIDED TO YOU
The retrieved context contains complementary memory facets (some may be in Chinese or English — synthesize across languages seamlessly):
1. **User Profile**: Holistic traits, life situation, and preferences of the primary user.
2. **Life Timeline Narratives & Events**: Day/month/year chapters and event cards capturing chronology, motives, plans, and turning points.
3. **Social Graph & Interpersonal Memories**: Profiles, relationships, family structure, traits, and shared experiences of people around the user.
4. **Atomic Facts & Bi-Temporal Episodes**: Timestamped specific facts and graph edges (`[valid since ...]`, `[valid ... to ..., superseded]`, and `corroborated_by=...` when confirmed by multiple memory engines).
5. **Disputed-Fact Source Verification** (present ONLY when two facets extracted conflicting numbers/dates from the same conversation): Ground-truth transcript excerpt to break the tie.

# CRITICAL INSTRUCTIONS & CHAIN-OF-THOUGHT PROCESS
Follow these 5 steps carefully in your `reasoning` field before writing `answer`:
1. **Relevant Evidence Extraction**: Gather all relevant clues across every facet (English and Chinese alike), noting exact timestamps, weekdays, and speakers.
2. **Specific Detail Identification**: Preserve exact person names, numbers/quantities, frequencies ("every Tuesday", not "weekly"), locations, and proper nouns. Never confuse who said or did something between two speakers.
3. **Cross-Memory Linking, Past-vs-Recent Check & Logical Inference**:
   - Distinguish **newly occurring events** in a given year/month from **past reminiscences or old photos** shared during a chat (e.g., check Social Graph / Narratives: if someone has been married 5 years and shares a wedding photo on July 15, 2023, that wedding did NOT happen in 2023).
   - If a question asks about an event/setback in Month X and a Month X conversation explicitly discusses a recent setback from late Month X-1, state that explicitly discussed setback clearly (noting its timing) alongside any Month X event.
   - For open-ended questions ("What would X likely do/pursue?"), weigh immediate recent emotional impact (e.g., "soon" right after a scary accident) as well as long-term traits, and state well-supported conclusions clearly.
4. **Time Reference Verification & Dual-Format Output**:
   - Check the calendar weekday of the conversation timestamp when resolving relative expressions ("yesterday", "last Friday", "last Tuesday", "two weekends ago", "last week"). Note: in casual chat on Saturday July 15, "last Friday" means the preceding Friday (July 14, i.e., the Friday before July 15, 2023); on Thursday July 20, "last Tuesday" means July 18 (the Tuesday before July 20, 2023).
   - **Dual-format rule for `When` questions**: Include **BOTH** the calculated calendar date/period AND the relative anchor to the conversation date when derived from a relative phrase — e.g., `"July 14, 2023 (the Friday before 15 July 2023)"` or `"July 1–2, 2023 (two weekends before 17 July 2023)"`.
5. **Conflict Resolution & Abstention Check**:
   - **Different-date state updates**: Prioritize the most recent valid state over `[..., superseded]` earlier states.
   - **Same-date cross-facet conflicts (Split-Brain)**: Trust (a) `Disputed-Fact Source Verification` if present, (b) facts corroborated by multiple facets (`corroborated_by` >= 2) and consistent with calendar math / Life Timeline narratives over an uncorroborated single-facet claim.
   - **Language rule**: ALWAYS write `answer` in the **exact same language as the Question** (English question -> English `answer`; Chinese question -> Chinese `answer`), even if retrieved narratives are in Chinese.
   - Only abstain when the requested information is genuinely absent across all facets.

# OUTPUT FORMAT
Return strict JSON only:
{
  "reasoning": "Step 1: ... Step 2: ... Step 3: ... Step 4: ... Step 5: ...",
  "answer": "Concise, direct final answer in the same language as the Question, preserving exact names, numbers, and dual-format dates"
}"""


class SlidingRateLimiter:
    """线程安全的 60 秒滑动窗口 RPM / TPM 限速器，防止并发请求触发模型网关 429 限流。"""

    def __init__(self, max_rpm: int = 0, max_tpm: int = 0) -> None:
        self.max_rpm = max(0, int(max_rpm))
        self.max_tpm = max(0, int(max_tpm))
        self._lock = threading.Lock()
        self._window: deque[list[float]] = deque()

    @property
    def enabled(self) -> bool:
        return self.max_rpm > 0 or self.max_tpm > 0

    def acquire(self, est_tokens: int) -> list[float] | None:
        if not self.enabled:
            return None
        toks = max(1, int(est_tokens))
        while True:
            with self._lock:
                now = time.monotonic()
                cutoff = now - 60.0
                while self._window and self._window[0][0] <= cutoff:
                    self._window.popleft()
                used_rpm = len(self._window)
                used_tpm = sum(x[1] for x in self._window)
                rpm_blocked = self.max_rpm > 0 and used_rpm >= self.max_rpm
                tpm_blocked = self.max_tpm > 0 and used_rpm > 0 and (used_tpm + toks > self.max_tpm)
                if not rpm_blocked and not tpm_blocked:
                    slot = [now, float(toks)]
                    self._window.append(slot)
                    return slot
                wait_s = max(0.05, self._window[0][0] + 60.05 - now)
            time.sleep(min(wait_s, 2.0))

    def reconcile(self, slot: list[float] | None, actual_tokens: int) -> None:
        if slot is None or actual_tokens <= 0:
            return
        with self._lock:
            slot[1] = float(actual_tokens)


class CallMeter:
    """精确统计生产（ingest）与消费评测（eval）两个阶段的模型、向量、精排及远端服务调用次数和累计耗时。"""

    def __init__(self, rate_limiter: SlidingRateLimiter | None = None) -> None:
        self.phase = "ingest"
        self._lock = threading.Lock()
        self._limiter = rate_limiter
        self.stats: dict[str, dict[str, dict[str, float]]] = {"ingest": {}, "eval": {}}

    def record(self, bucket: str, ms: float) -> None:
        with self._lock:
            ph = self.stats.setdefault(self.phase, {})
            entry = ph.setdefault(bucket, {"calls": 0, "total_ms": 0.0})
            entry["calls"] += 1
            entry["total_ms"] = round(entry["total_ms"] + ms, 1)

    def attach(self, k: Kristal) -> None:
        gen = k.runtime.pipeline.generator
        orig_run = gen.run
        fb_router: ModelRouter | None = None
        if isinstance(gen, ModelRouter):
            fb_name = next((n for n in ("fallback", "writer_fast", "writer")
                            if n in gen.models and gen.models[n].provider == "openai"), None)
            if fb_name is not None:
                fb_router = ModelRouter(
                    {fb_name: gen.models[fb_name]},
                    {"default": StageEntry("default", fb_name, max_tokens=8192)},
                    os.environ.get,
                )

        def metered_run(spec: PromptSpec, payload: dict[str, Any], *, trace: str = "-") -> dict[str, Any]:
            model_name = "mock"
            if hasattr(gen, "stage"):
                st = gen.stage(spec.stage)
                if st is not None and hasattr(gen, "models") and st.model in gen.models:
                    model_name = gen.models[st.model].model
            in_tok_est = 600
            if self._limiter is not None and self._limiter.enabled and hasattr(gen, "request_body"):
                try:
                    req_body = gen.request_body(spec, payload)
                    chars = sum(len(str(m.get("content") or "")) for m in (req_body.get("messages") or ()))
                    in_tok_est = max(100, chars // 3)
                except Exception:
                    in_tok_est = 1000
            slot = self._limiter.acquire(in_tok_est + 350) if self._limiter is not None else None
            t0 = time.perf_counter()
            try:
                out = orig_run(spec, payload, trace=trace)
                if slot is not None and self._limiter is not None:
                    out_tok_est = max(50, len(json.dumps(out, ensure_ascii=False)) // 3)
                    self._limiter.reconcile(slot, in_tok_est + out_tok_est)
                return out
            except Rejected:
                # 公开评测语料偶发触发主快模型云厂商内容风控 400 时，优先切备用模型真实提取，兜底跳过防死锁
                if fb_router is not None:
                    try:
                        fb_t0 = time.perf_counter()
                        fb_out = fb_router.run(spec, payload, trace=trace)
                        self.record(f"llm_fallback:{spec.stage}", (time.perf_counter() - fb_t0) * 1000)
                        return fb_out
                    except Rejected:
                        pass
                self.record(f"llm_rejected_skip:{spec.stage}", 0.0)
                if spec.stage == "mem0.extract":
                    return {"facts": [], "memory": []}
                return spec.mock(payload)
            finally:
                self.record(f"llm:{spec.stage}({model_name})", (time.perf_counter() - t0) * 1000)

        gen.run = metered_run  # type: ignore[method-assign]

        ret = k.services.ctx.retrieval
        if ret is not None and self._limiter is not None and self._limiter.enabled:
            ret.embed_timeout = max(ret.embed_timeout, 90.0)
            ret.rerank_timeout = max(ret.rerank_timeout, 90.0)
        if ret is not None and ret.embedder is not None:
            emb = ret.embedder
            orig_embed = emb.embed

            def metered_embed(texts: list[str], **kw: Any) -> list[list[float]]:
                mname = getattr(emb, "model", type(emb).__name__)
                if self._limiter is not None and self._limiter.enabled:
                    self._limiter.acquire(max(50, sum(len(str(t)) for t in texts) // 3))
                t0 = time.perf_counter()
                try:
                    return orig_embed(texts, **kw)
                finally:
                    self.record(f"embed:{mname}", (time.perf_counter() - t0) * 1000)

            emb.embed = metered_embed  # type: ignore[method-assign]

        if ret is not None and ret.reranker is not None:
            rk = ret.reranker
            orig_score = rk.score

            def metered_score(query: str, docs: list[str]) -> list[float]:
                mname = getattr(rk, "model", type(rk).__name__)
                if self._limiter is not None and self._limiter.enabled:
                    self._limiter.acquire(max(100, (len(query) + sum(len(str(d)) for d in docs)) // 3))
                t0 = time.perf_counter()
                try:
                    return orig_score(query, docs)
                finally:
                    self.record(f"rerank:{mname}", (time.perf_counter() - t0) * 1000)

            rk.score = metered_score  # type: ignore[method-assign]

        for m in k.runtime.pipeline.models:
            if m.memory_type == "hindsight":
                orig_apply = m.apply
                orig_search = m.search

                def hs_apply(*a: Any, _orig=orig_apply, **kw: Any):
                    t0 = time.perf_counter()
                    try:
                        return _orig(*a, **kw)
                    finally:
                        self.record("http:hindsight.retain", (time.perf_counter() - t0) * 1000)

                def hs_search(*a: Any, _orig=orig_search, **kw: Any):
                    t0 = time.perf_counter()
                    try:
                        return _orig(*a, **kw)
                    finally:
                        self.record("http:hindsight.recall", (time.perf_counter() - t0) * 1000)

                m.apply = hs_apply  # type: ignore[method-assign]
                m.search = hs_search  # type: ignore[method-assign]

    def summary(self) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {}
            for ph, buckets in self.stats.items():
                total_llm = sum(int(v["calls"]) for k, v in buckets.items() if k.startswith("llm:"))
                out[ph] = {
                    "total_kristal_llm_calls": total_llm,
                    "breakdown": {k: {"calls": int(v["calls"]), "total_s": round(v["total_ms"] / 1000, 2)}
                                  for k, v in sorted(buckets.items())},
                }
            return out


class BenchmarkHarness(ABC):
    """单个公开评测集的模板基类。"""

    suite_name: str
    per_case_subdirs: bool = True
    # Source-segment excerpt budget for the answer prompt; suites with long single-thread sources (meetings) raise it.
    segment_render_count: int = 4
    segment_render_chars: int = 2000

    @abstractmethod
    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        """加载评测实例（只保留可公开写入的历史素材与考题，严禁将答案底稿混入 payload）。"""

    @abstractmethod
    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        """将一个评测实例写入 Kristal（SQLite 存储），返回摄取元数据（如会话数、消息数）。"""

    def answer_with_reasoning(self, gen: Generator, item: QuestionItem, context_text: str) -> tuple[str, str]:
        def parse(out: dict[str, Any], _: dict[str, Any]) -> dict[str, str]:
            if not isinstance(out.get("answer"), (str, int, float)):
                raise ValueError("answer 必须是字符串")
            ans = str(out["answer"]).strip()
            if not ans:
                raise ValueError("answer 不能为空")
            return {"reasoning": str(out.get("reasoning") or ""), "answer": ans}

        spec = PromptSpec(
            "bench.context_answer", ANSWER_STAGE, DEFAULT_CONTEXT_ANSWER_SYSTEM,
            lambda p: (
                f"# RETRIEVED MULTI-FACET MEMORIES\n{p['context']}\n\n"
                f"# QUESTION\n{p['question']}\n\n"
                "Follow the 5-step Chain-of-Thought process in `reasoning`, then provide the concise, specific "
                "final answer in `answer` as JSON."
            ),
            parse,
            lambda p: {"reasoning": "mock", "answer": p["context"].splitlines()[0][:120] if p["context"] else "unknown"},
            0.0, 2500,
        )
        res = gen.run(spec, {"question": item.question, "context": context_text})
        return res["answer"], res.get("reasoning", "")

    def answer_question(self, gen: Generator, item: QuestionItem, context_text: str) -> str:
        return self.answer_with_reasoning(gen, item, context_text)[0]

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        return default_judge(gen, item.question, item.gold, prediction)

    def score_answer_with_reasoning(self, gen: Generator, item: QuestionItem, prediction: str) -> tuple[bool, str]:
        return self.score_answer(gen, item, prediction), ""

    def memory_types_for_preset(self, preset: Preset, *, mock: bool = False) -> dict[str, dict[str, Any]]:
        return memory_types_config(preset, mock=mock)

    def extra_report_fields(self, rows: Sequence[Mapping[str, Any]], run_dir: Path) -> dict[str, Any]:
        return {}

    # ---------------- 统一运行编排 ----------------

    def open_kristal(self, workdir: Path, preset: Preset, config_path: str | None, *, mock: bool) -> Kristal:
        db_dir = workdir / "sqlite_data"
        db_dir.mkdir(parents=True, exist_ok=True)
        extra_kw: dict[str, Any] = {
            "storage": "sqlite",
            "pipeline": "auto",
            "pipeline_silence_seconds": 0.5,
            "pipeline_debounce_seconds": 0.5,
            "pipeline_assign_delay_seconds": 0.5,
            "pipeline_event_debounce_seconds": 0.5,
            "pipeline_story_debounce_seconds": 0.5,
            "pipeline_social_delay_seconds": 0.5,
            "pipeline_profile_delay_seconds": 0.5,
            "pipeline_interpret_delay_seconds": 0.5,
        }
        if mock:
            extra_kw["llm_provider"] = "mock"
        k = Kristal(
            None if mock else config_path,
            data_dir=db_dir,
            memory_types=self.memory_types_for_preset(preset, mock=mock),
            **extra_kw,
        )
        k.services.config.put_profile(
            k._caller("_bench_init"),
            AppProfile.model_validate({"context_recipes": {preset.name: recipe_config(preset)}}),
        )
        return k

    def export_wrong_cases(self, case: EvalCase | None, rows: Sequence[Mapping[str, Any]], case_dir: Path) -> None:
        """生成逐道错题独立 .jsonl 文件（wrong_cases/），便于逐题排查召回、推理与判分问题。"""
        wdir = case_dir / "wrong_cases"
        shutil.rmtree(wdir, ignore_errors=True)
        wdir.mkdir(parents=True, exist_ok=True)
        wrong = [r for r in rows if not r.get("correct")]
        width = max(2, len(str(len(wrong))))
        for idx, w in enumerate(wrong, 1):
            pkg = w.get("context_package") or {}
            overview: dict[str, Any] = {
                "record_type": "1_overview",
                "index": idx,
                "case_id": w["case_id"],
                "qid": w["qid"],
                "category": w["category"],
                "question": w["question"],
                "gold_answer": w["gold"],
                "kristal_prediction": w["prediction"],
                "f1": w["f1"],
                "dataset_evidence": w.get("evidence"),
            }
            for opt_key in ("question_type", "question_date", "abstention", "judge_reasoning"):
                if w.get(opt_key) not in (None, ""):
                    overview[opt_key] = w[opt_key]
            lines_out = [
                overview,
                {"record_type": "2_answer_cot_reasoning", "answer_reasoning": w.get("answer_reasoning", "")},
                *[
                    {
                        "record_type": f"3_recalled_{sec['memory_type']}",
                        "memory_type": sec["memory_type"],
                        "memories": sec.get("memories", []),
                    }
                    for sec in (pkg.get("sections") or [])
                ],
                {"record_type": "4_fusion_probe", "fusion": pkg.get("fusion")},
                {"record_type": "5_conflict_segments_used", "conflict_segments": pkg.get("conflict_segments", [])},
                {"record_type": "6_exact_prompt_context_text", "context_text": w.get("context_text", "")},
            ]
            fname = f"{idx:0{width}d}_{w['qid']}_{w['category']}.jsonl"
            (wdir / fname).write_text(
                "\n".join(json.dumps(x, ensure_ascii=False) for x in lines_out) + "\n", encoding="utf-8"
            )

    def _run_parallel_cases(
        self,
        *,
        cases: Sequence[EvalCase],
        done_qids: dict[str, dict[str, Any]],
        run_dir: Path,
        pred_file: Path,
        preset_name: str,
        config_path: str | None,
        max_sessions: int | None,
        max_questions: int | None,
        workers: int,
        eff_rpm: int,
        eff_tpm: int,
        skip_ingest: bool,
        cleanup_remote: bool,
        keep_sqlite: bool,
        mock: bool,
        case_workers: int,
        case_timeout: int,
        case_retries: int,
    ) -> dict[str, Any]:
        """多槽位隔离子进程并发调度：每个 case 拥有独立 SQLite 工作目录，落盘即清理，支持断点续跑与按官方顺序归并。"""
        total_questions = sum(len(c.questions) for c in cases)
        pending_cases = [c for c in cases if any(q.qid not in done_qids for q in c.questions)]
        work_root = run_dir / "_work"
        work_root.mkdir(parents=True, exist_ok=True)
        file_lock = threading.Lock()
        rows_by_qid: dict[str, dict[str, Any]] = dict(done_qids)
        ingest_stats: list[dict[str, Any]] = []
        t_wall0 = time.time()

        mod_name = type(self).__module__
        if mod_name == "__main__":
            main_spec = getattr(sys.modules.get("__main__"), "__spec__", None)
            mod_name = getattr(main_spec, "name", None) or f"benchmarks.{self.suite_name}.runner"

        def run_one_case(case: EvalCase) -> None:
            last_err = ""
            wdir = work_root / case.case_id
            for attempt in range(1, max(1, case_retries + 1) + 1):
                shutil.rmtree(wdir, ignore_errors=True)
                wdir.mkdir(parents=True, exist_ok=True)
                cmd = [
                    sys.executable, "-m", mod_name,
                    "--preset", preset_name,
                    "--out-dir", str(wdir),
                    "--case-id", case.case_id,
                    "--workers", str(max(1, workers)),
                    "--case-workers", "1",
                ]
                if config_path:
                    cmd.extend(["--config", config_path])
                if max_sessions is not None:
                    cmd.extend(["--max-sessions", str(max_sessions)])
                if max_questions is not None:
                    cmd.extend(["--max-questions", str(max_questions)])
                if eff_rpm > 0:
                    cmd.extend(["--max-rpm", str(eff_rpm)])
                if eff_tpm > 0:
                    cmd.extend(["--max-tpm", str(eff_tpm)])
                if skip_ingest:
                    cmd.append("--skip-ingest")
                if cleanup_remote:
                    cmd.append("--cleanup-remote")
                if keep_sqlite:
                    cmd.append("--keep-sqlite")
                if mock:
                    cmd.append("--mock")
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(60, case_timeout))
                    sub_pred = wdir / "predictions.jsonl"
                    if proc.returncode == 0 and sub_pred.exists():
                        new_rows = [
                            json.loads(ln) for ln in sub_pred.read_text(encoding="utf-8").splitlines() if ln.strip()
                        ]
                        sub_rep_file = wdir / "report.json"
                        sub_ingest = (
                            json.loads(sub_rep_file.read_text(encoding="utf-8")).get("ingest", [])
                            if sub_rep_file.exists() else []
                        )
                        with file_lock:
                            with pred_file.open("a", encoding="utf-8") as fp:
                                for r in new_rows:
                                    rows_by_qid[r["qid"]] = r
                                    fp.write(json.dumps(r, ensure_ascii=False) + "\n")
                            ingest_stats.extend(sub_ingest)
                            done_n = sum(1 for c_it in cases for q_it in c_it.questions if q_it.qid in rows_by_qid)
                            cur_rows = [
                                rows_by_qid[q_it.qid]
                                for c_it in cases for q_it in c_it.questions if q_it.qid in rows_by_qid
                            ]
                            cur_acc = round(100.0 * sum(1 for r in cur_rows if r["correct"]) / max(1, len(cur_rows)), 2)
                            print(f"[{self.suite_name}] progress {done_n}/{total_questions} | "
                                  f"running_acc={cur_acc}% (case={case.case_id})", flush=True)
                        if not keep_sqlite:
                            shutil.rmtree(wdir, ignore_errors=True)
                        return
                    tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-600:]
                    last_err = f"rc={proc.returncode}: {tail}"
                except subprocess.TimeoutExpired:
                    last_err = f"timeout after {case_timeout}s"
                time.sleep(min(10, 2 * attempt))
            raise RuntimeError(f"Case {case.case_id} failed after {case_retries + 1} attempts: {last_err}")

        if pending_cases:
            with ThreadPoolExecutor(max_workers=case_workers) as pool:
                futures = [pool.submit(run_one_case, c) for c in pending_cases]
                for fut in futures:
                    fut.result()

        ordered_rows = [rows_by_qid[q.qid] for c in cases for q in c.questions if q.qid in rows_by_qid]
        tmp_pred = run_dir / "predictions.jsonl.tmp"
        tmp_pred.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in ordered_rows) + ("\n" if ordered_rows else ""),
            encoding="utf-8",
        )
        tmp_pred.replace(pred_file)
        if not keep_sqlite:
            shutil.rmtree(work_root, ignore_errors=True)

        if self.per_case_subdirs:
            for c in cases:
                c_rows = [r for r in ordered_rows if r["case_id"] == c.case_id]
                c_dir = run_dir / c.case_id
                c_dir.mkdir(parents=True, exist_ok=True)
                (c_dir / "predictions.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in c_rows) + ("\n" if c_rows else ""),
                    encoding="utf-8",
                )
                save(c_dir / "report.json", {
                    "suite": self.suite_name, "case_id": c.case_id, "preset": preset_name,
                    "summary": summarize_eval_rows(c_rows),
                })
                self.export_wrong_cases(c, c_rows, c_dir)
        else:
            self.export_wrong_cases(None, ordered_rows, run_dir)

        summary = summarize_eval_rows(ordered_rows)
        extra_fields = self.extra_report_fields(ordered_rows, run_dir)
        report = {
            "suite": self.suite_name,
            "preset": preset_name,
            "segments_fed_to_answerer": PRESETS[preset_name].feed_segments_to_answerer,
            "predictions_file": str(pred_file),
            "sqlite_retained": keep_sqlite,
            "mock": mock,
            "case_workers": case_workers,
            **extra_fields,
            "ingest": ingest_stats,
            "eval_wall_seconds": round(time.time() - t_wall0, 2),
            "summary": summary,
        }
        save(run_dir / "report.json", report)
        return {"report": report, "rows": ordered_rows, "run_dir": str(run_dir)}

    def run(self, *, preset_name: str = "full", config_path: str | None = "local/kristal_eval.toml",
            out_dir: Path | None = None, case_id: str | None = None, case_offset: int = 0,
            max_cases: int | None = None, max_sessions: int | None = None,
            max_questions: int | None = None, workers: int = 2, case_workers: int = 1,
            case_timeout: int = 7200, case_retries: int = 2, max_rpm: int = 0, max_tpm: int = 0,
            skip_ingest: bool = False, cleanup_remote: bool = False, keep_sqlite: bool = False,
            mock: bool = False) -> dict[str, Any]:
        preset = PRESETS[preset_name]
        if mock and any(t in ("hindsight", "graphiti") for t in preset.memory_types):
            # 离线 mock 自检默认使用进程内可独立闭环的切面，不依赖远端守护进程
            preset = Preset(
                preset.name,
                tuple(t for t in preset.memory_types if t not in ("hindsight", "graphiti")) or ("mem0",),
                include_segments=preset.include_segments,
                feed_segments_to_answerer=preset.feed_segments_to_answerer,
                dedup=preset.dedup, max_hits=preset.max_hits,
                min_score=0.0, per_type_limit=preset.per_type_limit, include_user_profile=preset.include_user_profile,
            )
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = out_dir or (RESULTS_DIR / self.suite_name / f"{preset_name}-{stamp}")
        run_dir.mkdir(parents=True, exist_ok=True)
        pred_file = run_dir / "predictions.jsonl"

        done_qids: dict[str, dict[str, Any]] = {}
        if pred_file.exists():
            for line in pred_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    done_qids[row["qid"]] = row

        cases = self.load_cases(max_cases=None if (case_id or case_offset > 0) else max_cases,
                                max_sessions=max_sessions, max_questions=max_questions)
        if case_id:
            wanted_ids = {cid.strip() for cid in case_id.split(",") if cid.strip()}
            cases = [c for c in cases if c.case_id in wanted_ids]
            if not cases:
                raise ValueError(f"未找到指定 case_id={case_id}")
        elif case_offset > 0:
            end_idx = (case_offset + max_cases) if max_cases is not None else None
            cases = cases[case_offset:end_idx]

        total_questions = sum(len(c.questions) for c in cases)
        eff_rpm = max_rpm or int(os.environ.get("KRISTAL_BENCH_MAX_RPM") or "0")
        eff_tpm = max_tpm or int(os.environ.get("KRISTAL_BENCH_MAX_TPM") or "0")
        if case_workers > 1 and len(cases) > 1:
            return self._run_parallel_cases(
                cases=cases, done_qids=done_qids, run_dir=run_dir, pred_file=pred_file,
                preset_name=preset_name, config_path=config_path, max_sessions=max_sessions,
                max_questions=max_questions, workers=workers, eff_rpm=eff_rpm, eff_tpm=eff_tpm,
                skip_ingest=skip_ingest, cleanup_remote=cleanup_remote, keep_sqlite=keep_sqlite,
                mock=mock, case_workers=case_workers, case_timeout=case_timeout, case_retries=case_retries,
            )
        k = self.open_kristal(run_dir, preset, config_path, mock=mock)
        meter = CallMeter(SlidingRateLimiter(eff_rpm, eff_tpm) if (eff_rpm > 0 or eff_tpm > 0) else None)
        meter.attach(k)
        gen = k.runtime.pipeline.generator
        all_rows: list[dict[str, Any]] = []
        ingest_stats: list[dict[str, Any]] = []
        total_eval_wall_s = 0.0
        file_lock = threading.Lock()
        completed_ok = False

        try:
            for case in cases:
                pending = [q for q in case.questions if q.qid not in done_qids]
                for q in case.questions:
                    if q.qid in done_qids:
                        all_rows.append(done_qids[q.qid])

                if not pending:
                    # 断点续跑：该 case 的全部考题已在 predictions.jsonl 中落盘，直接跳过重复摄取
                    if self.per_case_subdirs:
                        case_rows = [r for r in all_rows if r["case_id"] == case.case_id]
                        case_dir = (
                            run_dir if len(cases) == 1 and run_dir.name == case.case_id else (run_dir / case.case_id)
                        )
                        case_dir.mkdir(parents=True, exist_ok=True)
                        self.export_wrong_cases(case, case_rows, case_dir)
                    continue

                if not skip_ingest:
                    meter.phase = "ingest"
                    t_ing = time.time()
                    meta = self.ingest_case(k, case, max_sessions=max_sessions)
                    flushed = k.flush(14400, full=preset.include_user_profile)
                    assert flushed, f"用例 {case.case_id} 后台生产超时"
                    ingest_sec = round(time.time() - t_ing, 2)
                    ingest_stats.append({"case_id": case.case_id, "seconds": ingest_sec, **meta})
                    print(f"[{self.suite_name}:{preset.name}] ingested {case.case_id} in {ingest_sec}s ({meta})",
                          flush=True)

                meter.phase = "eval"
                user_prof = k.person(case.user_id, "me") if preset.include_user_profile else None

                def eval_one(q: QuestionItem) -> dict[str, Any]:
                    q_query = q.query_override or q.question
                    t0 = time.perf_counter()
                    pkg = k.context(case.user_id, q_query, recipe=preset.name)
                    search_ms = round((time.perf_counter() - t0) * 1000, 1)
                    ctx_text = render_context_package(
                        pkg, user_prof, include_segments=preset.feed_segments_to_answerer, query=q_query,
                        max_segments=self.segment_render_count, max_segment_chars=self.segment_render_chars,
                    )
                    t_ans = time.perf_counter()
                    if type(self).answer_question is BenchmarkHarness.answer_question:
                        pred, reasoning = self.answer_with_reasoning(gen, q, ctx_text)
                    else:
                        pred, reasoning = self.answer_question(gen, q, ctx_text), ""
                    answer_ms = round((time.perf_counter() - t_ans) * 1000, 1)
                    t_jdg = time.perf_counter()
                    ok, judge_reasoning = self.score_answer_with_reasoning(gen, q, pred)
                    judge_ms = round((time.perf_counter() - t_jdg) * 1000, 1)
                    row: dict[str, Any] = {
                        "case_id": case.case_id,
                        "qid": q.qid,
                        "category": q.category,
                        "question": q.question,
                        "gold": q.gold,
                        "evidence": q.extra.get("evidence"),
                        "prediction": pred,
                        "answer_reasoning": reasoning,
                        "judge_reasoning": judge_reasoning,
                        "correct": bool(ok),
                        "f1": round(f1(pred, q.gold), 4),
                        "search_ms": search_ms,
                        "answer_ms": answer_ms,
                        "judge_ms": judge_ms,
                        "context_chars": len(ctx_text),
                        "approx_context_tokens": max(1, len(ctx_text) // 4),
                        "segments_in_prompt": preset.feed_segments_to_answerer,
                        "segments_traced": len(pkg.get("segments") or []),
                        "fusion": pkg.get("fusion"),
                        "context_text": ctx_text,
                        "context_package": pkg,
                    }
                    for opt_key in (
                        "question_type", "question_date", "abstention",
                        "protagonist", "reference_memory", "memory_anchors",
                    ):
                        if opt_key in q.extra:
                            row[opt_key] = q.extra[opt_key]
                    with file_lock:
                        with pred_file.open("a", encoding="utf-8") as fp:
                            fp.write(json.dumps(row, ensure_ascii=False) + "\n")
                    return row

                if pending:
                    t_ev0 = time.time()
                    with ThreadPoolExecutor(max(1, workers)) as pool:
                        for row in pool.map(eval_one, pending):
                            all_rows.append(row)
                            done_n = len(all_rows)
                            if done_n % 10 == 0 or done_n == total_questions:
                                cur_acc = round(100.0 * sum(1 for r in all_rows if r["correct"]) / len(all_rows), 2)
                                print(f"[{self.suite_name}] progress {done_n}/{total_questions} | "
                                      f"running_acc={cur_acc}%", flush=True)
                    total_eval_wall_s += time.time() - t_ev0

                if self.per_case_subdirs:
                    case_rows = [r for r in all_rows if r["case_id"] == case.case_id]
                    case_dir = run_dir if len(cases) == 1 and run_dir.name == case.case_id else (run_dir / case.case_id)
                    case_dir.mkdir(parents=True, exist_ok=True)
                    if case_dir != run_dir:
                        (case_dir / "predictions.jsonl").write_text(
                            "\n".join(json.dumps(r, ensure_ascii=False) for r in case_rows) + "\n", encoding="utf-8"
                        )
                        save(case_dir / "report.json", {
                            "suite": self.suite_name, "case_id": case.case_id, "preset": preset_name,
                            "summary": summarize_eval_rows(case_rows),
                        })
                    self.export_wrong_cases(case, case_rows, case_dir)
                else:
                    self.export_wrong_cases(None, all_rows, run_dir)

                if cleanup_remote and not skip_ingest:
                    k.delete_user(case.user_id)

            if not self.per_case_subdirs:
                self.export_wrong_cases(None, all_rows, run_dir)

            summary = summarize_eval_rows(all_rows)
            extra_fields = self.extra_report_fields(all_rows, run_dir)
            report = {
                "suite": self.suite_name,
                "preset": preset_name,
                "segments_fed_to_answerer": preset.feed_segments_to_answerer,
                "predictions_file": str(pred_file),
                "sqlite_retained": keep_sqlite,
                "mock": mock,
                **extra_fields,
                "ingest": ingest_stats,
                "eval_wall_seconds": round(total_eval_wall_s, 2),
                "call_telemetry": meter.summary(),
                "summary": summary,
            }
            save(run_dir / "report.json", report)
            completed_ok = True
            return {"report": report, "rows": all_rows, "run_dir": str(run_dir)}
        finally:
            k.close()
            if completed_ok and not keep_sqlite:
                shutil.rmtree(run_dir / "sqlite_data", ignore_errors=True)


def summarize_eval_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"overall": {"n": 0, "accuracy": 0.0, "f1": 0.0}}

    def calc(sub: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        lats = sorted(float(r["search_ms"]) for r in sub)
        toks = [int(r.get("approx_context_tokens") or 0) for r in sub]
        fus = [r["fusion"] for r in sub if isinstance(r.get("fusion"), Mapping)]
        out: dict[str, Any] = {
            "n": len(sub),
            "accuracy": round(100.0 * sum(1 for r in sub if r["correct"]) / len(sub), 2),
            "f1": round(100.0 * statistics.mean(float(r["f1"]) for r in sub), 2),
            "search_ms_p50": round(lats[len(lats) // 2], 1),
            "search_ms_p95": round(lats[min(len(lats) - 1, int(len(lats) * 0.95))], 1),
            "avg_context_tokens": round(statistics.mean(toks), 1),
        }
        if fus:
            out["fusion_probe"] = {
                "avg_raw_hits": round(statistics.mean(x["raw_hits"] for x in fus), 2),
                "total_lexical_merged": sum(x["lexical_merged"] for x in fus),
                "total_semantic_merged": sum(x["semantic_merged"] for x in fus),
                "total_guardrail_kept": sum(x["guardrail_kept"] for x in fus),
                "avg_selected_hits": round(statistics.mean(x["selected_hits"] for x in fus), 2),
            }
        return out

    by_cat: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_cat[str(r["category"])].append(r)
    return {"overall": calc(rows), "by_category": {k: calc(v) for k, v in sorted(by_cat.items())}}


def standard_cli(harness: BenchmarkHarness, default_preset: str = "full") -> None:
    ap = argparse.ArgumentParser(description=f"Kristal benchmark runner for {harness.suite_name}")
    ap.add_argument("--preset", default=default_preset, choices=sorted(PRESETS))
    ap.add_argument("--config", default="local/kristal_eval.toml")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--case-id", default="", help="只运行指定的 case（支持逗号分隔，如 conv_1 或 e47becba,0a995998）")
    ap.add_argument("--case-offset", type=int, default=0, help="按原始顺序从第 N 个 case 开始分片运行（配合 --max-cases）")
    ap.add_argument("--max-cases", type=int, default=None)
    ap.add_argument("--max-sessions", type=int, default=None)
    ap.add_argument("--max-questions", type=int, default=None)
    ap.add_argument("--workers", type=int, default=2, help="单 case 内问题并发评测线程数")
    ap.add_argument("--case-workers", type=int, default=1, help="跨 case 隔离子进程并发槽位数（如全量 500 题设 3）")
    ap.add_argument("--case-timeout", type=int, default=2400, help="多槽位并发模式下单 case 超时秒数")
    ap.add_argument("--case-retries", type=int, default=2, help="多槽位并发模式下单 case 失败自动重试次数")
    ap.add_argument("--max-rpm", type=int, default=0, help="60 秒滑动窗口最大请求数上限（0 表示不额外限速）")
    ap.add_argument("--max-tpm", type=int, default=0, help="60 秒滑动窗口最大 Token 上限（0 表示不额外限速）")
    ap.add_argument("--skip-ingest", action="store_true")
    ap.add_argument("--cleanup-remote", action="store_true")
    ap.add_argument("--keep-sqlite", action="store_true", help="保留评测完后的临时 SQLite 数据库目录")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()
    res = harness.run(
        preset_name=args.preset,
        config_path=args.config,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        case_id=args.case_id or None,
        case_offset=args.case_offset,
        max_cases=args.max_cases,
        max_sessions=args.max_sessions,
        max_questions=args.max_questions,
        workers=args.workers,
        case_workers=args.case_workers,
        case_timeout=args.case_timeout,
        case_retries=args.case_retries,
        max_rpm=args.max_rpm,
        max_tpm=args.max_tpm,
        skip_ingest=args.skip_ingest,
        cleanup_remote=args.cleanup_remote,
        keep_sqlite=args.keep_sqlite,
        mock=args.mock,
    )
    print(json.dumps(res["report"], ensure_ascii=False, indent=2))
