# Contributing to Kristal

Kristal follows [GitHub Flow](https://docs.github.com/en/get-started/using-github/github-flow).
`main` is the only long-lived development branch and stays releasable at all times. Open one
focused pull request per change directly against `main`.

Found an exploitable security or authorization vulnerability? Do not open a public issue or PR;
report it privately via [`SECURITY.md`](.github/SECURITY.md).

## Before you start

- **Outside contributors** must link an existing [issue](https://github.com/2049lab/kristal/issues/new/choose)
  (`Fixes #<number>`) on code pull requests. Pure documentation or typo fixes may write `N/A — docs only`.
- **Bug fixes** start with a failing test that reproduces the problem.
- **New sources, memory types, external adapters, tables, configuration keys, and endpoints** start
  with a short proposal in `docs/design/YYYY-MM-DD-<topic>.md`. Align on the design before coding.
- **Public behavior changes** start in the [protocol docs](docs/README.md) (`concepts.md`,
  `data-model.md`, `api.md`). Include the contract, implementation, `.env.template` updates, and
  tests in the same PR.

See [AGENTS.md](AGENTS.md) for the module map, layer boundaries, multi-replica invariants, and code style.

## Create a branch

Fork the repository if you do not have write access. Branch from the latest `2049lab/kristal:main`
and use a descriptive prefix:

| Prefix | Change |
| --- | --- |
| `feat/` | New functionality |
| `fix/` or `hotfix/` | Bug fix or urgent patch |
| `refactor/` | Internal restructuring without behavior change |
| `perf/` | Performance or batching improvement |
| `docs/` | Documentation only |
| `bench/` | Benchmark harness or evaluation |
| `ci/` or `chore/` | Workflows, tooling, or maintenance |

Open a **Draft PR** for early feedback; heavy test matrices wait until the PR is marked ready for review.

## Run the checks locally

Use Python 3.11 or 3.12 with FFmpeg on your `PATH`:

```bash
python -m pip install -e ".[dev]"
python -m pyflakes src scripts tests .github/scripts
python -m pytest
python .github/scripts/check_repo_guards.py
```

The default suite uses in-memory storage and mock models—no API keys or external services required.

- **Storage or SQL changes:** also run `KRISTAL_TEST_STORAGE=sqlite python -m pytest` and the
  [MySQL and Redis checks](docs/internals/testing.md) against a dedicated test database.
- **Prompt wording, model, or facet retrieval changes:** include reproducible
  [benchmark results](benchmarks/README.md) and the configuration used in the PR description.

## Open a pull request

Write commits, PR titles, and PR descriptions in **English**:

1. **Title (Conventional Commits, ≤ 72 characters):**
   `<type>(<scope>): <imperative summary>` (or `<type>: <summary>`), because the PR title becomes
   the squash commit headline.
   - Allowed `<type>`: `feat`, `fix`, `hotfix`, `refactor`, `perf`, `docs`, `test`, `bench`, `ci`, `build`, `chore`, `revert`
   - Recommended `<scope>`: `capture`, `observation`, `memory`, `graph`, `access`, `pipeline`, `platform`, `storage`, `llm`, `external`, `sdk`, `web`, `bench`, `protocol`, `ci`
   - Examples: `fix(pipeline): prevent duplicate segment commits on retry`, `feat(external): add timeout guard to hindsight recall`
2. **Description (`.github/pull_request_template.md`):**
   Complete every required section—`ELI5`, `What Changed`, `Why`, `Linked Issue / Proposal`,
   `Distributed & Performance Impact` (finish `None, because ...` when unaffected; bare `N/A` fails CI),
   `Compatibility & Protocol`, `Verification`, and `Risk & Rollback`.
3. **Open-source hygiene:**
   Use fictional/seeded data only. Strip credentials, `.env`, private hostnames, internal ticket names,
   and raw user logs before pushing. Do not add unreviewed root-level files or directories.

## Automated checks, review, and merge

Every pull request goes through three stages before squash-merging into `main`:

1. **Automated guardrails (`PR Guardrails`, `PR Triage`, and `CI Gate`):**
   - `PR metadata and repository guards` validates the Conventional Commit title, template sections,
     root-directory minimalism, open-source hygiene, and local Markdown links within seconds.
   - `PR Triage` labels affected subdomains, protocol/schema touchpoints, and diff size.
   - `CI Gate` verifies the Python 3.11 / 3.12 test matrix across in-memory, SQLite, and MySQL + Redis
     (automatically skipped for pure documentation PRs). First-time fork contributors wait for maintainer
     approval before GitHub Actions workflows run.
2. **Automated AI review (`CodeRabbit`):**
   - Posts a change walkthrough, merge-risk assessment, inline code review against Kristal's layer and
     multi-replica rules, and pre-merge checks (title, description, linked-issue scope, out-of-scope
     changes, protocol sync, and hygiene). Address or reply to findings before requesting final merge.
3. **Maintainer review & squash merge:**
   - Keep the branch up to date with `main` (use **Update branch** on GitHub or rebase/merge `main`).
   - Resolve all review threads and obtain approval from the [code owner](.github/CODEOWNERS). New pushes
     dismiss prior approvals.
   - Maintainers squash-merge approved PRs (or enable **Auto-merge** while CI finishes); merged branches
     are deleted automatically. Force pushes to `main` and deletion of `main` are blocked for everyone.

### Community PRs

We appreciate every contribution and credit contributors when their work lands. To keep architectural
boundaries tight and iteration fast, maintainers may occasionally adapt or re-implement an external PR
in a follow-up PR with co-authorship credit and a link back to the original submission.
