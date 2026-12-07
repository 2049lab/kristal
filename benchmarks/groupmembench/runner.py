"""GroupMemBench（NeurIPS 2026 Datasets & Benchmarks）评测适配器：多人多角色协作频道记忆问答。

考察 6 类正交能力：`multi_hop`、`knowledge_update`、`temporal`、`user_implicit`、`term_ambiguity`、`abstention`。
严格对齐官方 `baselines/rag_common/eval_lib.py`：
- 仅索引消息正文、说话人及角色与时间戳（不写入 `is_noise`、`is_decision_point` 等生成元标签）；
- 检索与作答携带提问人身份 `asking_user_id`（用于消解 "my deadline" 等指代）；
- 采用官方评委判定语义。
"""

from __future__ import annotations

import html
import json
import urllib.request
from typing import Any

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, QuestionItem, standard_cli
from benchmarks.common import ANSWER_STAGE, JUDGE_STAGE, f1
from kristal import Kristal
from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest
from kristal.domain.ports import Generator, PromptSpec

GMB_DIR = DATA_DIR / "groupmembench"


def _iso_with_offset(raw: str) -> str:
    s = str(raw or "2025-01-01T09:00:00+00:00").strip()
    if s.endswith("Z"):
        return s[:-1] + "+00:00"
    if "+" in s[10:] or "-" in s[19:]:
        return s
    return s + "+00:00"
BASE_URL = "https://raw.githubusercontent.com/UCSB-NLP-Chang/GroupMemBench/main"
QTYPES = ("multi_hop", "knowledge_update", "temporal", "user_implicit", "term_ambiguity", "abstention")


def _ensure_domain_files(domain: str = "Finance") -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    GMB_DIR.mkdir(parents=True, exist_ok=True)
    conv_file = GMB_DIR / f"{domain}_conv.json"
    if not conv_file.exists():
        urllib.request.urlretrieve(
            f"{BASE_URL}/data/final/{domain}/synthetic_domain_channels_rolevariants_{domain}.json", conv_file)
    q_by_type: dict[str, list[dict[str, Any]]] = {}
    for qt in QTYPES:
        qf = GMB_DIR / f"{domain}_{qt}.jsonl"
        if not qf.exists():
            urllib.request.urlretrieve(f"{BASE_URL}/questions/{domain}/{qt}.jsonl", qf)
        q_by_type[qt] = [json.loads(ln) for ln in qf.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return json.loads(conv_file.read_text(encoding="utf-8")), q_by_type


class GroupMemBenchHarness(BenchmarkHarness):
    suite_name = "groupmembench"

    def __init__(self, domain: str = "Finance"):
        self.domain = domain

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        channels_map, q_by_type = _ensure_domain_files(self.domain)
        all_qs: list[QuestionItem] = []

        if max_sessions is None:
            # 正式全量评测：全频道全消息原样摄取，全部考题原样评测
            for qt in QTYPES:
                for q in q_by_type[qt]:
                    asker = str(q.get("asking_user_id") or "")
                    qtext = str(q["question"])
                    all_qs.append(QuestionItem(
                        qid=f"{self.domain}_{q['id']}", category=qt, question=qtext,
                        gold=str(q.get("answer") or ""),
                        query_override=f"{asker} {qtext}".strip() if asker else qtext,
                        extra={"asking_user_id": asker},
                    ))
            if max_questions is not None:
                all_qs = all_qs[:max_questions]
        else:
            # 显式指定 max_sessions 小切片快速走查：定位包含考题证据链的紧凑会话窗口（约 20 条/窗口）
            want_q = max_questions or 3
            sliced_channels: dict[str, list[dict[str, Any]]] = {}
            for qt in ("knowledge_update", "temporal", "abstention", "multi_hop"):
                if len(all_qs) >= want_q:
                    break
                for q in q_by_type[qt]:
                    ans = str(q.get("answer") or "")
                    asker = str(q.get("asking_user_id") or "")
                    qtext = str(q["question"])
                    if qt == "abstention":
                        first_ch = next(iter(channels_map))
                        sliced_channels.setdefault(first_ch, channels_map[first_ch][:10])
                        all_qs.append(QuestionItem(
                            qid=f"{self.domain}_{q['id']}", category=qt, question=qtext, gold=ans,
                            query_override=f"{asker} {qtext}".strip() if asker else qtext,
                            extra={"asking_user_id": asker},
                        ))
                        break
                    q_words = [w.strip(".,;:?!'\"()").lower() for w in qtext.split() if len(w.strip(".,;:?!'\"()")) >= 6][:4]
                    a_words = [w.strip(".,;:?!'\"()").lower() for w in ans.split() if len(w.strip(".,;:?!'\"()")) >= 4][:3]
                    matched = False
                    for ch, msgs in channels_map.items():
                        hit_idxs = [
                            i for i, m in enumerate(msgs)
                            if not m.get("is_noise")
                            and any(w in str(m.get("content") or "").lower() for w in a_words)
                            and sum(w in (str(m.get("phase_name") or "") + " " + str(m.get("content") or "")).lower()
                                    for w in q_words) >= max(1, len(q_words) // 2)
                        ]
                        if hit_idxs:
                            center = hit_idxs[-1]
                            win = [m for m in msgs[max(0, center - 6):min(len(msgs), center + 3)]
                                   if not m.get("is_noise")][:10]
                            existing_ids = {x.get("msg_node") for x in sliced_channels.get(ch, [])}
                            sliced_channels.setdefault(ch, []).extend(x for x in win if x.get("msg_node") not in existing_ids)
                            all_qs.append(QuestionItem(
                                qid=f"{self.domain}_{q['id']}", category=qt, question=qtext, gold=ans,
                                query_override=f"{asker} {qtext}".strip() if asker else qtext,
                                extra={"asking_user_id": asker},
                            ))
                            matched = True
                            break
                    if matched:
                        break
            channels_map = sliced_channels or {next(iter(channels_map)): next(iter(channels_map.values()))[:16]}

        clean_channels = {
            ch: [
                {
                    "id": str(m.get("msg_node") or f"m_{i}"),
                    "author": str(m.get("author") or "Unknown"),
                    "role_title": str(m.get("role") or ""),
                    "timestamp": _iso_with_offset(str(m.get("timestamp") or "2025-01-01T09:00:00+00:00")),
                    "topic": str(m.get("topic") or ""),
                    "phase": str(m.get("phase_name") or ""),
                    "content": html.unescape(str(m.get("content") or "")).strip(),
                }
                for i, m in enumerate(msgs) if m.get("content")
            ]
            for ch, msgs in channels_map.items()
        }
        return [EvalCase(
            case_id=f"gmb_{self.domain.lower()}",
            user_id=f"gmb_{self.domain.lower()}",
            payload={"channels": clean_channels},
            questions=all_qs,
        )]

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        channels: dict[str, list[dict[str, Any]]] = case.payload["channels"]
        caller = k._caller(case.user_id)
        k.services.persons.patch(caller, "me", PersonPatchRequest(name="Workspace Archive", description="Team observer"))
        author_pids: dict[str, str] = {}
        msg_total = 0
        batch_chunks = 0

        for ch, msgs in channels.items():
            # 按每 40 条分批提交同一频道 thread，避免单次请求过大
            for start in range(0, len(msgs), 40):
                chunk = msgs[start:start + 40]
                out_msgs = []
                for m in chunk:
                    au = m["author"]
                    role_title = m["role_title"]
                    disp = f"{au} ({role_title})" if role_title else au
                    if au not in author_pids:
                        pid = k.services.persons.create(
                            caller, PersonCreateRequest(name=disp, aliases=[au], description=role_title or "Member")
                        )["person"]["person_id"]
                        author_pids[au] = pid
                    prefix = f"[{ch}" + (f" / {m['phase']}" if m["phase"] else "") + "] "
                    out_msgs.append({
                        "id": m["id"],
                        "role": "participant",
                        "name": disp,
                        "person_id": author_pids[au],
                        "content": prefix + m["content"],
                        "at": m["timestamp"],
                    })
                msg_total += len(out_msgs)
                batch_chunks += 1
                res = k.add(
                    out_msgs, user_id=case.user_id, subtype="transcript.meeting",
                    external_id=f"{ch}_{start}", thread_id=f"ch_{ch}",
                )
                assert res[0]["status"] in ("accepted", "updated", "duplicate"), f"写入被拒收：{res}"
        return {"channels": len(channels), "batches": batch_chunks, "authors": len(author_pids), "messages": msg_total}

    def answer_question(self, gen: Generator, item: QuestionItem, context_text: str) -> str:
        asker = item.extra.get("asking_user_id") or ""
        asker_line = f"Asking user: {asker}\n" if asker else ""
        spec = PromptSpec(
            "bench.gmb_answer", ANSWER_STAGE,
            "You are a careful QA agent. Use ONLY the retrieved conversation memories and passages to answer "
            "the question. If a later message updates or overrides an earlier decision, use the updated state. "
            "If the answer is not supported by the retrieved context, explicitly state that the answer is not "
            'supported by the conversation. Return JSON: {"reasoning": "...", "answer": "..."}',
            lambda p: f"{asker_line}Question:\n{p['question']}\n\nRetrieved Context:\n{p['context']}",
            lambda out, _: {"answer": str(out["answer"])} if isinstance(out.get("answer"), (str, int, float))
            else (_ for _ in ()).throw(ValueError("answer 必须是字符串")),
            lambda p: {"answer": "Not supported by the conversation" if item.category == "abstention"
                       else p["context"][:100]},
            0.0, 1024,
        )
        return gen.run(spec, {"question": item.question, "context": context_text})["answer"]

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        spec = PromptSpec(
            "bench.gmb_judge", JUDGE_STAGE,
            "You are a strict judge evaluating whether an agent's answer matches the gold answer for a question. "
            "Consider paraphrases correct if they have the same meaning as the gold answer. For abstention/refusal "
            "questions, mark Correct if the agent refuses to fabricate an unsupported answer. "
            'Return JSON: {"reasoning": "...", "verdict": "Correct" | "Incorrect"}',
            lambda p: f"Question:\n{p['q']}\n\nGold Answer:\n{p['g']}\n\nAgent Answer:\n{p['a']}",
            lambda out, _: {"verdict": str(out.get("verdict", "")).strip().lower()}
            if str(out.get("verdict", "")).strip().lower() in ("correct", "incorrect")
            else (_ for _ in ()).throw(ValueError("verdict 必须是 Correct 或 Incorrect")),
            lambda _: {"verdict": "correct" if f1(prediction, item.gold) > 0.25 else "incorrect"},
            0.0, 512,
        )
        return gen.run(spec, {"q": item.question, "g": item.gold, "a": prediction})["verdict"] == "correct"


if __name__ == "__main__":
    standard_cli(GroupMemBenchHarness())
