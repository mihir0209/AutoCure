# AutoCure product roadmap execution plan

## Goal

Turn AutoCure from a well-hardened local application into an adoptable,
observable, verification-first incident remediation product without breaking
the H1-H11 security/hardening guarantees.

Wedge: self-hosted, verification-first incident remediation for teams using
GitHub plus OpenTelemetry-compatible observability. Ingest production errors,
group them into incidents, diagnose root causes, and produce tested,
human-approved fixes with proof.

## Decisions

- Stay single-team self-hosted for this cycle. Do not add organizations, teams,
  RBAC, SSO/SAML, billing, or quota systems yet.
- Keep the existing WebSocket ingestion path; add OTLP JSON ingestion alongside
  it rather than replacing it.
- Focus verified auto-healing on Python (the existing AST healing contract)
  before expanding languages.
- Do not add new files under `docs/development/`. Public repo hygiene files
  (`LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, concise README/deployment docs)
  are in scope.
- Validate with the existing verification environments and add focused tests
  for every new behavior.

## Execution checklist

### Phase A - Adoptable product surface

- [x] A1. Incident/triage domain: fingerprinting, grouping, lifecycle
      (`new`/`open`/`acknowledged`/`resolved`/`muted`), occurrence counts,
      first/last seen, severity, assignee, release/environment metadata;
      persistent SQLite store; REST API list/get/patch; wire ingestion paths.
- [x] A2. Standard ingestion: OTLP JSON `/v1/logs` and `/v1/traces` endpoints
      with service-token auth, resource/scope/attribute parsing, severity
      mapping, trace context, and exception events mapped into logs/incidents.
- [x] A3. Integration/navigation surface: GitHub App auth/check-run helper
      module, outbound notification dispatcher (Slack/Teams/PagerDuty/generic
      webhook), MCP stdio server exposing incident/log tools, incident routes
      linked from dashboard navigation/API.
- [x] A4. Modern AI provider layer: generic OpenAI-compatible provider
      presets (OpenAI, OpenRouter, Ollama, Anthropic/Gemini compatible
      endpoints, existing Groq/Cerebras/Azure/mock), token/cost tracking,
      configurable model/timeout/budget, and remove the unwired AutoGen path.

### Phase B - Trust and safety moat

- [x] B1. Verified remediation sandbox: hardened verification runner policy
      (scrubbed environment, isolated temp/cwd, timeout/output caps, optional
      Linux network namespace), security regression tests, and a healing
      evaluation harness with repeatable benchmark cases and JSON report.
- [x] B2. Agent security boundary: explicit untrusted-content prompt framing,
      output validation, tool/path limits, redaction checks, prompt-injection
      regression tests, and OWASP LLM/agentic threat-model notes in
      `SECURITY.md`.
- [x] B3. Decide fate of the 32 standalone healing experiments: add a
      deterministic opt-in registry/CLI entry point or remove dead modules;
      document the decision in this checklist.
      Decision: keep the 32 deterministic experimental sanitizer modules
      opt-in only, exposed through `healing.experimental` and the
      `python -m src.healing sanitizers` CLI listing; they are not
      auto-invoked by the supported `heal` / verified ASTPatcher + verifier
      pipeline.

### Phase C - Operability, deployment, and launch readiness

- [x] C1. Self-observability: request IDs, structured JSON access logs option,
      Prometheus `/metrics` endpoint (HTTP, WebSocket, analysis, LLM
      latency/tokens/cost, job/incident counters), `/readyz`, and OTLP trace
      context propagation through request/analysis paths.
- [x] C2. Modularize new product surface under `src/api/` and supporting
      modules; keep `main.py` compatibility while moving new routes out.
- [x] C3. Deployment assets: minimal Helm chart/Kubernetes manifests,
      reverse-proxy/TLS example (nginx), and backup/restore script with tests.
- [x] C4. Repo hygiene and supply chain: root `LICENSE` (MIT), `SECURITY.md`,
      `CONTRIBUTING.md`, concise product README update, self-hosted icon font
      (remove unpkg CDN), Dependabot config, lint/dependency/security/container
      scans, SHA-pinned Actions, and release workflow publishing an image with
      SBOM/provenance. No `docs/development/` additions.

### Final verification

- [x] Focused tests for every new module and route pass.
- [x] Full `scripts/verify.py --suite all` passes.
- [x] Healing `scripts/verify.py --suite healing` passes.
- [x] Integration lanes exercised (real Redis/Postgres/browser as available).
- [x] Fresh zero-context implementation review is READY.
- [x] Checklist completed and changes committed on the feature branch.

## Progress log

- Started: branch `feat/product-roadmap` from `main` (`c2f041e`).

- Implementation checkpoint: A1-C4 implemented on `feat/product-roadmap`; focused tests, ruff, bandit and pip-audit green. Full/healing/integration verification in progress.

- Review fixes: addressed two fresh zero-context reviews (prompt boundary escaping across all prompts, Helm data root/secrets/DB knobs, JSON access logger and metrics/tracing gaps, OTLP malformed/auth/queue cap, atomic IncidentStore transactions and server timestamps, GitHub App validation, zip-safe staged backup/restore with path-prefix restriction, MCP parameter validation, AI budget/config handling, icon accessibility, container allowlist regexes, and expanded focused tests).
- Final validation (pre-third-review): focused product/container/provider suites passed; `scripts/verify.py --suite all` passed 1454 tests (4 skipped) + Node 4 passed; healing suite passed; all ten integration lanes passed.
- Third review fixes: OTLP non-finite doubles normalized, incident JSON persistence sanitized for NaN/Infinity, `data/token.key` included in credential-bearing backup archives with docs and roundtrip test, server-side secret redaction applied to stored incidents and AI evidence with precise security docs, lifecycle notifications wired for API/MCP including PagerDuty resolve mapping, non-admin incident visibility tests added, backup directory entries accepted and case-insensitive duplicates rejected, GitHub App JWT auth decoupled from slug, Teams payload HTML escaping, metrics token comparison byte-safe, MCP assignee validation bounded.
- Fourth review fixes: OTLP production auth now verifies the full service token before parsing body and enforces service binding after decode; MCP lifecycle notifications dispatch synchronously with a bounded timeout; incident redaction is centralized in SQLite persistence (including PATCH metadata and OTLP environment/release/commit fields) with quoted-JSON/nested masking and raw non-finite scalar sanitization; report HTML inlines a self-hosted Phosphor CSS/font subset instead of the CDN; PagerDuty reopen/updated events trigger properly; auto-reopen notifications/analysis and backup creation symlink/bound checks added; AI timeout parsing hardened; expanded regression tests (48 focused tests).
- Fifth review fixes: backup creation uses stored ZIP members for restore-compatible ratio checks, writes through a restrictive temp file with atomic replace/cleanup, and skips symlinks plus Windows junctions; OTLP auto-reopen fingerprint lookup now uses the same redacted entry as persistence; redaction parses embedded JSON objects (nested secret containers and alias keys) and masks numeric secret values; reopen event naming tightened; MCP test isolation and regression tests expanded (59 focused tests).
- Sixth review fixes: redaction now guards deep nesting/recursion for JSON parsing and recursive values, handles Python-repr dict/list literals and empty-container/duplicate-key JSON without corruption, and covers free-text secret aliases; backup creation accounts for manifest size in limits, cleans temp archives on BaseException, and excludes its own output/temp paths from report archiving; regression tests expanded (60 focused tests).
- Seventh review fixes: embedded-structure detection now uses an O(n) bracket-pair map (bounded parsing/skip on malformed chunks) eliminating quadratic bracket scans; redaction covers short free-text alias values; OTLP deep JSON recursion returns 400 and OTLP value decoding is depth-bounded; muted incidents emit `incident.muted` and map to PagerDuty `acknowledge`; performance/regression tests expanded.
- Final validation (current tree): focused product/container/confidence suites 60 passed; ruff, bandit and pip-audit passed (with CI's documented `PYSEC-2026-4298`/`PYSEC-2026-1325` ignores); `scripts/verify.py --suite all` passed 1471 tests, 4 skipped + Node 4 passed (artifact `test-results/verification/20261231T091426.872771Z-dfe0e7cc972f455288836c5d80fd4512`); `scripts/verify.py --suite healing` passed 165 tests, 1 skipped (artifact `test-results/verification/20261231T092638.437275Z-50cfe05363b0425a9e266e23d92cdb2e`); all ten integration lanes passed (evidence `C:/Users/mihir/AppData/Local/Temp/4/opencode/int-roadmap-final7/20261231T093012Z-b7843b3ca72a4c11aa238a330cdb9ce7/integration.json`). Fresh zero-context review returned READY and changes were committed locally on `feat/product-roadmap`.
