"""BEAM 单段对话走查：写入了什么、两种记忆类型各存了什么、每一路检索到什么、各自怎么答、最后怎么答、官方口径打多少分。

    python -m benchmarks.beam.walkthrough --conversation 16 --config local/kristal.toml

只写入 chat（benchmarks/beam/README.md §4）；作答用官方提示词，评分用官方的评分提示词和计分（official.py）。
四路作答：只给 mem0 / 只给人生叙事 / 只给画像 / 最终（两种记忆 + 画像）。"""

from __future__ import annotations

import argparse
import ast
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from kristal.infrastructure.memory_frameworks.mem0 import VERSION as MEM0_VERSION  # 先于 mem0 导入：关掉上报

from benchmarks.beam import official
from benchmarks.common import ModelChat, save

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "beam"
PATHS = ("mem0", "life_timeline", "profile", "final")


def load(size: str, cid: str) -> dict[str, Any]:
    import pyarrow.parquet as pq
    rows = pq.read_table(DATA / f"{size}.parquet").to_pylist()
    return next(r for r in rows if str(r["conversation_id"]) == cid)


def sessions(conv: dict[str, Any]) -> list[tuple[datetime, list[dict[str, Any]]]]:
    out = []
    for s in conv["chat"]:
        anchor = next(m["time_anchor"] for m in s if m.get("time_anchor"))
        out.append((datetime.strptime(anchor, "%B-%d-%Y").replace(tzinfo=timezone.utc), s))
    return out


def render_memory(m: dict[str, Any]) -> str:
    lo, hi = (m.get("time_range") or [None, None])[:2]
    if m["memory_type"] == "mem0":
        return "\n".join(f"- [{(h.get('data') or {}).get('created_at') or lo}] {h['text']}" for h in m["data"]["hits"])
    level = (m.get("data") or {}).get("level", "")
    return f"- [{level} {str(lo)[:10]}..{str(hi)[:10]}] {m['content']}"


def render_profile(person: dict[str, Any]) -> str:
    prof = person.get("profile") or {}
    lines = [f"- {k}: {v['value']}" for k, v in prof.items() if isinstance(v, dict) and isinstance(v.get("value"), str)]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", default="100K")
    ap.add_argument("--conversation", default="16")
    ap.add_argument("--config", default="local/kristal.toml")
    ap.add_argument("--answer-model", default="gemini-4-argon")
    ap.add_argument("--judge-model", default="gemini-4-neon")
    ap.add_argument("--reuse", default="", help="沿用之前一次的结果目录：已经写入、生成过的数据直接读，不再写入")
    args = ap.parse_args()
    from kristal import Kristal

    conv = load(args.size, args.conversation)
    out = Path(args.reuse) if args.reuse else \
        ROOT / "results" / f"beam-walkthrough-{args.size}-{args.conversation}-{datetime.now():%Y%m%d-%H%M%S}"
    log = (out / "progress.log")
    out.mkdir(parents=True, exist_ok=True)

    def note(msg):
        with log.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%H:%M:%S} {msg}\n")

    life_sources = ["conversation/transcript.*", "media/recording.*", "conversation/agent.session"]
    types = {"mem0": {"enabled": True, "options": {"infer": True, "top_k": 30}},
             "life_timeline": {"sources": life_sources}}
    user = f"beam-{args.size}-{args.conversation}"
    report: dict[str, Any] = {"conversation": args.conversation, "size": args.size, "models": {
        "answer": args.answer_model, "judge": args.judge_model, "kristal_config": args.config, "mem0": MEM0_VERSION}}
    t0 = time.time()
    with Kristal(args.config, data_dir=out / "work", memory_types=types) as k:
        injected = []
        for i, (day, msgs) in enumerate(sessions(conv)):
            injected.append({"session": i + 1, "date": day.date().isoformat(), "messages": len(msgs),
                             "chars": sum(len(m["content"]) for m in msgs), "first_user": msgs[0]["content"][:300]})
            if args.reuse:
                continue
            items = [{"id": f"s{i + 1}-{j}", "role": m["role"], "content": m["content"],
                      "at": (day + timedelta(seconds=10 * j)).isoformat()} for j, m in enumerate(msgs)]
            k.add(items, user_id=user, subtype="agent.session", external_id=f"s{i + 1}", thread_id=f"s{i + 1}")
        report["injected"] = injected
        note(f"写入 {len(injected)} 次会话，等后台生成")
        assert k.flush(4 * 3600, full=True), "后台 4 小时内没做完"
        report["ingest_seconds"] = None if args.reuse else round(time.time() - t0)
        note(f"生成完成，用时 {report['ingest_seconds']}s")

        lt, cursor = [], None
        while True:
            page = k.memories(user, limit=100, cursor=cursor)
            lt += page["memories"]
            cursor = page.get("next_cursor")
            if not cursor:
                break
        m0 = k.runtime.pipeline.models.get("mem0").memory.vector_store.list(top_k=10_000)[0]
        me = k.person(user)["person"]
        report["stored"] = {
            "life_timeline": [{"level": (m.get("data") or {}).get("level"), "time_range": m.get("time_range"),
                               "content": m["content"]} for m in lt],
            "mem0": [{"text": p.payload.get("data"), "created_at": p.payload.get("created_at")} for p in m0],
            "profile": render_profile(me)}

        answer = ModelChat(args.config, args.answer_model)
        judge = ModelChat(args.config, args.judge_model)
        qs = ast.literal_eval(conv["probing_questions"])
        tasks = [(ability, n, q) for ability, lst in qs.items() for n, q in enumerate(lst)]

        def one(task):
            ability, n, q = task
            ctx = {"mem0": k.context(user, q["question"], memory_types=["mem0"]),
                   "life_timeline": k.context(user, q["question"], memory_types=["life_timeline"])}
            text = {t: "\n".join(render_memory(m) for s in pkg["sections"] for m in s["memories"]) for t, pkg in ctx.items()}
            text["profile"] = render_profile(me)
            text["final"] = "\n\n".join(f"## {name}\n{text[t]}" for t, name in (
                ("life_timeline", "Life timeline (narratives of the user's days, months, years)"),
                ("mem0", "Facts (mem0)"), ("profile", "User profile")) if text[t])
            res = {"ability": ability, "index": n, "question": q["question"], "rubric": q.get("rubric"),
                   "reference": q.get("answer") or q.get("ideal_response") or q.get("ideal_answer") or q.get("ideal_summary"),
                   "paths": {}}
            for p in PATHS:
                a = answer([{"role": "user", "content": official.answer_prompt(text[p] or "(empty)", q["question"])}])
                res["paths"][p] = {"context": text[p], "answer": a, **official.score(judge, ability, q.get("rubric") or [], a)}
            note(f"{ability}#{n} " + " ".join(f"{p}={res['paths'][p]['score']:.2f}" for p in PATHS))
            return res

        with ThreadPoolExecutor(6) as pool:
            rows = list(pool.map(one, tasks))
    report["questions"] = rows
    by: dict[str, dict[str, list[float]]] = {}
    for r in rows:
        for p in PATHS:
            by.setdefault(r["ability"], {}).setdefault(p, []).append(r["paths"][p]["score"])
    report["summary"] = {a: {p: round(100 * sum(v) / len(v), 1) for p, v in d.items()} for a, d in by.items()}
    report["summary"]["overall"] = {p: round(sum(report["summary"][a][p] for a in by) / len(by), 1) for p in PATHS}
    save(out / "report.json", report)
    note("完成：" + json.dumps(report["summary"]["overall"], ensure_ascii=False))
    print(out)


if __name__ == "__main__":
    main()
