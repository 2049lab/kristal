# Proposal: Migrating the internal memory server into Kristal

- Status: Accepted
- Author: Lin Dong
- Date: 2026-11-25
- Problem: Kristal's framework code lives in an internal service (`personal-context-mem-server`) that depends on
  company infrastructure, Chinese-only comments and prompts, and internal model gateways. This proposal defines what
  is migrated, what changes, how infrastructure becomes optional, how Kristal is consumed as a library and as a
  service, and in which phases the work happens.

## 1. Goals and non-goals

Goals:

- `pip install kristal` gives a persistent, single-node memory framework with zero infrastructure besides a model API.
- The same code scales out to a multi-replica service when the user configures shared infrastructure.
- Two forms with one core: an embeddable Python library and an HTTP service (plus an HTTP client).
- Public dependencies and public model providers only; English code, docs and prompts (Chinese kept as a language pack).
- Ship a finished product: users see the framework and its product docs, not the internal development history.

Non-goals:

- Keeping the internal service and Kristal on one code base. The migration is a **one-time copy**; the internal
  service keeps evolving on its own.
- Re-designing the memory architecture. The architecture is migrated as is; only adapters, naming and language change.
- Publishing internal design records, decision logs or development history.

## 2. Baseline

| Item | Value |
|---|---|
| Source repository | `personal-context-mem-server` (internal) |
| Baseline commit | `c609d25ac6bf93e69641b61bada64b39f4693ef7` (2026-11-24) |
| Source size | ~27.4k lines: domain 10.4k, application 7.7k, infrastructure 6.2k, starter 1.8k, api 1.3k |
| Tests | 475 tests, in-memory, no infrastructure, ~24 s (473 passed, 2 skipped at baseline) |
| Docs | 54 Markdown files, ~12.3k lines, Chinese |

Later internal fixes are ported by diffing against this baseline commit.

## 3. Engineering architecture (as is)

### 3.1 Layers

```
starter → api ← application → domain
                application → infrastructure → domain
```

- `api`: protocols and Pydantic request/response models. No web framework.
- `application`: use cases; `container.py` is the composition root. Services are synchronous, take Pydantic requests
  plus a `Caller`, return plain data and raise `DomainError`.
- `domain`: pure rules and extension-point interfaces.
- `infrastructure`: adapters (storage, queue, models, telemetry) and in-memory implementations of every port.
- `starter`: configuration, runtime assembly, FastAPI app, worker. **FastAPI is only imported here.**

### 3.2 Runtime assembly

Today the runtime is selected by three settings: storage (`memory` / `mysql`) × pipeline (`off` / `local` / `mq`) ×
model provider (`mock` / `config`). The web API and the background worker share one process and one runtime; a sweeper
thread re-dispatches stuck work using a Redis lease per shard.

### 3.3 Ports and implementations

| Area | Ports | Implementations today |
|---|---|---|
| Tasks | `TaskQueue`, `Dedup`, `Locker`, `Counter` | in-memory; Redis + internal message queue |
| Models | `Generator` (`PromptSpec` routed by stage), `Embedder`, `Reranker` | mock; OpenAI-compatible router |
| Vectors | `VectorIndex` | in-memory; Milvus; disabled |
| Storage | ~25 repository protocols | in-memory; MySQL (37 tables) + Redis |
| Files | `BlobStorage`, `MediaStore`, `MediaClipper` | in-memory; S3-compatible object store; ffmpeg |
| Observability | `logs.step`, trace context, LLM tracing | loguru; optional Langfuse |

Every port already has an in-memory implementation. This is what makes the library form cheap.

## 4. Memory architecture (as is)

### 4.1 Data flow

```
Item (raw, ODS) ─T1─► thread / Observation ─T2─► Segment ─revision log─T3─► dirty units ─T4─► facet memories (DWS) ─► Context (ADS)
 capture               observation: group, extract, segment, render, understand         memory: one consumer per facet
                                                                                          └─► person profiles (2 layers) ─► interpretation
cross-cutting: access (visibility, labels, withheld + tickets, permissions) and audit (change feed, audit log)
```

- **Incremental engine (generic):** revision log, per-facet cursors, dirty units, debounce, conditional writes and full
  version history. Adding a source or a facet never touches T1–T4.
- **Labels ("ingredient lists"):** a memory stores the set of data classes it was built from
  (writer × kind/subtype × visibility); every read decides per class. Permission changes apply on the next read
  without regeneration.
- **Person codes:** observations and memories reference people as `{{p_N}}` / `{{me}}`; names are resolved at read
  time, so renames and relationship changes never require regeneration.

### 4.2 Extension points

| Extension | Interface |
|---|---|
| new source (kind / subtype) | `ObservationProfile` composed of strategies (`ThreadResolver`, `UnitExtractor`, `SegmentationPolicy`, `SegmentRenderer`, `SegmentUnderstander`, `ObservationBuilder`, optional `IdentityResolver`) |
| new facet (memory type) | `MemoryModel` subclass, registered in `MemoryModelRegistry` |
| facet feeding profiles | `profile_requests`, `profile_material`, `profile_guide`, `profile_sections` |
| profile interpretation | `InterpretationPiece` |
| identity method | `Identifier` |

### 4.3 Coverage at baseline

- Sources in the observation layer: audio with caller-provided transcripts, and transcript conversations.
- Facets: one, `life_timeline` (year / month / day narrative, life events, styles, stories), ~4.5k lines.

### 4.4 Mapping to Kristal concepts

| Kristal concept | Code |
|---|---|
| Substrate | capture + observation |
| Facet | `MemoryModel` (one memory type) |
| Context | `ContextPackage` (`/v1/context:query`) |
| Persons & profiles | graph subdomain |
| Audit | labels, change feed, audit log |

**Naming clash:** the code uses `facet` for the level inside a memory type (day / month / year), 54 occurrences
including a database column. It is renamed to `level` so that `facet` means a memory type everywhere.

## 5. Migration scope

| Block | Lines | Decision |
|---|---|---|
| Generic core: observation, memory framework, context, access and audit, persons, platform | 15.0k | migrate |
| `life_timeline` facet incl. life events | 4.5k | migrate as the reference facet |
| Person profiles | 1.0k | migrate (core feature) |
| MySQL / Redis / object store / Milvus adapters, sweeper, worker | 2.9k | migrate, adapt (§6.1) |
| Multimodal identity recognition | 1.5k | migrate, **disabled by default** |
| Profile interpretation (letter, growth, parallel, …) | 1.1k | migrate, **disabled by default** |
| Chinese writing checks | 0.4k | migrate into the `zh` language pack |
| Workbench (read-only debugging UI) | 0.4k | migrate later, optional |
| Company infrastructure adapters | 0.7k | remove or replace (§6.1) |

Recognition and interpretation are woven into ~13 files (person repositories, person API, the `life_timeline`
facet). Carrying them with a feature switch is cheaper than cutting them out.

Not migrated: vendored proprietary SDKs, internal schema-provisioning workflow (the schema itself is kept), scripts
bound to internal environments or partners, `docs/design`, `docs/decisions`, `docs/archive`, IDE settings, the
internal Dockerfile.

## 6. Required changes

### 6.1 Infrastructure

| Today | Kristal |
|---|---|
| internal KMS client and config-cache patch | remove; secrets come from environment variables (`SecretStr`) |
| internal log-center integration (JSON stdout format, logger hijack workarounds) | remove; loguru to stderr and file, optional JSON |
| internal message queue SDK | replace with a Redis Streams `TaskQueue` (delayed delivery, at-least-once) |
| Redis via internal service discovery | plain `redis://` URL (standalone or cluster) |
| internal object store client | generic S3 client (AWS, MinIO, any S3-compatible store) |
| internal platform environment export | remove |
| MySQL, Milvus, ffmpeg | keep; Milvus and ffmpeg optional |
| internal-only dependencies | drop from `pyproject.toml` |

### 6.2 Model providers

The internal gateway is OpenAI-compatible, so chat and embeddings only need configuration. Small code changes:

- Gateway-specific headers → generic `extra_headers` in the model config; gateway-specific class names renamed.
- Rerank request format: today it sends `{id, text}` documents plus an `instruct` field; add a format option for
  providers that expect plain strings (Jina, Cohere, SiliconFlow).
- A `default` model fallback for stages, so a user can configure a single model (19 stages are declared today).
- Ship example configs: OpenAI, DeepSeek, Gemini, Qwen (DashScope), and local OpenAI-compatible servers (Ollama, vLLM).
- If no model is configured but `OPENAI_API_KEY` is set, use OpenAI defaults; otherwise fail at startup with guidance.
  The mock generator stays for tests only.
- Multimodal identity uses `video_url`, which is not part of the OpenAI format; it stays behind the recognition switch.

### 6.3 Observability

- Langfuse becomes the optional extra `kristal[langfuse]`. The code already uses the standard Langfuse Python SDK 3.x
  (`Langfuse(public_key, secret_key, host, …)`, `start_observation`, `create_trace_id`, `flush`) and imports it lazily,
  so it works with Langfuse Cloud or any self-hosted Langfuse without code changes. Clean up the internal default host,
  the service tag, the environment fallback and KMS-based secrets. Verify once against Langfuse Cloud.
- `xrayTraceId` → `trace_id` everywhere: request header `X-Trace-Id`, response body, log context, Langfuse metadata.

### 6.4 Protocol

- `trace_id` rename (§6.3).
- Error messages in English (in the English pass, §6.6); error codes unchanged.
- The base path is configurable (`KRISTAL_BASE_PATH`, default empty).
- HTTP responses keep the envelope `{code, msg, data, trace_id}`. Library methods return `data` directly and raise
  `KristalError(code, msg, details)` with the same codes (§8.2).

### 6.5 Renames

`mem_server` → `kristal`; `MEM_SERVER_*` → `KRISTAL_*`; `facet` (level) → `level`; internal product, partner and
environment names removed from code, comments, docs and sample data.

### 6.6 Language

Translating code text is done **last, in one English pass right before the public release** (phase 4). Until then,
comments, docstrings, log and error messages stay in Chinese, and new code follows the surrounding language, so that
reviews during the migration stay easy.

| What | Size | Treatment |
|---|---|---|
| comments | 966 lines (95% Chinese) | rewrite in English, shorter |
| docstrings | ~1.8k lines | rewrite in English |
| log and error strings | ~1.7k lines | English |
| prompts | ~1.3k lines | language packs (below) |

Prompts are not translated blindly. A `language` setting selects a prompt pack: `zh` is the current tuned version;
`en` is written and evaluated before it becomes available. Language-bound logic moves into the same packs:
the Chinese writing checks, character-count thresholds (e.g. 60-character signals, 300-character minimum per day),
display words for the user and unknown speakers ("I" / "you" / "someone else"), pinyin name matching and the lunar
calendar (`kristal[zh]`).

### 6.7 Docs, scripts and sample data

- Internal docs are not migrated: no design proposals, decision records, archives, evaluation reports or partner
  material. Kristal ships product docs only, written fresh in English: concepts, data model, API, architecture,
  pipeline, extension guide, quickstart.
- Migration material (including this proposal) lives in the private repository only and is removed before the public
  release (§9, phase 4).
- Keep scripts that run on public infrastructure (flow check, load test, seeding); drop the rest.
- Keep the fictional sample story; add an English one later.

### 6.8 Configuration

Settings come from three sources with one schema; the first one that sets a value wins:

1. arguments to the library (`Kristal(**settings)` / `Kristal.from_config(dict)`);
2. environment variables `KRISTAL_*`, also read from a `.env` file (twelve-factor, Docker-friendly);
3. an optional `kristal.toml` (`./kristal.toml` or `KRISTAL_CONFIG`);
4. built-in defaults.

Flat settings (database URL, Redis URL, S3 bucket, paths) are usually environment variables. Nested settings — models,
stage routing, embedding and rerank — live in `kristal.toml` (`[models.<name>]`, `[stages]`, `[embedding]`,
`[rerank]`), which replaces the JSON model config. API keys are referenced by environment-variable name, never
written in the file. TOML is read with the standard-library `tomllib` (Python 3.11), so it adds no dependency and is
the common choice in Python projects. Zero config still works: with `OPENAI_API_KEY` set, `Kristal()` runs standalone
with OpenAI defaults.

## 7. Infrastructure selection

There are two deployment modes. Users do not pick a mode; they configure infrastructure, and Kristal uses what is
configured and falls back to defaults for the rest.

### 7.1 Per-component selection

| Component | When configured | Default |
|---|---|---|
| database | MySQL | SQLite file (`~/.kristal/kristal.db`, path configurable), WAL mode |
| file storage | S3-compatible store | local directory (`~/.kristal/blobs/`) |
| vectors | Milvus | a table in the database with brute-force similarity (SQLite or MySQL) |
| dedup, locks, counters | Redis | in-process |
| tokens, tickets, nonces | Redis | stored in the database (so issued tokens survive restarts) |
| task queue | Redis Streams | in-process queue + sweeper |
| models | user config | required (see §6.2) |
| LLM tracing | Langfuse | disabled |

Durability without a message queue comes from an existing design rule: state lives only in the database, task
messages carry object IDs only, and the sweeper re-dispatches stuck items, lagging cursors and overdue dirty units from
the database. After a restart the in-process queue is empty, and the sweeper rebuilds the work.

The in-memory backend is kept for tests and for explicit use (`Kristal(storage="memory")`); it is not a deployment mode.

### 7.2 Deployment modes and safety

| Mode | Derived when | Guarantees |
|---|---|---|
| standalone | Redis is not configured | a **single-instance lease** in the database: a second process fails to start with a message to configure Redis first |
| cluster | Redis and MySQL are configured | startup validates that every shared component is present (e.g. S3 is required when files are written, because a local directory is not shared) |

Without the lease, two processes sharing MySQL but not Redis would run with process-local locks and queues and
silently corrupt results. Startup logs the resolved setup, for example:
`deployment=standalone db=sqlite(~/.kristal/kristal.db) queue=in-process blobs=local vectors=db llm=openai`.

### 7.3 New components for standalone

- SQLite repositories, derived from the MySQL repositories (~1.9k lines, ~30 MySQL-specific statements).
- Database-backed vector index, local-directory blob storage, database-backed tokens / tickets / nonces.
- A single-process sweeper and the single-instance lease.
- An assembly step that resolves components from configuration (replaces storage × pipeline in `starter/runtime.py`).

## 8. Two forms: library and service

### 8.1 Library

```python
from kristal import Kristal

k = Kristal()                                   # standalone defaults; or Kristal.from_config("kristal.yaml")
k.add(user_id="alice", items=[...])             # write items (ItemAppService)
k.flush()                                       # run the pipeline until idle (library convenience)
k.context(user_id="alice", query="...")         # unified consumption (ContextAppService)
k.memories(user_id="alice", facet="life_timeline", level="day")
k.trace(memory_id)                              # provenance: memory → segments → items
k.audit(user_id="alice")
```

The facade lives in the entry layer next to the server. It builds a `Caller` for a default app and account domain
(multi-app use: `k.app("glasses")`) and calls the existing application services. Background work runs on the
in-process queue; `flush()` drains it.

### 8.2 Service and client

- `kristal serve`: the FastAPI service with the current protocol (`/v1/...`), web and worker in one process.
- `KristalClient(base_url, ak, sk)`: HTTP client with the same method names as the library.

| | Success | Failure |
|---|---|---|
| HTTP | `{code: 0, msg, data, trace_id}` | `{code, msg, data}` with the HTTP status |
| library | returns `data` | raises `KristalError(code, msg, details)` |

Partial results (`withheld`, `complete`) are part of `data` in both forms. This matches the current code: services
already return data and raise `DomainError`; the envelope is added only by the HTTP layer.

### 8.3 Packaging

| Install | Adds |
|---|---|
| `kristal` | core, standalone mode (SQLite, local files, in-process queue): pydantic, loguru, httpx |
| `kristal[server]` | fastapi, uvicorn |
| `kristal[mysql]` | SQLAlchemy, PyMySQL |
| `kristal[redis]` | redis |
| `kristal[s3]` | boto3 |
| `kristal[milvus]` | pymilvus |
| `kristal[langfuse]` | langfuse |
| `kristal[zh]` | pypinyin, lunar_python |

## 9. Phases

Phases 1–3 happen in the private repository (development versions `0.0.x`). Phase 4 is the English pass and the
public release.

| Phase | Outcome | Scope | Exit criteria |
|---|---|---|---|
| 1. Port and clean | code in Kristal, no internal dependencies | copy baseline; renames (§6.5); remove and replace company infrastructure (§6.1); model config changes (§6.2); observability and protocol changes (§6.3, §6.4); configuration (§6.8); recognition and interpretation behind switches | all tests green in memory; `test_boundary` forbids internal packages |
| 2. Standalone + library | `pip install kristal` works long-term | §7.3 components; library facade (§8.1); `kristal serve`; packaging extras; example model configs; quickstart | quickstart runs on a clean machine with only a model key; restart keeps data and resumes work; second process refused |
| 3. Production | multi-replica deployment | Redis Streams queue; S3; MySQL and Milvus validated; cluster checks; `KristalClient`; schema management; workbench; CI | integration tests with zero leftovers; multi-replica load test |
| 4. English pass and public release (0.1.0) | a finished product in public | English comments, docstrings, logs and errors (§6.6); English product docs (§6.7); repository scan for internal names; remove migration material; publish with a fresh history (single initial commit) | no Chinese outside the `zh` language pack; no internal names; repository made public |
| 5. Languages and evaluation (0.2.0) | English users, measurable quality | `en` prompt pack and writing checks; display strings; language-aware thresholds; public benchmarks (LoCoMo, LongMemEval) | evaluation targets met in both languages |
| 6. Extensions | ecosystem | more sources (chat, documents, images, events); more facets; MCP server; JS SDK; recognition and interpretation polish | — |

### 9.1 Status

| Phase | Status | Evidence |
|---|---|---|
| 1. Port and clean | done | 480 tests on memory; no internal packages (`test_boundary`); flow check 102 / 104 |
| 2. Standalone + library | done | SQLite, local files, DB-backed vectors and short-lived state, lease, sweeper recovery; `Kristal` facade; `kristal serve`; extras; restart, kill -9 and second-process tests; real-model run |
| 3. Production | done | Redis Streams queue, S3, Milvus (Lite), MySQL with auto schema; deployment checks; `KristalClient`; separate `kristal worker`; CI (memory, SQLite, MySQL + Redis) |
| 4. English pass and public release | next | — |

Phase 3 validation on a local MySQL 9.7, Redis, MinIO and Milvus Lite:

- Tests: 535 on memory, 520 on SQLite, 546 on MySQL + Redis; line coverage 92% across the three runs.
- Multi-instance (real processes): shared apps, tokens and files; Redis queue consumed by two instances; one instance
  killed mid-pipeline; exactly one narrative per day; web-only instance with a separate worker; user deletion clean.
- Load tests: queue delivery (2880 signals, 96% merged, no lost updates, no concurrent execution of one object);
  pipeline (30 users, concurrent reads, 20 consecutive runs including chaos redelivery, 21–24 s each); persons on real
  infrastructure (20 users, 2 instances, no deadlocks, ledger checks pass); read throughput 82 req/s for one
  standalone process (46 with INFO logs), 96 / 125 / 150 req/s for 1 / 2 / 3 cluster instances on one laptop.
- Fixed on the way: MySQL deadlocks (transaction retry), SQLite read contention (shared connection), log work when
  logging is off, envelope re-encoding, long tail on short locks (local wait and jittered backoff).

Not covered yet: a standalone Milvus server (only Milvus Lite); container images (out of scope for now).

## 10. Decisions

Agreed:

1. One-time copy from the baseline commit; no shared code base with the internal service.
2. Two deployment modes, derived from configuration: standalone (default) and cluster. Each component uses the user's
   configuration when present and falls back to a default otherwise.
3. Default database is SQLite; MySQL when configured.
4. Standalone mode holds a single-instance lease; startup refuses a second process.
5. Langfuse is an optional extra.
6. `xrayTraceId` is renamed to `trace_id`.
7. HTTP keeps the `{code, msg, data}` envelope; library methods return data and raise errors.
8. Standalone persistence ships in the first public release (0.1.0).
9. Standalone vector storage: a table in the database with brute-force similarity.
10. Configuration: library arguments > `KRISTAL_*` environment variables (and `.env`) > `kristal.toml` > defaults (§6.8).
11. Code text is translated to English last, in one pass before the public release.
12. Internal docs and development history are not published; the public repository starts from a fresh history.

No open questions at the moment.


## 11. Risks

| Risk | Mitigation |
|---|---|
| English prompts produce weaker memories | keep `zh` as the tuned default; release `en` only after evaluation |
| Divergence from the internal service | baseline commit recorded; port fixes by diff |
| SQLite write contention under heavy pipelines | WAL mode, batched writes; MySQL for heavier single-node use |
| Brute-force vector search slows down for large users | per-user scoping; switch to Milvus or an embedded index when needed |
| Scope creep in phase 1 | phase 1 changes adapters, names and configuration only; no behavior changes |
| Internal history leaks into the public repository | publish from a fresh history; scan for internal names before release |
