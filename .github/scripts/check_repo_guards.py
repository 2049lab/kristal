"""Repository guardrails for pull requests and local checks.

Enforces:
1. Root-directory minimalism (`AGENTS.md §1`): blocks unreviewed top-level files/folders.
2. Open-source hygiene (`AGENTS.md §6 & §8`): blocks tracked `.env` / local config / IDE workspace
   artifacts, scans added diff lines for credential patterns, and protects `[project].dependencies`
   from optional external memory framework packages.
3. Markdown local link integrity across root docs and current `docs/` (excluding `docs/archive/`).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[2]

ALLOWED_ROOT_ENTRIES = frozenset(
    {
        ".coderabbit.yaml",
        ".env.template",
        ".github",
        ".gitignore",
        "AGENTS.md",
        "LICENSE",
        "README.md",
        "README.zh-CN.md",
        "benchmarks",
        "contribution.md",
        "docs",
        "examples",
        "kristal.toml.template",
        "pyproject.toml",
        "scripts",
        "src",
        "tests",
    }
)

FORBIDDEN_PATH_PATTERNS = (
    re.compile(r"^\.env(?:\..+)?$"),
    re.compile(r"^kristal\.toml$"),
    re.compile(r"(?:^|/)\.DS_Store$"),
    re.compile(r"(?:^|/)__pycache__/"),
    re.compile(r"\.py[cod]$"),
    re.compile(r"^\.coverage(?:\..+)?$"),
    re.compile(r"^local/"),
    re.compile(r"^logs/"),
    re.compile(r"^\.idea/"),
    re.compile(r"\.(?:pem|key|p12|pfx)$", re.IGNORECASE),
    re.compile(r"(?:^|/)id_(?:rsa|ed25519|ecdsa)$"),
)

ALLOWED_ENV_TEMPLATES = {".env.template"}

SECRET_LINE_PATTERNS = (
    ("Private key header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PRIVATE )?KEY-----")),
    ("OpenAI project API key", re.compile(r"\bsk-proj-[A-Za-z0-9_-]{24,}\b")),
    ("GitHub personal/OAuth token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("AWS access key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{24,}\b")),
)

INTERNAL_LEAK_PATTERNS = (
    (
        "Internal company domain",
        re.compile(r"\b(?:xiaohongshu\.com|xhscloud\.com|xhscdn\.com|rednote\.life)\b", re.IGNORECASE),
    ),
    (
        "Internal infrastructure identifier",
        re.compile(
            r"\b(?:redkms|redinfra|redhub|redenv|redmetrics|corvus|events-python-sdk|xray-langfuse|sayver)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Local developer macOS home path",
        re.compile(r"/Users/(?!(?:demo|example|user|alice|bob)\b)[A-Za-z0-9_.-]+"),
    ),
)

FORBIDDEN_CORE_DEPS = frozenset(
    {"mem0ai", "mem0", "graphiti-core", "falkordb", "neo4j", "qdrant-client", "timem-core", "timem"}
)

DOCS_ONLY_PATTERNS = (
    re.compile(r"^(?:README(?:\.zh-CN)?|AGENTS|contribution)\.md$"),
    re.compile(r"^LICENSE$"),
    re.compile(r"^\.coderabbit\.yaml$"),
    re.compile(r"^\.github/(?:CONTRIBUTING|SECURITY|pull_request_template)\.md$"),
    re.compile(r"^\.github/ISSUE_TEMPLATE/"),
    re.compile(r"^docs/(?!examples/).*\.(?:md|svg|png|gif|jpg|jpeg|webp)$"),
)


def _git_bytes(*args: str, cwd: Path = REPO_ROOT) -> bytes:
    return subprocess.check_output(["git", *args], cwd=cwd)


def list_root_entries(rev: str, repo_root: Path = REPO_ROOT) -> set[str]:
    out = _git_bytes("ls-tree", "-z", "--name-only", rev, cwd=repo_root)
    return {entry.decode("utf-8", errors="surrogateescape") for entry in out.split(b"\0") if entry}


def list_tracked_paths(rev: str | None = None, repo_root: Path = REPO_ROOT) -> list[str]:
    if rev:
        out = _git_bytes("ls-tree", "-r", "-z", "--name-only", rev, cwd=repo_root)
    else:
        out = _git_bytes("ls-files", "-z", cwd=repo_root)
    return [p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p]


def check_root_entries(base: str | None, head: str, repo_root: Path = REPO_ROOT) -> list[str]:
    if base:
        head_entries = list_root_entries(head, repo_root)
        blocked = sorted(head_entries - ALLOWED_ROOT_ENTRIES)
    else:
        tracked = list_tracked_paths(None, repo_root)
        top_entries = {p.split("/", 1)[0] for p in tracked if p}
        blocked = sorted(top_entries - ALLOWED_ROOT_ENTRIES)
    if not blocked:
        return []
    joined = ", ".join(f"`{x}`" for x in blocked)
    return [
        f"Unapproved root-level files/directories tracked in git: {joined}. "
        "Keep the repository root minimal (`AGENTS.md §1`); place files inside an existing package/subfolder."
    ]


def changed_paths(base: str, head: str, repo_root: Path = REPO_ROOT) -> list[str]:
    out = _git_bytes("diff", "-z", "--name-only", "--no-renames", "--diff-filter=ACMR", base, head, cwd=repo_root)
    return [p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p]


def all_changed_paths(base: str, head: str, repo_root: Path = REPO_ROOT) -> list[str]:
    out = _git_bytes("diff", "-z", "--name-only", "--no-renames", "--diff-filter=ACDMR", base, head, cwd=repo_root)
    return [p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p]


def is_docs_only(paths: list[str]) -> bool:
    if not paths:
        return False
    return all(any(pat.search(p) for pat in DOCS_ONLY_PATTERNS) for p in paths)


def check_forbidden_paths(paths: list[str]) -> list[str]:
    errors: list[str] = []
    for path in paths:
        if path in ALLOWED_ENV_TEMPLATES:
            continue
        if any(pat.search(path) for pat in FORBIDDEN_PATH_PATTERNS):
            errors.append(
                f"Forbidden file modified or added in git: `{path}` "
                "(never commit `.env`, `kristal.toml`, `.DS_Store`, `__pycache__`, `.coverage`, `local/`, `logs/`, or keys)."
            )
    return errors


def check_diff_secrets(base: str, head: str, repo_root: Path = REPO_ROOT) -> list[str]:
    raw = _git_bytes("diff", "--unified=0", "--no-color", "--diff-filter=ACMR", base, head, cwd=repo_root)
    text = raw.decode("utf-8", errors="replace")
    errors: list[str] = []
    current_file = "<unknown>"
    for line in text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        for label, pattern in SECRET_LINE_PATTERNS:
            if pattern.search(added):
                errors.append(f"Potential {label} detected in `{current_file}` diff. Remove credentials before pushing.")
    return errors


def check_pyproject_hygiene(repo_root: Path = REPO_ROOT) -> list[str]:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return ["Missing `pyproject.toml` at repository root."]
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data.get("project", {}).get("dependencies", [])
    errors: list[str] = []
    for spec in deps:
        pkg = re.split(r"[<>=!~;\[\s]", spec, maxsplit=1)[0].strip().lower().replace("_", "-")
        if pkg in FORBIDDEN_CORE_DEPS:
            errors.append(
                f"External memory package `{pkg}` must not be added to core `[project].dependencies` "
                "(`AGENTS.md §3.4 & §8.1`); keep it in `[project.optional-dependencies]`."
            )
    return errors


def _strip_code_from_markdown(text: str) -> str:
    """Remove fenced code blocks and inline code spans before scanning Markdown links."""
    out_lines: list[str] = []
    fence = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]).strip():
                fence = ""
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            ch = stripped[0]
            run = len(stripped) - len(stripped.lstrip(ch))
            if ch == "~" or "`" not in stripped[run:]:
                fence = ch * run
                continue
        line = re.sub(r"`+[^`]*`+", "", line)
        line = re.sub(r"<!--.*?-->", "", line)
        out_lines.append(line)
    return "\n".join(out_lines)


LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def check_markdown_links(repo_root: Path = REPO_ROOT) -> list[str]:
    md_files: list[Path] = []
    for name in ("README.md", "README.zh-CN.md", "AGENTS.md", "contribution.md"):
        p = repo_root / name
        if p.is_file():
            md_files.append(p)
    for sub in (repo_root / ".github", repo_root / "docs", repo_root / "benchmarks"):
        if sub.is_dir():
            for p in sorted(sub.rglob("*.md")):
                if "archive" in p.relative_to(repo_root).parts:
                    continue
                md_files.append(p)

    errors: list[str] = []
    for md in md_files:
        cleaned = _strip_code_from_markdown(md.read_text(encoding="utf-8"))
        for match in LINK_RE.finditer(cleaned):
            raw_target = match.group(1).strip()
            if not raw_target:
                continue
            if raw_target.startswith("<") and ">" in raw_target:
                raw_target = raw_target[1 : raw_target.index(">")].strip()
            else:
                raw_target = raw_target.split()[0]
            if raw_target.startswith(("#", "http://", "https://", "mailto:", "data:")):
                continue
            path_part = unquote(raw_target.split("#", 1)[0].split("?", 1)[0])
            if not path_part:
                continue
            resolved = (repo_root / path_part.lstrip("/")) if path_part.startswith("/") else (md.parent / path_part)
            if not resolved.exists():
                rel_md = md.relative_to(repo_root)
                errors.append(f"Broken relative link in `{rel_md}`: `{raw_target}` does not exist.")
    return errors


def check_open_source_hygiene(paths: list[str], repo_root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    self_rel = Path(".github/scripts/check_repo_guards.py")
    guard_test_rel = Path("tests/test_pr_guardrails.py")
    for rel in paths:
        rel_path = Path(rel)
        if rel_path in (self_rel, guard_test_rel):
            continue
        full = repo_root / rel_path
        if not full.is_file():
            continue
        raw = full.read_bytes()
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            for label, pat in INTERNAL_LEAK_PATTERNS:
                match = pat.search(line)
                if match:
                    errors.append(
                        f"{label} `{match.group(0)}` found in `{rel}:{line_no}` (`AGENTS.md §6`)."
                    )
    return errors


def check_commit_identities(base: str, head: str, repo_root: Path = REPO_ROOT) -> list[str]:
    out = _git_bytes("log", "--format=%h %ae %ce", f"{base}..{head}", cwd=repo_root).decode("utf-8", errors="replace")
    errors: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        sha, author_email, committer_email = parts[0], parts[1], parts[2]
        for role, email in (("author", author_email), ("committer", committer_email)):
            for _, pat in INTERNAL_LEAK_PATTERNS[:1]:
                if pat.search(email):
                    errors.append(
                        f"Commit `{sha}` uses internal corporate {role} email `{email}`; "
                        "use a GitHub noreply or personal email instead (`AGENTS.md §6`)."
                    )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Kristal repository guardrails.")
    parser.add_argument("--base", help="Base git commit SHA for diff-scoped checks.")
    parser.add_argument("--head", default="HEAD", help="Head git commit SHA (default: HEAD).")
    parser.add_argument(
        "--print-docs-only",
        action="store_true",
        help="Only print 'true' or 'false' indicating whether the diff between --base and --head is docs-only.",
    )
    args = parser.parse_args(argv)

    if args.print_docs_only:
        if not args.base:
            print("false")
            return 0
        paths = all_changed_paths(args.base, args.head)
        print("true" if is_docs_only(paths) else "false")
        return 0

    errors: list[str] = []
    errors.extend(check_root_entries(args.base, args.head))
    tracked = list_tracked_paths(args.head if args.base else None)
    errors.extend(check_forbidden_paths(tracked))
    errors.extend(check_open_source_hygiene(tracked))
    if args.base:
        paths = changed_paths(args.base, args.head)
        errors.extend(check_forbidden_paths(paths))
        errors.extend(check_diff_secrets(args.base, args.head))
        errors.extend(check_commit_identities(args.base, args.head))
    errors.extend(check_pyproject_hygiene())
    errors.extend(check_markdown_links())

    if not errors:
        print("Repository guardrails passed.")
        return 0

    for err in errors:
        print(f"::error title=Repository guard::{err}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
