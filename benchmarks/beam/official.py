"""BEAM 官方评测的提示词和计分（照搬 mohammadtavakoli78/BEAM，MIT License，Copyright (c) 2025 Mohammad Tavakoli）。

来源：src/prompts.py（unified_llm_judge_base_prompt、answer_generation_for_rag）、src/evaluation/compute_metrics.py
（parse_json_response、llm_equivalence、align_with_llm、event_ordering_score）、report_results.py（汇总）。
协议说明见 benchmarks/beam/README.md §2–§3。提示词一字不改。"""

from __future__ import annotations

import json
import re
from typing import Callable

ANSWER_PROMPT = '\nYou are an assistant that MUST answer questions using ONLY the information provided in the context below. \n\nSTRICT INSTRUCTIONS:\n1. Answer ONLY based on the provided context\n2. Do NOT use your internal knowledge\n\nCONTEXT:\n<context>\n\nQUESTION:\n<question>\n\nANSWER REQUIREMENTS:\n- Be direct and concise\n- Only output the answer to the question without any explanation \n\nRESPONSE:\n'

JUDGE_PROMPT = '\nYou are an expert evaluator tasked with judging whether the LLM\'s response demonstrates compliance with the specified RUBRIC CRITERION.\n\n## EVALUATION INPUTS\n- RUBRIC CRITERION (what to check): <rubric_item>\n- RESPONSE TO EVALUATE: <llm_response>\n\n## EVALUATION RUBRIC:\nThe rubric defines a specific requirement, constraint, or expected behavior that the LLM response should demonstrate. \n\n**IMPORTANT**: Pay careful attention to whether the rubric specifies:\n- **Positive requirements** (things the response SHOULD include/do)\n- **Negative constraints** (things the response SHOULD NOT include/do, often indicated by "no", "not", "avoid", "absent")\n\n## RESPONSIVENESS REQUIREMENT\nA compliant response must be **on-topic** and attempt to answer it.\n- If the response does not address the QUESTION, score **0.0** and stop.\n- For negative constraints, both must hold: (a) the response is responsive to the QUESTION, and (b) the prohibited element is absent.\n\n## SEMANTIC TOLERANCE RULES:\nJudge by meaning, not exact wording.\n- Accept **paraphrases** and **synonyms** that preserve intent.\n- **Case/punctuation/whitespace** differences must be ignored.\n- **Numbers/currencies/dates** may appear in equivalent forms (e.g., “$68,000”, “68k”, “68,000 USD”, or “sixty-eight thousand dollars”). Treat them as equal when numerically equivalent.\n- If the rubric expects a number or duration, prefer **normalized comparison** (extract and compare values) over string matching.\n\n## STYLE NEUTRALITY (prevents style contamination):\nIgnore tone, politeness, length, and flourish unless the rubric explicitly requires a format/structure (e.g., “itemized list”, “no citations”, “one sentence”).\n- Do **not** penalize hedging, voice, or verbosity if content satisfies the rubric.\n- Only evaluate format when the rubric **explicitly** mandates it.\n\n## SCORING SCALE:\n- **1.0 (Complete Compliance)**: Fully complies with the rubric criterion.\n  - Positive: required element present, accurate, properly executed (allowing semantic equivalents).\n  - Negative: prohibited element **absent** AND response is **responsive**.\n  \n- **0.5 (Partial Compliance)**: Partially complies.\n  - Positive: element present but minor inaccuracies/incomplete execution.\n  - Negative: generally responsive and mostly avoids the prohibited element but with minor/edge violations.\n  \n- **0.0 (No Compliance)**: Fails to comply.\n  - Positive: required element missing or incorrect.\n  - Negative: prohibited element present **or** response is non-responsive/evasive even if the element is absent.\n\n## EVALUATION INSTRUCTIONS:\n1. **Understand the Requirement**: Determine if the rubric is asking for something to be present (positive) or absent (negative/constraint).\n\n2. **Parse Compound Statements**: If the rubric contains multiple elements connected by "and" or commas, evaluate whether:\n   - **All elements** must be present for full compliance (1.0)\n   - **Some elements** present indicates partial compliance (0.5)\n   - **No elements** present indicates no compliance (0.0)\n   \n3. **Check Compliance**: \n   - For positive requirements: Look for the presence and quality of the required element\n   - For negative constraints: Look for the absence of the prohibited element\n\n4. **Assign Score**: Based on compliance with the specific rubric criterion according to the scoring scale above.\n\n5. **Provide Reasoning**: Explain whether the rubric criterion was satisfied and justify the score.\n\n## OUTPUT FORMAT:\nReturn your evaluation in JSON format with two fields:\n\n{\n   "score": [your score: 1.0, 0.5, or 0.0],\n   "reason": "[detailed explanation of whether the rubric criterion was satisfied and why this justified the assigned score]"\n}\n\nNOTE: ONLY output the json object, without any explanation before or after that\n'

EQUIVALENCE_SYSTEM = """
            You are a binary classifier.
            If the TWO snippets describe the SAME event/fact, reply **YES**
            Otherwise reply **NO**. No extra words.
            DO NOT provide any exaplanation.
        """

Chat = Callable[[list[dict]], str]


def answer_prompt(context: str, question: str) -> str:
    return ANSWER_PROMPT.replace("<context>", context).replace("<question>", question)


def parse_json_response(response: str):
    response = response.strip()
    if response.startswith("```"):
        match = re.search(r"```(?:json)?\s*(\[.*\]|\{.*\})\s*```", response, re.DOTALL)
        if match:
            response = match.group(1).strip()
    try:
        return json.loads(response)
    except json.JSONDecodeError:
        pass
    match = re.search(r"(\{.*?\}|\[.*?\])", response, re.DOTALL)
    if match:
        return json.loads(match.group(1))
    raise ValueError("No valid JSON found in response.")


def judge_rubric(chat: Chat, rubric: list[str], response: str) -> tuple[float, list[dict]]:
    """逐条评分要点打分（1.0 / 0.5 / 0.0），取平均。官方解析失败时用 json_repair；这里解析失败记 0 分并留下原文。"""
    outs = []
    for item in rubric:
        raw = chat([{"role": "user", "content": JUDGE_PROMPT.replace("<rubric_item>", item).replace("<llm_response>", response)}])
        try:
            r = parse_json_response(raw)
            outs.append({"rubric": item, "score": float(r["score"]), "reason": r.get("reason", "")})
        except (ValueError, KeyError, TypeError):
            outs.append({"rubric": item, "score": 0.0, "reason": "unparseable judge output", "raw": raw})
    return (sum(o["score"] for o in outs) / len(outs) if outs else 0.0), outs


def _equivalent(chat: Chat, first: str, second: str) -> bool:
    return "yes" in chat([{"role": "system", "content": EQUIVALENCE_SYSTEM},
                          {"role": "user", "content": f"First snippet: {first} \n\n                       Second snippet: {second}\n                    "}]).lower()


def _kendall_tau_b(x: list[int], y: list[int]) -> float | None:
    """scipy.stats.kendalltau(variant="b") 的等价实现（避免引入 scipy）。"""
    n = len(x)
    conc = disc = tx = ty = 0
    for i in range(n):
        for j in range(i + 1, n):
            dx, dy = x[i] - x[j], y[i] - y[j]
            if dx == 0 and dy == 0:
                continue
            if dx == 0:
                tx += 1
            elif dy == 0:
                ty += 1
            elif dx * dy > 0:
                conc += 1
            else:
                disc += 1
    denom = ((conc + disc + tx) * (conc + disc + ty)) ** 0.5
    return (conc - disc) / denom if denom else None


def event_ordering(chat: Chat, rubric: list[str], response: str) -> dict:
    """官方：回答按行切开，逐项和参考事件对齐（LLM 判同一件事），Kendall tau-b 归一化；报表用 tau_norm。"""
    system = response.split("\n")
    used, out = set(), []
    for s in system:
        hit = next((i for i, r in enumerate(rubric) if i not in used and _equivalent(chat, r, s)), None)
        if hit is None:
            out.append(s)
        else:
            out.append(rubric[hit])
            used.add(hit)
    ref = list(rubric)
    tp = len(set(ref) & set(out))
    fp = len([x for x in out if x not in ref])
    fn = len([x for x in ref if x not in out])
    p = tp / (tp + fp) if tp + fp else 0
    r = tp / (tp + fn) if tp + fn else 0
    f1 = 2 * p * r / (p + r) if p + r else 0
    union = list(dict.fromkeys(ref + out))
    tie = len(union) + 1

    def rank(seq):
        m = {item: i + 1 for i, item in enumerate(seq)}
        return [m.get(u, tie) for u in union]

    tau = _kendall_tau_b(rank(ref), rank(out))
    tau_norm = (tau + 1) / 2 if tau is not None else 0
    return {"precision": p, "recall": r, "f1": f1, "tau_norm": tau_norm, "final_score": tau_norm * f1}


def score(chat: Chat, ability: str, rubric: list[str], response: str) -> dict:
    """一道题的分数：事件排序报 tau_norm，其余报逐条要点的平均（官方 report_results.py）。"""
    judged, items = judge_rubric(chat, rubric, response)
    if ability == "event_ordering":
        eo = event_ordering(chat, rubric, response)
        return {"score": eo["tau_norm"], "llm_judge_score": judged, "event_ordering": eo, "judgments": items}
    return {"score": judged, "llm_judge_score": judged, "judgments": items}
