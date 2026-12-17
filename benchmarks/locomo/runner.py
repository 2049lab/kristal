"""LoCoMo（ACL 2024）多切面评测适配器：双人跨月长程多会话对话 QA。"""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, QuestionItem, standard_cli
from kristal import Kristal
from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest

DATA_FILE = DATA_DIR / "locomo10.json"
URL = "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json"
CATEGORIES = {1: "multi_hop", 2: "temporal", 3: "open_domain", 4: "single_hop"}


def _sessions_of(conv: dict[str, Any]) -> list[tuple[str, datetime, list[dict[str, Any]]]]:
    out = []
    for k, turns in conv.items():
        if k.startswith("session_") and not k.endswith("date_time") and isinstance(turns, list):
            when = datetime.strptime(conv[f"{k}_date_time"], "%I:%M %p on %d %B, %Y").replace(tzinfo=timezone.utc)
            out.append((k, when, turns))
    return sorted(out, key=lambda x: int(x[0].split("_")[1]))


def _turn_text(turn: dict[str, Any]) -> str:
    t = turn.get("text", "")
    return f"{t} [shared an image: {turn['blip_caption']}]" if turn.get("blip_caption") else t


class LoCoMoHarness(BenchmarkHarness):
    suite_name = "locomo"

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        if not DATA_FILE.exists():
            DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(URL, DATA_FILE)
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if max_cases is not None:
            raw = raw[:max_cases]
        cases: list[EvalCase] = []
        for idx, item in enumerate(raw):
            conv = item["conversation"]
            all_sess = _sessions_of(conv)
            kept_sess = all_sess[:max_sessions] if max_sessions is not None else all_sess
            kept_dia_ids = {t.get("dia_id") for _, _, turns in kept_sess for t in turns if t.get("dia_id")}

            dia_map = {
                t["dia_id"]: {"dia_id": t["dia_id"], "session": sk, "date_time": conv[f"{sk}_date_time"],
                              "speaker": t["speaker"], "text": t["text"],
                              **({"blip_caption": t["blip_caption"]} if t.get("blip_caption") else {})}
                for sk, _, turns in kept_sess for t in turns if t.get("dia_id")
            }
            q_items: list[QuestionItem] = []
            for q_idx, q in enumerate(item["qa"]):
                cat = q.get("category")
                if cat not in CATEGORIES:
                    continue
                ev = q.get("evidence") or []
                if max_sessions is not None and ev and not all(e in kept_dia_ids for e in ev):
                    continue
                q_items.append(QuestionItem(
                    qid=f"locomo_{idx}_q{q_idx}",
                    category=CATEGORIES[cat],
                    question=str(q["question"]),
                    gold=str(q["answer"]),
                    extra={"evidence": [dia_map.get(e, {"dia_id": e}) for e in ev]},
                ))
            if max_questions is not None:
                q_items = q_items[:max_questions]
            cases.append(EvalCase(
                case_id=f"conv_{idx}",
                user_id=f"locomo_u_{idx}",
                payload={"speaker_a": conv["speaker_a"], "speaker_b": conv["speaker_b"], "sessions": kept_sess},
                questions=q_items,
            ))
        return cases

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        p = case.payload
        a, b = p["speaker_a"], p["speaker_b"]
        caller = k._caller(case.user_id)
        k.services.persons.patch(caller, "me", PersonPatchRequest(name=a))
        pid = k.services.persons.create(caller, PersonCreateRequest(name=b))["person"]["person_id"]
        sess_list = p["sessions"][:max_sessions] if max_sessions is not None else p["sessions"]
        msg_total = 0
        for key, when, turns in sess_list:
            msgs = [
                {
                    "id": t.get("dia_id") or f"{key}_{i}",
                    "role": "user" if t["speaker"] == a else "participant",
                    "content": _turn_text(t),
                    "at": (when + timedelta(seconds=10 * i)).isoformat(),
                    **({} if t["speaker"] == a else {"name": b, "person_id": pid}),
                }
                for i, t in enumerate(turns)
            ]
            msg_total += len(msgs)
            k.add(msgs, user_id=case.user_id, subtype="transcript.ambient",
                  external_id=f"{case.case_id}_{key}", thread_id=f"{case.case_id}_{key}")
        return {"sessions": len(sess_list), "messages": msg_total}


if __name__ == "__main__":
    standard_cli(LoCoMoHarness())
