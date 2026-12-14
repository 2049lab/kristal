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

---

## 4. Reproducing LongMemEval-S (500 Questions, ICLR 2025)

`benchmarks.longmemeval.runner` evaluates all **500 questions** (`470` answerable across 6 official tasks + `30` `_abs` false-premise abstention questions, `23,867` full conversations) from the official cleaned release [`xiaowu0162/longmemeval-cleaned`](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) (`longmemeval_s_cleaned.json`, SHA-256 `d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442`).

### Protocol & Anti-Leakage Guarantees

1. **Zero ground-truth leakage**: Only raw `role`, `content`, and public `haystack_dates` are ingested into Kristal (`has_answer` and `answer_session_ids` are completely stripped before `EvalCase.payload` construction). The answer prompt receives only the retrieved Kristal context package, public `question_date`, and `question` — never `question_type` or `abstention` flags.
2. **Chronological ingestion & intra-day clamping**: `211/500` cases in the upstream dataset list `haystack_sessions` out of chronological order; the adapter sorts sessions ascending by public `haystack_dates` and clamps per-turn timestamps within `23:59:59` of the session day so late-night conversations never drift into the following calendar date.
3. **Official grading alignment & upstream export**: Built-in judging mirrors all 5 per-task grading branches of [`xiaowu0162/LongMemEval` `src/evaluation/evaluate_qa.py`](https://github.com/xiaowu0162/LongMemEval/blob/main/src/evaluation/evaluate_qa.py) and reports both Overall Micro Accuracy (`500` questions) and 6-Task Macro-Averaged Accuracy (`print_qa_metrics.py`). Every run also writes `hypotheses.jsonl` (`{"question_id", "hypothesis"}`) for direct scoring with the upstream repository.

### Step-by-Step Full 500-Question Run (`fast_fusion_segments`)

1. Install Kristal with Mem0 support in a Python 3.11 environment:
   ```bash
   python -m pip install -e ".[mem0]"
   ```
2. Start a dedicated open-source Hindsight HTTP service (`hindsight-api==1.3.2` with embedded `pg0-embedded==0.18.1`) in a separate Python 3.11+ environment pointed at your OpenAI-compatible model endpoints:
   ```bash
   pip install "hindsight-api==1.3.2" "pg0-embedded==0.18.1"
   export HINDSIGHT_API_LLM_PROVIDER="openai"
   export HINDSIGHT_API_LLM_BASE_URL="https://api.openai.com/v1"
   export HINDSIGHT_API_LLM_API_KEY="$OPENAI_API_KEY"
   export HINDSIGHT_API_LLM_MODEL="gpt-4.1-mini"
   export HINDSIGHT_API_EMBEDDINGS_PROVIDER="openai"
   export HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL="https://api.openai.com/v1"
   export HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY="$OPENAI_API_KEY"
   export HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL="text-embedding-3-small"
   hindsight-api --host 127.0.0.1 --port 8888
   ```
3. Copy `benchmarks/configs/public_template.toml` to `local/kristal_eval.toml`, configure your OpenAI-compatible generation, embedding, and rerank endpoints, and run all 500 questions across isolated concurrent case workers (automatically checkpointing per question in `predictions.jsonl` and cleaning temporary per-case state via `--cleanup-remote`):
   ```bash
   export HINDSIGHT_BASE_URL="http://127.0.0.1:8888"
   # Optional for air-gapped environments: export KRISTAL_LONGMEMEVAL_DATA="/path/to/longmemeval_s_cleaned.json"

   python -m benchmarks.longmemeval.runner \
     --preset fast_fusion_segments \
     --config local/kristal_eval.toml \
     --out-dir benchmarks/results/longmemeval/reproduction_500q \
     --case-workers 3 \
     --workers 1 \
     --max-rpm 13 \
     --max-tpm 115000 \
     --cleanup-remote
   ```
4. *(Optional)* Independently verify `hypotheses.jsonl` with the upstream LongMemEval evaluation scripts:
   ```bash
   git clone https://github.com/xiaowu0162/LongMemEval.git /tmp/LongMemEval
   python /tmp/LongMemEval/src/evaluation/evaluate_qa.py gpt-4o \
     benchmarks/results/longmemeval/reproduction_500q/hypotheses.jsonl \
     benchmarks/data/longmemeval/longmemeval_s_cleaned.json
   python /tmp/LongMemEval/src/evaluation/print_qa_metrics.py \
     benchmarks/results/longmemeval/reproduction_500q/hypotheses.jsonl.eval-results-gpt-4o \
     benchmarks/data/longmemeval/longmemeval_s_cleaned.json
   ```
