"""LongMemEval-S 评测适配器契约单测：官方分题型 Judge 提示词、时序升序与防跨夜漂移、零底稿泄漏、断点免重摄取与产物留痕。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from benchmarks.base import render_context_package
from benchmarks.longmemeval.runner import (
    LONGMEMEVAL_ANSWER_SYSTEM,
    OFFICIAL_QUESTION_TYPES,
    LongMemEvalHarness,
    _extract_dataset_evidence,
    _official_judge_prompt,
    _parse_judge_output,
    _parse_lme_date,
    _turn_timestamps,
    compute_official_longmemeval_metrics,
)
from tests.test_no_dotted_fields import DOTTED


def test_official_judge_prompts_preserve_all_five_evaluate_qa_rubrics():
    q, g, p = "How many days passed?", "18 days", "19 days passed."

    t_prompt = _official_judge_prompt("temporal-reasoning", q, g, p, abstention=False)
    assert "equivalent to the correct answer" in t_prompt
    assert "In addition, do not penalize off-by-one errors for the number of days" in t_prompt

    u_prompt = _official_judge_prompt("knowledge-update", "PB time?", "25:50", "Previously 27:00, now 25:50.", False)
    assert "equivalent to the correct answer" in u_prompt
    assert "contains some previous information along with an updated answer" in u_prompt

    p_prompt = _official_judge_prompt("single-session-preference", "Resources?", "Prefer Premiere Pro", "Try Premiere Pro", False)
    assert "rubric for desired personalized response" in p_prompt
    assert "recalls and utilizes the user's personal information correctly" in p_prompt

    m_prompt = _official_judge_prompt("multi-session", "How many?", "3", "3 items", False)
    assert "only contains a subset of the information required by the answer, answer no" in m_prompt

    a_prompt = _official_judge_prompt("temporal-reasoning", "When?", "Not mentioned", "You never mentioned this.", abstention=True)
    assert "unanswerable question, an explanation, and a response from a model" in a_prompt
    assert "do not penalize off-by-one" not in a_prompt

    assert _parse_judge_output({"reasoning": "Matches gold.", "verdict": "YES."}) == {
        "reasoning": "Matches gold.", "verdict": "yes",
    }
    assert _parse_judge_output({"verdict": False}) == {"reasoning": "", "verdict": "no"}
    with pytest.raises(ValueError, match="verdict"):
        _parse_judge_output({"verdict": "maybe"})


def test_answer_prompt_has_no_dotted_field_names():
    assert not DOTTED.findall(LONGMEMEVAL_ANSWER_SYSTEM)


def test_turn_timestamps_never_cross_midnight_on_late_long_sessions():
    late = _parse_lme_date("2023/05/30 (Tue) 23:55")
    assert late == datetime(2023, 5, 30, 23, 55, tzinfo=timezone.utc)
    stamps = _turn_timestamps(late, 132)
    assert len(stamps) == 132
    parsed = [datetime.fromisoformat(s) for s in stamps]
    assert parsed == sorted(parsed)
    assert all(dt.date() == late.date() for dt in parsed)


def test_segment_ranking_and_keyword_excerpting_prioritize_top_scored_evidence():
    long_body = ("Greeting line.\n" * 150) + "Shift table: Admon is assigned 8 am - 4 pm Day Shift on Sundays.\n" + ("Bye.\n" * 40)
    pkg = {
        "sections": [{
            "memory_type": "mem0",
            "memories": [{
                "score": 0.95,
                "data": {"hits": [
                    {"text": "Old noisy fact", "score": 0.12, "segments": ["seg_old"]},
                    {"text": "GM shift rotation sheet", "score": 0.95, "segments": ["seg_recent"],
                     "corroborated_by": ["mem0", "hindsight"]},
                ]},
            }],
        }],
        "segments": [
            {"segment_id": "seg_old", "time_range": ["2022-12-01T09:00:00+00:00", ""], "title": "Old", "text": "Old chat"},
            {"segment_id": "seg_recent", "time_range": ["2023-05-24T02:46:00+00:00", ""], "title": "Shifts", "text": long_body},
        ],
    }
    rendered = render_context_package(
        pkg, include_segments=True, query="What was the rotation for Admon on a Sunday?",
        max_segments=1, max_segment_chars=600,
    )
    assert "Shifts" in rendered and "Old chat" not in rendered
    assert "Admon is assigned 8 am - 4 pm Day Shift on Sundays" in rendered


def test_official_metrics_compute_both_overall_and_six_task_macro_average():
    rows = [
        {"qid": "q1", "question_type": "single-session-user", "category": "single-session-user", "abstention": False, "correct": True},
        {"qid": "q2_abs", "question_type": "single-session-user", "category": "abstention", "abstention": True, "correct": False},
        {"qid": "q3", "question_type": "temporal-reasoning", "category": "temporal-reasoning", "abstention": False, "correct": True},
    ]
    m = compute_official_longmemeval_metrics(rows)
    assert m["overall_accuracy"] == 66.67
    # single-session-user = 50.0%, temporal-reasoning = 100.0% -> macro average = 75.0%
    assert m["task_averaged_accuracy"] == 75.0
    assert m["answerable"] == {"n": 2, "correct": 2, "accuracy": 100.0}
    assert m["abstention"] == {"n": 1, "correct": 0, "accuracy": 0.0}


def test_synthetic_end_to_end_ingest_sort_no_leak_wrong_cases_and_checkpoint_resume(tmp_path: Path, monkeypatch):
    synthetic_entries: list[dict[str, Any]] = []
    for idx, qtype in enumerate((*OFFICIAL_QUESTION_TYPES, "single-session-user")):
        is_abs = idx == len(OFFICIAL_QUESTION_TYPES)
        qid = f"syn_{idx}_abs" if is_abs else f"syn_{idx}"
        # 故意将较晚的更新会话放在 haystack 前面，验证适配器按时间升序重排且剔除 has_answer
        synthetic_entries.append({
            "question_id": qid,
            "question_type": qtype,
            "question": f"What is my status for {qtype}?",
            "question_date": "2023/06/01 (Thu) 10:00",
            "answer": "You did not mention this." if is_abs else "Updated status alpha",
            "answer_session_ids": ["s_late"],
            "haystack_session_ids": ["s_late", "s_early"],
            "haystack_dates": ["2023/05/25 (Thu) 23:55", "2023/05/10 (Wed) 09:00"],
            "haystack_sessions": [
                [
                    {"role": "user", "content": "My latest status is alpha.", "has_answer": not is_abs},
                    {"role": "assistant", "content": "Noted your alpha update."},
                ],
                [
                    {"role": "user", "content": "My initial status was beta.", "has_answer": False},
                    {"role": "assistant", "content": "Got it."},
                ],
            ],
        })

    fake_data = tmp_path / "synthetic_lme.json"
    fake_data.write_text(json.dumps(synthetic_entries, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr("benchmarks.longmemeval.runner.DATA_FILE", fake_data)

    harness = LongMemEvalHarness()
    cases = harness.load_cases(max_cases=7)
    assert len(cases) == 7
    assert {c.questions[0].category for c in cases} == {*OFFICIAL_QUESTION_TYPES, "abstention"}

    first_sessions = cases[0].payload["sessions"]
    # 验证已按日期升序排列（s_early 在前，s_late 在后）且 payload 中无 has_answer 键
    assert [s[0] for s in first_sessions] == ["s_early", "s_late"]
    assert all("has_answer" not in turn for _, _, turns in first_sessions for turn in turns)
    # 评测后审计所需的标准证据保留在 QuestionItem.extra["evidence"] 中
    assert cases[0].questions[0].extra["evidence"][0]["session_id"] == "s_late"
    assert _extract_dataset_evidence(synthetic_entries[-1])[0]["note"] == "answer_session_reference"

    out_dir = tmp_path / "run_out"
    res1 = harness.run(preset_name="mem0", out_dir=out_dir, max_cases=2, workers=1, mock=True)
    assert len(res1["rows"]) == 2
    assert len(res1["report"]["ingest"]) == 2
    assert (out_dir / "predictions.jsonl").exists()
    assert (out_dir / "hypotheses.jsonl").exists()
    assert (out_dir / "report.json").exists()
    assert (out_dir / "wrong_cases").is_dir()
    # per_case_subdirs=False：不在顶层生成逐题空子目录
    assert not (out_dir / cases[0].case_id).exists()

    wrong_files = sorted((out_dir / "wrong_cases").glob("*.jsonl"))
    wrong_count = sum(1 for r in res1["rows"] if not r["correct"])
    assert len(wrong_files) == wrong_count
    if wrong_files:
        records = [json.loads(ln) for ln in wrong_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        rtypes = [r["record_type"] for r in records]
        assert rtypes[0] == "1_overview" and rtypes[1] == "2_answer_cot_reasoning"
        assert records[0]["dataset_evidence"]
        assert records[1]["answer_reasoning"] == "mock"

    # 断点续跑扩到 3 题：前 2 个已完成 case 必须跳过 ingest，仅摄取新增的第 3 个 case
    res2 = harness.run(preset_name="mem0", out_dir=out_dir, max_cases=3, workers=1, mock=True)
    assert len(res2["rows"]) == 3
    assert [x["case_id"] for x in res2["report"]["ingest"]] == [cases[2].case_id]


def test_parallel_case_workers_and_max_sessions_never_leak_ground_truth(tmp_path: Path, monkeypatch):
    entries = [
        {
            "question_id": f"par_{i}",
            "question_type": "multi-session",
            "question": f"Question number {i}?",
            "question_date": "2023/06/01 (Thu) 10:00",
            "answer": f"secret_gold_{i}",
            "answer_session_ids": ["s_second"],
            "haystack_session_ids": ["s_first", "s_second"],
            "haystack_dates": ["2023/05/01 (Mon) 09:00", "2023/05/10 (Wed) 09:00"],
            "haystack_sessions": [
                [{"role": "user", "content": f"First session {i}.", "has_answer": False}],
                [{"role": "user", "content": f"Second session {i}.", "has_answer": True}],
            ],
        }
        for i in range(3)
    ]
    fake_data = tmp_path / "par_lme.json"
    fake_data.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("KRISTAL_LONGMEMEVAL_DATA", str(fake_data))

    harness = LongMemEvalHarness()
    # max_sessions 仅按原始前缀切片，绝不偷看 answer_session_ids 将 s_second 提上来
    sliced = harness.load_cases(max_sessions=1)
    assert [s[0] for s in sliced[0].payload["sessions"]] == ["s_first"]
    payload_dump = json.dumps(sliced[0].payload)
    assert "secret_gold_" not in payload_dump
    assert "has_answer" not in payload_dump
    assert "answer_session_ids" not in payload_dump

    par_out = tmp_path / "par_out"
    res = harness.run(preset_name="mem0", out_dir=par_out, case_workers=2, workers=1, mock=True)
    assert [r["qid"] for r in res["rows"]] == ["par_0", "par_1", "par_2"]
    assert not (par_out / "_work").exists()
    assert res["report"]["case_workers"] == 2
    assert "dataset_sha256" in res["report"]
    assert res["report"]["dataset_sha256_matches_official"] is False
