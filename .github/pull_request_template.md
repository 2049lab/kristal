## ELI5

<!-- High-level explanation in 1–2 plain sentences. What changes for callers, operators, or contributors? -->

## What Changed

<!-- Keep scope tight: one change per PR. Explain the before/after behavior and the exact mechanism changed—not just the symptom. -->

## Why

<!-- What problem does this solve, and why is this design better than alternatives while preserving Kristal's layer boundaries and extension points? -->

## Linked Issue / Proposal

<!-- REQUIRED for outside contributors on code changes (use `Fixes #123`; `Refs` alone is not sufficient; docs/typo fixes may write `N/A — docs only`). -->
<!-- Maintainers (`2049lab` members): avoid opening redundant issues; link an existing issue, `docs/design/YYYY-MM-DD-<topic>.md`, or write `N/A — maintainer change`. -->

Fixes #

## Distributed & Performance Impact

<!-- REQUIRED. Kristal runs as stateless, multi-replica web + worker instances. Evaluate:
- In-process state vs. shared storage, idempotency, distributed locks, and deduplication
- Per-item loops vs. batched DB / cache / vector / HTTP calls, query scoping `(account_domain, user_id)`, and timeouts
- Queue lanes (`rt` / `bulk`) and pools (`main` / `heavy`)
Finish the sentence below if nothing gets slower, stateful, or contended (a bare `N/A` or `None` will fail CI). -->

None, because

## Compatibility & Protocol

<!-- REQUIRED. State impact on public HTTP endpoints, SDK signatures, `docs/` (`concepts.md`, `data-model.md`, `api.md`), `kristal.toml` / `.env.template`, or `schema.sql` upgrades.
Finish the sentence below if internal-only (a bare `N/A` or `None` will fail CI). -->

None, because

## Verification

<!-- List the exact checks run and their results. For bug fixes, confirm the new test failed before the fix. For prompt, model, or facet retrieval changes, include benchmark numbers and config. -->

- [ ] `python -m pyflakes src scripts tests` passed
- [ ] `python -m pytest` passed (plus `KRISTAL_TEST_STORAGE=sqlite python -m pytest` when touching storage/SQL)
- [ ] Added or updated tests at the right layer (failing first for bug fixes), or explained why below

## Risk & Rollback

<!-- REQUIRED. Choose Low, Medium, or High. Name what could break, who would see it, and whether a plain revert cleanly rolls it back (note any schema, ledger, or cursor state a revert would leave behind). -->

**Level:** <!-- Low | Medium | High -->

## AI Disclosure

<!-- Outside contributors: state which AI coding agent / model assisted, if any. `2049lab` maintainers may leave this blank. -->

## Checklist

- [ ] Focused on one slice; branch is up to date with `main`
- [ ] Layer boundaries (`tests/test_boundary.py`) and extension points respected without editing generic orchestration unnecessarily
- [ ] Public behavior, config, or schema changes are documented in `docs/` and `.env.template` in this PR
- [ ] Zero secrets, private hostnames/endpoints, internal ticket names, or real user data in code, fixtures, screenshots, or logs
- [ ] (Outside contributors) Read the [Contribution Guide](https://github.com/2049lab/kristal/blob/main/contribution.md)
