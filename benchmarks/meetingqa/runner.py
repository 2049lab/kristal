"""MeetingQA（AssoMem, ICLR 2026）评测适配器：跨 50 场多人产品/研发会议转写的记忆问答。

适配映射：
- 每场会议（`session_id`）映射为一条标准的 `conversation/transcript.meeting`；
- 多位参会人（`speaker_id`）自动注册为 Kristal 的 `Person` 卡片，确保观察层切段与外部记忆框架保留清晰发言人归属；
- 评分采用官方 `evaluation/generation_metrics.py` 的评委逻辑及词级 F1。
"""

from __future__ import annotations

import json
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, QuestionItem, standard_cli
from kristal import Kristal
from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest

RAW_FILE = DATA_DIR / "meetingqa" / "meeting_qa_raw.json"
RAW_URL = "https://raw.githubusercontent.com/facebookresearch/AssoMem/main/dataset/MeetingQA/meeting_qa_raw.json"


class MeetingQAHarness(BenchmarkHarness):
    suite_name = "meetingqa"

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        if not RAW_FILE.exists():
            RAW_FILE.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(RAW_URL, RAW_FILE)
        raw = json.loads(RAW_FILE.read_text(encoding="utf-8"))
        entries = raw["entries"]

        by_session: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        for e in entries:
            by_session.setdefault(e["session_id"], []).append(e)

        session_ids = list(by_session.keys())
        if max_sessions is not None:
            with_qa = [sid for sid in session_ids if any(e.get("qa_pairs") for e in by_session[sid])]
            without_qa = [sid for sid in session_ids if sid not in set(with_qa)]
            session_ids = (with_qa + without_qa)[:max_sessions]
        kept_set = set(session_ids)

        q_items: list[QuestionItem] = []
        for sid in session_ids:
            project = sid.split("_")[1] if "_" in sid else "meeting"
            for e in by_session[sid]:
                for idx, qa in enumerate(e.get("qa_pairs") or []):
                    q_items.append(QuestionItem(
                        qid=f"{e['entry_id']}_q{idx}",
                        category=f"project_{project}",
                        question=str(qa["question"]),
                        gold=str(qa["answer"]),
                    ))
        if max_questions is not None:
            q_items = q_items[:max_questions]

        # 只向记忆系统传递纯转写字段（session_id, entry_id, speaker_id, transcript_message），剥离 qa_pairs
        meetings = [
            {
                "session_id": sid,
                "turns": [
                    {"id": e["entry_id"], "speaker": e["speaker_id"], "text": e["transcript_message"]}
                    for e in by_session[sid]
                ],
            }
            for sid in session_ids if sid in kept_set
        ]
        return [EvalCase(
            case_id="meeting_corpus",
            user_id="meetingqa_workspace",
            payload={"meetings": meetings},
            questions=q_items,
        )]

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        meetings = case.payload["meetings"]
        if max_sessions is not None:
            meetings = meetings[:max_sessions]
        caller = k._caller(case.user_id)
        speaker_pids: dict[str, str] = {}
        primary_speaker: str | None = None
        base_time = datetime(2025, 3, 1, 9, 0, tzinfo=timezone.utc)
        msg_total = 0

        for m_idx, mtg in enumerate(meetings):
            when = base_time + timedelta(days=m_idx)
            msgs = []
            for t_idx, turn in enumerate(mtg["turns"]):
                sp = turn["speaker"]
                if primary_speaker is None:
                    primary_speaker = sp
                    k.services.persons.patch(caller, "me", PersonPatchRequest(name=sp, description="Meeting host"))
                elif sp != primary_speaker and sp not in speaker_pids:
                    pid = k.services.persons.create(
                        caller, PersonCreateRequest(name=sp, description="Meeting participant")
                    )["person"]["person_id"]
                    speaker_pids[sp] = pid

                is_me = sp == primary_speaker
                msgs.append({
                    "id": turn["id"],
                    "role": "user" if is_me else "participant",
                    "content": turn["text"],
                    "at": (when + timedelta(seconds=15 * t_idx)).isoformat(),
                    **({} if is_me else {"name": sp, "person_id": speaker_pids[sp]}),
                })
            msg_total += len(msgs)
            k.add(
                msgs, user_id=case.user_id, subtype="transcript.meeting",
                external_id=mtg["session_id"], thread_id=mtg["session_id"],
            )
        return {"meetings": len(meetings), "speakers": len(speaker_pids) + (1 if primary_speaker else 0),
                "messages": msg_total}


if __name__ == "__main__":
    standard_cli(MeetingQAHarness())
