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
import shutil
import statistics
import time
from abc import ABC, abstractmethod
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from benchmarks.common import ANSWER_STAGE, f1, judge as default_judge, save
from kristal import Kristal
from kristal.api.objects import AppProfile
from kristal.domain.ports import Generator, PromptSpec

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
        "fusion": Preset("fusion", ("mem0", "hindsight", "graphiti"), dedup=True, max_hits=12,
                         min_score=0.05, per_type_limit=15),
        "fusion_segments": Preset("fusion_segments", ("mem0", "hindsight", "graphiti"),
                                  include_segments=True, dedup=True, max_hits=12, min_score=0.05, per_type_limit=15),
        "full": Preset("full", ("life_timeline", "social_graph", "mem0", "hindsight", "graphiti"),
                       include_segments=True, dedup=True, max_hits=12, min_score=0.05,
                       per_type_limit=12, include_user_profile=True),
        "full_zh": Preset("full_zh", ("life_timeline", "social_graph", "mem0", "hindsight", "graphiti"),
                          include_segments=True, dedup=True, max_hits=12, min_score=0.05,
                          per_type_limit=12, include_user_profile=True),
        "native_zh": Preset("native_zh", ("life_timeline", "social_graph"),
                            include_segments=True, per_type_limit=8, include_user_profile=True),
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
        "types": types_cfg,
    }
    if preset.max_hits is not None:
        recipe["max_hits"] = preset.max_hits
    return recipe


def render_context_package(pkg: Mapping[str, Any], user_profile: Mapping[str, Any] | None = None,
                           max_segments: int = 4, max_segment_chars: int = 1600) -> str:
    """将 Kristal 返回的 ContextPackage（含原生记忆、外部框架命中及可选 Segment 原文）格式化为作答上下文文本。"""
    blocks: list[str] = []
    if user_profile:
        p = user_profile.get("person") or user_profile
        prof_parts = []
        if p.get("name"):
            prof_parts.append(f"Name: {p['name']}")
        if p.get("description"):
            prof_parts.append(f"Bio: {p['description']}")
        if p.get("profile"):
            prof_parts.append(f"Profile: {json.dumps(p['profile'], ensure_ascii=False)[:1200]}")
        if prof_parts:
            blocks.append("## User Profile\n" + "\n".join(prof_parts))

    ext_hits: list[tuple[float, str, str, str | None]] = []
    native_lines: list[str] = []
    for sec in pkg.get("sections") or []:
        mtype = sec["memory_type"]
        for m in sec.get("memories") or []:
            hits = (m.get("data") or {}).get("hits")
            if isinstance(hits, list):
                for h in hits:
                    when = (h.get("data") or {}).get("created_at") or ""
                    ext_hits.append((float(h.get("score") or 0.0), mtype, str(h.get("text") or ""), str(when)[:19]))
            elif m.get("content"):
                tr = m.get("time_range") or ["", ""]
                native_lines.append(f"[{mtype} | {str(tr[0])[:10]}] {m['content']}")

    if native_lines:
        blocks.append("## Narrative & Social Memories\n" + "\n\n".join(native_lines))
    if ext_hits:
        ext_hits.sort(key=lambda x: -x[0])
        lines = [f"- ({mtype}, score={sc:.3f}{', at=' + w if w else ''}) {txt}"
                 for sc, mtype, txt, w in ext_hits]
        blocks.append("## Retrieved Facts & Episodes\n" + "\n".join(lines))

    segs = list(pkg.get("segments") or [])[:max_segments]
    if segs:
        seg_lines = []
        for s in segs:
            tr = s.get("time_range") or ["", ""]
            title = s.get("title") or s.get("subtype") or "segment"
            body = str(s.get("text") or "")[:max_segment_chars]
            seg_lines.append(f"### Evidence [{str(tr[0])[:16]}] {title}\n{body}")
        blocks.append("## Source Transcript Segments\n" + "\n\n".join(seg_lines))

    return "\n\n".join(blocks) if blocks else "(no relevant memories retrieved)"


DEFAULT_CONTEXT_ANSWER_SYSTEM = """You answer questions strictly based on the retrieved memory context below.
- Pay careful attention to timestamps and validity windows: if a later fact updates or supersedes an earlier one, use the latest valid state unless the question asks about past history.
- Resolve relative dates ("yesterday", "last week") against the message/event timestamp, not today.
- If the question asks for information that is genuinely absent from the context, state clearly that the information is not mentioned in the conversation.
- Be concise and direct (at most 1-2 sentences).

Return JSON: {"answer": "..."}"""


class BenchmarkHarness(ABC):
    """单个公开评测集的模板基类。"""

    suite_name: str

    @abstractmethod
    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        """加载评测实例（只保留可公开写入的历史素材与考题，严禁将答案底稿混入 payload）。"""

    @abstractmethod
    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        """将一个评测实例写入 Kristal（SQLite 存储），返回摄取元数据（如会话数、消息数）。"""

    def answer_question(self, gen: Generator, item: QuestionItem, context_text: str) -> str:
        spec = PromptSpec(
            "bench.context_answer", ANSWER_STAGE, DEFAULT_CONTEXT_ANSWER_SYSTEM,
            lambda p: f"Context:\n{p['context']}\n\nQuestion: {p['question']}",
            lambda out, _: {"answer": str(out["answer"])} if isinstance(out.get("answer"), (str, int, float))
            else (_ for _ in ()).throw(ValueError("answer 必须是字符串")),
            lambda p: {"answer": p["context"].splitlines()[0][:120] if p["context"] else "unknown"},
            0.0, 1024,
        )
        return gen.run(spec, {"question": item.question, "context": context_text})["answer"]

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        return default_judge(gen, item.question, item.gold, prediction)

    # ---------------- 统一运行编排 ----------------

    def open_kristal(self, workdir: Path, preset: Preset, config_path: str | None, *, mock: bool) -> Kristal:
        db_dir = workdir / "sqlite_data"
        db_dir.mkdir(parents=True, exist_ok=True)
        extra_kw: dict[str, Any] = {
            "storage": "sqlite",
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
            memory_types=memory_types_config(preset, mock=mock),
            **extra_kw,
        )
        k.services.config.put_profile(
            k._caller("_bench_init"),
            AppProfile.model_validate({"context_recipes": {preset.name: recipe_config(preset)}}),
        )
        return k

    def run(self, *, preset_name: str = "fusion_segments", config_path: str | None = "local/kristal_eval.toml",
            out_dir: Path | None = None, max_cases: int | None = None, max_sessions: int | None = None,
            max_questions: int | None = None, workers: int = 2, skip_ingest: bool = False,
            cleanup_remote: bool = False, keep_sqlite: bool = False, mock: bool = False) -> dict[str, Any]:
        preset = PRESETS[preset_name]
        if mock and any(t in ("hindsight", "graphiti") for t in preset.memory_types):
            # 离线 mock 自检默认使用进程内可独立闭环的切面，不依赖远端守护进程
            preset = Preset(
                preset.name,
                tuple(t for t in preset.memory_types if t not in ("hindsight", "graphiti")) or ("mem0",),
                include_segments=preset.include_segments, dedup=preset.dedup, max_hits=preset.max_hits,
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

        cases = self.load_cases(max_cases=max_cases, max_sessions=max_sessions, max_questions=max_questions)
        k = self.open_kristal(run_dir, preset, config_path, mock=mock)
        gen = k.runtime.pipeline.generator
        all_rows: list[dict[str, Any]] = []
        ingest_stats: list[dict[str, Any]] = []
        write_lock_rows: list[str] = []

        try:
            for case in cases:
                if not skip_ingest:
                    t_ing = time.time()
                    meta = self.ingest_case(k, case, max_sessions=max_sessions)
                    flushed = k.flush(1800, full=preset.include_user_profile)
                    assert flushed, f"用例 {case.case_id} 后台生产超时"
                    ingest_sec = round(time.time() - t_ing, 2)
                    ingest_stats.append({"case_id": case.case_id, "seconds": ingest_sec, **meta})
                    print(f"[{self.suite_name}:{preset.name}] ingested {case.case_id} in {ingest_sec}s ({meta})",
                          flush=True)

                user_prof = k.person(case.user_id, "me") if preset.include_user_profile else None
                pending = [q for q in case.questions if q.qid not in done_qids]
                for q in case.questions:
                    if q.qid in done_qids:
                        all_rows.append(done_qids[q.qid])

                def eval_one(q: QuestionItem) -> dict[str, Any]:
                    t0 = time.perf_counter()
                    pkg = k.context(case.user_id, q.query_override or q.question, recipe=preset.name)
                    search_ms = round((time.perf_counter() - t0) * 1000, 1)
                    ctx_text = render_context_package(pkg, user_prof)
                    pred = self.answer_question(gen, q, ctx_text)
                    ok = self.score_answer(gen, q, pred)
                    return {
                        "case_id": case.case_id,
                        "qid": q.qid,
                        "category": q.category,
                        "question": q.question,
                        "gold": q.gold,
                        "prediction": pred,
                        "correct": bool(ok),
                        "f1": round(f1(pred, q.gold), 4),
                        "search_ms": search_ms,
                        "context_chars": len(ctx_text),
                        "approx_context_tokens": max(1, len(ctx_text) // 4),
                        "segments_returned": len(pkg.get("segments") or []),
                        "fusion": pkg.get("fusion"),
                        "context_text": ctx_text,
                        "context_package": pkg,
                    }

                if pending:
                    with ThreadPoolExecutor(max(1, workers)) as pool:
                        for row in pool.map(eval_one, pending):
                            all_rows.append(row)
                            with pred_file.open("a", encoding="utf-8") as fp:
                                fp.write(json.dumps(row, ensure_ascii=False) + "\n")
                            write_lock_rows.append(row["qid"])

                if cleanup_remote and not skip_ingest:
                    k.delete_user(case.user_id)

            summary = summarize_eval_rows(all_rows)
            report = {
                "suite": self.suite_name,
                "preset": preset_name,
                "predictions_file": str(pred_file),
                "sqlite_retained": keep_sqlite,
                "mock": mock,
                "ingest": ingest_stats,
                "summary": summary,
            }
            save(run_dir / "report.json", report)
            return {"report": report, "rows": all_rows, "run_dir": str(run_dir)}
        finally:
            k.close()
            if not keep_sqlite:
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
    ap.add_argument("--max-cases", type=int, default=None)
    ap.add_argument("--max-sessions", type=int, default=None)
    ap.add_argument("--max-questions", type=int, default=None)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--skip-ingest", action="store_true")
    ap.add_argument("--cleanup-remote", action="store_true")
    ap.add_argument("--keep-sqlite", action="store_true", help="保留评测完后的临时 SQLite 数据库目录")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()
    res = harness.run(
        preset_name=args.preset,
        config_path=args.config,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        max_cases=args.max_cases,
        max_sessions=args.max_sessions,
        max_questions=args.max_questions,
        workers=args.workers,
        skip_ingest=args.skip_ingest,
        cleanup_remote=args.cleanup_remote,
        keep_sqlite=args.keep_sqlite,
        mock=args.mock,
    )
    print(json.dumps(res["report"], ensure_ascii=False, indent=2))
