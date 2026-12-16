# Vertical Context Layers and Foundational Item Taxonomy

- **Status:** Accepted
- **Date:** 2026-04-20
- **Author:** Kristal maintainers

## Problem

1. Callers integrating Kristal as a general personal/application context store needed direct read access to raw `Item` records and observation-level `Segment` chunks—not only distilled `Memory` facets—while preserving authorization, withheld-ticket flows, audit trails, and zero-DDL upgrades on existing MySQL/SQLite deployments.
2. Library-mode (`Kristal`) callers lacked streaming multimodal `Blob` upload/read APIs when running without an HTTP server.
3. Callers onboarding diverse user data (generic images, videos, audio clips, standalone files, web clips, parsed documents, and rich multi-tool Agent sessions) hit avoidable friction:
   - `media` lacked foundational `image`, `audio`, `video`, and `file` subtypes (and `media_type` rejected `"file"` and multi-file lists).
   - `document` lacked `web.clip` and `doc` alongside `note`.
   - `source.origin` rejected valid lowercase third-party tool identifiers not pre-seeded in `catalog.json`.
   - Filtering `segments:list` by unsegmented `kind/subtype` patterns returned an ambiguous empty list instead of telling the caller that those types stay in the `Item` layer (`processing.segmenting = "skipped"`).

## Decision

1. **Vertical read APIs & public discovery:**
   - Make `GET /v1/types` and `GET /v1/origins` public discovery endpoints; add `GET /v1/memories/types`; widen `GET /v1/catalog` to read-capable callers.
   - Add page-paginated `POST /v1/items:list` (`items:read`), `POST /v1/segments:list`, and `POST /v1/segments:get` (`segments:read`, including `read_kind="segment"` ticket release), with zero DDL changes to `schema.sql`.
2. **Streaming multimodal Blobs & batch upload:**
   - Add chunked streaming `put_blob`, `put_blobs`, `blob` (local `path` in library mode, signed URL in HTTP mode), `open_blob`, and `read_blob` on `Kristal` and `KristalClient`, plus `POST /v1/blobs:batch` (up to 20 files per request).
3. **Foundational standard subtypes (Item-layer first, no `*/general` catch-alls):**
   - Keep all 23 existing subtypes intact and keep existing `ObservationProfile` / `MemoryModel.sources` narrow (`audio_profile.selector` tightened from `media/*` to `media/recording.*`).
   - Add 6 semantic foundational subtypes that stay at `segmenting = "skipped"` in this phase:
     - `media/image`, `media/audio`, `media/video`, `media/file` (expanding `media_type` to include `"file"` and supporting either `ref` or `files` up to 20 entries per `media` Item).
     - `document/web.clip`, `document/doc`.
   - Preserve full `conversation/agent.session` fields (`thinking`, `tool_calls`, `tool_call_id`, `is_error`, `model`, `usage`, `context_info`) across HTTP and SDK shortcuts.
   - Relax `source.origin` validation to accept any valid lowercase identifier (`[a-z0-9._-]+`) not impersonating another app's `x.<other_app>.*`, without mutating the canonical `/v1/origins` table.
4. **Explicit error when querying unsegmented types at the Segment layer:**
   - Return `42203 segmenting_not_supported` (`HTTP 422`) from `POST /v1/segments:list` (and `Kristal.segments` / `KristalClient.segments`) when requested `kinds` / `subtypes` (or `thread_ids` belonging solely to unsegmented items) have no registered `ObservationProfile`, listing `unsupported` and `supported_scopes` in `details`.
