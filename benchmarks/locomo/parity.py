"""接入验证（docs/archive/2026-11-26-mem0-parity-eval.md）：LoCoMo 子集上，Kristal + mem0 对比原生 mem0。

两边用同一个 mem0 版本和参数、同一个抽取模型和向量模型（都走 Kristal 的模型配置）、同一个作答模型和评委模型；
不同的只有 Kristal 的接入路径（写入经清洗、切段、理解后由适配器按段写入命名空间；检索经上下文包）。

    python -m benchmarks.locomo.parity --conversations 0,1 --config local/kristal.toml
    python -m benchmarks.locomo.parity --conversations 0 --max-questions 10 --mock      # 不调模型，检查脚本本身
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from kristal.infrastructure.memory_frameworks.mem0 import _KristalEmbedder, _KristalLlm  # 先于 mem0 导入：关掉上报

from benchmarks.common import answer, f1, judge, save, summarize

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "locomo10.json"
URL = "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json"
CATEGORIES = {1: "multi_hop", 2: "temporal", 3: "open_domain", 4: "single_hop"}   # 类别 5（对抗）没有标准答案，不评
TOP_K, THRESHOLD = 30, 0.1


# ---------------- 数据 ----------------

def load() -> list[dict[str, Any]]:
    if not DATA.exists():
        DATA.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(URL, DATA)
    return json.loads(DATA.read_text(encoding="utf-8"))


def sessions(conv: dict[str, Any]) -> list[tuple[str, datetime, list[dict[str, Any]]]]:
    """(会话名, 会话时间, 轮次)，按会话序号排好。LoCoMo 的时间没有时区，按 UTC。"""
    out = []
    for k, turns in conv.items():
        if k.startswith("session_") and not k.endswith("date_time") and isinstance(turns, list):
            when = datetime.strptime(conv[f"{k}_date_time"], "%I:%M %p on %d %B, %Y").replace(tzinfo=timezone.utc)
            out.append((k, when, turns))
    return sorted(out, key=lambda x: int(x[0].split("_")[1]))


def text_of(turn: dict[str, Any]) -> str:
    t = turn.get("text", "")
    return f"{t} [分享了一张图片：{turn['blip_caption']}]" if turn.get("blip_caption") else t


# ---------------- Kristal + mem0 ----------------

class KristalSide:
    name = "kristal_mem0"

    def __init__(self, workdir: Path, config: str | None, mock: bool):
        from kristal import Kristal
        opts = {"infer": True, "top_k": TOP_K, "search_threshold": THRESHOLD}
        types = {"mem0": {"enabled": True, "options": opts}, "life_timeline": {"enabled": False}}
        kw = {"llm_provider": "mock"} if mock else {}
        self.k = Kristal(None if mock else config, data_dir=workdir / "kristal", memory_types=types, **kw)

    @property
    def generator(self):
        return self.k.runtime.pipeline.generator

    @property
    def embedder(self):
        return self.k.services.ctx.retrieval.embedder

    def ingest(self, idx: int, conv: dict[str, Any]) -> None:
        from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest
        user, a, b = f"locomo-{idx}", conv["speaker_a"], conv["speaker_b"]
        caller = self.k._caller(user)
        self.k.services.persons.patch(caller, "me", PersonPatchRequest(name=a))
        pid = self.k.services.persons.create(caller, PersonCreateRequest(name=b))["person"]["person_id"]
        for key, when, turns in sessions(conv):
            msgs = [{"id": t.get("dia_id") or f"{key}-{i}", "role": "user" if t["speaker"] == a else "participant",
                     "content": text_of(t), "at": (when + timedelta(seconds=10 * i)).isoformat(),
                     **({} if t["speaker"] == a else {"name": b, "person_id": pid})} for i, t in enumerate(turns)]
            self.k.add(msgs, user_id=user, subtype="transcript.ambient", external_id=f"{idx}-{key}", thread_id=f"{idx}-{key}")
        assert self.k.flush(3600), "Kristal 后台在一小时内没做完"

    def search(self, idx: int, question: str) -> list[dict[str, Any]]:
        pkg = self.k.context(f"locomo-{idx}", question)
        mems = [m for s in pkg["sections"] if s["memory_type"] == "mem0" for m in s["memories"]]
        hits = [{"text": h["text"], "time": (h.get("data") or {}).get("created_at"), "score": h["score"],
                 "segments": h.get("segments")} for m in mems for h in m["data"]["hits"]]
        return sorted(hits, key=lambda h: -h["score"])[:TOP_K]

    def checks(self, idx: int, question: str) -> dict[str, bool]:
        """溯源：每条命中都对到段；权限：别的 app（没有授权）读不到 mem0 的内容。"""
        hits = self.search(idx, question)
        other = self.k.app("bench-other").context(f"locomo-{idx}", question)
        leaked = [m for s in other["sections"] if s["memory_type"] == "mem0" for m in s["memories"]]
        return {"traceable": all(h["segments"] for h in hits), "isolated": not leaked}

    def close(self) -> None:
        self.k.close()


# ---------------- 原生 mem0 ----------------

class NativeSide:
    name = "native_mem0"

    def __init__(self, workdir: Path, generator, embedder):
        from mem0 import Memory
        base = workdir / "native"
        base.mkdir(parents=True, exist_ok=True)
        bridge = {"provider": "openai", "config": {"api_key": "kristal-bridge", "model": "kristal-bridge"}}
        self.m = Memory.from_config({
            "vector_store": {"provider": "qdrant", "config": {"path": str(base / "qdrant"), "on_disk": True,
                                                              "collection_name": "native",
                                                              "embedding_model_dims": embedder.dim}},
            "llm": bridge, "embedder": {"provider": "openai", "config": {"api_key": "kristal-bridge",
                                                                         "embedding_dims": embedder.dim}},
            "history_db_path": str(base / "history.db")})
        self.m.llm, self.m.embedding_model = _KristalLlm(generator), _KristalEmbedder(embedder)

    def ingest(self, idx: int, conv: dict[str, Any]) -> None:
        a = conv["speaker_a"]
        for key, when, turns in sessions(conv):   # 和 mem0 官方评测一样：A 是 user，B 是 assistant，内容前写说话人
            msgs = [{"role": "user" if t["speaker"] == a else "assistant",
                     "content": f"[{(when + timedelta(seconds=10 * i)):%Y-%m-%d %H:%M}] {t['speaker']}: {text_of(t)}"}
                    for i, t in enumerate(turns)]
            self.m.add(msgs, user_id=f"native-{idx}", metadata={"created_at": when.isoformat()}, infer=True)

    def search(self, idx: int, question: str) -> list[dict[str, Any]]:
        res = self.m.search(question, filters={"user_id": f"native-{idx}"}, top_k=TOP_K, threshold=THRESHOLD)
        return [{"text": r["memory"], "time": r.get("created_at") or (r.get("metadata") or {}).get("created_at"),
                 "score": r.get("score")} for r in res.get("results", [])]

    def close(self) -> None:
        self.m.vector_store.client.close()


# ---------------- 跑分 ----------------

def run_side(side, data, convs, questions_cap, gen) -> list[dict[str, Any]]:
    rows = []
    for idx in convs:
        conv = data[idx]
        t0 = time.time()
        side.ingest(idx, conv["conversation"])
        print(f"[{side.name}] 对话 {idx} 写入用时 {time.time() - t0:.0f}s", flush=True)
        qa = [q for q in conv["qa"] if q.get("category") in CATEGORIES][:questions_cap]

        def one(q):
            t = time.perf_counter()
            mems = side.search(idx, q["question"])
            ms = (time.perf_counter() - t) * 1000
            pred = answer(gen, q["question"], mems)
            gold = str(q["answer"])
            return {"conversation": idx, "category": q["category"], "question": q["question"], "gold": gold,
                    "answer": pred, "correct": judge(gen, q["question"], gold, pred), "f1": f1(pred, gold),
                    "search_ms": ms, "memories": mems}

        with ThreadPoolExecutor(8) as pool:
            rows += list(pool.map(one, qa))
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conversations", default="0,1")
    ap.add_argument("--max-questions", type=int, default=10_000)
    ap.add_argument("--config", default="local/kristal.toml")
    ap.add_argument("--mock", action="store_true", help="不调模型：检查脚本本身")
    args = ap.parse_args()
    convs = [int(x) for x in args.conversations.split(",")]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "results" / f"locomo-parity-{stamp}"
    work = out / "work"
    data = load()
    kristal = KristalSide(work, args.config, args.mock)
    gen = kristal.generator
    report: dict[str, Any] = {"conversations": convs, "top_k": TOP_K, "threshold": THRESHOLD, "mock": args.mock}
    try:
        rows_k = run_side(kristal, data, convs, args.max_questions, gen)
        report["checks"] = [kristal.checks(i, data[i]["qa"][0]["question"]) for i in convs]
        native = NativeSide(work, gen, kristal.embedder)
        try:
            rows_n = run_side(native, data, convs, args.max_questions, gen)
        finally:
            native.close()
    finally:
        kristal.close()
    report["kristal_mem0"] = summarize(rows_k, CATEGORIES)
    report["native_mem0"] = summarize(rows_n, CATEGORIES)
    report["gap"] = round(report["kristal_mem0"]["overall"]["accuracy"] - report["native_mem0"]["overall"]["accuracy"], 2)
    save(out / "kristal_mem0.json", rows_k)
    save(out / "native_mem0.json", rows_n)
    save(out / "report.json", report)
    shutil.rmtree(work, ignore_errors=True)
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
