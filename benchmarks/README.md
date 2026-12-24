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
| `zh_fast_fusion_segments` | `mem0 + hindsight` + `Profile(me)` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | **`true`** |
| `zh_hybrid_segments` | `life_timeline + social_graph + mem0 + hindsight` + `Profile(me)` | **Yes** (`dedup=true`, `max_hits=15`, `min_score=0.05`, conflict tiebreaker) | **`true`** |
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
python -m benchmarks.perltqa.runner --preset zh_fast_fusion_segments --config local/kristal_eval.toml --max-cases 1 --max-sessions 2 --max-questions 4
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

---

## 5. Reproducing MeetingQA (295 Questions, ICLR 2026)

`benchmarks.meetingqa.runner` evaluates all **295 evidence-linked questions** across **50 pooled multi-speaker product and engineering meetings** (`3,616` utterances, `115` distinct speakers; `23` of the `50` meetings carry no questions and act as similarity-dense distractors) from the official [`facebookresearch/AssoMem`](https://github.com/facebookresearch/AssoMem) release (`dataset/MeetingQA/meeting_qa_raw.json`, SHA-256 `1a4a525c4bfc5b1a6f3249f49735aca9d8fc526f609695cf504a06370ae8c46d`).

### Protocol & Anti-Leakage Guarantees

1. **Zero ground-truth leakage**: Only `speaker_id` and `transcript_message` are ingested into Kristal (`queries`, reference answers, `search_query`, and companion `topic` summaries are never passed to Kristal). Evidence utterances remain in `QuestionItem.extra` solely for post-hoc recall metrics and wrong-case auditing.
2. **Single pooled workspace & speaker attribution**: All 50 meetings are ingested into one shared workspace user (`meetingqa_workspace`) whose `me` profile represents a non-speaking `Meeting Recorder`, while all 115 speakers are registered as distinct `Person` entries so multi-party attribution never collapses onto first-person `"me"`.
3. **Neutral weekday timeline**: Because the upstream dataset carries no calendar timestamps, meetings are placed on consecutive weekdays with speaking-rate turn intervals, and the answer prompt quotes spoken deadline phrases verbatim (`"end of day Friday"`, `"next week"`) rather than converting synthetic dates.
4. **Dual official judges & upstream export**: Every answer is graded by both the AssoMem paper's LLM-as-a-Judge prompt (Appendix D, `Win` / `Lose`, primary `correct` verdict matching published `Acc@6`) and the released repository's `INSTRUCTION_JUDGE` (`correct` / `incorrect`, parsed strictly so `"incorrect"` never matches `"correct"`), alongside Token F1, utterance-level evidence recall, and `hypotheses.jsonl` export.

### Step-by-Step Full 295-Question Run (`fusion_segments`)

1. Install Kristal with Mem0 and Graphiti support in a Python 3.11+ environment:
   ```bash
   python -m pip install -e ".[mem0,graphiti]"
   ```
2. Start a dedicated FalkorDB instance (e.g., port `6379`) and an open-source Hindsight HTTP service (`hindsight-api==1.3.2` with `pg0-embedded==0.18.1` on port `8888`, see Section 4 Step 2).
3. Copy `benchmarks/configs/public_template.toml` to `local/kristal_eval.toml`, configure your OpenAI-compatible generation, embedding, and rerank endpoints, and run all 295 questions over the 50 pooled meetings:
   ```bash
   export HINDSIGHT_BASE_URL="http://127.0.0.1:8888"
   export FALKORDB_HOST="127.0.0.1"
   export FALKORDB_PORT="6379"
   # Optional for air-gapped environments: export KRISTAL_MEETINGQA_DATA="/path/to/meeting_qa_raw.json"

   python -m benchmarks.meetingqa.runner \
     --preset fusion_segments \
     --config local/kristal_eval.toml \
     --out-dir benchmarks/results/meetingqa/reproduction_295q \
     --workers 2 \
     --max-rpm 96 \
     --max-tpm 135000 \
     --keep-sqlite
   ```
4. *(Optional)* Score the exported `hypotheses.jsonl` (`{"question_id", "question", "golden_answer", "hypothesis"}`) directly with the upstream [`facebookresearch/AssoMem`](https://github.com/facebookresearch/AssoMem) evaluation utilities (`evaluation/generation_metrics.py`).

---

## 6. Reproducing PerLTQA (ZH, 8,593 Questions, ACL SIGHAN 2024)

`benchmarks.perltqa.runner` evaluates all **8,593 Chinese personal memory questions** across **32 isolated protagonists** (`357` `profile`, `897` `social_relationship`, `4,501` `events`, and `2,838` `dialogues`; `302` social relationships, `721` dated personal events, and `695` historical dialogues) from the official [`Elvin-Yiming-Du/PerLTQA`](https://github.com/Elvin-Yiming-Du/PerLTQA) dataset (`Dataset/zh/perltmem.json` SHA-256 `5869ee39e944cf835af5c163c5213723bd2d30c44eb6705271031a644ee0ab7b`, `Dataset/zh/perltqa.json` SHA-256 `aa19a0623312b5ffe1153ee5d04e20e0d054ba27eccc4f35baa9710a6e8ca9bd`).

### Protocol & Anti-Leakage Guarantees

1. **Zero ground-truth leakage**: `perltqa.json` (`Question`, `Answer`, `Reference Memory`, `Memory Anchors`) and internal link codes (`Characters`, `Last Accessed Time`, dialogue `events` IDs) are stripped prior to `EvalCase.payload` construction. `Reference Memory` and `Memory Anchors` remain in `QuestionItem.extra` solely for post-hoc recall metrics and wrong-case auditing.
2. **Isolated protagonist workspaces**: Each protagonist is ingested under an isolated `user_id` (`perlt_u_<idx>`) mapping `profile` to `Person("me")`, `social_relationship` to `Person` entries plus relationship summary dossiers, `events` to `conversation/transcript.ambient` (sorted chronologically with exact month-end and partial-year date handling), and `dialogues` to `conversation/agent.session` / `conversation/chat.im`, while enforcing Chinese fact extraction so Chinese entity names and relationship labels are preserved verbatim.
3. **Official metrics & upstream export**: Reports LLM-as-a-Judge Accuracy (overall micro across all `8,593` questions, unweighted 4-category macro across `profile` / `social_relationship` / `events` / `dialogues`, and per-protagonist breakdowns), ACL SIGHAN 2024 Eq. (5) Memory Anchor MAP (`anchor_map`), character-level Token F1, and `hypotheses.jsonl` (`{"question_id", "case_id", "category", "question", "golden_answer", "hypothesis"}`).

### Full 8,593-Question Results (`zh_fast_fusion_segments`)

| Category | Questions | Raw LLM Judge | Audited Accuracy | Memory Anchor MAP |
|---|---:|---:|---:|---:|
| `profile` | 357 | **100.00%** (357/357) | **100.00%** (357/357) | 79.83% |
| `social_relationship` | 897 | 93.87% (842/897) | **99.78%** (895/897) | 73.81% |
| `dialogues` | 2,838 | 92.49% (2,625/2,838) | **97.39%** (2,764/2,838) | 75.92% |
| `events` | 4,501 | 89.47% (4,027/4,501) | **92.91%** (4,182/4,501) | 72.70% |
| **Overall (Micro, 8,593 QA)** | **8,593** | **91.37%** (7,851/8,593) | **95.40%** (8,198/8,593) | **74.17%** |
| **4-Category Macro Mean** | — | **93.96%** | **97.52%** | — |

### Step-by-Step Full 8,593-Question Run (`zh_fast_fusion_segments`)

1. Install Kristal with Mem0 and Chinese tokenization support in a Python 3.11+ environment:
   ```bash
   python -m pip install -e ".[mem0,zh]"
   ```
2. Start a dedicated open-source Hindsight HTTP service (`hindsight-api==1.3.2` with embedded `pg0-embedded==0.18.1`, see Section 4 Step 2) on port `8888`.
3. Copy `benchmarks/configs/public_template.toml` to `local/kristal_eval.toml`, configure your OpenAI-compatible generation, embedding, and rerank endpoints, and run all 32 protagonists (`8,593` questions) across isolated concurrent case workers (`--cleanup-remote` deletes temporary per-protagonist Hindsight banks upon completion):
   ```bash
   export HINDSIGHT_BASE_URL="http://127.0.0.1:8888"
   # Optional for air-gapped environments: export KRISTAL_PERLTQA_DIR="/path/to/perltqa_dir"

   python -m benchmarks.perltqa.runner \
     --preset zh_fast_fusion_segments \
     --config local/kristal_eval.toml \
     --out-dir benchmarks/results/perltqa/reproduction_full \
     --case-workers 3 \
     --workers 2 \
     --cleanup-remote
   ```
