"""PerLTQA (ACL SIGHAN 2024) Chinese personal long-term memory benchmark adapter for Kristal.

Evaluates multi-dimensional personal memory synthesis across 32 isolated Chinese protagonists
and 8,593 questions spanning 4 official memory categories:
- `profile` (357 questions): personal attributes & biography -> `Person("me")` + `Profile(me)`
- `social_relationship` (897 questions): relatives, friends & colleagues -> `Person` directory + `social_graph`
- `events` (4,501 questions): dated personal experiences -> `conversation/transcript.ambient` + `life_timeline`
- `dialogues` (2,838 questions): multi-turn chats with AI assistant or acquaintances -> `agent.session` / `chat.im`

Protocol & anti-leakage guarantees:
1. Zero ground-truth leakage: `perltqa.json` annotations (`Question`, `Answer`, `Reference Memory`,
   `Memory Anchors`) and internal link IDs (`Characters`, `Last Accessed Time`, dialogue `events` IDs)
   are completely stripped before `EvalCase.payload` construction.
2. Isolated per-protagonist memory stores: each protagonist is ingested under a distinct `user_id`
   (`perlt_u_<idx>`), supporting concurrent `--case-workers` execution and `--cleanup-remote`.
3. Dual official metrics: reports LLM-as-a-Judge Accuracy (overall micro, 4-category macro, and per
   category/protagonist), ACL SIGHAN 2024 Eq. (5) Memory Anchor MAP (`anchor_map`), character-level
   Token F1, and `hypotheses.jsonl` export.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from benchmarks.base import DATA_DIR, BenchmarkHarness, EvalCase, Preset, QuestionItem, standard_cli
from benchmarks.common import ANSWER_STAGE, JUDGE_PROMPT, JUDGE_STAGE, f1
from kristal import Kristal
from kristal.api.graph.persons import PersonCreateRequest, PersonPatchRequest
from kristal.domain.ports import Generator, PromptSpec

MEM_URL = "https://raw.githubusercontent.com/Elvin-Yiming-Du/PerLTQA/main/Dataset/zh/perltmem.json"
QA_URL = "https://raw.githubusercontent.com/Elvin-Yiming-Du/PerLTQA/main/Dataset/zh/perltqa.json"
OFFICIAL_MEM_SHA256 = "5869ee39e944cf835af5c163c5213723bd2d30c44eb6705271031a644ee0ab7b"
OFFICIAL_QA_SHA256 = "aa19a0623312b5ffe1153ee5d04e20e0d054ba27eccc4f35baa9710a6e8ca9bd"

SGT = timezone(timedelta(hours=8))
CATEGORIES = ("profile", "social_relationship", "events", "dialogues")
INGEST_BATCH_SIZE = 25
REL_GROUP_SIZE = 4

PROFILE_FIELD_LABELS: dict[str, str] = {
    "Gender": "性别 (Gender)",
    "Nickname": "昵称/小名 (Nickname)",
    "Title": "头衔/职称 (Title)",
    "Age": "年龄 (Age)",
    "Occupation": "职业/工作 (Occupation)",
    "Nationality": "国籍 (Nationality)",
    "Physical Characteristics": "外貌特征 (Physical Characteristics)",
    "Hobbies": "兴趣爱好 (Hobbies)",
    "Achievements": "主要成就 (Achievements)",
    "Ethnic Background": "民族 (Ethnic Background)",
    "Education Background": "教育背景/学历 (Education Background)",
    "Employer": "工作单位/雇主 (Employer)",
    "Awards and Role Models": "奖项与榜样 (Awards and Role Models)",
    "Awards": "所获奖项 (Awards)",
    "Role Models": "榜样人物 (Role Models)",
}

ZH_EXTRACTION_INSTRUCTIONS = (
    "以下内容为中文个人长期记忆素材（包含主角个人档案、亲友同事社交关系、日常与人生经历事件、以及历史对话）。"
    "请始终使用中文提取高信息量、自包含的精确事实，并严格保留："
    "（1）主角与所有涉及人物的真实全名、昵称及具体关系称谓（不要笼统写成“用户”）；"
    "（2）原始记录中的精确日期、年份、时段、地点、机构名称、作品/奖项名称与数字；"
    "（3）事件的起因、经过、具体方式、人物态度/困惑、他人给出的具体建议以及最终结果。"
)

ZH_HINDSIGHT_CONTEXT = (
    "中文个人长期记忆记录（含个人档案、社会关系、人生事件与历史对话）。"
    "请全程使用中文提取事实，完整保留人物全名、关系称谓、精确时间地点、事件细节与对话要点。"
)

PERLTQA_ANSWER_SYSTEM = """你是一个精准的中文个人长期记忆问答助手。请严格依据检索到的主角档案（User Profile）、人生时间线叙事（Life Timeline）、社交图谱（Social Graph）、细粒度记忆事实（Atomic Facts）以及原始记录片段（Source Transcript Segments）回答问题。

# 作答推理准则（请在 `reasoning` 中依次完成核对后再写 `answer`）
1. **核准人物身份与指代**：
   - 上下文中的“你 / 我 / 用户”均指代 `User Profile` 中列出的主角本人（注意识别主角的昵称/简称，例如“小明 / 明明”对应“王小明”或“张小明”，务必结合姓氏与亲友关系网确认）。
   - 严格区分主角本人与身边亲友（父母、姐弟、朋友、同事）各自的属性、经历、困惑或提出的建议，切勿张冠李戴。
2. **多源证据交叉印证**：
   - 询问个人基本属性（性别、昵称、头衔、年龄、职业、学历、单位、外貌、爱好、成就、榜样）时，优先核对 `User Profile` 与个人背景记录。
   - 询问亲友关系或人物介绍（如“X的朋友/同事/亲人是谁”）时，综合核对 `User Profile` 中的人物关系总表、`Social Graph` 与关系档案；若主角有多位符合同一关系称谓的人物（例如多位“朋友”或“同事”），请将符合该关系的姓名完整列出，避免只写一人而遗漏标答对象。
   - 询问具体事件或历史对话细节时，优先以 `Source Transcript Segments` 原文与事件记录中的明确日期、地点、交通/行动方式、原因和具体建议为准；若单段对话内的相对时间词（如“昨天”）与对应事件明确记载的出发/发生日期冲突，以事件记载的真实日期为准（或无需强行倒推前一天）。
3. **覆盖完整关键信息点**：
   - 确保问题所问的核心实体名称、时间、地点、行动方式或并列要点完整写出，不遗漏关键细节，也不编造上下文未提及的无关推测。
4. **简洁自然中文输出**：
   - 使用一到两句准确、凝练的中文直接作答。

只返回合法 JSON：
{
  "reasoning": "简明核对人物指代、对应证据原文与关键要素",
  "answer": "简洁准确的中文最终答案"
}"""

_FULL_DATE_RE = re.compile(
    r"(\d{3,4})[年\-/.](\d{1,2})[月\-/.](\d{1,2})[日号]?"
    r"(?:\s*(凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*(\d{1,2})[点时:：](\d{1,2})?)?"
)
_YEAR_MONTH_RE = re.compile(r"(\d{3,4})[年\-/.](\d{1,2})月?")
_YEAR_ONLY_RE = re.compile(r"(?<!公元前)(\d{4})年")


def _resolve_data_dir() -> Path:
    override = os.environ.get("KRISTAL_PERLTQA_DIR", "").strip()
    return Path(override) if override else (DATA_DIR / "perltqa")


def parse_zh_time(raw: str, fallback_idx: int = 0) -> datetime:
    """Parse Chinese date/time strings safely without clamping days 29-31 to 28."""
    s = str(raw or "").strip()
    if s and "公元前" not in s:
        m = _FULL_DATE_RE.search(s)
        if m:
            y = max(1900, min(2099, int(m.group(1))))
            mo = max(1, min(12, int(m.group(2))))
            max_day = calendar.monthrange(y, mo)[1]
            d = max(1, min(max_day, int(m.group(3))))
            ampm = m.group(4) or ""
            hr = int(m.group(5)) if m.group(5) else 10
            mn = int(m.group(6)) if m.group(6) else 0
            if ampm in ("下午", "傍晚", "晚上") and hr < 12:
                hr += 12
            elif ampm == "凌晨" and hr == 12:
                hr = 0
            return datetime(y, mo, d, min(23, hr), min(59, mn), tzinfo=SGT)
        ym = _YEAR_MONTH_RE.search(s)
        if ym:
            y = max(1900, min(2099, int(ym.group(1))))
            mo = max(1, min(12, int(ym.group(2))))
            return datetime(y, mo, 15, 10, 0, tzinfo=SGT)
        yo = _YEAR_ONLY_RE.search(s)
        if yo:
            y = max(1900, min(2099, int(yo.group(1))))
            return datetime(y, 6, 15, 10, 0, tzinfo=SGT)
    return datetime(2022, 5, 1, 9, 0, tzinfo=SGT) + timedelta(days=fallback_idx)


def extract_anchor_strings(raw_anchors: Any) -> list[str]:
    """Extract target anchor strings from PerLTQA's `Memory Anchors` list of `{anchor: [lo, hi]}` dicts."""
    out: list[str] = []
    if isinstance(raw_anchors, Sequence) and not isinstance(raw_anchors, (str, bytes)):
        for item in raw_anchors:
            if isinstance(item, Mapping):
                for k in item.keys():
                    ks = str(k).strip()
                    if ks:
                        out.append(ks)
            elif isinstance(item, str) and item.strip():
                out.append(item.strip())
    return out


def anchor_precision(prediction: str, anchors: Sequence[str]) -> float | None:
    """Official ACL SIGHAN 2024 Eq. (5) per-question memory-anchor hit ratio."""
    if not anchors:
        return None
    pred_norm = str(prediction or "")
    hits = sum(1 for a in anchors if a in pred_norm)
    return hits / len(anchors)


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


def parse_perltqa_judge(out: Mapping[str, Any]) -> dict[str, str]:
    raw = out.get("label")
    if raw is None:
        raw = out.get("verdict") if out.get("verdict") is not None else out.get("answer", "")
    up = str(raw).strip().strip("\"'").upper().rstrip(".!")
    if up in ("CORRECT", "TRUE", "YES", "WIN"):
        label = "CORRECT"
    elif up in ("WRONG", "INCORRECT", "FALSE", "NO", "LOSE"):
        label = "WRONG"
    else:
        raise ValueError(f"label must be CORRECT or WRONG, got {raw!r}")
    return {"reasoning": str(out.get("reasoning") or "").strip(), "label": label}


def compute_perltqa_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    def stat(sub: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if not sub:
            return {"n": 0, "correct": 0, "llm_judge_accuracy": 0.0, "token_f1": 0.0, "anchor_map": 0.0}
        n = len(sub)
        c = sum(1 for r in sub if r.get("correct"))
        ap_vals = [
            ap
            for r in sub
            if (ap := anchor_precision(str(r.get("prediction") or ""), r.get("memory_anchors") or ())) is not None
        ]
        return {
            "n": n,
            "correct": c,
            "llm_judge_accuracy": round(100.0 * c / n, 2),
            "token_f1": round(100.0 * sum(float(r.get("f1") or 0.0) for r in sub) / n, 2),
            "anchor_map": round(100.0 * (sum(ap_vals) / len(ap_vals)), 2) if ap_vals else 0.0,
        }

    by_cat: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    by_char: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_cat[str(r.get("category"))].append(r)
        by_char[str(r.get("case_id"))].append(r)

    cat_stats = {cat: stat(by_cat[cat]) for cat in CATEGORIES if cat in by_cat}
    macro = (
        round(sum(v["llm_judge_accuracy"] for v in cat_stats.values()) / len(cat_stats), 2)
        if cat_stats
        else 0.0
    )
    return {
        "overall": stat(rows),
        "category_macro_accuracy": macro,
        "by_category": cat_stats,
        "by_protagonist_count": len(by_char),
        "by_protagonist": {cid: stat(sub) for cid, sub in sorted(by_char.items())},
    }


def _format_profile_bio(
    protagonist: str,
    prof: Mapping[str, Any],
    desc: str,
    rels: Sequence[Mapping[str, str]] = (),
) -> str:
    lines: list[str] = [f"主角姓名：{protagonist}"]
    for k, v in prof.items():
        if k == "Protagonist" or v in (None, ""):
            continue
        label = PROFILE_FIELD_LABELS.get(str(k), str(k))
        lines.append(f"{label}：{v}")
    if desc.strip():
        lines.append(f"个人简介：{desc.strip()}")
    if rels:
        rel_brief = "、".join(
            f"{r['name']}（{r['relationship'] or '亲友'}：{r['description']}）"
            for r in rels
            if r.get("name")
        )
        if rel_brief:
            lines.append(f"社会关系网：{rel_brief}")
    return "；".join(lines)


class PerLTQAHarness(BenchmarkHarness):
    suite_name = "perltqa"
    per_case_subdirs = True
    segment_render_count = 6
    segment_render_chars = 3000

    def memory_types_for_preset(self, preset: Preset, *, mock: bool = False) -> dict[str, dict[str, Any]]:
        cfg = super().memory_types_for_preset(preset, mock=mock)
        if "mem0" in cfg:
            cfg["mem0"]["options"] = {
                **cfg["mem0"].get("options", {}),
                "custom_instructions": ZH_EXTRACTION_INSTRUCTIONS,
            }
        if "graphiti" in cfg:
            cfg["graphiti"]["options"] = {
                **cfg["graphiti"].get("options", {}),
                "custom_extraction_instructions": ZH_EXTRACTION_INSTRUCTIONS,
            }
        if "hindsight" in cfg:
            cfg["hindsight"]["options"] = {
                **cfg["hindsight"].get("options", {}),
                "context_label": ZH_HINDSIGHT_CONTEXT,
            }
        return cfg

    def load_cases(
        self,
        *,
        max_cases: int | None = None,
        max_sessions: int | None = None,
        max_questions: int | None = None,
    ) -> list[EvalCase]:
        perlt_dir = _resolve_data_dir()
        perlt_dir.mkdir(parents=True, exist_ok=True)
        mem_file = perlt_dir / "perltmem.json"
        qa_file = perlt_dir / "perltqa.json"
        if not mem_file.exists():
            urllib.request.urlretrieve(MEM_URL, mem_file)
        if not qa_file.exists():
            urllib.request.urlretrieve(QA_URL, qa_file)

        mem_list = json.loads(mem_file.read_text(encoding="utf-8"))
        qa_list = json.loads(qa_file.read_text(encoding="utf-8"))
        mem_by_name = {
            str((entry.get("profile") or {}).get("Protagonist") or ""): entry
            for entry in mem_list
            if isinstance(entry, dict)
        }

        if max_cases is not None:
            qa_list = qa_list[:max_cases]

        cases: list[EvalCase] = []
        for c_idx, qa_entry in enumerate(qa_list):
            char_name = next(iter(qa_entry))
            mem = mem_by_name.get(char_name)
            if not mem:
                continue

            raw_events = dict(mem.get("events") or {})
            raw_dialogs = dict(mem.get("dialogues") or {})
            if max_sessions is not None:
                ev_keys = list(raw_events.keys())[:max_sessions]
                raw_events = {k: raw_events[k] for k in ev_keys}
                dlg_keys = [dk for dk, dv in raw_dialogs.items() if dv.get("events") in raw_events]
                if not dlg_keys:
                    dlg_keys = list(raw_dialogs.keys())[:max_sessions]
                raw_dialogs = {k: raw_dialogs[k] for k in dlg_keys[:max_sessions]}

            kept_refs = set(raw_events.keys()) | set(raw_dialogs.keys())

            # Strip internal cross-reference IDs (`Characters`, `Last Accessed Time`, `dlg['events']`) from payload
            clean_events = [
                {
                    "slot": idx,
                    "creation_time": str(ev.get("Creation Time") or "").strip(),
                    "theme": str(ev.get("Theme") or "").strip(),
                    "content": str(ev.get("content") or ev.get("summary") or "").strip(),
                }
                for idx, (_, ev) in enumerate(raw_events.items())
                if isinstance(ev, Mapping) and str(ev.get("content") or ev.get("summary") or "").strip()
            ]
            clean_dialogs = [
                {
                    "slot": idx,
                    "contents": {
                        str(tl): [str(line) for line in (lines or []) if str(line).strip()]
                        for tl, lines in (dlg.get("contents") or {}).items()
                    },
                }
                for idx, (_, dlg) in enumerate(raw_dialogs.items())
                if isinstance(dlg, Mapping) and dlg.get("contents")
            ]
            clean_rels = [
                {
                    "name": str(rel.get("Supporting Characters") or "").strip(),
                    "relationship": str(rel.get("Relationship") or "").strip(),
                    "description": str(rel.get("Description") or "").strip(),
                }
                for _, rel in (mem.get("social_relationship") or {}).items()
                if isinstance(rel, Mapping) and str(rel.get("Supporting Characters") or "").strip()
            ]
            clean_profile = {
                str(k): v
                for k, v in (mem.get("profile") or {}).items()
                if v not in (None, "")
            }

            sec_buckets: dict[str, list[QuestionItem]] = {}
            for sec_name in CATEGORIES:
                sec_val = qa_entry[char_name].get(sec_name)
                if sec_val is None:
                    continue
                for q_suffix, q in _flatten_qa_section(sec_name, sec_val):
                    ref_str = str(q.get("Reference Memory") or "")
                    if max_sessions is not None and sec_name in ("events", "dialogues"):
                        if not any(rk in ref_str for rk in kept_refs):
                            continue
                    anchors = extract_anchor_strings(q.get("Memory Anchors"))
                    sec_buckets.setdefault(sec_name, []).append(
                        QuestionItem(
                            qid=f"perlt_{c_idx}_{q_suffix}",
                            category=sec_name,
                            question=str(q["Question"]).strip(),
                            gold=str(q["Answer"]).strip(),
                            extra={
                                "protagonist": char_name,
                                "reference_memory": ref_str,
                                "memory_anchors": anchors,
                            },
                        )
                    )

            all_qs: list[QuestionItem] = []
            if max_questions is not None:
                r_idx = 0
                keys = [k for k in CATEGORIES if k in sec_buckets]
                while len(all_qs) < max_questions and any(r_idx < len(sec_buckets[k]) for k in keys):
                    for k in keys:
                        if r_idx < len(sec_buckets[k]) and len(all_qs) < max_questions:
                            all_qs.append(sec_buckets[k][r_idx])
                    r_idx += 1
            else:
                for k in CATEGORIES:
                    all_qs.extend(sec_buckets.get(k, ()))

            cases.append(
                EvalCase(
                    case_id=f"char_{c_idx:02d}_{char_name}",
                    user_id=f"perlt_u_{c_idx:02d}",
                    payload={
                        "name": char_name,
                        "profile": clean_profile,
                        "profile_description": str(mem.get("profile_description") or "").strip(),
                        "social_relationships": clean_rels,
                        "events": clean_events,
                        "dialogues": clean_dialogs,
                    },
                    questions=all_qs,
                )
            )
        return cases

    def ingest_case(self, k: Kristal, case: EvalCase, *, max_sessions: int | None = None) -> dict[str, Any]:
        p = case.payload
        protagonist = str(p["name"])
        prof = p["profile"]
        caller = k._caller(case.user_id)

        aliases = [str(prof["Nickname"]).strip()] if prof.get("Nickname") else []
        bio_text = _format_profile_bio(
            protagonist, prof, str(p.get("profile_description") or ""), p.get("social_relationships") or ()
        )
        k.services.persons.patch(
            caller,
            "me",
            PersonPatchRequest(name=protagonist, aliases=aliases, description=bio_text[:4000]),
        )

        person_by_name: dict[str, str] = {}
        rel_entries: list[str] = []
        for rel in p["social_relationships"]:
            sname = rel["name"]
            r_type = rel["relationship"] or None
            r_desc = rel["description"] or "认识的人"
            if sname not in person_by_name:
                person_by_name[sname] = k.services.persons.create(
                    caller,
                    PersonCreateRequest(name=sname, relation_to_user=r_type, description=r_desc),
                )["person"]["person_id"]
            rel_entries.append(f"{protagonist}的{r_type or '亲友'}是「{sname}」：{r_desc}")

        items: list[dict[str, Any]] = []
        init_time = datetime(2021, 1, 1, 9, 0, tzinfo=SGT)
        items.append(
            k._conversation(
                [{"id": "profile_0", "role": "user", "content": f"【个人基础档案】{bio_text}", "at": init_time.isoformat()}],
                f"{case.case_id}_profile",
                f"{case.case_id}_profile",
                "agent.session",
                None,
            )
        )

        for r_start in range(0, len(rel_entries), REL_GROUP_SIZE):
            group = rel_entries[r_start : r_start + REL_GROUP_SIZE]
            r_time = init_time + timedelta(minutes=10 * (r_start // REL_GROUP_SIZE + 1))
            r_text = f"【{protagonist}的社交关系档案】\n" + "\n".join(f"- {line}" for line in group)
            items.append(
                k._conversation(
                    [{"id": f"rel_{r_start}", "role": "user", "content": r_text, "at": r_time.isoformat()}],
                    f"{case.case_id}_rel_{r_start}",
                    f"{case.case_id}_rel_{r_start}",
                    "agent.session",
                    None,
                )
            )

        ev_list = p["events"][:max_sessions] if max_sessions is not None else p["events"]
        for ev in ev_list:
            slot = int(ev["slot"])
            raw_ct = ev["creation_time"]
            when = parse_zh_time(raw_ct, fallback_idx=slot + 1)
            time_prefix = f"【发生时间：{raw_ct}】" if raw_ct else ""
            theme_prefix = f"【主题：{ev['theme']}】" if ev["theme"] else ""
            body = f"{time_prefix}{theme_prefix}{ev['content']}"
            items.append(
                k._conversation(
                    [{"id": f"ev_{slot}", "role": "user", "content": body, "at": when.isoformat()}],
                    f"{case.case_id}_ev_{slot}",
                    f"{case.case_id}_ev_{slot}",
                    "transcript.ambient",
                    None,
                )
            )

        dlg_count = 0
        msg_total = 1 + len(range(0, len(rel_entries), REL_GROUP_SIZE)) + len(ev_list)
        dlg_list = p["dialogues"][:max_sessions] if max_sessions is not None else p["dialogues"]
        for dlg in dlg_list:
            slot = int(dlg["slot"])
            for t_idx, (time_label, raw_lines) in enumerate((dlg.get("contents") or {}).items()):
                when = parse_zh_time(time_label, fallback_idx=100 + slot)
                has_ai = any(str(ln).startswith(("AI", "助手", "AI助手")) for ln in raw_lines)
                subtype = "agent.session" if has_ai else "transcript.ambient"
                msgs: list[dict[str, Any]] = []
                for m_idx, ln in enumerate(raw_lines):
                    s = str(ln)
                    if ":" in s:
                        sp_name, body = s.split(":", 1)
                    elif "：" in s:
                        sp_name, body = s.split("：", 1)
                    else:
                        sp_name, body = protagonist, s
                    sp_name, body = sp_name.strip(), body.strip()
                    if not body:
                        continue
                    if m_idx == 0 and time_label.strip():
                        body = f"【对话时间：{time_label.strip()}】{body}"
                    if sp_name == protagonist:
                        role, extra = "user", {}
                    elif sp_name in ("AI", "AI助手", "助手"):
                        role, extra = "assistant", {}
                    else:
                        role = "participant"
                        pid = person_by_name.get(sp_name)
                        extra = {"name": sp_name, **({"person_id": pid} if pid else {})}
                    msgs.append(
                        {
                            "id": f"d_{slot}_{t_idx}_{m_idx}",
                            "role": role,
                            "content": body,
                            "at": (when + timedelta(seconds=15 * m_idx)).isoformat(),
                            **extra,
                        }
                    )
                if msgs:
                    items.append(
                        k._conversation(
                            msgs,
                            f"{case.case_id}_dlg_{slot}_{t_idx}",
                            f"{case.case_id}_dlg_{slot}_{t_idx}",
                            subtype,
                            None,
                        )
                    )
                    dlg_count += 1
                    msg_total += len(msgs)

        for start in range(0, len(items), INGEST_BATCH_SIZE):
            res = k.add(items=items[start : start + INGEST_BATCH_SIZE], user_id=case.user_id)
            bad = [r for r in res if r.get("status") not in ("accepted", "updated", "duplicate")]
            assert not bad, f"PerLTQA ingest rejected items: {bad[:2]}"

        return {
            "protagonist": protagonist,
            "persons": len(person_by_name) + 1,
            "events": len(ev_list),
            "dialogues": dlg_count,
            "messages": msg_total,
        }

    def answer_with_reasoning(self, gen: Generator, item: QuestionItem, context_text: str) -> tuple[str, str]:
        def parse(out: dict[str, Any], _: dict[str, Any]) -> dict[str, str]:
            if not isinstance(out.get("answer"), (str, int, float)):
                raise ValueError("answer must be a string")
            ans = str(out["answer"]).strip()
            if not ans:
                raise ValueError("answer must not be empty")
            return {"reasoning": str(out.get("reasoning") or "").strip(), "answer": ans}

        spec = PromptSpec(
            "bench.perltqa_answer",
            ANSWER_STAGE,
            PERLTQA_ANSWER_SYSTEM,
            lambda p: (
                f"# 检索到的多切面记忆与原文片段\n{p['context']}\n\n"
                f"# 问题\n{p['question']}\n\n"
                "请先在 `reasoning` 中核对人物指代与证据原文，再在 `answer` 中给出简洁准确的中文答案（严格 JSON）。"
            ),
            parse,
            lambda p: {"reasoning": "mock", "answer": p["context"].splitlines()[0][:80] if p["context"] else "未知"},
            0.0,
            1200,
        )
        res = gen.run(spec, {"question": item.question, "context": context_text})
        return res["answer"], res.get("reasoning", "")

    def score_answer_with_reasoning(self, gen: Generator, item: QuestionItem, prediction: str) -> tuple[bool, str]:
        lexical_ok = f1(prediction, item.gold) > 0.3
        prompt_body = (
            JUDGE_PROMPT.format(question=item.question, gold_answer=item.gold, generated_answer=prediction).rstrip()
            + "\n\nFor auditability, return strict JSON only: "
            + '{"reasoning": "<one brief sentence>", "label": "CORRECT"} '
            + 'or {"reasoning": "<one brief sentence>", "label": "WRONG"}.'
        )
        res = gen.run(
            PromptSpec(
                "bench.perltqa_judge",
                JUDGE_STAGE,
                "You are an objective bilingual benchmark judge. Return valid JSON only.",
                lambda _: prompt_body,
                lambda out, _: parse_perltqa_judge(out),
                lambda _: {"reasoning": "mock lexical check", "label": "CORRECT" if lexical_ok else "WRONG"},
                0.0,
                384,
            ),
            {},
        )
        return res["label"] == "CORRECT", f"[{res['label']}] {res.get('reasoning', '')}"

    def score_answer(self, gen: Generator, item: QuestionItem, prediction: str) -> bool:
        return self.score_answer_with_reasoning(gen, item, prediction)[0]

    def extra_report_fields(self, rows: Sequence[Mapping[str, Any]], run_dir: Path) -> dict[str, Any]:
        # Attach `memory_anchors` / `reference_memory` metrics if rows come from predictions.jsonl
        enriched: list[dict[str, Any]] = []
        anchor_by_qid: dict[str, list[str]] = {}
        try:
            for c in self.load_cases():
                for q in c.questions:
                    anchor_by_qid[q.qid] = list(q.extra.get("memory_anchors") or ())
        except Exception:
            anchor_by_qid = {}

        for r in rows:
            d = dict(r)
            if "memory_anchors" not in d and d.get("qid") in anchor_by_qid:
                d["memory_anchors"] = anchor_by_qid[d["qid"]]
            enriched.append(d)

        hyp_file = run_dir / "hypotheses.jsonl"
        hyp_lines = [
            json.dumps(
                {
                    "question_id": r["qid"],
                    "case_id": r["case_id"],
                    "category": r["category"],
                    "question": r["question"],
                    "golden_answer": r["gold"],
                    "hypothesis": r["prediction"],
                },
                ensure_ascii=False,
            )
            for r in enriched
        ]
        hyp_file.write_text("\n".join(hyp_lines) + ("\n" if hyp_lines else ""), encoding="utf-8")

        out: dict[str, Any] = {
            "hypotheses_file": str(hyp_file),
            "official_perltqa": compute_perltqa_metrics(enriched),
        }
        perlt_dir = _resolve_data_dir()
        mem_file, qa_file = perlt_dir / "perltmem.json", perlt_dir / "perltqa.json"
        if mem_file.exists() and qa_file.exists():
            mem_sha = hashlib.sha256(mem_file.read_bytes()).hexdigest()
            qa_sha = hashlib.sha256(qa_file.read_bytes()).hexdigest()
            out["dataset_sha256"] = {"perltmem.json": mem_sha, "perltqa.json": qa_sha}
            out["dataset_sha256_matches_official"] = (
                mem_sha == OFFICIAL_MEM_SHA256 and qa_sha == OFFICIAL_QA_SHA256
            )
        return out


if __name__ == "__main__":
    standard_cli(PerLTQAHarness(), default_preset="zh_fast_fusion_segments")
