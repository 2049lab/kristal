# Kristal Multi-Facet Memory Benchmarks

Reproducible open-source evaluation harnesses for Kristal across **general long-term memory** and **multi-party meeting / collaboration** benchmarks.

All harnesses live outside `src/kristal/` (not packaged into the wheel), persist Kristal state in **SQLite** (`{run_dir}/sqlite_data/kristal.db`), checkpoint predictions per question (`predictions.jsonl`), and emit cross-channel fusion probes (`fusion_probe`).

---

## 1. Benchmark Matrix & Kristal Mapping

| Suite | Venue | Scenario & Capabilities Tested | Kristal Standard `kind/subtype` Used | Official Scoring Protocol |
|---|---|---|---|---|
| **LoCoMo** (`benchmarks.locomo.runner`) | ACL 2024 | Multi-session dyadic chat: `single_hop`, `multi_hop`, `temporal`, `open_domain` | `conversation/chat.im` + `Person` directory | LLM-as-Judge Accuracy + Token F1 |
| **LongMemEval-S** (`benchmarks.longmemeval.runner`) | ICLR 2025 | Multi-session AI assistant (~115K tokens/case): `knowledge-update`, `temporal-reasoning`, `multi-session`, `single-session-*`, `abstention` | `conversation/agent.session` | Official per-task `evaluate_qa.py` Judge Prompts |
| **MeetingQA** (`benchmarks.meetingqa.runner`) | ICLR 2026 (AssoMem) | Multi-speaker historical meeting transcripts across 50 meetings | `conversation/transcript.meeting` + multi-speaker `Person` cards | Official LLM-as-Judge Accuracy + Token F1 |
| **GroupMemBench** (`benchmarks.groupmembench.runner`) | NeurIPS 2026 | Multi-role group channels with decision evolution: `multi_hop`, `knowledge_update`, `temporal`, `user_implicit`, `term_ambiguity`, `abstention` | `conversation/transcript.meeting` (role-tagged speakers) | Official `Final: Correct / Incorrect` Judge |
| **PerLTQA (ZH)** (`benchmarks.perltqa.runner`) | ACL SIGHAN 2024 | Chinese personal memory combining `profile`, `social_relationship`, `events`, and `dialogues` | `Person` (`me` + relations) + `transcript.ambient` + `agent.session` / `chat.im` | LLM-as-Judge Accuracy + Token F1 |

No custom `kind/subtype` definitions are required; every benchmark maps onto Kristal's standard protocol types.

---

## 2. Ablation Presets

| Preset | Enabled Memory Facets | Unified Rerank + Cross-Channel Dedup | Raw Segment Evidence (`include_segments`) |
|---|---|---|---|
| `mem0` | `mem0` | Per-type rerank | `false` |
| `hindsight` | `hindsight` (HTTP service) | Per-type rerank | `false` |
| `graphiti` | `graphiti` (bi-temporal KG) | Per-type rerank | `false` |
| `fast_fusion` | `mem0 + hindsight` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | `false` (on conflict only) |
| `fast_fusion_segments` | `mem0 + hindsight` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | **`true`** |
| `fusion` | `mem0 + hindsight + graphiti` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | `false` (on conflict only) |
| `fusion_segments` | `mem0 + hindsight + graphiti` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`) | **`true`** |
| `full` | `life_timeline + social_graph + mem0 + hindsight + graphiti` + `Profile(me)` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | `false` (on conflict only) |
| `full_segments` | `life_timeline + social_graph + mem0 + hindsight + graphiti` + `Profile(me)` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`) | **`true`** |
| `full_zh` | `life_timeline + social_graph + mem0 + hindsight + graphiti` + `Profile(me)` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | `false` (on conflict only) |

---

## 3. Running Evaluations

### Offline Smoke Check (Zero API Keys Required)

```bash
python -m benchmarks.locomo.runner --mock --max-cases 1 --max-sessions 2 --max-questions 3
python -m benchmarks.longmemeval.runner --mock --max-cases 2 --max-sessions 2
python -m benchmarks.meetingqa.runner --mock --max-sessions 2 --max-questions 3
python -m benchmarks.groupmembench.runner --mock --max-sessions 1 --max-questions 3
python -m benchmarks.perltqa.runner --mock --max-cases 1 --max-sessions 2 --max-questions 4
```

### Live Multi-Facet Evaluation

Copy `benchmarks/configs/public_template.toml` to `local/kristal_eval.toml` (gitignored), export your provider keys and external service endpoints (`HINDSIGHT_BASE_URL`, `FALKORDB_HOST`, `FALKORDB_PORT`), then run:

```bash
export HINDSIGHT_BASE_URL="http://127.0.0.1:8888"
export FALKORDB_HOST="127.0.0.1"
export FALKORDB_PORT="6379"

# Minimal walkthrough across all 5 suites
python -m benchmarks.locomo.runner --preset fusion_segments --config local/kristal_eval.toml --max-cases 1 --max-sessions 3 --max-questions 3
python -m benchmarks.longmemeval.runner --preset fusion_segments --config local/kristal_eval.toml --max-cases 2 --max-sessions 3
python -m benchmarks.meetingqa.runner --preset fusion_segments --config local/kristal_eval.toml --max-sessions 3 --max-questions 3
python -m benchmarks.groupmembench.runner --preset fusion_segments --config local/kristal_eval.toml --max-sessions 1 --max-questions 3
python -m benchmarks.perltqa.runner --preset full_zh --config local/kristal_eval.toml --max-cases 1 --max-sessions 2 --max-questions 4
```

To re-evaluate a different retrieval preset against an already-ingested SQLite database without re-running ingestion, pass `--out-dir <existing_run_dir> --skip-ingest`. To cap client-side request rates against provider quotas, pass `--max-rpm <N> --max-tpm <M>`.
