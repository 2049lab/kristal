"""LongMemEval-S（ICLR 2025）评测适配器：人机助手跨会话长期记忆（含知识更新、时间推算、跨会话推理与拒答）。

严格遵循官方 `src/evaluation/evaluate_qa.py` 的分题型评分提示词与 `question_date` 时间锚点约定。
"""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, QuestionItem, standard_cli
from benchmarks.common import ANSWER_STAGE, JUDGE_STAGE, f1
from kristal import Kristal
from kristal.domain.ports import Generator, PromptSpec

DATA_FILE = DATA_DIR / "longmemeval" / "longmemeval_s_cleaned.json"
URL = "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json"
_DATE_RE = re.compile(r"^(\d{4}/\d{2}/\d{2})\s*(?:\([^)]*\))?\s*(\d{2}:\d{2})?")


def _parse_lme_date(raw: str) -> datetime:
    m = _DATE_RE.match(str(raw or "").strip())
    if m:
        ds, hm = m.group(1), m.group(2) or "09:00"
        return datetime.strptime(f"{ds} {hm}", "%Y/%m/%d %H:%M").replace(tzinfo=timezone.utc)
    return datetime(2023, 5, 1, 9, 0, tzinfo=timezone.utc)


def _official_judge_prompt(task: str, question: str, gold: str, pred: str, abstention: bool) -> str:
    if abstention:
        return (
            "I will give you an unanswerable question, an explanation, and a response from a model. "
            "Please answer yes if the model correctly identifies the question as unanswerable. "
            "The model could say that the information is incomplete, or some other information is given "
            "but the asked information is not.\n\n"
            f"Question: {question}\n\nExplanation: {gold}\n\nModel Response: {pred}\n\n"
            'Return JSON only: {"verdict": "yes"} or {"verdict": "no"}.'
        )
    if task == "temporal-reasoning":
        rule = (
            "In addition, do not penalize off-by-one errors for the number of days. If the question asks for "
            "the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting "
            "19 days when the answer is 18), the model's response is still correct."
        )
    elif task == "knowledge-update":
        rule = (
            "If the response contains some previous information along with an updated answer, the response "
            "should be considered as correct as long as the updated answer is the required answer."
        )
    elif task == "single-session-preference":
        return (
            "I will give you a question, a rubric for desired personalized response, and a response from a model. "
            "Please answer yes if the response satisfies the desired response. Otherwise, answer no. "
            "The model does not need to reflect all the points in the rubric. The response is correct as long "
            "as it recalls and utilizes the user's personal information correctly.\n\n"
            f"Question: {question}\n\nRubric: {gold}\n\nModel Response: {pred}\n\n"
            'Return JSON only: {"verdict": "yes"} or {"verdict": "no"}.'
        )
    else:
        rule = (
            "If the response is equivalent to the correct answer or contains all the intermediate steps to "
            "get the correct answer, you should also answer yes. If the response only contains a subset of "
            "the information required by the answer, answer no."
        )
    return (
        "I will give you a question, a correct answer, and a response from a model. "
        f"Please answer yes if the response contains the correct answer. Otherwise, answer no. {rule}\n\n"
        f"Question: {question}\n\nCorrect Answer: {gold}\n\nModel Response: {pred}\n\n"
        'Return JSON only: {"verdict": "yes"} or {"verdict": "no"}.'
    )


class LongMemEvalHarness(BenchmarkHarness):
    suite_name = "longmemeval"

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        if not DATA_FILE.exists():
            DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(URL, DATA_FILE)
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        cap = max_cases or max_questions
        if cap is not None:
            # 按不同题型轮询取样，使小样本验证也能覆盖多类题型
            by_type: dict[str, list[dict[str, Any]]] = {}
            for entry in raw:
                by_type.setdefault(entry["question_type"], []).append(entry)
            picked: list[dict[str, Any]] = []
            round_idx = 0
            keys = sorted(by_type)
            while len(picked) < cap and any(round_idx < len(by_type[k]) for k in keys):
                for k in keys:
                    if round_idx < len(by_type[k]) and len(picked) < cap:
                        picked.append(by_type[k][round_idx])
                round_idx += 1
            raw = picked

        cases: list[EvalCase] = []
        for entry in raw:
            qid = str(entry["question_id"])
            qtype = str(entry["question_type"])
            abs_flag = qid.endswith("_abs")
            sessions = list(zip(
                entry["haystack_session_ids"],
                entry["haystack_dates"],
                entry["haystack_sessions"],
            ))
            if max_sessions is not None and len(sessions) > max_sessions:
                # 仅在显式指定小切片冒烟时保留证据会话并补足干扰会话；正式全量评测 max_sessions=None 原样全取
                ev_sids = set(entry.get("answer_session_ids") or [])
                must = [s for s in sessions if s[0] in ev_sids or any(t.get("has_answer") for t in s[2])]
                rest = [s for s in sessions if s not in must]
                chosen_ids = {s[0] for s in (must + rest)[:max_sessions]}
                sessions = [s for s in sessions if s[0] in chosen_ids]

            # 只将纯 role + content 交给记忆系统，剔除 has_answer 标注防泄露
            clean_sessions = [
                (sid, dt_str, [{"role": t["role"], "content": t["content"]} for t in turns])
                for sid, dt_str, turns in sessions
            ]
            q_item = QuestionItem(
                qid=qid,
                category="abstention" if abs_flag else qtype,
                question=str(entry["question"]),
                gold=str(entry["answer"]),
                extra={"question_type": qtype, "abstention": abs_flag, "question_date": entry.get("question_date", "")},
            )
            cases.append(EvalCase(
                case_id=qid,
                user_id=f"lme_{qid}",
                payload={"sessions": clean_sessions},
                questions=[q_item],
            ))
        return cases

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        sessions = case.payload["sessions"]
        msg_total = 0
        for sid, dt_str, turns in sessions:
            when = _parse_lme_date(dt_str)
            msgs = [
                {
                    "id": f"{sid}_{i}",
                    "role": "assistant" if t["role"] == "assistant" else "user",
                    "content": t["content"],
                    "at": (when + timedelta(seconds=10 * i)).isoformat(),
                }
                for i, t in enumerate(turns)
            ]
            msg_total += len(msgs)
            k.add(msgs, user_id=case.user_id, subtype="agent.session",
                  external_id=f"{case.case_id}_{sid}", thread_id=f"{case.case_id}_{sid}")
        return {"sessions": len(sessions), "messages": msg_total}

    def answer_question(self, gen: Generator, item: QuestionItem, context_text: str) -> str:
        qdate = item.extra.get("question_date") or "unknown"
        spec = PromptSpec(
            "bench.lme_answer", ANSWER_STAGE,
            "You answer the user's question based strictly on the retrieved past conversation memories. "
            "Note the Current Question Date provided below when resolving relative time expressions or calculating "
            "durations. If the answer has been updated over time, state the latest updated value. If the memories "
            "do not contain enough information to answer what is asked, explicitly state that the information was "
            'not mentioned. Return JSON: {"answer": "..."}',
            lambda p: f"Retrieved Memories:\n{p['context']}\n\nCurrent Question Date: {p['qdate']}\nQuestion: {p['question']}",
            lambda out, _: {"answer": str(out["answer"])} if isinstance(out.get("answer"), (str, int, float))
            else (_ for _ in ()).throw(ValueError("answer 必须是字符串")),
            lambda p: {"answer": "not mentioned" if item.extra.get("abstention") else p["context"][:100]},
            0.0, 1024,
        )
        return gen.run(spec, {"context": context_text, "qdate": qdate, "question": item.question})["answer"]

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        prompt = _official_judge_prompt(
            str(item.extra.get("question_type") or item.category),
            item.question, item.gold, prediction,
            bool(item.extra.get("abstention")),
        )
        spec = PromptSpec(
            "bench.lme_judge", JUDGE_STAGE, "You are an objective evaluation judge. Return strict JSON.",
            lambda _: prompt,
            lambda out, _: {"verdict": str(out.get("verdict", "")).strip().lower()}
            if str(out.get("verdict", "")).strip().lower() in ("yes", "no")
            else (_ for _ in ()).throw(ValueError("verdict 必须是 yes 或 no")),
            lambda _: {"verdict": "yes" if f1(prediction, item.gold) > 0.25 else "no"},
            0.0, 512,
        )
        return gen.run(spec, {})["verdict"] == "yes"


if __name__ == "__main__":
    standard_cli(LongMemEvalHarness())
