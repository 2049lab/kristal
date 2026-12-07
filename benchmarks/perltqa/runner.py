"""PerLTQA（ACL SIGHAN 2024）中文长期记忆评测适配器：验证 Kristal 原生中文切面（人生叙事 + 社交图谱 + 画像）与外部框架的协同融合。

数据结构映射（无需新增任何自定义 kind/subtype，完全使用 Kristal 标准协议）：
- `profile` / `profile_description`：设置用户本人（`me`）姓名、昵称与个人简介，并作为首段自述会话写入；
- `social_relationship`：注册人物卡片（姓名、`relation_to_user`、描述），使观察层与社交图谱具备初始社会关系锚点；
- `events`：按发生日期转为第一视角日常事件记录（`conversation/transcript.ambient`），驱动 `life_timeline` 与外部框架；
- `dialogues`：按时间戳解析为标准多轮对话（与 AI 助手走 `agent.session`，与亲友同事走 `chat.im`）。
"""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, QuestionItem, standard_cli
from benchmarks.common import ANSWER_STAGE
from kristal import Kristal
from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest
from kristal.domain.ports import Generator, PromptSpec

PERLT_DIR = DATA_DIR / "perltqa"
MEM_FILE = PERLT_DIR / "perltmem.json"
QA_FILE = PERLT_DIR / "perltqa.json"
MEM_URL = "https://raw.githubusercontent.com/Elvin-Yiming-Du/PerLTQA/main/Dataset/zh/perltmem.json"
QA_URL = "https://raw.githubusercontent.com/Elvin-Yiming-Du/PerLTQA/main/Dataset/zh/perltqa.json"
SGT = timezone(timedelta(hours=8))
_ZH_DATE = re.compile(r"(\d{4})[年\-/](\d{1,2})[月\-/](\d{1,2})日?(?:\s*(上午|下午|晚上|早上|中午)?\s*(\d{1,2})[点:：](\d{1,2})?)?")


def _parse_zh_time(raw: str, fallback_idx: int = 0) -> datetime:
    m = _ZH_DATE.search(str(raw or ""))
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        ampm = m.group(4) or ""
        hr = int(m.group(5)) if m.group(5) else 10
        mn = int(m.group(6)) if m.group(6) else 0
        if ampm in ("下午", "晚上") and hr < 12:
            hr += 12
        return datetime(y, max(1, min(12, mo)), max(1, min(28, d)), min(23, hr), min(59, mn), tzinfo=SGT)
    return datetime(2022, 5, 1, 9, 0, tzinfo=SGT) + timedelta(days=fallback_idx)


def _flatten_qa_section(sec_name: str, sec_data: Any) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(sec_data, list):
        for idx, q in enumerate(sec_data):
            if isinstance(q, dict) and "Question" in q:
                out.append((f"{sec_name}_{idx}", q))
    elif isinstance(sec_data, dict):
        for ref_key, q_list in sec_data.items():
            if isinstance(q_list, list):
                for idx, q in enumerate(q_list):
                    if isinstance(q, dict) and "Question" in q:
                        out.append((f"{sec_name}_{ref_key}_{idx}", q))
    return out


class PerLTQAHarness(BenchmarkHarness):
    suite_name = "perltqa"

    def load_cases(self, *, max_cases: int | None = None, max_sessions: int | None = None,
                   max_questions: int | None = None) -> list[EvalCase]:
        PERLT_DIR.mkdir(parents=True, exist_ok=True)
        if not MEM_FILE.exists():
            urllib.request.urlretrieve(MEM_URL, MEM_FILE)
        if not QA_FILE.exists():
            urllib.request.urlretrieve(QA_URL, QA_FILE)

        mem_list = json.loads(MEM_FILE.read_text(encoding="utf-8"))
        qa_list = json.loads(QA_FILE.read_text(encoding="utf-8"))
        mem_by_name = {
            str((entry.get("profile") or {}).get("Protagonist") or ""): entry
            for entry in mem_list if isinstance(entry, dict)
        }

        if max_cases is not None:
            qa_list = qa_list[:max_cases]

        cases: list[EvalCase] = []
        for c_idx, qa_entry in enumerate(qa_list):
            char_name = next(iter(qa_entry))
            mem = mem_by_name.get(char_name)
            if not mem:
                continue

            events_dict = dict(mem.get("events") or {})
            dialogs_dict = dict(mem.get("dialogues") or {})
            if max_sessions is not None:
                ev_keys = list(events_dict.keys())[:max_sessions]
                events_dict = {k: events_dict[k] for k in ev_keys}
                dlg_keys = [dk for dk, dv in dialogs_dict.items() if dv.get("events") in events_dict]
                if not dlg_keys:
                    dlg_keys = list(dialogs_dict.keys())[:max_sessions]
                dialogs_dict = {k: dialogs_dict[k] for k in dlg_keys[:max_sessions]}

            kept_refs = set(events_dict.keys()) | set(dialogs_dict.keys())
            sec_buckets: dict[str, list[QuestionItem]] = {}
            for sec_name, sec_val in qa_entry[char_name].items():
                for q_suffix, q in _flatten_qa_section(sec_name, sec_val):
                    ref_str = str(q.get("Reference Memory") or "")
                    if max_sessions is not None and sec_name in ("events", "dialogues"):
                        if not any(rk in ref_str for rk in kept_refs):
                            continue
                    sec_buckets.setdefault(sec_name, []).append(QuestionItem(
                        qid=f"perlt_{c_idx}_{q_suffix}",
                        category=sec_name,
                        question=str(q["Question"]),
                        gold=str(q["Answer"]),
                    ))

            all_qs: list[QuestionItem] = []
            if max_questions is not None:
                r_idx = 0
                keys = list(sec_buckets.keys())
                while len(all_qs) < max_questions and any(r_idx < len(sec_buckets[k]) for k in keys):
                    for k in keys:
                        if r_idx < len(sec_buckets[k]) and len(all_qs) < max_questions:
                            all_qs.append(sec_buckets[k][r_idx])
                    r_idx += 1
            else:
                for v in sec_buckets.values():
                    all_qs.extend(v)

            cases.append(EvalCase(
                case_id=f"char_{c_idx}_{char_name}",
                user_id=f"perlt_u_{c_idx}",
                payload={
                    "name": char_name,
                    "profile": mem.get("profile") or {},
                    "profile_description": str(mem.get("profile_description") or ""),
                    "social_relationship": mem.get("social_relationship") or {},
                    "events": events_dict,
                    "dialogues": dialogs_dict,
                },
                questions=all_qs,
            ))
        return cases

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        p = case.payload
        protagonist = p["name"]
        prof = p["profile"]
        caller = k._caller(case.user_id)

        aliases = [str(prof["Nickname"])] if prof.get("Nickname") else []
        bio_lines = [f"{k_name}：{v}" for k_name, v in prof.items() if v and k_name != "Protagonist"]
        if p["profile_description"]:
            bio_lines.append(p["profile_description"])
        bio_text = "；".join(bio_lines)
        k.services.persons.patch(
            caller, "me",
            PersonPatchRequest(name=protagonist, aliases=aliases, description=bio_text[:1000]),
        )

        # 注册亲友、同事卡片
        person_by_name: dict[str, str] = {}
        rel_summary_lines: list[str] = []
        for _, rel in (p["social_relationship"] or {}).items():
            sname = str(rel.get("Supporting Characters") or "").strip()
            if not sname:
                continue
            r_type = str(rel.get("Relationship") or "").strip() or None
            r_desc = str(rel.get("Description") or "").strip() or "认识的人"
            pid = k.services.persons.create(
                caller, PersonCreateRequest(name=sname, relation_to_user=r_type, description=r_desc)
            )["person"]["person_id"]
            person_by_name[sname] = pid
            rel_summary_lines.append(f"{sname}（{r_type or '亲友'}）：{r_desc}")

        # 将人物基础档案与社交关系作为首段助手建档对话写入，确保外部框架同样可见
        init_time = datetime(2022, 1, 1, 9, 0, tzinfo=SGT)
        intro_text = f"我是{protagonist}。个人背景：{bio_text}。" + (
            "我身边的重要人物有：" + "；".join(rel_summary_lines) if rel_summary_lines else ""
        )
        k.add(
            [{"id": "intro_0", "role": "user", "content": intro_text, "at": init_time.isoformat()}],
            user_id=case.user_id, subtype="agent.session", external_id=f"{case.case_id}_intro",
            thread_id=f"{case.case_id}_intro",
        )

        ev_count = 0
        for idx, (ev_id, ev) in enumerate((p["events"] or {}).items()):
            when = _parse_zh_time(str(ev.get("Creation Time") or ""), fallback_idx=idx + 1)
            theme = f"【{ev['Theme']}】" if ev.get("Theme") else ""
            content = f"{theme}{ev.get('content') or ev.get('summary') or ''}".strip()
            if not content:
                continue
            k.add(
                [{"id": f"ev_{ev_id}", "role": "user", "content": content, "at": when.isoformat()}],
                user_id=case.user_id, subtype="transcript.ambient",
                external_id=f"{case.case_id}_ev_{ev_id}", thread_id=f"{case.case_id}_ev_{ev_id}",
            )
            ev_count += 1

        dlg_count = 0
        msg_count = 1
        for idx, (dlg_id, dlg) in enumerate((p["dialogues"] or {}).items()):
            contents = dlg.get("contents") or {}
            for t_idx, (time_label, raw_lines) in enumerate(contents.items()):
                when = _parse_zh_time(time_label, fallback_idx=100 + idx)
                has_ai = any(str(ln).startswith(("AI", "助手", "AI助手")) for ln in raw_lines)
                subtype = "agent.session" if has_ai else "chat.im"
                msgs = []
                for m_idx, ln in enumerate(raw_lines):
                    s = str(ln)
                    sp_name, body = (s.split(":", 1) if ":" in s else (s.split("：", 1) if "：" in s else (protagonist, s)))
                    sp_name, body = sp_name.strip(), body.strip()
                    if sp_name == protagonist:
                        role, extra = "user", {}
                    elif sp_name in ("AI", "AI助手", "助手"):
                        role, extra = "assistant", {}
                    else:
                        role = "participant"
                        pid = person_by_name.get(sp_name)
                        extra = {"name": sp_name, **({"person_id": pid} if pid else {})}
                    msgs.append({
                        "id": f"{dlg_id}_{t_idx}_{m_idx}",
                        "role": role,
                        "content": body,
                        "at": (when + timedelta(seconds=15 * m_idx)).isoformat(),
                        **extra,
                    })
                if msgs:
                    k.add(
                        msgs, user_id=case.user_id, subtype=subtype,
                        external_id=f"{case.case_id}_dlg_{dlg_id}_{t_idx}",
                        thread_id=f"{case.case_id}_dlg_{dlg_id}_{t_idx}",
                    )
                    dlg_count += 1
                    msg_count += len(msgs)
        return {"persons": len(person_by_name) + 1, "events": ev_count, "dialogues": dlg_count, "messages": msg_count}

    def answer_question(self, gen: Generator, item: QuestionItem, context_text: str) -> str:
        spec = PromptSpec(
            "bench.perltqa_answer", ANSWER_STAGE,
            "你是一个精准的中文记忆问答助手。请严格依据下方检索到的用户档案、社交图谱、人生叙事、细粒度记忆和对话原文回答问题。"
            '请用简洁准确的中文一两句话直接作答。返回 JSON：{"answer": "..."}',
            lambda p: f"检索到的上下文：\n{p['context']}\n\n问题：{p['question']}",
            lambda out, _: {"answer": str(out["answer"])} if isinstance(out.get("answer"), (str, int, float))
            else (_ for _ in ()).throw(ValueError("answer 必须是字符串")),
            lambda p: {"answer": p["context"].splitlines()[0][:80] if p["context"] else "未知"},
            0.0, 1024,
        )
        return gen.run(spec, {"question": item.question, "context": context_text})["answer"]


if __name__ == "__main__":
    standard_cli(PerLTQAHarness(), default_preset="full_zh")
