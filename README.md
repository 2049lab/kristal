<p align="center"><strong>English</strong> · <a href="https://github.com/2049lab/kristal/blob/main/README.zh-CN.md">简体中文</a></p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kristal-banner.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/kristal-banner-light.svg">
  <img alt="Kristal — One memory. Many facets." src="https://raw.githubusercontent.com/2049lab/kristal/main/docs/assets/kristal-banner-light.png" width="100%">
</picture>

**Kristal is an open-source, all-in-one context and long-term memory framework for AI.**
Build timelines and relationship graphs from conversations. Give each app the context it needs, with links back to the source.

<p align="center">
  <a href="#quickstart">Quickstart</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#http-service">HTTP service</a> ·
  <a href="https://github.com/2049lab/kristal/blob/main/docs/README.md">Docs</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kristal-flow.gif">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/kristal-flow-light.gif">
  <img alt="Agent chats, files, web fetches, messages and recordings flow up into Kristal. As the crystal rotates, Mem0, Graphiti, Hindsight, Social Graph and Life Timeline light up. The selected memories form one context package for output." src="https://raw.githubusercontent.com/2049lab/kristal/main/docs/assets/kristal-flow-light.gif" width="100%">
</picture>

Each face represents a memory type. A single request can draw on several enabled facets and return one `ContextPackage`.

## Quickstart

Use Python 3.11 or 3.12. This example runs locally with SQLite and a deterministic mock model. No API key is required.

```bash
pip install kristal
```

```python
from kristal import Kristal

with Kristal(llm_provider="mock") as k:
    note = "On Friday I'm reviewing the new homepage with Mira, our designer."
    k.add([{"role": "user", "content": note}], user_id="alex", external_id="review-1")
    if not k.flush():
        raise TimeoutError("Memory processing timed out")
    ctx = k.context("alex", "What's planned for Friday?", memory_types=["life_timeline"])
    for hit in ctx["sections"][0]["memories"][:1]:
        print(hit["content"], k.trace("alex", hit["memory_id"])["items"])
```

The example prints a daily memory and its source items. `flush()` waits for the first readable memories. Use `flush(full=True)` to include background work such as longer-term summaries and profiles. Data lives in `~/.kristal` by default.

**Pre-alpha.** APIs may change. Built-in prompts currently produce Chinese narratives. To use a live model, set `OPENAI_API_KEY` and replace `Kristal(llm_provider="mock")` with `Kristal()`, or [configure a provider](#configuration).

## How it works

Kristal takes its name from a crystal. Each **facet** models a different aspect of the same evidence. **Collapse** happens at read time, when a recipe selects what matters for one task and assembles a [`ContextPackage`](https://github.com/2049lab/kristal/blob/main/docs/data-model.md#contextpackage).

1. **Capture once.** Kristal turns chats (`conversation/chat.*`), assistant sessions (`conversation/agent.session`), transcripts (`conversation/transcript.*`) and recordings with transcripts (`media/recording.*`) into shared observations. Apps can include file attachments and text they fetch from the web in a conversation. Standalone documents are stored and traceable but do not yet generate memories.
2. **Build independent memories.** `life_timeline` organizes days, months, years and events. `social_graph` tracks people, relationships and shared experiences. Facets can feed a shared person directory and user profile. Deployment settings and the writing app jointly determine which facets receive each segment.
3. **Read by task.** Ask a question, choose a time range or specify a recipe. Kristal reranks relevant memories across facets and groups results by type. The reader's permissions still apply.

### Extend the facets

| Facet | How to connect |
| --- | --- |
| Mem0 | `pip install "kristal[mem0]"` for local use, or connect over HTTP |
| Hindsight | Connect to a running HTTP service without extra client dependencies |
| Graphiti | `pip install "kristal[graphiti]"` and connect to FalkorDB or Neo4j |
| Your own | Implement and register a [`MemoryModel`](https://github.com/2049lab/kristal/blob/main/src/kristal/domain/memory/base.py) |

[External adapters](https://github.com/2049lab/kristal/blob/main/docs/internals/external-memory.md) are opt-in. Each framework keeps its storage and retrieval. For queries across external facets, enable `dedup` to merge similar hits while keeping conflicting numbers or opposite claims separate. With `conflict_segments` enabled too, the reader can inspect permitted source segments behind disagreements about the same passage.

### Share and audit

Use `k.app("notes")` to act as another app in the same account domain. Read scopes, visibility (`once`, `session`, `app`, `domain`) and explicit grants govern access. Reads that need confirmation return tickets in `withheld`. Audit records track access, and `trace()` follows a native memory through its segments to the original items. User deletion also clears the user's external memory namespaces.

## Benchmarks

| Suite | Questions | Raw LLM judge | After evidence review |
| --- | ---: | ---: | ---: |
| LoCoMo-10 · ACL 2024 | 1,540 | **90.91%** (1,400) | **95.19%** (1,466) |
| LongMemEval-S · ICLR 2025 | 500 | Pending | Pending |

The LoCoMo run used the `full` preset and categories 1–4. A review of all 140 rejected answers against the evidence reversed 66 decisions. The 23 uncertain cases still count as wrong. The reviewed score is specific to this run.

LongMemEval-S tests assistant histories of about 115K tokens per case. See the [benchmark guide](https://github.com/2049lab/kristal/blob/main/benchmarks/README.md) for presets, offline smoke tests and runners for MeetingQA, GroupMemBench and PerLTQA.

## HTTP service

Start a local demo in a fresh shell. The short processing delays are for this example. Keep using the same shell so the registration step can read the generated admin token.

```bash
pip install "kristal[server]"
export KRISTAL_ADMIN_TOKEN="$(openssl rand -hex 32)"
KRISTAL_LLM_PROVIDER=mock KRISTAL_PIPELINE_SILENCE_SECONDS=2 \
  KRISTAL_PIPELINE_DEBOUNCE_SECONDS=1 KRISTAL_PIPELINE_ASSIGN_DELAY_SECONDS=2 \
  kristal serve --host 127.0.0.1 --port 8000 &
server_pid=$!
```

Once the server is ready, run this Python example in the same shell. It registers a new app named `notes`, then uses `KristalClient` to sign requests with HMAC-SHA256. Register each app only once and store its keys securely. The server shows the secret key only at creation.

```python
import os
import time
import httpx
from kristal import KristalClient

base = "http://127.0.0.1:8000"
app = httpx.post(
    f"{base}/admin/v1/apps",
    headers={"X-Admin-Token": os.environ["KRISTAL_ADMIN_TOKEN"]},
    json={"app_id": "notes", "name": "Notes", "owner": "demo", "account_domain": "home"},
    timeout=10,
).raise_for_status().json()["data"]

with KristalClient(base, ak=app["ak"], sk=app["sk"]) as client:
    client.add([{"role": "user", "content": "Homepage review on Friday."}], user_id="alex")
    for _ in range(30):
        if client.memories("alex")["memories"]:
            break
        time.sleep(1)
    else:
        raise TimeoutError("Memory processing timed out")
    print(client.context("alex", "What's planned for Friday?")["sections"])
```

Open `http://127.0.0.1:8000/workbench` to inspect memories or `http://127.0.0.1:8000/docs` for the interactive API. Stop the demo with `kill "$server_pid"` in the original shell.

## Configuration

Use `kristal.toml` to route stages to OpenAI-compatible models. This example uses a separate model for writing timeline entries. Store keys in the environment.

```toml
[models.main]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "gpt-4o-mini"

[models.writer]
base = "main"
model = "gpt-4o"

[stages]
default = { model = "main" }
"life_timeline.write" = { model = "writer" }

[embedding]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"
model = "text-embedding-3-small"
dimensions = 1536
```

For the library, use `Kristal("kristal.toml")`. For the service, run `kristal --config kristal.toml serve`. Constructor arguments take precedence over environment variables, then TOML, then defaults.

- **Standalone** uses one process, SQLite, local files and an in-process queue.
- **Multi-replica** requires MySQL, Redis Streams and S3-compatible storage. Use `kristal worker` to run background processing separately. Milvus and Langfuse are optional.
- `pip install "kristal[all]"` includes the server, infrastructure integrations, Chinese language helpers and Mem0. Graphiti has a separate extra.

[Documentation](https://github.com/2049lab/kristal/blob/main/docs/README.md) · [API](https://github.com/2049lab/kristal/blob/main/docs/api.md) · [Model examples](https://github.com/2049lab/kristal/tree/main/examples/config) · [TOML template](https://github.com/2049lab/kristal/blob/main/kristal.toml.template) · [Environment](https://github.com/2049lab/kristal/blob/main/.env.template) · [Contributing](https://github.com/2049lab/kristal/blob/main/AGENTS.md) · [MIT license](https://github.com/2049lab/kristal/blob/main/LICENSE)
