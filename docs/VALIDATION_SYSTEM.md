# What AutoCure verifies

An analysis report records a diagnosis, its confidence score and any proposed edits. A review branch adds a check against the current source and its syntax. Only the [local healing workflow](HEALING.md) runs the target project's tests. A test shown in a report as **Suggested test (not run)** still needs to be executed. Production `/ws/logs/{user_id}` ingestion requires an authenticated session (same-origin cookie or `Authorization: Bearer <session_token>`), registered/visible service ownership, same-host Origin when present, and binds sockets to token hashes for revocation; H10 also accepts admin-provisioned scope-limited `Authorization: Bearer acs_...` service tokens (never HTTP APIs/dashboard), and production logout is a CSRF-protected `POST /logout` form (GET 405). Trusted-local keeps permissive behavior; H9 coverage is in `tests/test_h9_security_residuals.py`, H10 coverage is in `tests/test_h10_service_tokens.py`, and H11 Redis live-socket leases/durable log buffers are covered by `tests/test_h11_live_state.py` and the real-Redis integration lane.

## Startup and input checks

Run `python quickstart.py --check` from the project root to check Python, Git, required imports, the database and provider choices, the port range and configuration parsing. On Windows the launcher also checks for Uvicorn's loop factory support. A successful check prints the configured address, database type and provider. It does not start a server or contact external services.

At startup, [validate_production_config](../src/utils/validators.py) logs warnings about default or missing secrets, wildcard origins and missing provider settings. These warnings allow startup to continue. A failed database connection can still prevent startup. `GET /health` shows that the server responds. Check `GET /api/v1/repo/{user_id}/status` separately for repository readiness.

- `POST /api/v1/register` requires `user_id` and `repo_url`. The optional `base_branch` defaults to `main`. Use letters, digits, underscores or hyphens in the ID. Dots are allowed after the first character. Invalid IDs and blank or whitespace-only URLs or branch names return HTTP 400 before saving or cloning. Duplicate IDs return 409 and a failure to save returns 503. FastAPI can return 422 for an invalid request model.
- The [WebSocket receiver](../src/main.py) parses JSON and validates a [LogEntry](../src/utils/models.py). The connection path supplies the service ID. Malformed JSON and unsupported field values such as an unknown log level produce an `error` event. See the [frame format](HANDLER_INTEGRATION.md#raw-websocket-protocol).
- `ERROR`, `CRITICAL` and `FATAL` can start analysis. The server filters replay markers, favicon and robots requests, and some framework routing errors. With an attached checkout, a source that cannot be mapped to a repository file produces `error_ignored` with `non_repo_source`.

## Model responses

[AIAnalyzer](../src/services/ai_analyzer.py) expects one complete JSON object. It accepts a Markdown code fence, a leading reasoning block and simple introductory prose. Duplicate keys, multiple answers, incomplete documents and nonfinite numbers fail validation. It checks the provider envelope and each complete batch of tool requests before executing any tool. At most five batches can run, followed by one opportunity to return a final answer.

| Response model | Checks and limits |
| --- | --- |
| Analysis | Requires a nonblank cause and numeric confidence from 0 to 1. An optional `error_pin` requires a file and positive line. Invalid analysis yields `Unable to determine root cause` with confidence 0. |
| Fix proposals | Each proposal needs a target, positive line number, original and changed code, explanation and confidence from 0 to 1. An invalid batch yields no proposals. |
| Review | Requires `approve`, `request_changes` or `comment`, a score from 0 to 100 and a summary. Each inline comment requires a file, positive line and message. Invalid reviews yield `comment`, score 0 and `Review unavailable`, with local AST findings preserved. |

The final `RootCauseAnalysis` and `FixProposal` models constrain confidence to the range 0–1. Mock mode uses a fixed initial confidence of `0.95`. A mock proposal requires a supported single-line Python change found by [ASTPatcher](../src/healing/ast_patcher.py) in the checkout. Mock reviews state that no AI assessment or test results are available.

## HTTP replay and confidence

Normal server analysis skips replay because the default [ErrorReplicator](../src/services/error_replicator.py) has no base URL. A Python caller can pass `base_url` to `ConfidenceValidator.validate_error` for a service that can receive test requests. Replay sends real HTTP requests and can change service data. The recorded endpoint must be service-relative, such as `/items`.

1. The replicator tries the original input and variations, up to five distinct requests. `GET` and `DELETE` send query parameters. `POST`, `PUT` and `PATCH` send JSON. `DELETE` runs once. Each request carries the `autocure-try` marker so the receiving service can suppress repeat analysis.
2. A reproduction requires an HTTP error, the original status if known, and the exact exception type and detail. For example, `IndexError: bad index` can match a text body, a JSON `detail` or `message` containing that string, or `{"error_type":"IndexError","detail":"bad index"}`. Redirects are not followed. Responses longer than 5,000 bytes do not qualify.
3. Only a reproduced error gets a second analysis. The root cause must match the initial one after case folding and whitespace normalization. An empty or undetermined cause cannot match. Successful responses, unrelated errors, timeouts, transport failures and failed or different analyses count as attempts with no match.

[ConfidenceValidator](../src/services/confidence_validator.py) uses the initial percentage when replay is skipped. When replay runs or fails, it computes the following score.

```text
score = 0.4 × initial_percentage + 60 × matching_iterations / max(1, validation_iterations)
```

For an initial score of 95%, one match in five gives 50%. A replay failure before any recorded attempt gives 38%. Skipping replay leaves the score at 95%. The server requests proposals at **75% or higher**. It can still return zero proposals.

The `analysis_complete` event reports the percentage in `confidence`, the threshold result in `confidence_met`, both iteration counts and a `validation_evidence` summary. The report API stores confidence as a fraction, so a WebSocket score of `95` appears as `0.95` in report metadata.

## Source and test evidence

An [explicit publication request](WORKFLOW.md#publish-a-review-branch) for a saved proposal requires the same service ID, repository URL and base branch as the analysis. Reports without a recorded checkout require a new analysis. The server checks the registration before queuing the request and the attached checkout before pushing. A changed or additional `origin` fetch or push URL prevents publication.

[GitHubService](../src/services/github_service.py) checks the entire batch against the fetched base. It requires unambiguous full-line matches in tracked regular files and rejects overlapping edits. It compiles the complete updated Python file or parses other supported languages with Tree-sitter. A missing parser or syntax error prevents publication. `queued` confirms acceptance and durable job persistence. Git creating the requested branch, or checkpointed replay matching the expected existing commit after a crash/race, counts as success. Check `publishing` for active work and `fix_status` for the stored result. H8 durable analysis/review/checkout jobs follow the same persisted acceptance/recovery model with deterministic report IDs, strict payload bounds and registration-identity checkpoints; email/dashboard/WS notifications remain best-effort after report persistence.

The local CLI uses a [pytest probe](../src/healing/pytest_probe.py) to record executed test IDs, failures and collection, setup or teardown errors. It reads this evidence separately from terminal output. For `--apply`, the [verifier](../src/healing/verifier.py) requires a baseline failure at the exact file and line with the requested exception type. The candidate must pass the same set of executed tests, including the previously failing tests. Empty and skipped-only runs, inconsistent evidence, infrastructure errors, timeouts and unresolved descendants cannot authorize retention.

The default and `--check` restore the original source after testing a candidate. A custom `test_cmd` passed to the Python verifier defines success by exit status. Check `metadata.final_state` and `metadata.errors` for the outcome of the file transaction. Follow the [recovery instructions](HEALING.md#verification-and-recovery) if a snapshot remains.

## Verification scope

For pinned setup and an aggregate result, follow the [development guide](DEVELOPMENT.md)
and run `python scripts/verify.py --suite all` in the Python 3.12 environment.
The runner uses fixed pytest settings, loopback proxy bypass and a new artifact
directory per run. Its JSON summary distinguishes failures and incomplete runs
from passes. `--suite healing` uses a separate minimal Python 3.14 environment;
it is not full-application coverage. See [phase status](development/STATUS.md)
for fresh results and unexecuted platform gates.

After [installing the dependencies](../README.md#start-locally), run these focused checks from the project root. The [full suite](../README.md#run-the-tests) also covers the AST pipeline, load tests and standalone modules.

```sh
python -m pytest -q tests/test_confidence.py tests/test_dashboard_api.py tests/test_server_lifecycle.py
python -m pytest -q tests/test_review_commit.py
python -m pytest -q tests/test_websocket_client.py tests/test_demo_services.py tests/test_launchers.py
python -m pytest -q tests/test_transaction.py tests/test_transaction_cli.py tests/test_ast_patcher_rigor.py tests/test_regression_guard.py
npm ci
npm test
```

The automated server tests use temporary storage, mock analysis and local HTTP and WebSocket peers. Git tests use temporary file remotes to check branch attachment, changed destinations, existing refs, commit contents, preservation of local work and replay reconciliation. API tests cover registration replacement during requests and background work, old reports, overlapping publication and deletion, interrupted responses, durable publication/non-publication job recovery, scoped claims, deterministic report idempotency, deferral timeouts, cancellation, retry and privacy-safe logs. The [one-error walkthrough](WORKFLOW.md#send-one-error) exercises registration, cloning, a real exception and a stored proposal without a hosted account.

The stabilization checks covered the application on Windows with Python 3.12, the Node client on Node.js 24, and focused healing tests on Windows with Python 3.14 and on Linux. Separate loopback checks exercised PostgreSQL 16 and Redis 7. Chrome checks used touch emulation at widths from 320 to 2560 pixels. The pinned Tree-sitter packages can emit a `Language(path, name)` deprecation warning.

The [native integration runner](DEVELOPMENT.md#opt-in-integration-checks)
separately exercises both application databases, Redis 7.4, seven senders,
Chromium and review-branch creation on local file remotes. The [provider and
mail checks](DEVELOPMENT.md#local-provider-and-mail-checks) use synthetic
responses and verify delivery to an isolated STARTTLS sink. The [Compose
verifier](DEVELOPMENT.md#opt-in-container-checks) builds the image in a
disposable Linux project, checks expected startup failures, and verifies
report bytes, PostgreSQL rows, Redis state and checkout data across container
replacement. See [development status](development/STATUS.md) for execution
evidence. Hosted AI responses, real email delivery, GitHub-hosted publication
and physical phones remain outside these checks.
