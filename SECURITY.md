# Security Policy

## Reporting a vulnerability

Please report security issues privately to the repository owner instead of
opening a public issue. Include the affected version/commit, reproduction
steps, impact, and any suggested remediation. Do not include real customer
secrets, tokens, or production logs in reports.

## Supported scope

AutoCure is a trusted-local / self-hosted release candidate. Security hardening
covers authentication, session/CSRF handling, encrypted repository tokens,
bounded request/log inputs, fail-closed rate limiting, service ingestion tokens,
durable jobs, and multi-worker Redis/PostgreSQL integration.

## Agent and LLM threat model

AutoCure sends user-controlled evidence (log messages, stack traces, source
files, diffs, and repository tool output) to an LLM. Model output can influence
fix proposals and Git branch/PR publication. We treat all of that content as
untrusted and apply the following controls (mapped to OWASP Top 10 for LLM
Applications 2025 and Agentic Applications 2026):

- **Prompt injection (LLM01/ASI01):** untrusted evidence is wrapped in
  `<untrusted_*>` delimiters and system prompts explicitly forbid following
  instructions found in data. Closing-tag injection is escaped and best-effort
  pattern redaction masks common secrets in untrusted evidence sent to AI
  providers. This reduces, but does not eliminate, prompt-injection risk; do
  not give the model credentials or direct production access.
- **Improper output handling (LLM05):** responses are schema-validated before
  use. Patches are compiled and verified by tests before retention; publication
  requires an explicit user action.
- **Excessive agency (LLM06):** repository tools are read-only and confined to
  the registered checkout; no model-controlled shell command is executed.
  Verification runs in a child process tree with a scrubbed environment,
  bounded output/time, transactional rollback, and optional Linux network
  namespace isolation (`--isolate-network`).
- **Sensitive information disclosure (LLM02):** server-side best-effort
  pattern redaction masks common API keys, bearer tokens, and secret-like
  `password`/`token` fields in stored incident payloads and untrusted evidence
  sent to AI providers. This is pattern-based and is not a guarantee or full
  PII classifier; unknown formats or secrets in source files/reports may still
  be sent. The system prompt instructs the model not to reveal system prompts
  or secrets. Operators must still keep credentials in environment/secret
  stores and avoid sending secrets in logs.
- **Supply chain:** dependencies are pinned and scanned in CI;
  GitHub Actions are pinned by commit SHA; release images include provenance
  and SBOM metadata.
- **Insecure plugin/tool design & excessive permissions:** MCP and outbound
  webhook tools are bounded to incident/log operations and never execute code.

Known residual risks:

- Prompt injection cannot be fully eliminated with current LLMs. Keep human
  approval for publishing branches/PRs, restrict model API keys, and review
  diffs before merge.
- The local healing verifier is not a hardened multi-tenant container jail.
  Verify untrusted repositories in a disposable container/VM; Linux
  `--isolate-network` depends on host `unshare` capabilities.
- Dashboard sockets, outbound notification delivery, and notification email are
  best-effort. Redis cluster mode and hosted multi-tenant isolation are out of
  scope for the current release candidate.

## Hardening checklist for operators

- Run production behind HTTPS with a reverse proxy (see `deploy/nginx/autocure.conf`).
- Set `AUTOCURE_PROFILE=production`, strong bootstrap admin password, explicit
  `AUTOCURE_TOKEN_KEY`/previous rotation key, PostgreSQL, authenticated Redis,
  and webhook/AI-provider secrets via a secret manager.
- Restrict `/metrics` (bearer `AUTOCURE_METRICS_TOKEN` or admin session) and
  alert on authentication, rate-limit, job, and AI error metrics.
- Back up the data root (`/app/state` in the Helm chart) with
  `scripts/backup_restore.py` and test restores. Archives include
  `data/token.key` when present and are credential-bearing; store them
  encrypted and access-restricted (the script best-effort sets mode 0600).
  Database-only copies omit `data/token.key`, so encrypted token rows are
  unreadable without the matching key.
- Rotate service tokens and repository credentials; audit registrations and
  incidents.
