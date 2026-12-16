"""Validate pull request title and description structure against Kristal's PR template.

Runs in GitHub Actions (`pr-check.yml`) with zero third-party dependencies so
contributors receive actionable feedback within seconds of opening or editing a PR.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

MAX_TITLE_LENGTH = 72
MAX_BODY_LENGTH = 65_536

ALLOWED_TYPES = (
    "feat",
    "fix",
    "hotfix",
    "refactor",
    "perf",
    "docs",
    "test",
    "bench",
    "ci",
    "build",
    "chore",
    "revert",
)
TITLE_RE = re.compile(
    r"^(?P<type>" + "|".join(ALLOWED_TYPES) + r")(?:\((?P<scope>[a-z0-9_/-]+)\))?!?: (?P<summary>\S.*)$"
)

MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
EXEMPT_ACTORS = {"dependabot[bot]", "github-actions[bot]"}

ISSUE_LINK_RE = re.compile(
    r"(?:(?:fixes|closes|resolves)\s+(?:[\w.-]+/[\w.-]+)?#\d+|"
    r"https://github\.com/2049lab/kristal/issues/\d+|"
    r"docs/design/\d{4}-\d{2}-\d{2}-[\w-]+\.md)",
    re.IGNORECASE,
)
MAINTAINER_LINK_RE = re.compile(
    r"(?:#\d+|https://github\.com/2049lab/kristal/(?:issues|pull)/\d+|"
    r"docs/design/\d{4}-\d{2}-\d{2}-[\w-]+\.md|"
    r"n/?a\b.+)",
    re.IGNORECASE,
)
BARE_PLACEHOLDER_RE = re.compile(r"^(?:n/?a|none|no|nothing|tbd|todo|-+|fixes\s*#?)$", re.IGNORECASE)
NONE_BECAUSE_EMPTY_RE = re.compile(r"^none,?\s*because[\s.:…_-]*$", re.IGNORECASE)
RISK_LEVEL_RE = re.compile(r"\b(low|medium|high)\b", re.IGNORECASE)


def strip_comments_and_fences(body: str) -> list[str]:
    """Return visible Markdown lines outside HTML comments and fenced code blocks."""
    lines: list[str] = []
    in_comment = False
    fence_char = ""
    fence_len = 0

    for raw in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw.lstrip(" ")
        leading = len(raw) - len(stripped)

        if fence_char:
            if leading < 4 and stripped.startswith(fence_char * fence_len) and not stripped.strip(fence_char).strip():
                fence_char = ""
                fence_len = 0
            continue

        if not in_comment and leading < 4 and (stripped.startswith("```") or stripped.startswith("~~~")):
            ch = stripped[0]
            run = len(stripped) - len(stripped.lstrip(ch))
            if ch == "~" or "`" not in stripped[run:]:
                fence_char = ch
                fence_len = run
                continue

        out: list[str] = []
        i = 0
        while i < len(raw):
            if in_comment:
                end = raw.find("-->", i)
                if end == -1:
                    i = len(raw)
                else:
                    in_comment = False
                    i = end + 3
            else:
                if raw[i] == "`":
                    tick_end = i
                    while tick_end < len(raw) and raw[tick_end] == "`":
                        tick_end += 1
                    ticks = raw[i:tick_end]
                    close = raw.find(ticks, tick_end)
                    if close != -1:
                        out.append(raw[i : close + len(ticks)])
                        i = close + len(ticks)
                        continue
                if raw.startswith("<!--", i):
                    in_comment = True
                    out.append(" ")
                    i += 4
                else:
                    out.append(raw[i])
                    i += 1
        lines.append("".join(out))
    return lines


def parse_sections(body: str) -> dict[str, list[str]]:
    """Map normalized level-2 Markdown heading names to their visible non-empty answer lines."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in strip_comments_and_fences(body):
        m = re.match(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$", line)
        if m:
            level, title = len(m.group(1)), m.group(2).strip().lower()
            if level <= 2:
                current = title if level == 2 else None
            continue
        if current is not None:
            cleaned = line.strip()
            if cleaned and not re.match(r"^(?:\*{3,}|-{3,}|_{3,})$", cleaned):
                sections.setdefault(current, []).append(cleaned)
    return sections


def _clean_item(line: str) -> str:
    text = re.sub(r"^(?:[-+*]|\d+[.)])\s*", "", line.strip())
    text = re.sub(r"^\[[ xX]\]\s*", "", text)
    return text.strip(" \t*_`.,;:!?")


def check_title(title: str) -> list[str]:
    errors: list[str] = []
    clean = (title or "").strip()
    if not clean:
        return ["PR title is empty."]
    if len(clean) > MAX_TITLE_LENGTH:
        errors.append(
            f"PR title is {len(clean)} characters (maximum {MAX_TITLE_LENGTH}). "
            "Keep the squash commit headline concise."
        )
    m = TITLE_RE.match(clean)
    if not m:
        allowed = ", ".join(ALLOWED_TYPES)
        errors.append(
            "PR title must follow Conventional Commits: `<type>(<scope>): <imperative summary>` "
            f"(or `<type>: <summary>`), where `<type>` is one of: {allowed}. "
            "Example: `fix(pipeline): prevent duplicate segment commits on retry`."
        )
        return errors
    summary = m.group("summary").strip()
    if len(summary) < 5:
        errors.append("PR title summary after `: ` is too short to describe the change.")
    return errors


def _check_reasoned_section(sections: dict[str, list[str]], heading: str, display: str) -> str | None:
    lines = sections.get(heading, [])
    if not lines:
        return f"Missing or empty `## {display}` section."
    cleaned = [_clean_item(x) for x in lines if _clean_item(x)]
    plain = " ".join(cleaned).strip()
    if not plain:
        return f"`## {display}` contains no substantive explanation."
    if NONE_BECAUSE_EMPTY_RE.match(plain):
        return f"Finish the `None, because ...` sentence in `## {display}` with a concrete reason."
    if all(BARE_PLACEHOLDER_RE.match(x) for x in cleaned):
        return f"`## {display}` cannot be a bare `{plain}`; explain why (e.g. `None, because ...`)."
    return None


def check_body(
    body: str,
    *,
    author_association: str = "NONE",
    docs_only: bool = False,
) -> list[str]:
    text = body or ""
    if len(text) > MAX_BODY_LENGTH:
        return [f"PR description exceeds {MAX_BODY_LENGTH} characters."]
    if not text.strip():
        return ["PR description is empty. Fill out `.github/pull_request_template.md`."]

    sections = parse_sections(text)
    errors: list[str] = []

    for heading, display in (
        ("eli5", "ELI5"),
        ("what changed", "What Changed"),
        ("why", "Why"),
    ):
        lines = [_clean_item(x) for x in sections.get(heading, []) if _clean_item(x)]
        if not lines or all(BARE_PLACEHOLDER_RE.match(x) for x in lines):
            errors.append(f"Missing or incomplete `## {display}` section in PR description.")

    linked_lines = sections.get("linked issue / proposal", [])
    linked_text = " ".join(linked_lines).strip()
    is_maintainer = author_association.upper() in MAINTAINER_ASSOCIATIONS
    if not linked_text or BARE_PLACEHOLDER_RE.match(_clean_item(linked_text)):
        if is_maintainer or docs_only:
            errors.append(
                "`## Linked Issue / Proposal` still has the unedited placeholder. "
                "Link an issue/proposal or write `N/A — <reason>`."
            )
        else:
            errors.append(
                "Outside code contributions must link an issue using `Fixes #<number>` "
                "(or a reviewed `docs/design/YYYY-MM-DD-<topic>.md` proposal) in `## Linked Issue / Proposal`."
            )
    elif not is_maintainer and not docs_only:
        if not ISSUE_LINK_RE.search(linked_text):
            errors.append(
                "Outside code contributions require a closing issue reference (`Fixes #<number>`) "
                "or design proposal path in `## Linked Issue / Proposal` (`Refs` alone is insufficient)."
            )
    elif not MAINTAINER_LINK_RE.search(linked_text):
        errors.append(
            "`## Linked Issue / Proposal` must reference an issue (`#123`), a design doc, or `N/A — <reason>`."
        )

    for heading, display in (
        ("distributed & performance impact", "Distributed & Performance Impact"),
        ("compatibility & protocol", "Compatibility & Protocol"),
    ):
        err = _check_reasoned_section(sections, heading, display)
        if err:
            errors.append(err)

    verif_raw = sections.get("verification", [])
    has_checked_box = any(re.match(r"^[-+*]\s*\[[xX]\]", x) for x in verif_raw)
    has_freeform_verif = any(
        not re.match(r"^[-+*]\s*\[\s\]", x) and not BARE_PLACEHOLDER_RE.match(_clean_item(x))
        for x in verif_raw
        if _clean_item(x)
    )
    if not verif_raw or (not has_checked_box and not has_freeform_verif):
        errors.append(
            "`## Verification` must check off the verification items run (`- [x]`) or list the commands and results."
        )

    risk_lines = sections.get("risk & rollback", [])
    risk_text = " ".join(risk_lines)
    if not risk_lines or not RISK_LEVEL_RE.search(risk_text):
        errors.append("`## Risk & Rollback` must state a risk level (`Low`, `Medium`, or `High`) and rollback notes.")
    else:
        without_label = re.sub(r"\*?level:?\*?\s*(?:low|medium|high)\b[.:;-]*", "", risk_text, flags=re.IGNORECASE)
        if len(_clean_item(without_label)) < 8:
            errors.append("`## Risk & Rollback` must explain potential blast radius and how to roll back, not just the level.")

    return errors


def validate_pr(
    title: str,
    body: str,
    *,
    author: str = "",
    author_association: str = "NONE",
    docs_only: bool = False,
) -> list[str]:
    if author in EXEMPT_ACTORS:
        return []
    return check_title(title) + check_body(body, author_association=author_association, docs_only=docs_only)


def _write_summary(errors: list[str], title: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = ["## PR Metadata Check\n", f"**Title:** `{title}`\n"]
    if not errors:
        lines.append("All PR title and template sections passed validation.\n")
    else:
        lines.append("### Action required\n")
        for err in errors:
            lines.append(f"- {err}")
        lines.append(
            "\nUpdate the PR title or description to re-trigger this check. "
            "See [`.github/pull_request_template.md`](../blob/main/.github/pull_request_template.md) "
            "and [`contribution.md`](../blob/main/contribution.md).\n"
        )
    with Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main() -> int:
    title = os.environ.get("PR_TITLE", "")
    body = os.environ.get("PR_BODY", "")
    author = os.environ.get("PR_AUTHOR", "")
    assoc = os.environ.get("PR_AUTHOR_ASSOCIATION", "NONE")
    docs_only = os.environ.get("PR_DOCS_ONLY", "false").lower() == "true"

    errors = validate_pr(title, body, author=author, author_association=assoc, docs_only=docs_only)
    _write_summary(errors, title)
    if not errors:
        print("PR metadata validation passed.")
        return 0

    for err in errors:
        print(f"::error title=PR metadata check::{err}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
