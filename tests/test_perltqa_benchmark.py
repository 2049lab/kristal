"""PerLTQA (ZH) adapter contract tests: date parsing, zero leakage, anchor MAP, and native facet mock run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.perltqa.runner import (
    PERLTQA_ANSWER_SYSTEM,
    PerLTQAHarness,
    anchor_precision,
    compute_perltqa_metrics,
    extract_anchor_strings,
    parse_perltqa_judge,
    parse_zh_time,
)
from tests.test_no_dotted_fields import DOTTED


def _fixture_files(tmp_path: Path) -> Path:
    mem = [
        {
            "profile": {
                "Protagonist": "林晓峰",
                "Gender": "男",
                "Nickname": "阿峰",
                "Title": "架构师",
                "Age": 31,
                "Occupation": "分布式系统工程师",
                "Hobbies": "徒步、围棋",
            },
            "profile_description": "林晓峰是一名热爱围棋与户外徒步的工程师。",
            "social_relationship": {
                "0_0": {
                    "Supporting Characters": "林晓雨",
                    "Relationship": "妹妹",
                    "Description": "林晓峰的妹妹，在医院担任儿科医生。",
                }
            },
            "events": {
                "0_0_0": {
                    "content": "林晓峰与妹妹林晓雨在2022年5月31日前往杭州西湖徒步，并在湖畔茶馆下围棋。",
                    "summary": "西湖徒步下棋",
                    "Characters": ["SECRET_CHAR_ID_0_0"],
                    "Creation Time": "2022年5月31日",
                    "Last Accessed Time": "SECRET_ACCESS_TIME",
                    "Theme": "周末户外徒步",
                }
            },
            "dialogues": {
                "0_0_0#0": {
                    "events": "0_0_0",
                    "contents": {
                        "2022年5月31日 下午3点": [
                            "林晓峰:晓雨，今天西湖徒步真舒服！",
                            "林晓雨:是呀哥，待会我们去湖畔茶馆下一盘围棋吧。",
                        ]
                    },
                }
            },
        }
    ]
    qa = [
        {
            "林晓峰": {
                "profile": [
                    {
                        "Question": "林晓峰的头衔是什么？",
                        "Answer": "林晓峰的头衔是架构师。",
                        "Reference Memory": "Title",
                        "Memory Anchors": [{"架构师": [-1, -1]}],
                    }
                ],
                "social_relationship": {
                    "0_0": [
                        {
                            "Question": "林晓峰的妹妹是谁？",
                            "Answer": "林晓雨",
                            "Reference Memory": "['0_0']",
                            "Memory Anchors": [{"林晓雨": [-1, -1]}],
                        }
                    ]
                },
                "events": {
                    "0_0_0": [
                        {
                            "Question": "林晓峰和林晓雨哪一天去杭州西湖徒步？",
                            "Answer": "2022年5月31日",
                            "Reference Memory": "['0_0_0']",
                            "Memory Anchors": [{"2022年5月31日": [9, 19]}, {"杭州西湖": [22, 26]}],
                        }
                    ]
                },
                "dialogues": {
                    "0_0_0#0": [
                        {
                            "Question": "林晓雨提议徒步后去哪里下围棋？",
                            "Answer": "湖畔茶馆",
                            "Reference Memory": "['0_0_0#0']",
                            "Memory Anchors": [{"湖畔茶馆": [10, 14]}],
                        }
                    ]
                },
            }
        }
    ]
    (tmp_path / "perltmem.json").write_text(json.dumps(mem, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "perltqa.json").write_text(json.dumps(qa, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_parse_zh_time_preserves_month_end_days_and_handles_partial_years():
    dt31 = parse_zh_time("2022年5月31日 下午3点15")
    assert (dt31.year, dt31.month, dt31.day, dt31.hour, dt31.minute) == (2022, 5, 31, 15, 15)
    dt_ym = parse_zh_time("2019年11月")
    assert (dt_ym.year, dt_ym.month) == (2019, 11)
    dt_y = parse_zh_time("1961年某天晚上")
    assert dt_y.year == 1961
    dt_bce = parse_zh_time("公元前73年", fallback_idx=3)
    assert dt_bce.year == 2022 and dt_bce.day == 4


def test_prompts_have_no_dotted_field_names_and_judge_parser_is_strict():
    assert not DOTTED.findall(PERLTQA_ANSWER_SYSTEM)
    assert parse_perltqa_judge({"label": "CORRECT", "reasoning": "ok"})["label"] == "CORRECT"
    assert parse_perltqa_judge({"label": "wrong."})["label"] == "WRONG"
    with pytest.raises(ValueError, match="CORRECT or WRONG"):
        parse_perltqa_judge({"label": "partially"})


def test_anchor_map_and_category_macro_metrics():
    anchors = extract_anchor_strings([{"美国亚利桑那州": [20, 26]}, {"大峡谷": [28, 30]}])
    assert anchors == ["美国亚利桑那州", "大峡谷"]
    assert anchor_precision("他们去了美国亚利桑那州旅游", anchors) == 0.5
    rows = [
        {"case_id": "c0", "category": "profile", "correct": True, "f1": 1.0,
         "prediction": "架构师", "memory_anchors": ["架构师"]},
        {"case_id": "c0", "category": "events", "correct": False, "f1": 0.5,
         "prediction": "杭州", "memory_anchors": ["杭州", "西湖"]},
    ]
    m = compute_perltqa_metrics(rows)
    assert m["overall"]["llm_judge_accuracy"] == 50.0
    assert m["overall"]["anchor_map"] == 75.0
    assert m["category_macro_accuracy"] == 50.0


def test_loader_strips_qa_and_internal_ids_and_mock_run_completes(tmp_path: Path, monkeypatch):
    d = _fixture_files(tmp_path)
    monkeypatch.setenv("KRISTAL_PERLTQA_DIR", str(d))
    harness = PerLTQAHarness()
    cases = harness.load_cases()
    assert len(cases) == 1 and len(cases[0].questions) == 4
    payload_str = json.dumps(cases[0].payload, ensure_ascii=False)
    for leaked in ("SECRET_CHAR_ID_0_0", "SECRET_ACCESS_TIME", "Memory Anchors", "Reference Memory", "0_0_0#0"):
        assert leaked not in payload_str

    res = harness.run(preset_name="zh_hybrid_segments", config_path=None, out_dir=tmp_path / "run",
                      workers=1, mock=True, keep_sqlite=True)
    run_dir = Path(res["run_dir"])
    rows = [json.loads(x) for x in (run_dir / "predictions.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) == 4
    assert all("memory_anchors" in r and "protagonist" in r for r in rows)
    assert (run_dir / "hypotheses.jsonl").exists()
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["official_perltqa"]["overall"]["n"] == 4
    assert report["dataset_sha256_matches_official"] is False
