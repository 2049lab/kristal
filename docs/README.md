# Kristal documentation

## Reading order

1. [concepts.md](concepts.md): concepts and rules (items, observations, segments, memory types, context package,
   persons and profiles, visibility, authorization, time zones)
2. [data-model.md](data-model.md): every field of every object
3. [api.md](api.md): HTTP service endpoints, usage scenarios, request/response examples, authentication, errors
4. [sdk.md](sdk.md): Python embedded library (`Kristal`) and HTTP client (`KristalClient`) API reference and cookbooks
5. `internals/`: how Kristal works inside

| Internal doc | What it covers |
|---|---|
| [architecture.md](internals/architecture.md) | layers, subdomains, extension points |
| [pipeline.md](internals/pipeline.md) | the production pipeline (T1–T4), tasks, concurrency, the context package |
| [storage.md](internals/storage.md) | repositories, tables, concurrent writes |
| [infrastructure.md](internals/infrastructure.md) | component selection, deployment modes, connection layer |
| [llm.md](internals/llm.md) | model stages, configuration, retries |
| [prompts.md](internals/prompts.md) | prompt principles and writing rules |
| [life-timeline.md](internals/life-timeline.md), [life-events.md](internals/life-events.md) | the life timeline memory type and its events |
| [social-graph.md](internals/social-graph.md) | the social graph memory type: clue ledger, entity resolution, graph synthesis |
| [external-memory.md](internals/external-memory.md) | plugging open-source memory frameworks in as memory types |
| [profile.md](internals/profile.md) | person profiles and interpretation |
| [observability.md](internals/observability.md) | logs, trace IDs, LLM call tracing |
| [testing.md](internals/testing.md) | tests, storage variants, flow check, load tests |

Proposals under discussion go into `design/`; they are not a basis for implementation (see [AGENTS.md](../AGENTS.md#2-documentation)).
