# Contributing to Kristal

Kristal follows [GitHub Flow](https://docs.github.com/en/get-started/using-github/github-flow).
`main` is the only long-lived development branch. Keep it releasable. Open one pull request
per change, directly against `main`.

## Before you start

- **Bug fixes** start with a failing test that reproduces the problem.
- **New sources, memory types, adapters, tables, configuration keys, and endpoints** need a
  short proposal in `docs/design/YYYY-MM-DD-<topic>.md`. Get feedback on the design before implementation.
- **Public behavior changes** start in the [protocol docs](docs/README.md). Include the contract,
  implementation, and tests in the same PR.

See [AGENTS.md](AGENTS.md) for the module map, layer boundaries, and engineering conventions.

## Create a branch

Fork the repository if you don't have write access. Start from the latest `2049lab/kristal:main`
and choose a short, descriptive branch name.

| Prefix | Change |
| --- | --- |
| `feat/` | New functionality |
| `fix/` or `hotfix/` | Bug fix or urgent patch |
| `refactor/` | Internal restructuring |
| `docs/` | Documentation |
| `bench/` | Benchmark harness or evaluation |

Use a draft PR for early feedback. Push follow-up commits to the same branch.

## Run the checks

Use Python 3.11 or 3.12 with FFmpeg on your `PATH`. Activate a virtual environment in the repository root.

```bash
python -m pip install -e ".[dev]"
python -m pyflakes src scripts tests
python -m pytest
```

The default suite uses in-memory storage and mock models. It needs no API keys or external services.

For storage changes, also run `KRISTAL_TEST_STORAGE=sqlite python -m pytest` and the
[MySQL and Redis checks](docs/internals/testing.md). Use a dedicated test database.
For prompt, model, or facet changes, include the [evaluation results](benchmarks/README.md)
and the configuration used to reproduce them.

## Open a pull request

Write commits and PRs in English. Use an imperative title of at most 72 characters.
The PR title becomes the default squash commit title.

Explain the problem, the change, and how you verified it. Link related issues or design proposals
and flag any compatibility or migration impact. Use fictional data and remove credentials, private
endpoints, and raw logs before pushing.

## Review and merge

1. Bring the branch up to date with `main`. Use **Update branch** on GitHub or merge the latest
   upstream `main` into your branch.
2. All five [CI checks](.github/workflows/ci.yml) must pass. The test matrix covers in-memory
   storage and SQLite on Python 3.11 and 3.12, plus MySQL with Redis on Python 3.11.
3. Resolve all review conversations and obtain approval from the [code owner](.github/CODEOWNERS).
   Changes to the reviewed diff invalidate earlier approvals.

Maintainers squash-merge approved PRs. GitHub automatically deletes eligible branches in this
repository after merge. Contributors using forks manage their own branches.

Only the designated maintainer has a direct-push exception. Force pushes to `main` and deletion
of `main` are blocked for everyone.
