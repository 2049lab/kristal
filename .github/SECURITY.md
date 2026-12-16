# Security Policy

## Reporting a Vulnerability

**Do not report exploitable security or authorization vulnerabilities through public GitHub issues, pull requests, or discussions.**

Report vulnerabilities privately through GitHub:
[**Security → Report a vulnerability**](https://github.com/2049lab/kristal/security/advisories/new).

Reserve private reports for exploitable trust-boundary violations where public disclosure would put deployments at risk before a fix ships. For defense-in-depth hardening ideas or non-security bugs, open a regular public issue or pull request.

### Required Information

Include concise, actionable details:

- Affected component and layer (`access`, `starter/web/auth`, `capture`, `memory`, `external_memory`, `storage`, `sdk`, etc.)
- Exact Kristal version or `main` commit SHA, deployment mode (`standalone` or `cluster`), and Python version
- A minimal, self-contained end-to-end reproducer verified on the latest release or `main` using fictional data
- The trust boundary crossed: who the caller is, what credentials/grants they start with, and what unauthorized read, write, or state mutation they achieve

AI-assisted security research is welcome when a human researcher personally verifies the end-to-end reproducer against `main` and confirms that it crosses a real trust boundary below. Unverified scanner dumps without a working reproducer may be closed without follow-up.

## Threat Model & Scope

Kristal is a multi-app memory framework deployed either as an embedded Python library or as a shared HTTP + worker service.

### In Scope

Real trust-boundary crossings on a properly configured deployment:

- **Cross-app or cross-user authorization bypass**: reading items, segments, built-in memories, external memory namespaces, persons, or profiles outside the caller's `(account_domain, user_id)`, `read_scopes`, `visibility`, and user grants
- **Ticket & withholding bypass**: redeeming unapproved or expired approval tickets, or leaking withheld content before approval
- **Withdrawal & erasure leaks**: content remaining searchable after item deletion, visibility tightening, or user erasure (`DELETE /v1/users/{user_id}`), including in connected external memory stores
- **Authentication & signature bypass**: forging HMAC-SHA256 app signatures, replay protection (`nonce`) bypass, or admin endpoint access without a valid `KRISTAL_ADMIN_TOKEN`
- **Injection across untrusted inputs**: SQL injection, path traversal in local blob storage, or SSRF/command injection triggered via item payloads, search queries, or API parameters

### Out of Scope

- **Same-process Python caller in embedded SDK mode**: code running in the same Python process as `Kristal(...)` already shares the OS user's file and memory permissions (`app()` switching in the local library is a convenience API, not a sandbox against host code)
- **Misconfigured deployments**: running HTTP services without TLS on untrusted networks, exposing Redis/MySQL/Milvus ports publicly without authentication, or sharing `KRISTAL_ADMIN_TOKEN` / app secret keys with untrusted parties
- **Prompt quality or LLM hallucination**: model output quality issues that do not cross an access-control, namespace-isolation, or data-erasure boundary
- **Vulnerabilities in third-party upstream services** (MySQL, Redis, Milvus, external LLM gateways, or external memory servers) unless Kristal's adapter introduces the flaw

## Supported Versions & Disclosure

- **Supported versions**: Security fixes land on `main` and ship in the next release. Verify against `main` or the latest PyPI release before reporting.
- **Credit**: Confirmed fixes are credited in release notes and advisories when requested.
- **Disclosure**: Please allow a reasonable window for a patched release to ship before publishing exploit details for confirmed vulnerabilities.
