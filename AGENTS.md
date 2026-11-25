# AGENTS.md

Conventions for humans and AI agents working on this repository.

## Project status

- Kristal is being extracted from an internal memory server (`personal-context-mem-server`) and open-sourced incrementally.
- GitHub: `2049lab/kristal`, **private** until the code has been migrated, cleaned of internal dependencies and reviewed.
- License: MIT.

## Release

- PyPI name: `kristal`. **Not yet published**: the first upload (0.0.1) failed because `~/.pypirc` has no API token.
  To publish: create a token at https://pypi.org/manage/account/token/, then
  `TWINE_USERNAME=__token__ TWINE_PASSWORD='pypi-...' twine upload dist/*`.
  After the first upload, replace the account-wide token with one scoped to the `kristal` project.
- npm `kristal` is taken; use a scoped name (e.g. `@kristal/sdk`) or `kristal-memory` for a future JS SDK.

## Git

- Commit messages, PR titles and descriptions are written in **English**.
- Commits are authored as `林动 <lindong2@xiaohongshu.com>` (the existing git identity); do not change it.
- Do not push or change repository visibility without the maintainer's approval.

## Code

- Python >= 3.11, `src/` layout, package `kristal`.
- Code, comments, docstrings and docs are in English.
