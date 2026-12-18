# AGENTS.md: Contributor Guide

For humans and AI agents working on Kristal. What Kristal is and how to run it: [README.md](README.md).

Kristal is a multi-faceted memory framework for AI. Raw data from many apps and sources lands on one shared substrate;
each memory type is a **facet** built on top of it; all facets converge into one consumption layer; a shared person
directory and user profile sit alongside; every write and read is auditable.

> **Status: pre-alpha.** APIs may change between minor versions.

**The rules that matter most**

1. **Protocol first.** External behavior is defined by the current docs in `docs/` (concepts, data model, API).
   Change the docs first, then the code, in the same pull request.
2. **Layers never leak.** `domain` depends on nothing; dependency direction is enforced by `tests/test_boundary.py`.
3. **Trust only current docs.** `docs/design/` (proposals) and `docs/archive/` (outdated) are not a basis for implementation.
4. **Subdomains talk through services.** Capture → observation → facets → consumption and profiles. Upstream never knows
   downstream. New sources, new facets and new profile inputs are added at extension points, not by editing orchestration.
5. **Write it as a distributed service.** Kristal runs as multiple stateless replicas; every change must be correct and
   performant under concurrency (§5.1).
6. **Open by default.** Everything must run on public packages and public services, with an in-memory fallback.
   No internal dependencies, hostnames, credentials or real user data, ever (§6).

---

## 0. Kristal at a glance

Kristal is a **shell for memory**. The shell owns everything memory types share; memory types are plugged in.

| The shell (shared, built once) | Plugged in (one per memory type) |
|---|---|
| intake of many sources (recordings, transcripts, chats, assistant sessions, files) | how memories are modeled: a native `MemoryModel` (e.g. `life_timeline`) |
| cleaning, threading, segmentation, understanding (per source profile) | or an adapter to an open-source framework: an `ExternalMemoryModel` subclass (e.g. `mem0`) whose storage and retrieval stay the framework's |
| authorization (labels, grants, tickets), audit, tracing to raw items, erasure | which inputs it consumes (`sources`, deployment and app routing) |
| unified consumption (context package), persons and profiles, multi-app sharing | its own options (`[memory_types.<name>.options]`) and optional dependency (`kristal[<name>]`) |

Two entry points run the same runtime: the library (`from kristal import Kristal`) and the service (`kristal serve`,
`kristal worker`, `KristalClient`). Storage, queue, files and vectors use what is configured and fall back to local
defaults (SQLite, in-process queue, local directory, vectors in the database).

### 0.1 Module map

| Area | Where | What lives there |
|---|---|---|
| protocol | `docs/concepts.md`, `docs/data-model.md`, `docs/api.md`; `src/kristal/api/` | external behavior and request/response models |
| sources | `domain/observation/kinds/` (`blocks.py`, `audio.py`, `conversation.py`, `document.py`, `media.py`, `common.py`), `infrastructure/observation/` (`file_unpacker.py`) | two-pipeline source profiles: Turn Pipeline (`conversation/*`, `media/audio`) and Unified `ContentBlock[]` Pipeline (`document/*`, `media/{image,video,file}`) |
| pipeline | `application/pipeline/` | T1 item → T2 segment → T3 consume → T4 build, tasks, sweeper |
| memory types | `domain/memory/` (`base.py`, `registry.py`, `external.py`, `types/`) | the `MemoryModel` contract, routing, the external-framework base class, `life_timeline` |
| framework adapters | `infrastructure/memory_frameworks/` | one module per framework (`mem0.py`); imports its library only when enabled |
| reading | `application/memory/` (`context.py`, `read.py`, `retrieval.py`, `routing.py`) | context package, recall, rerank, app-level routing |
| persons and profiles | `domain/graph/`, `application/graph/` | person directory, identity, profiles, interpretation |
| access | `domain/access/`, `application/access/` | labels, read decisions, grants, tickets |
| storage | `infrastructure/storage/` (`mysql/schema.sql` is the single schema), `infrastructure/memory/` | SQL repositories (MySQL and SQLite), Redis, S3, local files, in-memory implementations |
| models | `infrastructure/llm/` | OpenAI-compatible generation, embedding, rerank; stage routing |
| wiring | `starter/` (`config.py`, `runtime.py`, `sdk.py`, `client.py`, `web/`) | settings, deployment plan, composition, library, HTTP |
| tests | `tests/` | by layer and chain; storage variants via `KRISTAL_TEST_STORAGE` |
| benchmarks | `benchmarks/` | public benchmark harnesses (not packaged) |

## 1. Repository layout

```
kristal/
├── AGENTS.md          this guide
├── contribution.md    GitHub Flow, local checks, and pull request requirements
├── README.md          overview, quickstart, configuration
├── LICENSE            MIT
├── pyproject.toml     package metadata and dependencies
├── .env.template      configuration template without secrets; copy to .env locally (.env is never committed)
├── kristal.toml.template  TOML configuration template for models, stages, and memory types
├── .coderabbit.yaml   automated AI code review and pre-merge checks configuration
├── docs/              documentation, see §2
├── src/kristal/       framework code, see §3
├── tests/             tests by layer, see §7; sample data in tests/fixtures/mock_data (fictional)
├── .github/           CI, PR guardrails, triage, issue/PR templates, security policy, and code owners
├── examples/          example configuration (model providers)
├── benchmarks/        public benchmark harnesses (not packaged; datasets and results are gitignored)
└── scripts/           maintenance and load-test scripts
```

Keep the root minimal. Discuss new top-level directories in an issue first and update this section.

## 2. Documentation

The goal of the layout: **contributors only need to read current docs; nothing else can mislead them.**

```
docs/
├── README.md          entry point: reading order, open questions, index
├── concepts.md        ┐
├── data-model.md      │ current external protocol & SDK contract (single source of truth)
├── api.md             │
├── sdk.md             ┘
├── internals/         current internal design: pipeline, storage, models, observability
├── design/            proposals under discussion, not yet accepted
├── decisions/         accepted decisions (ADRs), append-only
└── archive/           superseded or abandoned docs, read-only
```

| Directory | Contents | Basis for implementation? | How it changes |
|---|---|---|---|
| root protocol docs | what callers can observe: concepts, rules, fields, endpoints | **yes, the only one** | together with the code that changes the behavior |
| `internals/` | how Kristal works inside: pipeline, storage schema, retrieval, model stages | yes, for internals | together with the code |
| `design/` | proposals, comparisons of options | **no** | freely; once accepted, merge into current docs and archive |
| `decisions/` | one decision per file, with the reasoning | yes, as the "why" | append-only; a reversal is a new record that supersedes the old one |
| `archive/` | superseded, merged or abandoned docs | **no** | move in only, never edit |

- **External vs internal.** Protocol docs describe only observable behavior; libraries, models and table layouts go to
  `internals/`. Swapping a storage engine or a model must not touch the protocol.
- **File names.** `internals/<topic>.md`; `design/YYYY-MM-DD-<topic>.md` with status (draft / in review / accepted /
  abandoned), author and the problem it solves; `decisions/NNNN-<topic>.md` with date, decision, reasoning and impact;
  `archive/YYYY-MM-DD-<original-name>.md` whose first line says why it was archived and where the current content lives.
  Topics are lowercase English with hyphens.
- **One fact, one place.** Fields are defined only in `data-model.md`; `api.md` links to them. Rules live in
  `concepts.md`; everything else links there. Use relative links to section anchors and search for old anchors after
  renaming a heading.
- Tunable numbers are marked `[initial]`; open rules are marked `[TBD]` and listed in `docs/README.md`.
- Examples use fictional data and placeholder IDs. Never include real user data or real keys.

**Reading order for agents:** `docs/README.md` → `concepts.md` → `data-model.md` → `api.md` → `internals/` (when changing
internals) → `decisions/` (when you need the reasoning). Do not implement from `design/` or `archive/` unless asked.

## 3. Architecture

### 3.1 Layers

```
starter → api ← application → domain
                application → infrastructure → domain
```

| Layer | Contents | Must not depend on |
|---|---|---|
| `api/` | external contract: service protocols and request/response models (Pydantic) | application, infrastructure, starter |
| `starter/` | bootstrapping: configuration, logging, wiring; `web/` holds the app factory, middleware, auth and controllers | — |
| `application/` | use cases orchestrated per the API docs; `container.py` is the composition root | starter |
| `domain/` | pure rules: entities, error codes, read authorization, validation, extension-point interfaces | any other layer |
| `infrastructure/` | adapters: `clients/` (database, cache, object store, vector store, queue), `storage/` (repositories on shared storage), `memory/` (in-memory implementations for tests and local runs), `tasks/`, `llm/`, `telemetry/` | api, application, starter |

### 3.2 Subdomains

Every layer uses the **same subdomain names**, so a feature is found in the same-named package of each layer. Code
shared across subdomains lives at the layer root.

| Subdomain | Responsibility |
|---|---|
| `access` | tokens, tickets, authorization grants, read decisions, audit labels |
| `capture` | blobs, items (raw input): write, provenance, deletion |
| `observation` | substrate: items → threads → segments / observations; source profiles and strategies |
| `memory` | facets (memory types), the facet registry, the context package (consumption) |
| `graph` | persons (social graph), identity resolution, user and person profiles |
| `platform` | configuration, observability, administration |
| `pipeline` | production pipeline orchestration (application layer only) |

- Put new files into an existing subdomain. A new subdomain needs an issue and an update to this table.
- A package's `__init__.py` holds a one-line docstring and no re-exports: import from the concrete module.
- Split a package by responsibility once it grows beyond about 8 files.

### 3.3 Data flow

Each stage only knows the output of the previous stage, never how it was produced.

```
Item (raw) ─T1─► source profile ─► thread / Observation ─T2─► Segment ─revision log─T3─► dirty units ─T4─► facet memories
  capture             observation (substrate): group, extract, segment, render, understand        memory: one consumer per facet
                                                                                                     └─► profiles (graph)
```

| Stage | Produces | Knows | Does not know |
|---|---|---|---|
| capture | Item | the protocol (kind / subtype) | observation, facets |
| observation | Observation, Segment, revision log | Items + source profiles | which facets exist |
| memory | facet memories | Segments (or lower-level memories) via `MemoryReader` | source profiles, raw formats |
| profiles | person profiles | material handed over by facets | which facets exist, how segments and memories are stored |

Cross-subdomain calls go through interfaces or callbacks wired in the composition root. Asynchronous work always goes
through the task queue; task bodies carry IDs only and handlers read the latest state. Generic orchestration (T1–T4,
context package, profile service) never knows concrete sources or facets.

### 3.4 Extension points

**Add capabilities by implementing an interface and registering it. Do not edit generic orchestration.**

| To add | Implement | Register in | Untouched |
|---|---|---|---|
| a new source (kind / subtype) | an `ObservationProfile`: multi-turn dialogue/speech uses `TimelineRenderer`; static documents/media/files subclass `UnifiedBlockExtractor` (`domain/observation/kinds/blocks.py`) to normalize inputs to `UnpackedBlock[]` (`ContentBlock[]` + `locator`) and reuse `ContentBlockSegmentation` + `ContentBlockRenderer` ([internals/pipeline.md §6.7](docs/internals/pipeline.md)) | `ProfileRegistry` | T1 / T2, facets |
| a new parsable file format or multimodal analyzer | whitelist format in `domain/capture/file_formats.py` and unpack to `ContentBlock[]` in `FileUnpacker` (`infrastructure/observation/file_unpacker.py`), or implement `MediaAnalyzer` (`infrastructure/llm/`) | `AppContext` / `preflight.py` | T1 / T2, `blocks.py`, `Segment` schema |
| an open-source memory framework as a facet | an `ExternalMemoryModel` subclass (`infrastructure/memory_frameworks/<name>.py`) in either **library mode** (opt-in extra `kristal[<name>]`, lazy-imported only when configured, bridging Kristal models) or **HTTP service mode** (via `FrameworkHttpClient`, connecting to a caller-managed service URL with zero extra deps; never spawn/host external memory daemons in-process): implement `apply`, `search`, `drop`, optionally `delete_ids`, `to_messages`, `config_model` ([docs](docs/internals/external-memory.md)); `default_enabled = False`, enabled only in `[memory_types.<name>]`, never added to core `dependencies` or `kristal[all]` | `MemoryModelRegistry` (via `extra_models` in `starter/runtime.py`) | T1–T4, reading, authorization, audit |
| a new facet (memory type) | a `MemoryModel` subclass: `affected_units`, `gather`, `generate`, `order`, `present`; optionally `sources`, `ready`, `parents`, `recall`, `stages` | `MemoryModelRegistry` | T3 / T4, context package, observation |
| facet-specific endpoints | same-named packages in `api/memory/types/<facet>`, `application/memory/types/<facet>`, `controllers/memory/types/<facet>` | composition root + app factory | other facets |
| a facet feeding profiles | `profile_requests`, `profile_material`, `profile_guide`, `profile_sections` on the `MemoryModel` | — | profile service, prompts, schema |
| a profile dimension | an entry in `PROFILE_DIMENSIONS` | — | schema, profile service |
| an identity method | an `Identifier` implementation | identity orchestration | API |
| a model stage | declare it on `PromptSpec.stage`, configure the model; prompts live in the subdomain's `*_prompts.py` | model config | callers |
| an infrastructure backend | the port in `domain/ports.py` (or the repository protocol), plus an in-memory implementation if none exists | `starter/infra.py` | api, domain |

### 3.5 Rules

- **New endpoint:** model and protocol method in `api/<subdomain>/` → implementation in `application/<subdomain>/` →
  route in `starter/web/controllers/<subdomain>/`, registered in the app factory with `tags` and `summary` → tests.
- Routes declare protocol paths only (`/v1/...`, `/admin/v1/...`); the base path is added once by the app factory
  (`KRISTAL_BASE_PATH`).
- Controllers parse parameters and call services. No business logic.
- Authorization is decided in `domain` only, once. Never re-implement permission checks in controllers or adapters.
- Replacing a kernel (storage, extraction, retrieval) changes `infrastructure` and the orchestration in `application`;
  `api` and `domain` stay as they are.
- Subdomains call each other's services, never each other's repositories. A fact is stored in exactly one place.
- External dependencies (LLM, vector store, object store, queue) are defined as interfaces first. Keep the in-memory
  or mock implementation so tests and the quickstart run without any infrastructure.

## 4. Code style

- **Python 3.11.** Do not use 3.12+ features (`type X = ...`, PEP 695 generics, `itertools.batched`, `typing.override`,
  reusing the same quote type inside f-strings). Type-annotate; use `from __future__ import annotations`.
- **English everywhere:** identifiers, docstrings, comments, log messages, error messages, docs.
  *Migration exception:* until the English pass before the public release, migrated comments, docstrings, log and
  error messages stay in Chinese and new code follows the surrounding language. Identifiers are English from the start.
- Module and class docstrings explain *why* and link to the relevant doc section. No line-by-line comments; keep
  comments short and only where the code cannot speak for itself.
- **Imports:** absolute across layers (`from kristal.domain.errors import ...`), relative within a layer
  (`from ..support import ...`); absolute imports first, then a blank line, then relative imports. The boundary test
  relies on this.
- **No dots in field names; use underscores.** Applies to prompt output formats, API fields and stored JSON keys
  (`life_timeline_experience`). Models turn dotted keys into nested objects. Dots are fine in identifier values
  (`memory.created`, task names) and JSON paths. Guarded by `tests/test_no_dotted_fields.py`.
- **Closed value sets use `StrEnum`** in `domain/models.py`; reference members, not string literals. The API layer uses
  `Literal`; tests keep both in sync. In 3.11, `"x" in SomeEnum` raises — check membership against tuples.
- Errors are raised via `DomainError` and the factories in `domain/errors.py`; codes match `api.md`. Do not invent
  error codes elsewhere.
- **Configuration** comes from `KRISTAL_*` environment variables read in `starter/config.py`; update `.env.template`
  with every new setting. Secrets use `SecretStr` and live only in `.env` or the deployment's secret store.
- Infrastructure clients live in `infrastructure/clients/`, are assembled lazily by `starter/infra.py` and are
  disabled when not configured. Table names, cache keys, object keys and collection names get the configured prefix
  through the client helpers; never hand-write them.
- **Logs are written for debugging.** Each business step logs through `telemetry.logs.step(stage, what, **data)` with
  the full data it worked on. Never log secrets, tokens or signatures (`step` redacts them); log file contents as size
  and sha256 only. Deployments decide log level and retention for user content. Wrap thread-pool submissions with
  `telemetry.trace.carry` so trace IDs propagate.
- New dependencies go into `pyproject.toml`. Prefer stable releases published more than 7 days ago, avoid unbounded
  version ranges, and use only licenses compatible with MIT (MIT, BSD, Apache-2.0, ISC, PSF).

### 4.0 Quality bar

Kristal is read, reused and extended by people we never meet. Every change is held to this bar:

- **Readable first.** Names say what a thing is in the domain (`segment`, `memory_unit`, not `data2`). A function does
  one thing and fits on a screen; split it when a reader has to scroll to follow it. Prefer plain code over clever code.
- **Simple, not shallow.** Solve the actual problem with the smallest design that keeps the layering and extension
  points intact. No speculative options, no dead code, no commented-out code, no copy-paste: share the abstraction.
- **Robust by construction.** Validate at the boundary (API models, configuration, external responses), then trust the
  types inside. Every external call has a timeout and a clear failure mode; retries are bounded and only for errors
  that are safe to retry. Writes are idempotent; concurrent paths are covered by a test (§5).
- **Errors are handled where they can be handled.** Raise `DomainError` with the documented code; do not swallow
  exceptions. A broad `except` is allowed only at a process or task boundary and must log with the stack.
- **No test-only branches in product code.** Do not reach into another module's private attributes; if a test needs a
  seam, add a proper port or parameter.
- **Configuration has one precedence order** (arguments → environment → `kristal.toml` → defaults) everywhere,
  including the library. Tunable numbers live in one place, named, with an `[initial]` marker.
- **Public surfaces are stable.** `Kristal`, `KristalClient`, the HTTP protocol, configuration names and table
  schemas are public API: change them deliberately, document the change, and say so in the release notes.
- **Every bug fix starts with a failing test**, and every new behavior comes with tests at the right layer
  (domain rule → unit test; orchestration → service test; wire behavior → HTTP test; storage → repository contract
  test on memory, SQLite and MySQL).
- **Leave it cleaner.** If you touch a confusing piece of code, make it clearer in the same change, within reason.

### 4.1 Prompts

Prompt wording drives output quality, so prompt changes are reviewed like behavior changes:

- Prompts live in the owning subdomain's `*_prompts.py`; shared writing rules are reusable blocks, not copies.
- Format and protocol fixes (output schema, field names, enums, placeholders) can be made freely.
- Wording changes must come with evaluation results (§7) in the pull request, listing the sentences that changed.

## 5. Distributed systems and performance

### 5.1 Hard rules

**Horizontal scaling is mandatory.** No change may introduce a single point: no work that only one instance can do, no
global lock, no single hot key, no "leader" scan. Throughput must grow by adding instances. Reviews check this.

Kristal is **stateless and multi-replica**: any request may hit any instance, and instances restart or scale at any
time. The in-memory backend (`KRISTAL_STORAGE=memory`) is single-replica and exists for tests and local runs.
**Never keep business state in process memory**; read and write it through repositories.

| Aspect | Rule |
|---|---|
| State | Business data lives in shared storage (database, cache, vector store, object store), never in process memory or local files. In-process caches must be disposable and rebuildable, with a clear invalidation story across instances. |
| Concurrency | Several instances may process the same user or record at once. Writes are idempotent (idempotency keys, upserts, conditional updates). Cross-instance mutual exclusion uses a distributed lock with a TTL that only its owner releases; never substitute a process-local lock. |
| Async tasks | The pipeline runs on the task queue. State lives in the database; messages carry object IDs only and are deduplicated per object; handlers read the latest state and catch up in one go. Tasks are retryable and safe to deliver more than once. Never run model calls or other long work on request threads, and never rely on in-memory timers; use the queue's delayed delivery. |
| Time | Timers and timeouts are judged by timestamps in storage, not by an instance's clock state. Scheduled work triggered on many instances must deduplicate. |
| IO | Batch whenever possible: bulk reads and writes, chunked `IN (...)`, collect then commit. No per-item database, cache, vector-store or remote calls inside loops. Every external call has a timeout. |
| Queries | Every query is scoped by `(account_domain, user_id)` and hits an index. Push authorization filters into the query; never load everything and filter. Paginate with cursors, not large offsets. |
| Resources | Size connection and thread pools as "per instance × replicas" so shared databases and caches are not exhausted. Long-lived connections must reconnect. |

## 6. Open-source hygiene

Kristal is public code. Every contribution must keep it buildable and runnable by anyone:

- **Public dependencies only.** Everything installs from public PyPI. No vendored proprietary SDKs, private package
  indexes or company-internal services.
- **Every external service is optional.** Database, cache, queue, object store, vector store and model providers are
  behind interfaces, configured by environment variables, and have an in-memory or mock fallback. `pip install kristal`
  plus the in-memory backend must run the quickstart and the full test suite with zero infrastructure.
- **Model providers are generic.** Use OpenAI-compatible endpoints configured by URL, model and API-key variable.
  Provider-specific headers go into configuration (`extra_headers`), not code.
- **No internal or private content:** no internal hostnames, URLs, account names, ticket links, internal product names,
  environment names or incident references in code, comments, docs, tests or commit messages.
- **No secrets, no real data.** Never commit `.env`, keys, tokens or real user data. Sample data under `examples/` and
  test fixtures are fictional. Demo credentials in sample data must be obviously fake and only work locally.
- When porting code from the internal system, strip internal dependencies and names in the same change; the English
  rewrite of comments and messages happens later in one pass. Internal design records, decision logs and
  development history are never published.

## 7. Testing and evaluation

### 7.1 Local setup

```bash
conda create -n kristal python=3.11 -y
conda activate kristal
pip install -e ".[dev]"                                   # public PyPI only
cp .env.template .env                                     # optional; kristal.toml works too
```

- Private configuration (internal model gateways, real keys, verification scripts) goes into `local/`, which is
  gitignored. Point to it with `KRISTAL_CONFIG=local/kristal.toml`.
- Model configuration examples for public providers live in `examples/config/`.

### 7.2 Checks

| What | Command | When |
|---|---|---|
| unit + end-to-end (in-memory) | `python -m pytest` | before every commit |
| the same suites on SQLite | `KRISTAL_TEST_STORAGE=sqlite python -m pytest` | after changing storage, repositories or SQL |
| the same suites on MySQL | `KRISTAL_TEST_STORAGE=mysql KRISTAL_TEST_MYSQL_URL=mysql://user:pw@host:3306/empty_db python -m pytest` | same |
| flow check against a running server | `KRISTAL_STORAGE=memory KRISTAL_MOCK_DATA_DIR=tests/fixtures/mock_data KRISTAL_LLM_PROVIDER=mock KRISTAL_ADMIN_TOKEN=flow-check KRISTAL_PIPELINE=local KRISTAL_PIPELINE_SILENCE_SECONDS=3 KRISTAL_PIPELINE_DEBOUNCE_SECONDS=3 kristal serve &` then `python scripts/flow_check.py --base http://127.0.0.1:8000` | after changing endpoints, permissions or sample data |
| layer boundaries | included in pytest (`tests/test_boundary.py`) | same |
| static checks | `python -m pyflakes src scripts tests` | before every commit |
| Redis and multi-instance | add `KRISTAL_TEST_REDIS_URL=redis://...`; `KRISTAL_TEST_CLUSTER=1` with `KRISTAL_MYSQL_*`, `KRISTAL_REDIS_URL`, `KRISTAL_S3_*` | after changing storage, tasks or the pipeline |
| load tests | `scripts/load_test.py delivery / pipeline / persons`, `scripts/standalone_stress.py`, `scripts/read_bench.py` ([docs/internals/testing.md](docs/internals/testing.md)) | after changing the pipeline, locking or storage |
| facet evaluation | benchmark scripts under `scripts/` on public datasets | after changing prompts, models or facets |

- Tests are organized by layer and chain; see [docs/internals/testing.md](docs/internals/testing.md). CI runs memory and SQLite on Python 3.11 / 3.12, plus MySQL with Redis.
- Fix bugs by first writing a failing test that reproduces them.
- Integration tests clean up everything they create (`try/finally`) and verify zero leftovers.
- When an endpoint or the sample data changes, update the examples and docs that exercise them in the same change.

## 8. Git and pull requests

- `main` is always releasable: tests pass and the server starts.
- Follow [GitHub Flow](contribution.md). Branch from the latest `main`, keep the branch short-lived, and target
  `main` directly. See the [contribution guide](contribution.md#create-a-branch) for branch prefixes.
- Before squash-merging, sync with `main`, pass required status checks (`PR metadata and repository guards` and
  `CI Gate` in [`.github/workflows/`](.github/workflows/)), address automated CodeRabbit pre-merge checks and review
  threads, and obtain [code owner](.github/CODEOWNERS) approval. Changes to the diff invalidate prior approvals.
- One commit does one thing. **Commit messages, PR titles and descriptions are in English**: PR titles and commit
  headlines use Conventional Commits (`<type>(<scope>): <imperative summary>`, ≤ 72 characters), followed by a blank
  line and *why* the change was made.
- Protocol changes and the matching code change belong in the same pull request.
- Commit with your own identity; never rewrite other people's authorship.
- Never commit `.env`, logs, secrets, real user data, `.DS_Store` or `__pycache__`. Never force-push `main`.
- Do not push to the shared remote or change repository visibility without maintainer approval.

### 8.1 Working as a team

- **Design before code.** A change that adds a source, a memory type, an adapter, a table, a configuration key or an
  endpoint starts with a short proposal in `docs/design/YYYY-MM-DD-<topic>.md`: scope, interfaces, data and protocol
  changes, tests, risks. Review it, then implement; when merged, fold it into the current docs and archive it.
- **Own a slice.** One pull request touches one area of the module map where possible. Cross-area changes (for
  example a new hook on `MemoryModel` plus its first user) land kernel first, then the user, as separate commits.
- **Contracts are shared.** `MemoryModel`, `ExternalMemoryModel`, `ObservationProfile`, repository protocols, the
  schema and the protocol docs are used by everyone: changing them needs a reviewer who owns a consumer.
- **Schema changes** go into `infrastructure/storage/mysql/schema.sql` only (SQLite derives from it), with a note on
  how existing databases upgrade.
- **Every PR** passes `python -m pytest`, the SQLite run when storage is touched, and `pyflakes`; new behavior has
  tests at the right layer; docs and `.env.template` are updated in the same PR.
- **Adapters** pin the framework version, keep imports inside their module, never weaken the withdrawal guarantee
  (withdrawn content must really be deleted), and come with an integration test that skips when the extra is absent.

## 9. Releases

- Package: [`kristal` on PyPI](https://pypi.org/project/kristal/). Repository: `2049lab/kristal`.
- Versioning follows SemVer; while in `0.x`, minor versions may break APIs and must say so in the release notes.
- Release steps: bump `version` in `pyproject.toml` and `kristal.__version__`, tag `vX.Y.Z`, build with
  `python -m build`, run `twine check dist/*`, then upload. Upload tokens are scoped to the `kristal` project and are
  passed through the environment (`TWINE_USERNAME=__token__`, `TWINE_PASSWORD`), never written to files or committed.
- npm `kristal` is taken; a future JS SDK uses a scoped name (e.g. `@kristal/sdk`) or `kristal-memory`.
