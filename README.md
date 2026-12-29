<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kristal-banner.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/kristal-banner-light.svg">
  <img alt="Kristal — One memory. Many facets." src="https://raw.githubusercontent.com/2049lab/kristal/main/docs/assets/kristal-banner-light.png" width="100%">
</picture>

<p align="center">
  <strong>Kristal is an open-source context framework for sharing long-term memory across apps and devices.</strong><br>
  Connect each source once. Query multiple engines through one API with shared permissions and auditing.
</p>

<p align="center">
  <a href="#quickstart"><img src="https://img.shields.io/badge/Quickstart-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white&amp;labelColor=555" alt="Quickstart"></a>
  <a href="#memory-facets"><img src="https://img.shields.io/badge/Memory_facets-00896B?style=flat-square&amp;logo=databricks&amp;logoColor=white&amp;labelColor=555" alt="Memory facets"></a>
  <a href="#benchmarks"><img src="https://img.shields.io/badge/Benchmarks-7053BA?style=flat-square&amp;logo=speedtest&amp;logoColor=white&amp;labelColor=555" alt="Benchmarks"></a>
  <a href="https://github.com/2049lab/kristal/blob/main/docs/README.md"><img src="https://img.shields.io/badge/Docs-2E79B5?style=flat-square&amp;logo=github&amp;logoColor=white&amp;labelColor=555" alt="Docs"></a>
  <a href="https://github.com/2049lab/kristal/blob/main/contribution.md"><img src="https://img.shields.io/badge/Contributing-C45132?style=flat-square&amp;logo=git&amp;logoColor=white&amp;labelColor=555" alt="Contributing"></a>
  <a href="https://github.com/2049lab/kristal/blob/main/README.zh-CN.md"><img src="https://img.shields.io/badge/%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-49525F?style=flat-square&amp;logo=googletranslate&amp;logoColor=white&amp;labelColor=555" alt="简体中文"></a>
</p>

## Quickstart

Python 3.11 / 3.12 · MIT · Pre-alpha

```bash
pip install kristal

# Optional memory engines and HTTP server (install on demand)
pip install "kristal[timem]"
pip install "kristal[server]"
```

The agent queries release rules from `runbook` and deployment logs from `ops` in one call.
The code runs locally with SQLite and a mock model. No API key required.

```python
from kristal import Kristal

records = {
    "runbook": [
        {"role": "user", "content": "Rollout requires 24h in canary and <0.5% errors."},
        {"role": "user", "content": "Rollout windows open daily at 10:00 and 16:00."},
    ],
    "ops": [
        {"role": "user", "content": "Thu 09:00 — Started the v2.0 canary."},
        {"role": "user", "content": "Thu 15:00 — Hotfix deployed. Canary timer reset."},
        {"role": "user", "content": "Fri 10:00 — The error rate is 0.2%."},
    ],
}
query = (
    "Can v2.0 roll out at 10:00 on Friday? "
    "If the error rate holds, when is the earliest eligible window?"
)

with Kristal(app="agent", llm_provider="mock") as k:
    for app, msgs in records.items():
        k.app(app).add(msgs, user_id="release", external_id="v2", visibility="domain")
    if not k.flush():
        raise TimeoutError("Memory processing timed out")
    ctx = k.context("release", query, memory_types=["life_timeline"])
    for hit in ctx["sections"][0]["memories"]:
        for item in k.trace("release", hit["memory_id"])["items"]:
            for msg in item["payload"]["messages"]:
                print(item["owner_app_id"], msg["content"][0]["text"])
```

The output lists the five source messages retrieved via `context()` and `trace()`. The mock model
leaves the release decision to the caller.

**The first eligible window is Friday at 16:00.** At 10:00, the error rate is within the limit, but
only 19 hours have elapsed since the restart. The canary reaches 24 hours at 15:00.

<details>
<summary>SDK reference and model configuration</summary>

The two apps set `visibility="domain"` to share these records with authorized readers in the same account domain.

| SDK method | Operation |
| --- | --- |
| `add()` | Store source records and schedule memory processing. |
| `flush()` | Wait for pending writes to become searchable. |
| `context()` | Query selected facets in parallel and return one context package. |
| `trace()` | Trace a built-in memory back to its source segments and original records. |

The default data directory is `~/.kristal`. To use a live model, remove `llm_provider="mock"` and
set `OPENAI_API_KEY` or configure a provider in [`kristal.toml`](https://github.com/2049lab/kristal/blob/main/kristal.toml.template).

</details>

## Memory facets

Kristal normalizes multimodal records across eight standard source types (`conversation/transcript.ambient`, `conversation/agent.session`, `document/note`, `document/doc`, `media/image`, `media/audio`, `media/video`, and `media/file` including PDF, Office, HTML, EPUB, and source code) into neutral, facet-agnostic **Segments** (`source_context`, `title`, `summary`, event-granular `points`, and traceable `entries`/`text`).

Before downstream consumption, a shared **JEV Cognitive Lens** evaluates each segment against every enabled facet's declared focus and classifies it into one of three attention levels:
- `none` — skipped before any downstream LLM or external engine call;
- `index` — passes only lightweight `points`, `summary`, and `source_context` (zero raw transcript/code noise);
- `full` — passes full first-hand text alongside structured points and reading directives.

At read time, an app can query any combination of enabled facets across sources and engines in one call.

<picture>
  <source media="(prefers-color-scheme: dark)" type="image/svg+xml" srcset="docs/assets/kristal-flow.svg">
  <source media="(prefers-color-scheme: light)" type="image/svg+xml" srcset="docs/assets/kristal-flow-light.svg">
  <img alt="Memory engines process shared source segments. Each app selects facets and receives a context package subject to its access permissions." src="https://raw.githubusercontent.com/2049lab/kristal/main/docs/assets/kristal-flow-light.gif" width="100%">
</picture>

### Context assembly

Apps specify a query, time range, and memory types through `context()` or
[`POST /v1/context:query`](https://github.com/2049lab/kristal/blob/main/docs/api.md#post-v1contextquery). An app can save its facet selection,
result limits, and retrieval parameters as a [context recipe](https://github.com/2049lab/kristal/blob/main/docs/data-model.md#contextrecipe).

Kristal checks access, searches the selected facets in parallel, and optionally reranks and deduplicates
matches across engines. It returns one [`ContextPackage`](https://github.com/2049lab/kristal/blob/main/docs/data-model.md#contextpackage) with results
grouped by memory type. Kristal assembles the package at read time and does not persist it.

<details>
<summary>Retrieval, deduplication, and conflicts</summary>

- `memory_types` overrides the recipe's default facet selection and sets the order of the returned sections.
- `include_segments` returns permitted source passages and references to multimodal attachments.
- `dedup` merges similar matches from external engines for text queries. Claims with different numbers or opposite meanings stay separate.
- `conflict_segments` works with `dedup` to return the original passage when conflicting claims cite the same segment, subject to the app's read permissions.

</details>

### Pluggable memory engines

Each engine retains its own storage and retrieval logic. Apps can add or replace engines without changing
the query interface, access checks, or audit trail.

| Engine | Memory model | Integration |
| --- | --- | --- |
| Life Timeline | Events and time-based summaries | Built in |
| Social Graph | People, relationships, and shared experiences | Built in |
| [TiMem](https://github.com/2049lab/timem) | Temporal memory with evolving episodes and versioned evidence | Python library (`kristal[timem]`, SQLite per namespace) |
| Mem0 | Individual facts and preferences | Python library (`kristal[mem0]`) or HTTP |
| Graphiti | Temporal knowledge graphs | Python library (`kristal[graphiti]`) with FalkorDB or Neo4j |
| Hindsight | Observations and their supporting evidence | HTTP |
| Custom | Custom schemas and retrieval | Implement and register a [`MemoryModel`](https://github.com/2049lab/kristal/blob/main/src/kristal/domain/memory/base.py) |

Any open-source memory framework that supports writes, search, and namespace deletion can integrate
with Kristal through an [`ExternalMemoryModel` adapter](https://github.com/2049lab/kristal/blob/main/docs/internals/external-memory.md).

<details>
<summary>Custom data sources and engine configuration</summary>

`kind` identifies the record format and `subtype` identifies the application-specific type. Apps can
define subtypes under `x.<app_id>.<name>`. The [type registry](https://github.com/2049lab/kristal/blob/main/docs/api.md#put-v1typeskindsubtype)
accepts a payload schema, field descriptions, and the fields to use for memory modeling (`memory_fields`).

`source.origin` and `source.device_id` identify the originating system and device. Register an
[`ObservationProfile`](https://github.com/2049lab/kristal/blob/main/src/kristal/domain/observation/profiles.py) to customize normalization and segmentation.

For local integrations, run `pip install "kristal[timem]"`, `pip install "kristal[mem0]"`, or `pip install "kristal[graphiti]"`.
HTTP adapters need no additional client packages.

In `kristal.toml`, each `[memory_types.<name>]` section controls activation (`enabled`), cognitive lens filtering (`lens_enabled`, `what`, `focus`, `ignore`), input routing (`sources`, defaults to `["*/*"]`), and engine-specific settings (`options`). External engines are off by default; once enabled, they automatically inherit JEV atomic-fact filtering. Custom adapters implement `apply`, `search`, and `drop` and register with `MemoryModelRegistry`.

</details>

### Cross-app access and auditing

Apps and devices in the same account domain can share a user's long-term memory, person directory, and
profiles. Kristal checks each memory against the app's read scopes, source visibility, and user grants.
A context recipe cannot expand access.

Kristal maintains a single [audit log](https://github.com/2049lab/kristal/blob/main/docs/api.md#get-v1audit) for reads and writes across engines.
Deleting a user also clears that user's namespaces in connected memory stores.

<details>
<summary>App identity and approval tickets</summary>

The Python SDK uses `app()` to switch app identity. HTTP clients sign requests with app credentials.
Cross-app reads depend on `read_scopes`, `visibility`, and explicit grants.

When a read requires user approval, Kristal returns a ticket in `withheld`. The app can redeem it after
approval to retrieve the corresponding records. See [access and authorization](https://github.com/2049lab/kristal/blob/main/docs/concepts.md#51-资格read_scopes-和-trust).

</details>

## Benchmarks

| Benchmark | Questions | Best score |
| --- | ---: | ---: |
| [LoCoMo-10](https://github.com/2049lab/kristal/blob/main/benchmarks/README.md#3-running-evaluations) | 1,540 | **95.19%** |
| [LongMemEval-S](https://github.com/2049lab/kristal/blob/main/benchmarks/README.md#4-reproducing-longmemeval-s-500-questions-iclr-2025) | 500 | **95.80%** |
| [MeetingQA](https://github.com/2049lab/kristal/blob/main/benchmarks/README.md#5-reproducing-meetingqa-295-questions-iclr-2026) | 295 | **96.61%** |
| [PerLTQA (ZH)](https://github.com/2049lab/kristal/blob/main/benchmarks/README.md#6-reproducing-perltqa-zh-8593-questions-acl-sighan-2024) | 8,593 | **95.40%** |

## Deployment

The Python library and HTTP service share a runtime. A single process uses SQLite, local files, and an
in-process queue by default. Multi-replica deployments use MySQL, Redis Streams, and S3-compatible
object storage. Run background jobs separately with `kristal worker`.

<details>
<summary>HTTP service and client</summary>

```bash
pip install "kristal[server]"
kristal serve --host 127.0.0.1 --port 8000
```

The service uses the same model configuration as the SDK. Set `KRISTAL_ADMIN_TOKEN` to enable
[app registration](https://github.com/2049lab/kristal/blob/main/docs/api.md#post-adminv1apps). Store the secret key on the application backend.
Kristal returns it only at creation.

`KristalClient(base_url, ak, sk)` signs requests with HMAC-SHA256. The service exposes a health check
at `/healthz`, a read-only workbench at `/workbench`, and interactive API documentation at `/docs`.

</details>

<details>
<summary>Model routing, privacy encryption, and optional dependencies</summary>

In `kristal.toml`, configure the six model modules for live deployments: `[models.<name>]` + `[stages]` (text generation), `[multimodal]` (image/video understanding), `[asr]` (speech diarization), `[jev]` (TypeSafe `/v1/systemone` or OpenAI-compatible structured decision routing), `[embedding]`, and `[rerank]`. Set `llm_provider = "mock"` (or per-module `provider = "mock"`) for offline runs. Constructor arguments take precedence over environment variables, then TOML settings, then defaults.

Core `pip install kristal` stays minimal and runs out of the box on SQLite and local files. Install optional extras on demand (combinable, e.g. `pip install "kristal[server,mysql,redis,crypto]"`):

| Extra | Command | Purpose & underlying packages |
| --- | --- | --- |
| `server` | `pip install "kristal[server]"` | FastAPI + Uvicorn HTTP service (`kristal serve`) |
| `mysql` | `pip install "kristal[mysql]"` | Shared MySQL relational storage (`SQLAlchemy`, `PyMySQL`) |
| `redis` | `pip install "kristal[redis]"` | Distributed locks, nonces, short-lived tokens/tickets, and Redis Streams queue (`redis`) |
| `s3` | `pip install "kristal[s3]"` | S3-compatible object storage for media and document blobs (`boto3`) |
| `milvus` | `pip install "kristal[milvus]"` | Milvus vector index for semantic memory recall (`pymilvus`) |
| `langfuse` | `pip install "kristal[langfuse]"` | OpenTelemetry / Langfuse LLM generation and retrieval tracing (`langfuse`, `openai`) |
| `zh` | `pip install "kristal[zh]"` | Chinese phonetic person matching and lunar calendar support (`pypinyin`, `lunar_python`) |
| `crypto` | `pip install "kristal[crypto]"` | Per-user `AES-256-GCM` field-level envelope encryption (`KRISTAL_ENCRYPTION_KEY` or custom `MasterKeyPort` KMS) and cryptographic user erasure (`cryptography`) |
| `timem` / `mem0` / `graphiti` | `pip install "kristal[timem]"` | Local library-mode external memory engines (install individually on demand) |
| `all` | `pip install "kristal[all]"` | Convenience bundle: `server`, `mysql`, `redis`, `s3`, `milvus`, `langfuse`, `zh`, `crypto`, and `mem0` |

Set `KRISTAL_PRIVACY_MODE=redact` (with optional `KRISTAL_DEBUG_ALLOWLIST_USERS`) to automatically mask user plaintext and model prompts/outputs in logs and Langfuse traces while keeping IDs, status enums, character lengths, and latency metrics intact.

</details>

## Contributing

Kristal follows GitHub Flow. Create a short-lived branch from the latest `main` and open a PR against `main`.
See the [contribution guide](https://github.com/2049lab/kristal/blob/main/contribution.md) for branch names, local checks, and merge requirements.

## Resources

[Documentation](https://github.com/2049lab/kristal/blob/main/docs/README.md) · [Python SDK](https://github.com/2049lab/kristal/blob/main/docs/sdk.md) · [HTTP API](https://github.com/2049lab/kristal/blob/main/docs/api.md) · [Model configuration](https://github.com/2049lab/kristal/tree/main/examples/config) ·
[Configuration template](https://github.com/2049lab/kristal/blob/main/kristal.toml.template) · [Environment variables](https://github.com/2049lab/kristal/blob/main/.env.template) ·
[Engineering guide](https://github.com/2049lab/kristal/blob/main/AGENTS.md) · [MIT license](https://github.com/2049lab/kristal/blob/main/LICENSE)
