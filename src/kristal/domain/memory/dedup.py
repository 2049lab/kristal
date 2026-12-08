"""跨记忆渠道的细粒度命中融合：全局相关性排序 + 两级混合去重（中英 Shingling + 多语言向量余弦 + 数字/否定词硬护栏）。

设计原则（纯领域逻辑，无外部依赖）：
1. 硬护栏优先：候选条目若包含更高分已入选条目中不存在的新数字（金额、日期、版本号），或否定极性相反，视为增量/状态更正事实，绝不判重；
2. 第一级（0ms 字面快筛）：剥离时间戳与框架元数据后缀，英文提取实词词元、中文提取汉字二元组（2-gram），包含率 >= lexical_threshold 即合并；
3. 第二级（多语言语义判重）：对通过第一级的剩余候选批量取一次向量（外部注入函数，失败或未配时自动跳过），余弦相似度 >= semantic_threshold 即合并（含中英跨语言同义重复）；
4. 溯源合并与可观测探针：被合并项的来源 `segments` 并入保留项，并完整产出 `fusion` 探针统计供日志与评测核验。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence

from .model import MemoryRecord

LEXICAL_THRESHOLD = 0.80
SEMANTIC_THRESHOLD = 0.88

_LEADING_TS = re.compile(r"^\s*\[[0-9]{4}-[0-9]{2}-[0-9]{2}[^\]]*\]\s*")
_TRAILING_BRACKET = re.compile(r"\s*\[(?:valid|invalidated)[^\]]*\]\s*$", re.IGNORECASE)
_HINDSIGHT_PIPE = re.compile(r"\s*\|\s*(?:When|Where|Involving|Constraint|Relevant)\b.*$", re.IGNORECASE)
_NOTED_PAREN = re.compile(r"\s*\((?:noted|recorded|mentioned)[^)]*\)\s*\.?\s*$", re.IGNORECASE)
_ASCII_WORD = re.compile(r"[a-z0-9]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_EN_NEG = re.compile(
    r"\b(?:not|no|never|none|neither|without|cannot|cant|dont|doesnt|didnt|wont|isnt|arent|wasnt|werent)\b"
)
_ZH_NEG = re.compile(r"(?:不|没|未|无|别|莫|勿|取消|停止|不再|并非)")
_EN_STOP = frozenset({
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being", "to", "of", "in", "on", "at",
    "for", "with", "by", "from", "that", "this", "it", "as", "and", "or", "has", "have", "had", "user",
})


def clean_fact_text(text: str) -> str:
    """剥离时间戳前缀与外部框架附加的元信息尾缀，只留事实主干用于判重和数值提取。"""
    s = _LEADING_TS.sub("", str(text or "").strip())
    s = _TRAILING_BRACKET.sub("", s)
    s = _HINDSIGHT_PIPE.sub("", s)
    s = _NOTED_PAREN.sub("", s)
    return s.strip()


_MONTH_MAP = {
    "january": "1", "jan": "1", "february": "2", "feb": "2", "march": "3", "mar": "3",
    "april": "4", "apr": "4", "may": "5", "june": "6", "jun": "6",
    "july": "7", "jul": "7", "august": "8", "aug": "8", "september": "9", "sep": "9", "sept": "9",
    "october": "10", "oct": "10", "november": "11", "nov": "11", "december": "12", "dec": "12",
}
_MONTH_RE = re.compile(r"\b(" + "|".join(_MONTH_MAP) + r")\b", re.IGNORECASE)


def _norm_num(raw: str) -> str:
    if "." in raw:
        head, tail = raw.split(".", 1)
        return f"{int(head)}.{tail.rstrip('0') or '0'}"
    return str(int(raw))


def extract_numbers(text: str) -> set[str]:
    """提取去千分位、英文月份转数字且去掉前导零后的数字集合（使 'July 12, 2023' 与 '2023-07-12' 同构为 {'7','12','2023'}）。"""
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", clean_fact_text(text))
    s = _MONTH_RE.sub(lambda m: f" {_MONTH_MAP[m.group(1).lower()]} ", s)
    return {_norm_num(n) for n in _NUMBER.findall(s)}


def has_negation(text: str) -> bool:
    cleaned = clean_fact_text(text).lower().replace("'", "")
    return bool(_EN_NEG.search(cleaned) or _ZH_NEG.search(cleaned))


def bilingual_shingles(text: str) -> set[str]:
    """英文/数字按实词词元 + 中文按汉字滑窗二元组（单字段保留单字），统一支持纯英、纯中与中英混排。"""
    cleaned = re.sub(r"(?<=\d),(?=\d{3}\b)", "", clean_fact_text(text)).lower()
    tokens = {w for w in _ASCII_WORD.findall(cleaned) if w not in _EN_STOP}
    for run in _CJK_RUN.findall(cleaned):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def containment(candidate: set[str], keeper: set[str]) -> float:
    if not candidate or not keeper:
        return 0.0
    return len(candidate & keeper) / len(candidate)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


def _guardrail_blocks(cand_nums: set[str], cand_neg: bool, keep_nums: set[str], keep_neg: bool) -> bool:
    """硬护栏：候选出现了已入选条目没有的新数字，或否定极性相反时，禁止合并。"""
    if cand_neg != keep_neg:
        return True
    return bool(cand_nums - keep_nums)


@dataclass
class _FlatItem:
    type_idx: int
    memory_type: str
    memory_id: str
    hit_idx: int
    hit: dict[str, Any]
    score: float
    shingles: set[str]
    numbers: set[str]
    negated: bool


def fuse_external_sections(
    picked: list[tuple[str, list[MemoryRecord], bool]],
    scores: dict[str, float] | None,
    *,
    dedup: bool,
    max_hits: int | None,
    embed_fn: Callable[[list[str]], list[list[float]] | None] | None = None,
    lexical_threshold: float = LEXICAL_THRESHOLD,
    semantic_threshold: float = SEMANTIC_THRESHOLD,
) -> tuple[list[tuple[str, list[MemoryRecord], bool]], list[MemoryRecord], dict[str, Any]]:
    """对外部记忆切面（data 含 hits 列表的命名空间记录）执行跨渠道全局排序、两级混合去重与全局 max_hits 截断。
    原生记忆切面（如 life_timeline、social_graph）保持各自结构原样不动。
    """
    items: list[_FlatItem] = []
    before_by_type: dict[str, int] = {}
    rec_map: dict[tuple[int, str], MemoryRecord] = {}

    for t_idx, (mtype, mems, _) in enumerate(picked):
        ext_count = 0
        for m in mems:
            if m.level != "namespace" or not isinstance(m.data.get("hits"), list):
                continue
            rec_map[(t_idx, m.memory_id)] = m
            for h_idx, h in enumerate(m.data["hits"]):
                txt = str(h.get("text") or "")
                ext_count += 1
                h_copy = dict(h)
                h_copy.setdefault("corroborated_by", [mtype])
                items.append(_FlatItem(
                    type_idx=t_idx, memory_type=mtype, memory_id=m.memory_id, hit_idx=h_idx,
                    hit=h_copy, score=float(h.get("score") or 0.0),
                    shingles=bilingual_shingles(txt), numbers=extract_numbers(txt), negated=has_negation(txt),
                ))
        if ext_count or any(m.level == "namespace" for m in mems):
            before_by_type[mtype] = ext_count

    if not items:
        stats = {
            "raw_hits": 0, "lexical_merged": 0, "semantic_merged": 0, "guardrail_kept": 0,
            "same_segment_conflicts": 0, "conflict_segment_ids": [],
            "selected_hits": 0, "by_type": {}, "merged_pairs": [],
        }
        all_used = [m for _, ms, _ in picked for m in ms]
        return picked, all_used, stats

    # 全局按统一相关性得分降序排列（同分按通道与原序稳定排列）
    ranked = sorted(items, key=lambda x: (-x.score, x.type_idx, x.hit_idx))

    lexical_merged = 0
    semantic_merged = 0
    guardrail_kept = 0
    same_segment_conflicts = 0
    conflict_seg_set: list[str] = []
    merged_pairs: list[dict[str, Any]] = []

    def _record_conflict_if_same_seg(cand: _FlatItem, keep: _FlatItem) -> None:
        nonlocal same_segment_conflicts
        shared = [s for s in (cand.hit.get("segments") or []) if s in set(keep.hit.get("segments") or [])]
        if not shared:
            return
        same_segment_conflicts += 1
        for s in shared:
            if s not in conflict_seg_set:
                conflict_seg_set.append(s)
        cand.hit["conflict_segments"] = list(dict.fromkeys([*(cand.hit.get("conflict_segments") or []), *shared]))
        keep.hit["conflict_segments"] = list(dict.fromkeys([*(keep.hit.get("conflict_segments") or []), *shared]))

    def _merge_into(keep: _FlatItem, cand: _FlatItem) -> None:
        keep.hit["segments"] = list(dict.fromkeys([*(keep.hit.get("segments") or []),
                                                   *(cand.hit.get("segments") or [])]))
        keep.hit["corroborated_by"] = list(dict.fromkeys([*(keep.hit.get("corroborated_by") or [keep.memory_type]),
                                                          *(cand.hit.get("corroborated_by") or [cand.memory_type])]))

    if dedup and len(ranked) > 1:
        # 第一级：中英混合 Shingling 包含率去重
        stage1: list[_FlatItem] = []
        for cand in ranked:
            merged_into: _FlatItem | None = None
            for keep in stage1:
                cov = containment(cand.shingles, keep.shingles)
                if cov >= lexical_threshold:
                    if _guardrail_blocks(cand.numbers, cand.negated, keep.numbers, keep.negated):
                        guardrail_kept += 1
                        _record_conflict_if_same_seg(cand, keep)
                        continue
                    merged_into = keep
                    lexical_merged += 1
                    merged_pairs.append({
                        "method": "lexical", "similarity": round(cov, 4),
                        "dropped_type": cand.memory_type, "dropped_text": cand.hit.get("text", "")[:160],
                        "kept_type": keep.memory_type, "kept_text": keep.hit.get("text", "")[:160],
                    })
                    break
            if merged_into is not None:
                _merge_into(merged_into, cand)
            else:
                stage1.append(cand)

        # 第二级：单次批量多语言向量余弦去重（跨语言 / 同义改写）
        vecs = embed_fn([clean_fact_text(x.hit.get("text", "")) or " " for x in stage1]) \
            if (embed_fn is not None and len(stage1) > 1) else None
        if vecs is not None and len(vecs) == len(stage1):
            survivors: list[_FlatItem] = []
            survivor_vecs: list[list[float]] = []
            for cand, c_vec in zip(stage1, vecs):
                merged_into = None
                for keep, k_vec in zip(survivors, survivor_vecs):
                    sim = _cosine(c_vec, k_vec)
                    if sim >= semantic_threshold:
                        if _guardrail_blocks(cand.numbers, cand.negated, keep.numbers, keep.negated):
                            guardrail_kept += 1
                            _record_conflict_if_same_seg(cand, keep)
                            continue
                        merged_into = keep
                        semantic_merged += 1
                        merged_pairs.append({
                            "method": "semantic", "similarity": round(sim, 4),
                            "dropped_type": cand.memory_type, "dropped_text": cand.hit.get("text", "")[:160],
                            "kept_type": keep.memory_type, "kept_text": keep.hit.get("text", "")[:160],
                        })
                        break
                if merged_into is not None:
                    _merge_into(merged_into, cand)
                else:
                    survivors.append(cand)
                    survivor_vecs.append(c_vec)
        else:
            survivors = stage1
    else:
        survivors = ranked

    selected = survivors[:max_hits] if max_hits is not None else survivors

    # 将全局胜出的条目归位回各自记忆类型与命名空间记录，收敛正文与关联 Segment
    grouped: dict[tuple[int, str], list[dict[str, Any]]] = {}
    best_score: dict[str, float] = {}
    after_by_type: dict[str, int] = {k: 0 for k in before_by_type}
    for it in selected:
        grouped.setdefault((it.type_idx, it.memory_id), []).append(it.hit)
        after_by_type[it.memory_type] = after_by_type.get(it.memory_type, 0) + 1
        if it.memory_id not in best_score or it.score > best_score[it.memory_id]:
            best_score[it.memory_id] = it.score

    new_picked: list[tuple[str, list[MemoryRecord], bool]] = []
    new_used: list[MemoryRecord] = []
    for t_idx, (mtype, mems, complete) in enumerate(picked):
        updated_mems: list[MemoryRecord] = []
        for m in mems:
            if (t_idx, m.memory_id) not in rec_map:
                updated_mems.append(m)
                continue
            kept_hits = grouped.get((t_idx, m.memory_id))
            if not kept_hits:
                if scores is not None:
                    scores.pop(m.memory_id, None)
                continue
            segs = list(dict.fromkeys(s for h in kept_hits for s in h.get("segments") or []))
            packed = replace(
                m,
                content_template="\n".join(str(h.get("text") or "") for h in kept_hits),
                data={"namespace": m.data.get("namespace"), "hits": kept_hits},
                sources=[(s, 1.0) for s in segs],
            )
            if scores is not None and m.memory_id in best_score:
                scores[m.memory_id] = best_score[m.memory_id]
            updated_mems.append(packed)
        new_picked.append((mtype, updated_mems, complete))
        new_used.extend(updated_mems)

    # 仅保留入选条目中实际携带的同段冲突段 ID
    selected_conflicts: list[str] = []
    for it in selected:
        for s in it.hit.get("conflict_segments") or ():
            if s not in selected_conflicts:
                selected_conflicts.append(s)

    stats = {
        "raw_hits": len(items),
        "lexical_merged": lexical_merged,
        "semantic_merged": semantic_merged,
        "guardrail_kept": guardrail_kept,
        "same_segment_conflicts": same_segment_conflicts,
        "conflict_segment_ids": selected_conflicts[:5],
        "selected_hits": len(selected),
        "by_type": {t: {"before": before_by_type.get(t, 0), "after": after_by_type.get(t, 0)}
                    for t in before_by_type},
        "merged_pairs": merged_pairs[:20],
    }
    return new_picked, new_used, stats
