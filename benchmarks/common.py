"""评测共用：作答、评分（经 Kristal 的模型配置调模型）、F1、结果汇总。"""

from __future__ import annotations

import json
import re
import statistics
import string
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Sequence

from kristal.domain.ports import Generator, PromptSpec

ANSWER_STAGE, JUDGE_STAGE = "bench.answer", "bench.judge"

ANSWER_SYSTEM = """You answer questions about a long-running conversation between two people, using only the memories
retrieved from that conversation. Each memory may carry the time it was recorded. Resolve relative times ("last week",
"yesterday") against the memory's time, not today. If the memories do not contain the answer, give your best short
guess from them. Answer in at most a short sentence.

Return JSON: {"answer": "..."}"""

# mem0 论文的评分提示词（mem0ai/mem0 evaluation/metrics/llm_judge.py，Apache-2.0），各家评测引用最多
JUDGE_PROMPT = """
Your task is to label an answer to a question as 'CORRECT' or 'WRONG'. You will be given the following data:
 (1) a question (posed by one user to another user),
 (2) a 'gold' (ground truth) answer,
 (3) a generated answer
which you will score as CORRECT/WRONG.

The point of the question is to ask about something one user should know about the other user based on their prior conversations.
The gold answer will usually be a concise and short answer that includes the referenced topic, for example:
Question: Do you remember what I got the last time I went to Hawaii?
Gold answer: A shell necklace
The generated answer might be much longer, but you should be generous with your grading - as long as it touches on the same topic as the gold answer, it should be counted as CORRECT.

For time related questions, the gold answer will be a specific date, month, year, etc. The generated answer might be much longer or use relative time references (like "last Tuesday" or "next month"), but you should be generous with your grading - as long as it refers to the same date or time period as the gold answer, it should be counted as CORRECT. Even if the format differs (e.g., "May 7th" vs "7 May"), consider it CORRECT if it's the same date.

Now it's time for the real question:
Question: {question}
Gold answer: {gold_answer}
Generated answer: {generated_answer}

First, provide a short (one sentence) explanation of your reasoning, then finish with CORRECT or WRONG.
Do NOT include both CORRECT and WRONG in your response, or it will break the evaluation script.

Just return the label CORRECT or WRONG in a json format with the key as "label".
"""


def _answer_spec() -> PromptSpec:
    def render(p):
        mems = "\n".join(f"- [{m.get('time') or 'unknown time'}] {m['text']}" for m in p["memories"]) or "(none)"
        return f"Memories:\n{mems}\n\nQuestion: {p['question']}"

    def parse(out, p):
        if not isinstance(out.get("answer"), (str, int, float)):
            raise ValueError("answer 必须是字符串")
        return {"answer": str(out["answer"])}

    return PromptSpec("bench.answer", ANSWER_STAGE, ANSWER_SYSTEM, render, parse,
                      lambda p: {"answer": p["memories"][0]["text"] if p["memories"] else "unknown"}, 0.0, 1024)


def _judge_spec() -> PromptSpec:
    def parse(out, p):
        label = str(out.get("label", "")).strip().upper()
        if label not in ("CORRECT", "WRONG"):
            raise ValueError("label 只能是 CORRECT / WRONG")
        return {"label": label}

    return PromptSpec("bench.judge", JUDGE_STAGE, "You are a strict JSON-only grader.",
                      lambda p: JUDGE_PROMPT.format(**p), parse,
                      lambda p: {"label": "CORRECT" if f1(p["generated_answer"], p["gold_answer"]) > 0.3 else "WRONG"},
                      0.0, 2048)


def answer(gen: Generator, question: str, memories: Sequence[dict[str, Any]]) -> str:
    return gen.run(_answer_spec(), {"question": question, "memories": list(memories)})["answer"]


def judge(gen: Generator, question: str, gold: str, generated: str) -> bool:
    out = gen.run(_judge_spec(), {"question": question, "gold_answer": gold, "generated_answer": generated})
    return out["label"] == "CORRECT"


def _tokens(s: str) -> list[str]:
    s = str(s).lower()
    s = "".join(ch for ch in s if ch not in string.punctuation)
    s = re.sub(r"\b(a|an|the|and)\b", " ", s)
    return s.split()


def f1(pred: str, gold: str) -> float:
    p, g = _tokens(pred), _tokens(gold)
    common = sum((Counter(p) & Counter(g)).values())
    if not p or not g or common == 0:
        return 0.0
    precision, recall = common / len(p), common / len(g)
    return 2 * precision * recall / (precision + recall)


def summarize(rows: Sequence[dict[str, Any]], names: dict[int, str]) -> dict[str, Any]:
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[names.get(r["category"], str(r["category"]))].append(r)
    def stat(rs):
        lat = sorted(r["search_ms"] for r in rs)
        return {"n": len(rs), "accuracy": round(100 * sum(r["correct"] for r in rs) / len(rs), 2),
                "f1": round(100 * statistics.mean(r["f1"] for r in rs), 2),
                "search_ms_p50": round(lat[len(lat) // 2], 1), "search_ms_p95": round(lat[int(len(lat) * 0.95)], 1)}
    return {"overall": stat(rows), **{k: stat(v) for k, v in sorted(by.items())}}


def save(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


class ModelChat:
    """按 Kristal 模型配置（[models.<名字>]）直接调 OpenAI 兼容的 /chat/completions，返回纯文本。
    评测的作答和评分要照搬官方提示词、要模型的原始输出，所以不走 Kristal 的 JSON 生成器。"""

    def __init__(self, config: str | Path, name: str, temperature: float = 0.0, max_tokens: int = 8192):
        import os
        import tomllib

        from dotenv import dotenv_values
        m = tomllib.loads(Path(config).read_text(encoding="utf-8"))["models"][name]
        key = os.environ.get(m.get("api_key_env", "")) or dotenv_values(".env").get(m.get("api_key_env", "")) or ""
        auth = {"Authorization": f"Bearer {key}"} if m.get("auth_header", "bearer") == "bearer" else {"api-key": key}
        self.url = m["base_url"].rstrip("/") + "/chat/completions"
        self.headers = {**auth, **(m.get("extra_headers") or {}), "Content-Type": "application/json"}
        self.body = {"model": m["model"], "temperature": temperature, "max_tokens": max_tokens, **(m.get("extra_body") or {})}
        self.name, self.timeout = name, float(m.get("timeout_seconds", 600))

    def __call__(self, messages: list[dict]) -> str:
        import time

        import httpx
        for attempt in range(4):
            try:
                r = httpx.post(self.url, headers=self.headers, json={**self.body, "messages": messages}, timeout=self.timeout)
                if r.status_code < 500 and r.status_code != 429:
                    r.raise_for_status()
                    return r.json()["choices"][0]["message"]["content"] or ""
            except (httpx.TransportError, httpx.TimeoutException):
                pass
            time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{self.name} 调用失败")
