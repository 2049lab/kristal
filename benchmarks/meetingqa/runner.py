"""MeetingQA (AssoMem, ICLR 2026) adapter: memory QA over 50 pooled multi-speaker product meetings.

Dataset: the official processed release `dataset/MeetingQA/meeting_qa_raw.json` of facebookresearch/AssoMem
(3,616 utterances across 50 meetings, 295 questions attached to their evidence utterance). The 295 questions are
the subset of the 600 raw `QA_pairs` that carry a resolvable evidence turn; 23 of the 50 meetings carry no question
and act as similarity-dense distractors (several meetings discuss the same fictional product).

Protocol guarantees:
1. **Zero ground-truth leakage**: only `speaker_id` + `transcript_message` are written to Kristal. The attached
   `queries` (question, answer, `search_query`) and the companion `topic` summaries are never ingested; evidence
   turns stay in `QuestionItem.extra` for retrieval metrics and wrong-case audit only.
2. **One pooled memory store**: all 50 meetings go into one workspace user, so every question must find its meeting
   among look-alike meetings (the "similarity-dense" setting the benchmark was built for). The workspace owner is a
   non-speaking meeting recorder; every speaker is a `Person`, so attribution never collapses onto "me".
3. **Neutral timeline**: the dataset has no timestamps. Meetings are placed on consecutive weekdays in release order
   and utterances advance by speaking time; the reader is told to quote deadline phrases ("end of day Friday")
   verbatim instead of resolving them to calendar dates, so the synthetic dates cannot change any answer.
4. **Official grading, two judges per answer**: the primary verdict (`correct`) uses the paper's LLM-as-a-Judge
   prompt (AssoMem Appendix D, Win / Lose), which produced the published Acc@6. The secondary verdict uses the
   released repo's `INSTRUCTION_JUDGE` (correct / incorrect) with a strict parser, since the upstream
   `"correct" in judgment` check also matches "incorrect". Token F1 and utterance-level evidence recall are
   reported too, and `hypotheses.jsonl` is exported for upstream re-scoring (BERTScore, judge).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, Preset, QuestionItem, standard_cli
from benchmarks.common import ANSWER_STAGE, JUDGE_STAGE, f1
from kristal import Kristal
from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest
from kristal.domain.ports import Generator, PromptSpec

DATA_FILE = DATA_DIR / "meetingqa" / "meeting_qa_raw.json"
RAW_URL = "https://raw.githubusercontent.com/facebookresearch/AssoMem/main/dataset/MeetingQA/meeting_qa_raw.json"
OFFICIAL_DATASET_SHA256 = "1a4a525c4bfc5b1a6f3249f49735aca9d8fc526f609695cf504a06370ae8c46d"
WORKSPACE_USER = "meetingqa_workspace"
RECORDER_NAME = "Meeting Recorder"
FIRST_MEETING_AT = datetime(2025, 3, 3, 10, 0, tzinfo=timezone.utc)   # a Monday; dates are neutral [initial]
WORDS_PER_SECOND = 2.5                                                  # ~150 wpm speaking rate [initial]
MIN_TURN_SECONDS = 3.0
INGEST_BATCH_SIZE = 25
QUESTION_FORMS = ("who", "what", "when", "how", "other")

MEETING_EXTRACTION_INSTRUCTIONS = (
    "These are multi-speaker product and engineering team meeting transcripts. Every utterance is prefixed with "
    "its speaker's name. Extract self-contained facts that always name: (1) the product or system being discussed "
    "(e.g. the product name) and the meeting topic; (2) WHO proposed, suggested, asked, agreed or objected to what; "
    "(3) decisions, plans, strategies, prices, metrics and technical choices with their exact wording; (4) every "
    "task or action item with its OWNER (the person or party who must do it, which may differ from the speaker, "
    "e.g. 'waiting on API keys from the client' means the client provides them) and its deadline phrase quoted "
    "verbatim (e.g. 'by end of day Friday', 'next week', 'before the next meeting'). Keep full person names."
)

MEETING_HINDSIGHT_CONTEXT = (
    "Multi-speaker product team meeting transcript. Attribute every proposal, decision, task and deadline to the "
    "named speaker or owner, always mention the product being discussed, and keep deadline phrases verbatim."
)

MEETINGQA_ANSWER_SYSTEM = """You are a meeting memory assistant. The user recorded many product and engineering team meetings and now asks a question about them. Answer from the retrieved meeting memories.

# MEMORY STRUCTURE PROVIDED TO YOU
The retrieved context may contain: atomic facts and episodes extracted from the meetings (ranked by relevance, `corroborated_by=...` when several memory engines agree), people and narrative memories, and **Source Transcript Segments** — verbatim meeting excerpts in the form `[time] Speaker Name: utterance`. The user ("Meeting Recorder") never speaks in the meetings; every line belongs to the named participant.

# CHAIN-OF-THOUGHT PROCESS
Complete these 5 steps in `reasoning` before writing `answer`:

1. **Locate the meeting**: Many meetings discuss look-alike products and topics. Identify the meeting that matches ALL constraints in the question (product name, people, topic, task). When the question names no product ("the CRM system being discussed", "the next sprint"), pick the meeting whose transcript lines match the question's specific wording most closely, and prefer verbatim transcript evidence over paraphrased facts.

2. **Find the decisive utterance**: Quote the exact transcript line(s) that answer the question, with their speaker names. If facts and transcript disagree, trust the transcript.

3. **Resolve attribution precisely** (critical for "Who" questions):
   - "Who suggested / proposed / asked / mentioned X" -> the SPEAKER of the line that introduces X.
   - "Who is responsible for / working on / leading / will do X" -> the OWNER of the task. The owner may be the speaker ("I've been working on...") or someone else the speaker assigns or names ("Saanvi, can you work on that?" -> Saanvi; "waiting on the API keys from the client" -> the client).
   - Use the name exactly as written in the transcript (full name when the transcript gives one).

4. **Time phrases**: Meeting dates in the memories are synthetic placeholders. For "When / deadline / timeline" questions, answer with the time expression exactly as spoken in the meeting transcript ("End of day Friday", "Next week", "Tomorrow afternoon", "By the next meeting", "Two weeks from now"). Never convert it to a calendar date, even when an extracted fact restates it as one.

5. **Formulate a single best answer**: Give ONE specific answer — the shortest complete phrase that answers the question, preserving the transcript's key terms (names, product names, numbers, prices, technical terms). Do not list several alternative candidates. Do not answer "IDK" if any matching evidence exists; if truly nothing matches, give your best grounded guess from the closest meeting.

# OUTPUT FORMAT
Return strict JSON only:
{
  "reasoning": "Step 1: ... Step 2: ... Step 3: ... Step 4: ... Step 5: ...",
  "answer": "Short, specific final answer"
}"""

# AssoMem paper (ICLR 2026) Appendix D "LLM-as-a-Judge Prompt", verbatim up to the output requirement.
PAPER_JUDGE_BODY = """### TASK DESCRIPTION
You are a helpful judge to evaluate the quality of the response to a user question.
You will be given a user question and two responses: one is the golden response, one is the generated response.
Please evaluate the quality of the generated response based on the following criteria:
a) If the response is relevant to the user question.
b) If the response answers the question or not.
c) If the response is consistent and coherent.
If you think the generated response meets these criteria or semantically responds to the user as the golden response does, you should output "Win", otherwise "Lose".

### INPUT
User query: {question}
Golden Response: {response_1}
Generated Response: {response_2}

### OUTPUT REQUIREMENT
Output "Win" or "Lose" only. Do not output anything else."""

# AssoMem repo utils/prompts.py INSTRUCTION_JUDGE, verbatim up to the output requirement.
OFFICIAL_JUDGE_BODY = """### TASK DESCRIPTION
You are a judge that evaluates the quality of generated answers compared to golden answers.
Given a question, a generated answer, and a golden answer, determine if the generated answer is correct.

### INPUT
Question: {question}
Generated Answer: {generated}
Golden Answer: {golden}

### OUTPUT REQUIREMENT
Output only "correct" or "incorrect"."""

JUDGE_TRACE_TAIL = (
    "\n\nFor auditability, return JSON only: "
    '{"reasoning": "<one brief sentence>", "verdict": "correct"} or '
    '{"reasoning": "<one brief sentence>", "verdict": "incorrect"}.'
)
PAPER_JUDGE_TRACE_TAIL = (
    "\n\nFor auditability, return JSON only: "
    '{"reasoning": "<one brief sentence>", "verdict": "Win"} or '
    '{"reasoning": "<one brief sentence>", "verdict": "Lose"}.'
)
REPO_JUDGE_TAG = "[repo_judge:"

_NORM_RE = re.compile(r"[^a-z0-9]+")


def _resolve_data_file() -> Path:
    override = os.environ.get("KRISTAL_MEETINGQA_DATA", "").strip()
    return Path(override) if override else DATA_FILE


def question_form(question: str) -> str:
    """Report bucket derived from the public question wording only (the dataset ships no type labels)."""
    first = (question.strip().split() or [""])[0].lower()
    return first if first in QUESTION_FORMS[:-1] else "other"


def official_judge_prompt(question: str, golden: str, generated: str) -> str:
    return OFFICIAL_JUDGE_BODY.format(question=question, generated=generated, golden=golden) + JUDGE_TRACE_TAIL


def paper_judge_prompt(question: str, golden: str, generated: str) -> str:
    return PAPER_JUDGE_BODY.format(question=question, response_1=golden, response_2=generated) + PAPER_JUDGE_TRACE_TAIL


def parse_paper_judge_output(out: Mapping[str, Any]) -> dict[str, str]:
    raw = out.get("verdict")
    if raw is None:
        raw = out.get("label") if out.get("label") is not None else out.get("answer", "")
    cleaned = str(raw).strip().strip("\"'").lower().rstrip(".!")
    if cleaned not in ("win", "lose"):
        raise ValueError(f"verdict must be Win or Lose, got {raw!r}")
    return {"reasoning": str(out.get("reasoning") or "").strip(), "verdict": cleaned}


def repo_judge_correct(row: Mapping[str, Any]) -> bool:
    return f"{REPO_JUDGE_TAG} correct]" in str(row.get("judge_reasoning") or "")


def parse_judge_output(out: Mapping[str, Any]) -> dict[str, str]:
    """Exact-label parser: upstream `"correct" in judgment` would also count "incorrect" as correct."""
    raw = out.get("verdict")
    if raw is None:
        raw = out.get("label") if out.get("label") is not None else out.get("answer", "")
    if isinstance(raw, bool):
        verdict = "correct" if raw else "incorrect"
    else:
        cleaned = str(raw).strip().strip("\"'").lower().rstrip(".!")
        if cleaned in ("correct", "yes", "true"):
            verdict = "correct"
        elif cleaned in ("incorrect", "no", "false", "wrong"):
            verdict = "incorrect"
        else:
            raise ValueError(f"verdict must be correct or incorrect, got {raw!r}")
    return {"reasoning": str(out.get("reasoning") or "").strip(), "verdict": verdict}


def _normalize(text: str) -> str:
    return " ".join(_NORM_RE.sub(" ", text.lower()).split())


def evidence_found(evidence_text: str, haystack: str, probe_words: int = 12) -> bool:
    """Utterance-level hit: the evidence turn's opening words appear verbatim (normalized) in the haystack."""
    words = _normalize(evidence_text).split()
    if not words:
        return False
    probe = " ".join(words[:probe_words])
    return probe in _normalize(haystack)


def meeting_turn_timestamps(start: datetime, texts: Sequence[str]) -> list[str]:
    """Monotonic per-utterance times advancing by speaking duration, so segmentation sees a realistic meeting."""
    stamps: list[str] = []
    cur = start
    for t in texts:
        stamps.append(cur.isoformat())
        cur += timedelta(seconds=max(MIN_TURN_SECONDS, len(t.split()) / WORDS_PER_SECOND))
    return stamps


def meeting_start(index: int) -> datetime:
    """Meeting N on the N-th weekday after the first meeting, all at the same hour."""
    day = FIRST_MEETING_AT
    for _ in range(index):
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    return day


def load_meetings_and_questions(raw: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[QuestionItem]]:
    """Split the release into ingestible meetings (speaker + text only) and questions (kept out of ingestion)."""
    meetings: OrderedDict[str, list[dict[str, str]]] = OrderedDict()
    questions: list[QuestionItem] = []
    for entry in raw["entries"]:
        sid, eid = str(entry["session_id"]), str(entry["entry_id"])
        speaker, text = str(entry["speaker_id"]).strip(), str(entry["transcript_message"])
        meetings.setdefault(sid, []).append({"id": eid, "speaker": speaker, "text": text})
        queries = json.loads((entry.get("metadata") or {}).get("queries") or "[]")
        for j, q in enumerate(queries):
            question = str(q["question"]).strip()
            questions.append(QuestionItem(
                qid=f"{eid}_q{j}",
                category=question_form(question),
                question=question,
                gold=str(q["answer"]).strip(),
                extra={
                    "meeting_id": sid,
                    "evidence": [{"meeting_id": sid, "entry_id": eid, "speaker": speaker, "text": text}],
                },
            ))
    return [{"meeting_id": k, "turns": v} for k, v in meetings.items()], questions


def stratified_sample(questions: Sequence[QuestionItem], cap: int) -> list[QuestionItem]:
    """Pilot sample: round-robin over question forms; within a form, round-robin over meetings."""
    by_form: dict[str, list[QuestionItem]] = defaultdict(list)
    for form in QUESTION_FORMS:
        per_meeting: OrderedDict[str, list[QuestionItem]] = OrderedDict()
        for q in questions:
            if q.category == form:
                per_meeting.setdefault(str(q.extra["meeting_id"]), []).append(q)
        lanes = list(per_meeting.values())
        depth = max((len(x) for x in lanes), default=0)
        by_form[form] = [lane[i] for i in range(depth) for lane in lanes if i < len(lane)]
    picked: list[QuestionItem] = []
    idx = 0
    while len(picked) < cap and any(idx < len(v) for v in by_form.values()):
        for form in QUESTION_FORMS:
            if idx < len(by_form[form]) and len(picked) < cap:
                picked.append(by_form[form][idx])
        idx += 1
    order = {q.qid: i for i, q in enumerate(questions)}
    return sorted(picked, key=lambda q: order[q.qid])


def compute_meetingqa_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Judge accuracy, token F1 and evidence recall, overall and per question form."""
    def stat(sub: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if not sub:
            return {"n": 0}
        n = len(sub)
        ev_prompt = sum(1 for r in sub if _row_evidence_hit(r, traced=False))
        ev_traced = sum(1 for r in sub if _row_evidence_hit(r, traced=True))
        return {
            "n": n,
            "correct": sum(1 for r in sub if r.get("correct")),
            "llm_judge_accuracy": round(100.0 * sum(1 for r in sub if r.get("correct")) / n, 2),
            "repo_judge_accuracy": round(100.0 * sum(1 for r in sub if repo_judge_correct(r)) / n, 2),
            "token_f1": round(100.0 * sum(float(r.get("f1") or 0.0) for r in sub) / n, 2),
            "evidence_recall_in_prompt": round(100.0 * ev_prompt / n, 2),
            "evidence_recall_traced": round(100.0 * ev_traced / n, 2),
        }

    by_form: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_form[str(r.get("category"))].append(r)
    return {
        "overall": stat(rows),
        "by_question_form": {k: stat(by_form[k]) for k in QUESTION_FORMS if k in by_form},
    }


def _row_evidence_hit(row: Mapping[str, Any], *, traced: bool) -> bool:
    ev = row.get("evidence") or []
    if not ev:
        return False
    if traced:
        pkg = row.get("context_package") or {}
        parts = [str(s.get("text") or "") for s in pkg.get("segments") or []]
        parts += [str(s.get("text") or "") for s in pkg.get("conflict_segments") or []]
        hay = "\n".join(parts) + "\n" + str(row.get("context_text") or "")
    else:
        hay = str(row.get("context_text") or "")
    return any(evidence_found(str(e.get("text") or ""), hay) for e in ev)


class MeetingQAHarness(BenchmarkHarness):
    suite_name = "meetingqa"
    per_case_subdirs = False
    # A meeting is one ~10K-char segment; a wider excerpt keeps the decisive utterance inside the prompt [initial].
    segment_render_chars = 4000

    def memory_types_for_preset(self, preset: Preset, *, mock: bool = False) -> dict[str, dict[str, Any]]:
        cfg = super().memory_types_for_preset(preset, mock=mock)
        if "mem0" in cfg:
            cfg["mem0"]["options"] = {**cfg["mem0"].get("options", {}),
                                      "custom_instructions": MEETING_EXTRACTION_INSTRUCTIONS}
        if "graphiti" in cfg:
            cfg["graphiti"]["options"] = {**cfg["graphiti"].get("options", {}),
                                          "custom_extraction_instructions": MEETING_EXTRACTION_INSTRUCTIONS}
        if "hindsight" in cfg:
            cfg["hindsight"]["options"] = {**cfg["hindsight"].get("options", {}),
                                           "context_label": MEETING_HINDSIGHT_CONTEXT}
        return cfg

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        data_file = _resolve_data_file()
        if not data_file.exists():
            data_file.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(RAW_URL, data_file)
        meetings, questions = load_meetings_and_questions(json.loads(data_file.read_text(encoding="utf-8")))
        if max_sessions is not None:
            # Smoke runs only: ingest a meeting prefix and keep the questions those meetings can answer.
            meetings = meetings[:max_sessions]
            kept = {m["meeting_id"] for m in meetings}
            questions = [q for q in questions if q.extra["meeting_id"] in kept]
        if max_questions is not None and max_questions < len(questions):
            questions = stratified_sample(questions, max_questions)
        return [EvalCase(case_id="meetingqa_pool", user_id=WORKSPACE_USER,
                         payload={"meetings": meetings}, questions=questions)]

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        meetings = case.payload["meetings"]
        if max_sessions is not None:
            meetings = meetings[:max_sessions]
        caller = k._caller(case.user_id)
        k.services.persons.patch(caller, "me", PersonPatchRequest(
            name=RECORDER_NAME, description="Records the team's meetings; never speaks in them."))
        person_ids: dict[str, str] = {}
        for mtg in meetings:
            for turn in mtg["turns"]:
                name = turn["speaker"]
                if name not in person_ids:
                    person_ids[name] = k.services.persons.create(
                        caller, PersonCreateRequest(name=name, description="Meeting participant"),
                    )["person"]["person_id"]

        items: list[dict[str, Any]] = []
        msg_total = 0
        for idx, mtg in enumerate(meetings):
            turns = mtg["turns"]
            stamps = meeting_turn_timestamps(meeting_start(idx), [t["text"] for t in turns])
            msgs = [{"id": t["id"], "role": "participant", "content": t["text"], "at": stamps[i],
                     "name": t["speaker"], "person_id": person_ids[t["speaker"]]}
                    for i, t in enumerate(turns)]
            msg_total += len(msgs)
            items.append(k._conversation(msgs, mtg["meeting_id"], mtg["meeting_id"], "transcript.ambient", None))
        for start in range(0, len(items), INGEST_BATCH_SIZE):
            res = k.add(items=items[start:start + INGEST_BATCH_SIZE], user_id=case.user_id)
            bad = [r for r in res if r.get("status") not in ("accepted", "updated", "duplicate")]
            assert not bad, f"MeetingQA ingest rejected items: {bad[:2]}"
        return {"meetings": len(items), "speakers": len(person_ids), "messages": msg_total}

    def answer_with_reasoning(self, gen: Generator, item: QuestionItem, context_text: str) -> tuple[str, str]:
        def parse(out: dict[str, Any], _: dict[str, Any]) -> dict[str, str]:
            if not isinstance(out.get("answer"), (str, int, float)):
                raise ValueError("answer must be a string")
            ans = str(out["answer"]).strip()
            if not ans:
                raise ValueError("answer must not be empty")
            return {"reasoning": str(out.get("reasoning") or "").strip(), "answer": ans}

        spec = PromptSpec(
            "bench.meetingqa_answer", ANSWER_STAGE, MEETINGQA_ANSWER_SYSTEM,
            lambda p: (
                f"# RETRIEVED MEETING MEMORIES\n{p['context']}\n\n"
                f"# QUESTION\n{p['question']}\n\n"
                "Execute the 5-step Chain-of-Thought in `reasoning`, then give the single best short answer in "
                "`answer` as strict JSON."
            ),
            parse,
            lambda p: {"reasoning": "mock", "answer": p["context"].splitlines()[0][:120] if p["context"] else "IDK"},
            0.0, 1500,
        )
        res = gen.run(spec, {"context": context_text, "question": item.question})
        return res["answer"], res.get("reasoning", "")

    def score_answer_with_reasoning(self, gen: Generator, item: QuestionItem, prediction: str) -> tuple[bool, str]:
        """Primary verdict from the paper judge; the repo judge verdict is kept in the trace for the second metric."""
        system = "You are an objective benchmark judge. Follow the task description strictly and return valid JSON only."
        lexical_ok = f1(prediction, item.gold) > 0.3
        paper = gen.run(PromptSpec(
            "bench.meetingqa_judge_paper", JUDGE_STAGE, system,
            lambda _: paper_judge_prompt(item.question, item.gold, prediction),
            lambda out, _: parse_paper_judge_output(out),
            lambda _: {"reasoning": "mock lexical overlap check", "verdict": "Win" if lexical_ok else "Lose"},
            0.0, 256,
        ), {})
        repo = gen.run(PromptSpec(
            "bench.meetingqa_judge_repo", JUDGE_STAGE, system,
            lambda _: official_judge_prompt(item.question, item.gold, prediction),
            lambda out, _: parse_judge_output(out),
            lambda _: {"reasoning": "mock lexical overlap check", "verdict": "correct" if lexical_ok else "incorrect"},
            0.0, 256,
        ), {})
        trace = (f"[paper_judge: {paper['verdict']}] {paper.get('reasoning', '')} || "
                 f"{REPO_JUDGE_TAG} {repo['verdict']}] {repo.get('reasoning', '')}")
        return paper["verdict"] == "win", trace

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        return self.score_answer_with_reasoning(gen, item, prediction)[0]

    def extra_report_fields(self, rows: Sequence[Mapping[str, Any]], run_dir: Path) -> dict[str, Any]:
        hyp_file = run_dir / "hypotheses.jsonl"
        hyp_lines = [json.dumps({"question_id": r["qid"], "question": r["question"], "golden_answer": r["gold"],
                                 "hypothesis": r["prediction"]}, ensure_ascii=False) for r in rows]
        hyp_file.write_text("\n".join(hyp_lines) + ("\n" if hyp_lines else ""), encoding="utf-8")
        out: dict[str, Any] = {"hypotheses_file": str(hyp_file), "official_meetingqa": compute_meetingqa_metrics(rows)}
        data_file = _resolve_data_file()
        if data_file.exists():
            sha = hashlib.sha256(data_file.read_bytes()).hexdigest()
            out["dataset_sha256"] = sha
            out["dataset_sha256_matches_official"] = sha == OFFICIAL_DATASET_SHA256
        return out


if __name__ == "__main__":
    standard_cli(MeetingQAHarness(), default_preset="fast_fusion_segments")
