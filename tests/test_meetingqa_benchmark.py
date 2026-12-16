"""MeetingQA adapter contract tests: official judge prompt, zero leakage, speaker attribution, timeline and metrics."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from benchmarks.meetingqa.runner import (
    MEETINGQA_ANSWER_SYSTEM,
    OFFICIAL_JUDGE_BODY,
    PAPER_JUDGE_BODY,
    RECORDER_NAME,
    MeetingQAHarness,
    compute_meetingqa_metrics,
    evidence_found,
    load_meetings_and_questions,
    meeting_start,
    meeting_turn_timestamps,
    official_judge_prompt,
    paper_judge_prompt,
    parse_judge_output,
    parse_paper_judge_output,
    repo_judge_correct,
    question_form,
    stratified_sample,
)
from tests.test_no_dotted_fields import DOTTED


def _raw_release() -> dict:
    def entry(sid: str, eid: str, speaker: str, text: str, queries: list | None = None) -> dict:
        return {"session_id": sid, "entry_id": eid, "speaker_id": speaker, "transcript_message": text,
                "metadata": {"queries": json.dumps(queries or [])}}

    return {"dataset_name": "fixture", "entries": [
        entry("meeting_Nova_1_aaaa", "aaaa_000", "Avery Stone", "Let's review the Nova pricing today."),
        entry("meeting_Nova_1_aaaa", "aaaa_001", "Bo Lee", "I think we should use a tiered pricing model.",
              [{"question": "Who suggested a tiered pricing model?", "answer": "Bo Lee",
                "search_query": "SECRET_QUERY", "search_participants": ""}]),
        entry("meeting_Nova_1_aaaa", "aaaa_002", "Avery Stone", "We're still waiting on the API keys from the client.",
              [{"question": "Who was responsible for getting the API keys?", "answer": "The client",
                "search_query": "api keys", "search_participants": ""},
               {"question": "What is the status of the API keys?", "answer": "Waiting on the client",
                "search_query": "status", "search_participants": ""}]),
        entry("meeting_Nova_2_bbbb", "bbbb_000", "Cy Park", "Training is scheduled for next week.",
              [{"question": "When was the training session scheduled for?", "answer": "Next week",
                "search_query": "training", "search_participants": ""}]),
        entry("meeting_Echo_1_cccc", "cccc_000", "Dee Ray", "Distractor meeting about Echo dashboards."),
    ]}


def test_official_judge_prompt_is_verbatim_and_parser_rejects_substring_trap():
    prompt = official_judge_prompt("Who?", "Bo Lee", "Bo Lee suggested it.")
    assert prompt.startswith(OFFICIAL_JUDGE_BODY.format(question="Who?", generated="Bo Lee suggested it.",
                                                        golden="Bo Lee"))
    assert 'Output only "correct" or "incorrect".' in prompt
    assert parse_judge_output({"verdict": "incorrect"})["verdict"] == "incorrect"
    assert parse_judge_output({"verdict": "Correct."})["verdict"] == "correct"
    assert parse_judge_output({"verdict": False})["verdict"] == "incorrect"
    with pytest.raises(ValueError, match="verdict"):
        parse_judge_output({"verdict": "partially correct"})


def test_paper_judge_prompt_is_appendix_d_verbatim():
    prompt = paper_judge_prompt("Who?", "Bo Lee", "Bo")
    assert prompt.startswith(PAPER_JUDGE_BODY.format(question="Who?", response_1="Bo Lee", response_2="Bo"))
    assert 'output "Win", otherwise "Lose"' in prompt
    assert parse_paper_judge_output({"verdict": "Win"})["verdict"] == "win"
    assert parse_paper_judge_output({"verdict": "LOSE."})["verdict"] == "lose"
    with pytest.raises(ValueError, match="Win or Lose"):
        parse_paper_judge_output({"verdict": "tie"})
    assert repo_judge_correct({"judge_reasoning": "[paper_judge: win] ok || [repo_judge: correct] ok"})
    assert not repo_judge_correct({"judge_reasoning": "[paper_judge: win] ok || [repo_judge: incorrect] no"})


def test_prompts_have_no_dotted_field_names():
    assert not DOTTED.findall(MEETINGQA_ANSWER_SYSTEM)


def test_meeting_excerpt_budget_is_suite_local():
    from benchmarks.base import BenchmarkHarness
    from benchmarks.longmemeval.runner import LongMemEvalHarness

    assert MeetingQAHarness.segment_render_chars > BenchmarkHarness.segment_render_chars == 2000
    assert LongMemEvalHarness.segment_render_chars == 2000 and LongMemEvalHarness.segment_render_count == 4


def test_loader_keeps_questions_out_of_ingested_payload():
    meetings, questions = load_meetings_and_questions(_raw_release())
    assert [m["meeting_id"] for m in meetings] == ["meeting_Nova_1_aaaa", "meeting_Nova_2_bbbb", "meeting_Echo_1_cccc"]
    assert [q.qid for q in questions] == ["aaaa_001_q0", "aaaa_002_q0", "aaaa_002_q1", "bbbb_000_q0"]
    assert questions[1].extra["evidence"][0]["speaker"] == "Avery Stone"
    payload = json.dumps(meetings)
    for leaked in ("SECRET_QUERY", "The client", "queries", "Who suggested", "metadata"):
        assert leaked not in payload
    assert set(meetings[0]["turns"][0]) == {"id", "speaker", "text"}


def test_question_form_and_stratified_sample_cover_every_form():
    assert question_form("Who is leading?") == "who"
    assert question_form("When is it due?") == "when"
    assert question_form("Can we ship?") == "other"
    _, questions = load_meetings_and_questions(_raw_release())
    picked = stratified_sample(questions, 3)
    assert {q.category for q in picked} == {"who", "what", "when"}
    assert [q.qid for q in picked] == sorted(q.qid for q in picked)


def test_neutral_timeline_is_monotonic_and_skips_weekends():
    stamps = [datetime.fromisoformat(s) for s in meeting_turn_timestamps(meeting_start(0), ["a b c", "x " * 50])]
    assert stamps == sorted(stamps) and (stamps[1] - stamps[0]).total_seconds() == 3.0
    assert meeting_start(0).weekday() == 0
    assert meeting_start(5).weekday() == 0 and (meeting_start(5) - meeting_start(0)).days == 7


def test_evidence_recall_matches_normalized_utterance():
    ev = "Ah, yeah, the API keys, we're still waiting on those from the client, but I've got a call in."
    assert evidence_found(ev, "[10:02] Mei Lin: ah yeah the API keys -- we're still waiting on those from the client")
    assert not evidence_found(ev, "Mei Lin is waiting on API keys.")
    rows = [
        {"category": "who", "correct": True, "f1": 1.0, "evidence": [{"text": "Bo said tiered pricing now"}],
         "judge_reasoning": "[paper_judge: win] x || [repo_judge: correct] y",
         "context_text": "Bo: bo said tiered pricing now.", "context_package": {}},
        {"category": "when", "correct": False, "f1": 0.0, "evidence": [{"text": "Training next week ok"}],
         "context_text": "nothing", "context_package": {"segments": [{"text": "Cy: Training next week, ok?"}]}},
    ]
    m = compute_meetingqa_metrics(rows)
    assert m["overall"]["llm_judge_accuracy"] == 50.0
    assert m["overall"]["repo_judge_accuracy"] == 50.0
    assert m["overall"]["evidence_recall_in_prompt"] == 50.0
    assert m["overall"]["evidence_recall_traced"] == 100.0
    assert list(m["by_question_form"]) == ["who", "when"]


def test_mock_run_ingests_speakers_as_people_and_writes_artifacts(tmp_path: Path, monkeypatch):
    data = tmp_path / "meeting_qa_raw.json"
    data.write_text(json.dumps(_raw_release()), encoding="utf-8")
    monkeypatch.setenv("KRISTAL_MEETINGQA_DATA", str(data))
    harness = MeetingQAHarness()
    res = harness.run(preset_name="mem0", config_path=None, out_dir=tmp_path / "run", workers=1,
                      mock=True, keep_sqlite=True)
    run_dir = Path(res["run_dir"])
    rows = [json.loads(x) for x in (run_dir / "predictions.jsonl").read_text().splitlines() if x.strip()]
    assert len(rows) == 4
    assert (run_dir / "hypotheses.jsonl").exists() and (run_dir / "wrong_cases").is_dir()
    report = json.loads((run_dir / "report.json").read_text())
    assert report["ingest"][0]["meetings"] == 3 and report["ingest"][0]["speakers"] == 4
    assert report["official_meetingqa"]["overall"]["n"] == 4
    assert report["dataset_sha256_matches_official"] is False
    assert RECORDER_NAME == "Meeting Recorder"


def test_call_meter_rate_limits_embedding_and_rerank(tmp_path: Path):
    from benchmarks.base import PRESETS, CallMeter, SlidingRateLimiter

    harness = MeetingQAHarness()
    k = harness.open_kristal(tmp_path / "m", PRESETS["mem0"], None, mock=True)
    try:
        limiter = SlidingRateLimiter(max_rpm=120, max_tpm=100000)
        meter = CallMeter(limiter)
        meter.attach(k)
        ret = k.services.ctx.retrieval
        assert ret is not None and ret.embed_timeout >= 90.0 and ret.rerank_timeout >= 90.0
        ret.embedder.embed(["pricing model"])
        ret.reranker.score("who suggested pricing?", ["Bo Lee suggested tiered pricing."])
        assert len(limiter._window) == 2
    finally:
        k.close()

