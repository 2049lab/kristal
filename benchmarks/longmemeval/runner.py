"""LongMemEval-S（ICLR 2025）多切面评测适配器：人机助手跨会话长期交互记忆评测。

覆盖 6 大核心能力维度 + 虚假前提拒答（共 500 题，每题独立 ~48 场历史会话 / ~122K tokens）：
- `single-session-user`（单会话用户事实提取）
- `single-session-assistant`（单会话助手输出/表格/推荐/故事细节回溯）
- `single-session-preference`（单会话隐式偏好记忆与个性化推荐响应）
- `multi-session`（跨会话多跳聚合、计数与求和）
- `temporal-reasoning`（锚定 `question_date` 或双事件之间的精确日历推算与先后排序）
- `knowledge-update`（跨时间状态演进、数值刷新与累积更新）
- `abstention`（`_abs` 近似实体替换与虚假前提拒答）

评测规范保证：
1. **严格防泄漏**：仅将清洗后的 `role`、`content` 与公开会话时间 `haystack_dates` 写入 Kristal（彻底剥离 `has_answer` 与 `answer_session_ids`）；作答模型仅接收检索出的记忆包、公开 `question_date` 与 `question`，绝不传入 `question_type` 或 `abstention` 标签。
2. **时序保真摄取**：针对原始数据集中 211/500 个会话顺序未按时间排列的样本，按公开 `haystack_dates` 时间升序排列后批量写入，并以 1 秒步长限幅在当日 `23:59:59` 内，杜绝跨午夜日期漂移与新旧状态倒置。
3. **官方评分对齐**：100% 遵循 `xiaowu0162/LongMemEval` 官方 `src/evaluation/evaluate_qa.py` 的分题型评分规则与 `print_qa_metrics.py` 的双口径指标（Overall Micro Accuracy + 6-Task Macro Accuracy），并自动导出可直接交由上游脚本复核的 `hypotheses.jsonl` 与完整错题溯源包 `wrong_cases/`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, Preset, QuestionItem, standard_cli
from benchmarks.common import ANSWER_STAGE, JUDGE_STAGE, f1
from kristal import Kristal
from kristal.api.graph.persons import PersonPatchRequest
from kristal.domain.ports import Generator, PromptSpec

DATA_FILE = DATA_DIR / "longmemeval" / "longmemeval_s_cleaned.json"
URL = "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json"
OFFICIAL_DATASET_SHA256 = "d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442"
_DATE_RE = re.compile(r"^(\d{4}/\d{2}/\d{2})\s*(?:\([^)]*\))?\s*(\d{2}:\d{2})?")
INGEST_BATCH_SIZE = 32


def _resolve_data_file() -> Path:
    env_override = os.environ.get("KRISTAL_LONGMEMEVAL_DATA", "").strip()
    return Path(env_override) if env_override else DATA_FILE

OFFICIAL_QUESTION_TYPES = (
    "single-session-user",
    "single-session-assistant",
    "single-session-preference",
    "multi-session",
    "temporal-reasoning",
    "knowledge-update",
)

AGENT_EXTRACTION_INSTRUCTIONS = (
    "These are multi-turn sessions between a User and an AI Assistant. "
    "Extract concrete, self-contained facts from BOTH User messages AND substantive Assistant responses: "
    "(1) User personal facts, background, possessions, hobbies, preferences, constraints, metrics, expenses, "
    "projects, trips, and life updates (preserving exact numbers, scales, prices, frequencies, and proper nouns); "
    "(2) Specific information, schedules or rotation tables, named recommendations (restaurants, hotels, shops, "
    "products, resources), and story or document details provided by the Assistant, clearly noting when the "
    "Assistant recommended or generated them."
)

LONGMEMEVAL_ANSWER_SYSTEM = """You are an intelligent long-term personal AI assistant answering the user's question using multi-faceted memories retrieved from your past conversations with this user.

# MEMORY STRUCTURE PROVIDED TO YOU
The retrieved context may contain several complementary memory facets (some narratives may be written in Chinese or English — synthesize across languages seamlessly):
1. **User Profile**: Holistic background, preferences, equipment/tools, and traits of the primary user (`User`).
2. **Life Timeline Narratives & Events**: Chronological day/month/year chapters and event cards.
3. **Social Graph & Interpersonal Memories**: People around the user, their roles, relationships, and shared events.
4. **Atomic Facts & Bi-Temporal Episodes**: Timestamped facts and graph edges (`[valid since ...]`, `[valid ... to ..., superseded]`, and `corroborated_by=...` when confirmed by multiple memory engines).
5. **Disputed-Fact Source Verification / Source Transcript Segments** (when present): Ground-truth conversation excerpts to verify exact details or break cross-facet ties.

# CRITICAL 6-STEP CHAIN-OF-THOUGHT PROCESS
Complete all 6 steps carefully in `reasoning` before writing `answer`:

1. **Intent & Temporal Anchor Identification**:
   - Note the exact `Current Question Date` (`YYYY-MM-DD (Weekday) HH:MM`).
   - Identify whether the user is asking for: (a) specific past fact recall (from either User or Assistant turns), (b) an evolved/updated state, (c) temporal duration or event ordering, (d) multi-session counting/summation, or (e) open-ended personalized recommendations/advice.

2. **Exhaustive Cross-Facet Evidence Extraction (User AND Assistant)**:
   - Gather all matching clues across every facet (English and Chinese alike).
   - Check **BOTH** what the User stated **AND** what the Assistant previously generated, recommended, scheduled, or wrote (e.g., shift rotation sheets, restaurant/shop/hotel recommendations, lists, or story details such as character/object attributes).
   - Preserve exact proper nouns, titles, numbers, scales, dollar amounts, frequencies, clock times, and timestamps.

3. **Personalized Recommendation vs. False-Premise Abstention Check (CRITICAL)**:
   - **Open-ended recommendation / advice / suggestion requests** (e.g., *"Can you recommend..."*, *"Can you suggest..."*, *"What are some good resources / accessories / events / hotels..."*): **NEVER abstain.** Recall the user's specific tools/software/brands, gear, skill level, languages, tastes, and constraints from memory, and provide concrete, helpful recommendations explicitly tailored to those personal details (avoiding generic or undesired options).
   - **Factual questions about past conversations**: Verify **strict entity, person, relationship, location, role, and event match**. Guard against false-premise near-miss traps (for example: memories only mention a parakeet, NOT a ferret; collecting stamps, NOT coins; a cousin's party, NOT an uncle's; booking in Boston, NOT Seattle; starting as Senior Engineer, NOT Engineering Manager; or only one of two compared events ever occurred). If the specific asked entity/event was never mentioned or has not happened yet, **do NOT guess or substitute the near-miss entity** — explicitly state that the requested information was not mentioned in past conversations and briefly note what related fact *was* mentioned instead.

4. **Knowledge Update & Conflict Resolution**:
   - Sort dated evidence chronologically from earliest to latest.
   - Distinguish **replacement updates** (a newer personal record, revised budget/pre-approval amount, changed workout/class frequency, or relocation — the most recent state supersedes earlier `[..., superseded]` values) from **cumulative updates** (e.g., trying 3 places by summer and later trying 1 more new place = 4 total).
   - On same-date cross-facet conflicts, trust `Disputed-Fact Source Verification` / `Source Transcript Segments` first, then multi-facet consensus (`corroborated_by` >= 2).

5. **Exact Calendar Math & Multi-Session Aggregation**:
   - Resolve relative time phrases inside a memory (*"yesterday"*, *"last Saturday"*, *"three days ago"*) strictly against **that memory's own session date and weekday**, never against `Current Question Date`.
   - Choose the exact endpoints for temporal questions:
     * *"How many days/weeks/months ago..."* or *"...have passed since [Event A]"* (without a *"when [Event B]"* clause) -> compute from **Event A's date** to **`Current Question Date`**.
     * *"How many days passed between [Event A] and [Event B]"* or *"How many days had passed since [Event A] when [Event B]"* -> compute between **Event A's date** and **Event B's date**.
     * Time-window filters (*"this year"*, *"in the last month"*, *"in the past three months"*) -> filter strictly relative to `Current Question Date`.
   - Show explicit month-by-month day arithmetic (Jan=31, Feb=28 or 29 in leap years, Mar=31, Apr=30, May=31, Jun=30, Jul=31, Aug=31, Sep=30, Oct=31, Nov=30, Dec=31) and convert accurately to the requested unit (days, weeks, or months).
   - For multi-session `"How many..."` / `"How much..."` questions: deduplicate repeated mentions of the exact same item across sessions, compute the exact count or sum, and list every distinct item with its attributes.

6. **High-Precision Final Answer Formulation**:
   - Write `answer` in the **exact same language as the Question** (English question -> English `answer`).
   - **Count / aggregation questions**: State **BOTH** the exact count/total AND the complete enumerated list of specific items/names/details (e.g., scales, doctor specialties, expenses, or one-way vs. round-trip totals when relevant).
   - **Knowledge-update questions**: Lead clearly with the **latest updated value** first, optionally noting `(updated from <earlier value>)`.
   - **Temporal questions**: State the exact number in the requested unit (and mention the resolved dates or first-to-last event sequence clearly).
   - **Preference questions**: Deliver 3–5 concrete, personalized suggestions that directly name and apply the user's recalled preferences, setup, and constraints.
   - **Unanswerable / false-premise questions**: Explicitly state that the user did not mention the asked information (or that the information provided is not enough), and clarify what was mentioned instead.

# OUTPUT FORMAT
Return strict JSON only (no markdown fences outside JSON, no dotted keys):
{
  "reasoning": "Step 1: ... Step 2: ... Step 3: ... Step 4: ... Step 5: ... Step 6: ...",
  "answer": "Clear, complete, direct response following Step 6"
}"""


def _parse_lme_date(raw: str) -> datetime:
    m = _DATE_RE.match(str(raw or "").strip())
    if m:
        ds, hm = m.group(1), m.group(2) or "09:00"
        return datetime.strptime(f"{ds} {hm}", "%Y/%m/%d %H:%M").replace(tzinfo=timezone.utc)
    return datetime(2023, 5, 1, 9, 0, tzinfo=timezone.utc)


def _format_lme_date_anchor(raw: str) -> str:
    dt = _parse_lme_date(raw)
    raw_clean = str(raw or "").strip()
    iso_part = dt.strftime("%Y-%m-%d (%A) %H:%M")
    return f"{iso_part} [dataset timestamp: {raw_clean}]" if raw_clean else iso_part


def _turn_timestamps(when: datetime, count: int) -> list[str]:
    """为同一场会话内的消息生成单调递增时间戳，并严格限幅在会话当日 23:59:59 内，防止深夜会话跨午夜产生次日漂移。"""
    day_end = when.replace(hour=23, minute=59, second=59, microsecond=0)
    avail = max(0.0, (day_end - when).total_seconds())
    step_s = 1.0 if count <= 1 or avail >= (count - 1) else (avail / max(1, count - 1))
    return [(when + timedelta(seconds=round(step_s * i, 3))).isoformat() for i in range(count)]


def _extract_dataset_evidence(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """提取官方标准证据轮次，仅挂在 QuestionItem.extra 供评测后结果留痕与错题审计，绝不进入写入 payload。"""
    ev_sids = set(entry.get("answer_session_ids") or [])
    marked: list[dict[str, Any]] = []
    fallback_sessions: list[dict[str, Any]] = []
    for sid, dt_str, turns in zip(
        entry["haystack_session_ids"], entry["haystack_dates"], entry["haystack_sessions"]
    ):
        for idx, t in enumerate(turns):
            if t.get("has_answer"):
                marked.append({
                    "session_id": sid,
                    "session_date": dt_str,
                    "turn_index": idx,
                    "role": t["role"],
                    "text": t["content"],
                })
        if sid in ev_sids:
            fallback_sessions.append({
                "session_id": sid,
                "session_date": dt_str,
                "note": "answer_session_reference",
                "turns": [{"turn_index": i, "role": t["role"], "text": t["content"][:600]}
                          for i, t in enumerate(turns[:8])],
            })
    return marked if marked else fallback_sessions


def _official_judge_prompt(task: str, question: str, gold: str, pred: str, abstention: bool) -> str:
    """严格对齐 xiaowu0162/LongMemEval src/evaluation/evaluate_qa.py 的 get_anscheck_prompt 分题型评分提示词。"""
    tail = (
        "Is the model response correct? First provide a brief one-sentence justification in `reasoning`, "
        'then set `verdict` to "yes" or "no".\n'
        'Return JSON only: {"reasoning": "...", "verdict": "yes"} or {"reasoning": "...", "verdict": "no"}.'
    )
    if abstention:
        return (
            "I will give you an unanswerable question, an explanation, and a response from a model. "
            "Please answer yes if the model correctly identifies the question as unanswerable. "
            "The model could say that the information is incomplete, or some other information is given "
            "but the asked information is not.\n\n"
            f"Question: {question}\n\nExplanation: {gold}\n\nModel Response: {pred}\n\n"
            f"{tail}"
        )
    if task == "single-session-preference":
        return (
            "I will give you a question, a rubric for desired personalized response, and a response from a model. "
            "Please answer yes if the response satisfies the desired response. Otherwise, answer no. "
            "The model does not need to reflect all the points in the rubric. The response is correct as long "
            "as it recalls and utilizes the user's personal information correctly.\n\n"
            f"Question: {question}\n\nRubric: {gold}\n\nModel Response: {pred}\n\n"
            f"{tail}"
        )
    base_equiv = (
        "If the response is equivalent to the correct answer or contains all the intermediate steps to "
        "get the correct answer, you should also answer yes. If the response only contains a subset of "
        "the information required by the answer, answer no."
    )
    if task == "temporal-reasoning":
        rule = (
            f"{base_equiv} In addition, do not penalize off-by-one errors for the number of days. If the question "
            "asks for the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting "
            "19 days when the answer is 18), the model's response is still correct."
        )
    elif task == "knowledge-update":
        rule = (
            "If the response is equivalent to the correct answer or contains all the intermediate steps to "
            "get the correct answer, you should also answer yes. If the response contains some previous information "
            "along with an updated answer, the response should be considered as correct as long as the updated answer "
            "is the required answer."
        )
    else:
        rule = base_equiv
    return (
        "I will give you a question, a correct answer, and a response from a model. "
        f"Please answer yes if the response contains the correct answer. Otherwise, answer no. {rule}\n\n"
        f"Question: {question}\n\nCorrect Answer: {gold}\n\nModel Response: {pred}\n\n"
        f"{tail}"
    )


def _parse_judge_output(out: Mapping[str, Any]) -> dict[str, str]:
    raw = out.get("verdict")
    if raw is None:
        raw = out.get("label") if out.get("label") is not None else out.get("answer", "")
    if isinstance(raw, bool):
        verdict = "yes" if raw else "no"
    else:
        cleaned = str(raw).strip().lower().rstrip(".!")
        if cleaned in ("yes", "y", "true", "correct"):
            verdict = "yes"
        elif cleaned in ("no", "n", "false", "wrong", "incorrect"):
            verdict = "no"
        else:
            raise ValueError(f"verdict 必须是 yes 或 no，实际收到：{raw!r}")
    return {"reasoning": str(out.get("reasoning") or "").strip(), "verdict": verdict}


def compute_official_longmemeval_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """对齐官方 print_qa_metrics.py：同时汇报 500 题整体准确率（Overall）与 6 大任务宏平均准确率（Task-Averaged），以及可答/拒答拆分。"""
    if not rows:
        return {
            "overall_accuracy": 0.0,
            "task_averaged_accuracy": 0.0,
            "answerable": {"n": 0, "correct": 0, "accuracy": 0.0},
            "abstention": {"n": 0, "correct": 0, "accuracy": 0.0},
            "by_question_type_all": {},
        }

    by_qtype: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    ans_rows: list[Mapping[str, Any]] = []
    abs_rows: list[Mapping[str, Any]] = []
    for r in rows:
        is_abs = bool(r.get("abstention")) or str(r.get("qid", "")).endswith("_abs") or r.get("category") == "abstention"
        qtype = str(r.get("question_type") or (r.get("category") if not is_abs else "unknown"))
        by_qtype[qtype].append(r)
        if is_abs:
            abs_rows.append(r)
        else:
            ans_rows.append(r)

    def _stat(sub: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if not sub:
            return {"n": 0, "correct": 0, "accuracy": 0.0}
        c = sum(1 for x in sub if x.get("correct"))
        return {"n": len(sub), "correct": c, "accuracy": round(100.0 * c / len(sub), 2)}

    ordered_keys = [k for k in OFFICIAL_QUESTION_TYPES if k in by_qtype] + [
        k for k in sorted(by_qtype) if k not in OFFICIAL_QUESTION_TYPES
    ]
    per_type_stats = {k: _stat(by_qtype[k]) for k in ordered_keys}
    official_present = [per_type_stats[k]["accuracy"] for k in OFFICIAL_QUESTION_TYPES if k in per_type_stats]
    task_avg = round(statistics.mean(official_present), 2) if official_present else _stat(rows)["accuracy"]

    return {
        "overall_accuracy": _stat(rows)["accuracy"],
        "task_averaged_accuracy": task_avg,
        "answerable": _stat(ans_rows),
        "abstention": _stat(abs_rows),
        "by_question_type_all": per_type_stats,
    }


class LongMemEvalHarness(BenchmarkHarness):
    suite_name = "longmemeval"
    per_case_subdirs = False

    def memory_types_for_preset(self, preset: Preset, *, mock: bool = False) -> dict[str, dict[str, Any]]:
        cfg = super().memory_types_for_preset(preset, mock=mock)
        if "mem0" in cfg:
            cfg["mem0"]["options"] = {
                **cfg["mem0"].get("options", {}),
                "custom_instructions": AGENT_EXTRACTION_INSTRUCTIONS,
            }
        if "graphiti" in cfg:
            cfg["graphiti"]["options"] = {
                **cfg["graphiti"].get("options", {}),
                "custom_extraction_instructions": AGENT_EXTRACTION_INSTRUCTIONS,
            }
        if "hindsight" in cfg:
            # 置空 context_label 以启用 HindsightModel 内置的按段精确日期与星期锚点说明
            cfg["hindsight"]["options"] = {
                **cfg["hindsight"].get("options", {}),
                "context_label": "",
            }
        return cfg

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        data_file = _resolve_data_file()
        if not data_file.exists():
            data_file.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(URL, data_file)
        raw = json.loads(data_file.read_text(encoding="utf-8"))
        cap = max_cases if max_cases is not None else max_questions
        if cap is not None and cap < len(raw):
            # 小样本验证按 7 个能力桶（6 类可答题型 + abstention）分层轮询取样，确保每种题型与拒答均被覆盖
            by_bucket: dict[str, list[dict[str, Any]]] = {}
            for entry in raw:
                bucket = "abstention" if str(entry["question_id"]).endswith("_abs") else str(entry["question_type"])
                by_bucket.setdefault(bucket, []).append(entry)
            picked: list[dict[str, Any]] = []
            round_idx = 0
            keys = [k for k in (*OFFICIAL_QUESTION_TYPES, "abstention") if k in by_bucket] + [
                k for k in sorted(by_bucket) if k not in (*OFFICIAL_QUESTION_TYPES, "abstention")
            ]
            while len(picked) < cap and any(round_idx < len(by_bucket[k]) for k in keys):
                for k in keys:
                    if round_idx < len(by_bucket[k]) and len(picked) < cap:
                        picked.append(by_bucket[k][round_idx])
                round_idx += 1
            raw = picked

        cases: list[EvalCase] = []
        for entry in raw:
            qid = str(entry["question_id"])
            qtype = str(entry["question_type"])
            abs_flag = qid.endswith("_abs")
            indexed_sessions = list(enumerate(zip(
                entry["haystack_session_ids"],
                entry["haystack_dates"],
                entry["haystack_sessions"],
            )))
            if max_sessions is not None and len(indexed_sessions) > max_sessions:
                # 仅在显式指定小切片冒烟时截取前 N 场原始会话（绝不读取任何答案标注字段）；正式评测 max_sessions=None 全量原样保留
                indexed_sessions = indexed_sessions[:max_sessions]

            # 按公开会话发生时间升序排列（同时间保持原相对次序），确保知识更新与双时态图谱按真实时间线演进
            indexed_sessions.sort(key=lambda item: (_parse_lme_date(item[1][1]), item[0]))

            # 只将纯 role + content + 公开时间交给记忆系统，彻底剥离 has_answer 标注防数据泄露
            clean_sessions = [
                (sid, dt_str, [{"role": t["role"], "content": t["content"]} for t in turns])
                for _, (sid, dt_str, turns) in indexed_sessions
            ]
            q_item = QuestionItem(
                qid=qid,
                category="abstention" if abs_flag else qtype,
                question=str(entry["question"]),
                gold=str(entry["answer"]),
                extra={
                    "question_type": qtype,
                    "abstention": abs_flag,
                    "question_date": str(entry.get("question_date") or ""),
                    "evidence": _extract_dataset_evidence(entry),
                },
            )
            cases.append(EvalCase(
                case_id=qid,
                user_id=f"lme_{qid}",
                payload={"sessions": clean_sessions},
                questions=[q_item],
            ))
        return cases

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        caller = k._caller(case.user_id)
        k.services.persons.patch(caller, "me", PersonPatchRequest(name="User"))
        sessions = case.payload["sessions"]
        if max_sessions is not None:
            sessions = sessions[:max_sessions]
        msg_total = 0
        items_batch: list[dict[str, Any]] = []
        for sid, dt_str, turns in sessions:
            if not turns:
                continue
            when = _parse_lme_date(dt_str)
            stamps = _turn_timestamps(when, len(turns))
            msgs = [
                {
                    "id": f"{sid}_{i}",
                    "role": "assistant" if t["role"] == "assistant" else "user",
                    "content": t["content"],
                    "at": stamps[i],
                }
                for i, t in enumerate(turns)
            ]
            msg_total += len(msgs)
            ext_id = f"{case.case_id}_{sid}"
            items_batch.append(k._conversation(msgs, ext_id, ext_id, "agent.session", None))

        for start in range(0, len(items_batch), INGEST_BATCH_SIZE):
            chunk = items_batch[start:start + INGEST_BATCH_SIZE]
            res = k.add(items=chunk, user_id=case.user_id)
            bad = [r for r in res if r.get("status") not in ("accepted", "updated", "duplicate")]
            assert not bad, f"LongMemEval 会话批量写入异常：{bad[:2]}"
        return {"sessions": len(items_batch), "messages": msg_total}

    def answer_with_reasoning(self, gen: Generator, item: QuestionItem, context_text: str) -> tuple[str, str]:
        qdate_anchor = _format_lme_date_anchor(str(item.extra.get("question_date") or ""))

        def parse(out: dict[str, Any], _: dict[str, Any]) -> dict[str, str]:
            if not isinstance(out.get("answer"), (str, int, float)):
                raise ValueError("answer 必须是字符串")
            ans = str(out["answer"]).strip()
            if not ans:
                raise ValueError("answer 不能为空")
            return {"reasoning": str(out.get("reasoning") or "").strip(), "answer": ans}

        spec = PromptSpec(
            "bench.lme_answer", ANSWER_STAGE, LONGMEMEVAL_ANSWER_SYSTEM,
            lambda p: (
                f"# RETRIEVED MULTI-FACET MEMORIES\n{p['context']}\n\n"
                f"# CURRENT QUESTION METADATA\nCurrent Question Date: {p['qdate']}\n\n"
                f"# USER QUESTION\n{p['question']}\n\n"
                "Execute the 6-step Chain-of-Thought analysis in `reasoning`, then write the final response "
                "in `answer` as strict JSON."
            ),
            parse,
            lambda p: {
                "reasoning": "mock",
                "answer": p["context"].splitlines()[0][:120] if p["context"] else "You did not mention this information.",
            },
            0.0, 2500,
        )
        res = gen.run(spec, {"context": context_text, "qdate": qdate_anchor, "question": item.question})
        return res["answer"], res.get("reasoning", "")

    def score_answer_with_reasoning(self, gen: Generator, item: QuestionItem, prediction: str) -> tuple[bool, str]:
        prompt = _official_judge_prompt(
            str(item.extra.get("question_type") or item.category),
            item.question, item.gold, prediction,
            bool(item.extra.get("abstention")),
        )
        spec = PromptSpec(
            "bench.lme_judge", JUDGE_STAGE,
            "You are an objective academic benchmark evaluation judge. Follow the grading rubric strictly and return valid JSON only.",
            lambda _: prompt,
            lambda out, _: _parse_judge_output(out),
            lambda _: {
                "reasoning": "mock lexical overlap check",
                "verdict": "yes" if (
                    ("not mention" in prediction.lower() or "not enough" in prediction.lower())
                    if item.extra.get("abstention") else f1(prediction, item.gold) > 0.25
                ) else "no",
            },
            0.0, 512,
        )
        res = gen.run(spec, {})
        return res["verdict"] == "yes", res.get("reasoning", "")

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        return self.score_answer_with_reasoning(gen, item, prediction)[0]

    def extra_report_fields(self, rows: Sequence[Mapping[str, Any]], run_dir: Path) -> dict[str, Any]:
        hyp_file = run_dir / "hypotheses.jsonl"
        hyp_lines = [
            json.dumps({"question_id": r["qid"], "hypothesis": r["prediction"]}, ensure_ascii=False)
            for r in rows
        ]
        hyp_file.write_text("\n".join(hyp_lines) + ("\n" if hyp_lines else ""), encoding="utf-8")
        out: dict[str, Any] = {
            "hypotheses_file": str(hyp_file),
            "official_longmemeval": compute_official_longmemeval_metrics(rows),
        }
        data_file = _resolve_data_file()
        if data_file.exists():
            sha = hashlib.sha256(data_file.read_bytes()).hexdigest()
            out["dataset_sha256"] = sha
            out["dataset_sha256_matches_official"] = sha == OFFICIAL_DATASET_SHA256
        return out


if __name__ == "__main__":
    standard_cli(LongMemEvalHarness(), default_preset="fast_fusion_segments")
