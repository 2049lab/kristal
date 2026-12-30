"""Unit tests for `.github/scripts/` PR metadata, repository guardrails, and `.coderabbit.yaml`."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = ROOT / ".github" / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pr_meta = _load_script("check_pr_metadata")
repo_guards = _load_script("check_repo_guards")


VALID_BODY = """
## ELI5

Prevent duplicate segment commits when a worker retries a delayed tail check.

## What Changed

- Guard `SegmentObservation` against re-emitting already committed revisions when `received_version` matches.

## Why

Idempotent retries are required under at-least-once Redis Streams delivery.

## Linked Issue / Proposal

Fixes #42

## Distributed & Performance Impact

None, because the check reuses the existing `(account_domain, user_id)` revision row read inside the transaction.

## Compatibility & Protocol

None, because public wire formats, configuration keys, and `schema.sql` are unchanged.

## Verification

- [x] `python -m pyflakes src scripts tests` passed
- [x] `python -m pytest` passed

## Risk & Rollback

**Level:** Low — touches only duplicate retry suppression; plain `git revert` restores previous behavior cleanly.
"""


def test_pr_title_validation():
    assert pr_meta.check_title("fix(pipeline): prevent duplicate segment commits on retry") == []
    assert pr_meta.check_title("docs: clarify context recipe defaults") == []
    assert pr_meta.check_title("Update pipeline") != []
    assert pr_meta.check_title("feat(memory): " + "x" * 70) != []


def test_pr_body_validation_outside_vs_maintainer():
    assert pr_meta.validate_pr(
        "fix(pipeline): prevent duplicate segment commits on retry",
        VALID_BODY,
        author="external-dev",
        author_association="FIRST_TIME_CONTRIBUTOR",
    ) == []

    # Outside contributor leaving bare `Fixes #` on a code PR fails
    no_issue = VALID_BODY.replace("Fixes #42", "Fixes #")
    errs = pr_meta.check_body(no_issue, author_association="NONE", docs_only=False)
    assert any("Linked Issue" in e or "Outside code contributions" in e for e in errs)

    # Maintainer can write `N/A — maintainer change` without creating a dummy issue
    maintainer_body = VALID_BODY.replace("Fixes #42", "N/A — maintainer governance update")
    assert pr_meta.check_body(maintainer_body, author_association="OWNER", docs_only=False) == []

    # Outside contributor on a docs-only PR can write `N/A — docs only`
    docs_body = VALID_BODY.replace("Fixes #42", "N/A — docs only")
    assert pr_meta.check_body(docs_body, author_association="NONE", docs_only=True) == []

    # Unfinished `None, because` placeholder fails (mirrors Orca's Performance section check)
    incomplete_perf = VALID_BODY.replace(
        "None, because the check reuses the existing `(account_domain, user_id)` revision row read inside the transaction.",
        "None, because\n<!-- comment does not count -->",
    )
    errs = pr_meta.check_body(incomplete_perf, author_association="OWNER")
    assert any("Distributed & Performance Impact" in e for e in errs)

    # Bare `N/A` in Compatibility fails
    bare_na = VALID_BODY.replace(
        "None, because public wire formats, configuration keys, and `schema.sql` are unchanged.",
        "N/A",
    )
    errs = pr_meta.check_body(bare_na, author_association="OWNER")
    assert any("Compatibility & Protocol" in e for e in errs)

    # Dependabot is exempt from human PR template checks
    assert pr_meta.validate_pr("Bump httpx from 0.27.0 to 0.28.1", "", author="dependabot[bot]") == []


def test_repo_guards_on_current_repository(tmp_path):
    assert repo_guards.check_pyproject_hygiene(ROOT) == []
    assert repo_guards.check_markdown_links(ROOT) == []
    assert repo_guards.check_root_entries(None, "HEAD", ROOT) == []
    tracked = repo_guards.list_tracked_paths(None, ROOT)
    assert repo_guards.check_forbidden_paths(tracked) == []
    assert repo_guards.check_open_source_hygiene(tracked, ROOT) == []
    assert repo_guards.is_docs_only(["README.md", "docs/concepts.md", ".coderabbit.yaml"]) is True
    assert repo_guards.is_docs_only(["README.md", "docs/examples/items/event-workout.json"]) is False
    assert repo_guards.is_docs_only(["src/kristal/domain/models.py"]) is False
    assert repo_guards.check_forbidden_paths([".env.template"]) == []
    assert repo_guards.check_forbidden_paths([".env"]) != []
    assert repo_guards.check_forbidden_paths(["kristal.toml"]) != []
    assert repo_guards.check_forbidden_paths([".coverage"]) != []
    assert repo_guards.check_forbidden_paths([".idea/kristal.iml"]) != []

    leak = tmp_path / "sample.py"
    leak.write_text('PATH = "/Users/realdev/project/src"\n', encoding="utf-8")
    assert repo_guards.check_open_source_hygiene(["sample.py"], tmp_path) != []
    clean = tmp_path / "demo.json"
    clean.write_text('{"cwd": "/Users/demo/project"}\n', encoding="utf-8")
    assert repo_guards.check_open_source_hygiene(["demo.json"], tmp_path) == []


def test_coderabbit_config_custom_check_limits():
    cfg_path = ROOT / ".coderabbit.yaml"
    assert cfg_path.is_file()
    text = cfg_path.read_text(encoding="utf-8")
    assert "pre_merge_checks:" in text
    assert "override_requested_reviewers_only: true" in text
    # Every custom check name in CodeRabbit V2 must be <= 50 chars
    import re
    names = re.findall(r"^\s*-\s+name:\s*(.+?)\s*$", text, flags=re.MULTILINE)
    assert len(names) >= 4
    for name in names:
        clean = name.strip("\"'")
        assert 1 <= len(clean) <= 50, f"Custom check name out of range: {clean!r}"
        assert json.dumps(clean)  # valid UTF-8 string
