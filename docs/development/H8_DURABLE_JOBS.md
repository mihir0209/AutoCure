# H8 durable non-publication jobs

Status: READY after independent spec review. Baseline H7 commit
`9ee1deda1429eec4c30611e78e25a465f7c21074`. H11 later supersedes the
durable live service socket/log-buffer non-goal with Redis leases/durable
lists; H8 job contracts below are unchanged.

Scope: reuse the H6 SQLite/PostgreSQL `jobs` outbox, leases, heartbeat,
recovery worker and result/progress contract for non-publication work:
automatic and manual log analysis, branch/PR/commit reviews, explicit
repository clone/sync, and periodic pulls. Every durable job is persisted
before its live background task runs, and pending/expired jobs are recovered by
the existing lifespan worker. Report-producing jobs use a deterministic report
ID derived from the job ID so retries and crash recovery return/update the same
indexed report.

Credential/privacy invariant: job payloads, progress, results and `last_error`
never contain registration repository/access tokens, session tokens or
registration email fields by construction. Declared user/service input text
fields (bounded log entry text, PR title/description/branch/author fields,
commit message/author/ref) are allowed only inside those bounded payload
fields and may themselves contain arbitrary token/email-like text supplied by
a service; H8 handlers must not copy that input into progress, results,
`last_error` or logger messages. H8-owned logs (the `server` logger from H8
triggers/handlers/analysis changes and H8-modified email-service save log) and
H8-emitted error/failure messages use static text, counts, user IDs or
exception class names only; external service loggers outside the allowlist
retain their existing behavior and are excluded from the static-log test.
Retained existing behavior such as bounded `error_ignored.source_file`
(user-input-derived) and FastAPI 422 validation bodies are outside that
static-only error rule.

Non-goals: no change to H6 explicit apply-fix publication semantics, H6
publication lock or H6 `publish_review` results; no removal of H7's
cross-worker registration/checkout synchronization, its checkout maintenance
lock, or its local coalesced attachment scheduler used for registration-event
reconciliation and review checkout fallback; no guaranteed email/dashboard/WS
notification delivery (notifications remain best-effort); no exactly-once
external GitHub comment guarantee beyond existing dedupe markers; no durable
live service sockets/log buffers; no Redis cluster, hosted CI, live provider
credentials or deployment changes.

## 1. Job kinds, payloads, scope and idempotency

Constants in `src/main.py`:

- `ANALYSIS_JOB_KIND = 'analyze_log'`
- `REVIEW_BRANCH_JOB_KIND = 'review_branch'`
- `REVIEW_PR_JOB_KIND = 'review_pr'`
- `REVIEW_COMMIT_JOB_KIND = 'review_commit'`
- `CHECKOUT_ATTACH_JOB_KIND = 'checkout_attach'`
- `CHECKOUT_PULL_JOB_KIND = 'checkout_pull'`
- `DURABLE_JOB_KINDS = (PUBLISH_JOB_KIND, ANALYSIS_JOB_KIND,
  REVIEW_BRANCH_JOB_KIND, REVIEW_PR_JOB_KIND, REVIEW_COMMIT_JOB_KIND,
  CHECKOUT_ATTACH_JOB_KIND, CHECKOUT_PULL_JOB_KIND)`

All jobs except unregistered analysis set `scope_key` to the service
`user_id`. Unregistered analysis (a WebSocket error for a `user_id` with no
local registration, including existing stress tests) uses `scope_key = ''`,
preserving existing analysis behavior and making the job claimable/recoverable
by any worker. `subject_id` is debug correlation only and never stores raw
input-derived text: `''` for analysis and checkout jobs, `str(pr_number)` for
PR review (integer/non-bool bounded numeric), `sha256(branch.encode()).
hexdigest()[:16]` for branch review and `sha256(commit_sha.encode()).
hexdigest()[:16]` for commit review. No registration credentials, session
tokens or registration email fields are stored there; privacy tests scan
`subject_id` too.


Registration target: `_job_registration_target(registration)` returns the
SHA-256 hex digest of the canonical JSON list
`[user_id, repo_url, base_branch, created_at.isoformat()]`. Every
non-publication payload has `registration_target` (64 lowercase hex chars)
except `analyze_log` may use `""` for unregistered analysis. No URL, token or
email is stored in the target.

### Two-layer identity model

- Handler eligibility layer (before work/recovery): validate payload target
  against the current local registration. Resolve the current local
  registration object once at handler entry and pass that object to H7/AI
  helpers. A metadata-only H7 update before execution has the same target and
  therefore uses the latest token/email. If target is non-empty and current is
  missing or target differs -> return skipped `registration_changed`. For
  `analyze_log` with empty target, proceed only when
  `user_registrations.get(user_id) is None`; if a registration appeared since
  enqueue -> skipped `registration_changed`. At handler entry only the target
  hash is available: a same-target replacement (metadata-only update or
  same-`created_at` delete/re-register) before an attempt is indistinguishable
  from the original registration and is treated as eligible (uses the current
  object; if a completed deterministic report row for that user/type already
  exists, early resumption returns it). Replacement during an in-flight attempt
  is still caught by the in-flight guard layer below; no persisted lifecycle
  nonce is added in H8.
- In-flight guard layer: H7 helpers' object-identity checks
  (`_try_attach_registered_checkout`, `_review_changes`,
  `_pull_registered_checkout`, and `analyze_error`'s captured registration
  checks) remain unchanged and catch deletion/replacement during an await.
  After a helper returns `skipped_identity`/`None`/`False`, or at handler
  identity checkpoints, classify with `_registration_skip_reason(user_id,
  captured_registration)`: treat captured `None` as target `''`; if a current
  registration exists for captured `None` return `registration_changed`.
  For non-None captures:
  - current registration missing or target differs -> `registration_changed`;
  - current registration is a different object with the same target (including
    metadata-only update or same-`created_at` delete/re-register) ->
    `registration_replaced`.
  Handlers must not continue side effects after either skip result. This keeps
  existing replacement-discard tests (including same-`created_at` re-register)
  passing while recovery may resolve a metadata-only token rotation before the
  handler starts.

### Payload normalization and validation

Add `_normalize_job_payload(kind, payload, *, truncate: bool)` used by triggers
with `truncate=True` before enqueue, and by handlers with `truncate=False` on
stored payloads. Common rules: payload must be a dict; `user_id` is a string
matching `^[\w-][\w.-]{0,127}$`; `registration_target` is 64 lowercase hex
chars (or `''` only for `analyze_log`); required keys wrong-type/missing ->
trigger raises `ValueError` (HTTP 400 `Invalid job payload`; WebSocket sends
`analysis_failed`). On read (`truncate=False`), raw values exceeding declared
bounds or wrong type are NOT truncated: normalize raises
`ValueError('Invalid job payload')` and handlers raise non-retryable
`JobError('Invalid job payload')` (canonical stored payload over
`max_request_bytes` raises `ValueError('Job payload exceeds limits')` ->
non-retryable `JobError('Job payload exceeds limits')` on read).
Unknown extra fields are dropped. With
`truncate=True`, only explicitly listed input text/optional fields are
truncated/defaulted to the bounds below; canonical JSON size must not exceed
`config.max_request_bytes` (trigger raises `ValueError('Job payload exceeds
limits')` -> route HTTP 400 `Job payload exceeds limits`; WebSocket sends
`analysis_failed`). Payloads never include registration repository/access
tokens, session tokens or registration email fields; only declared bounded
input fields may contain arbitrary service-supplied text.

Kind payloads:

- `analyze_log`: `{user_id, registration_target, log_entry: dict}`.
  `log_entry` is a bounded `LogEntry` dict with `user_id` set to `user_id`.
  Change `ConnectionManager.add_log` to return the bounded copy it already
  creates/stores (fields truncated to `max_log_message_bytes`, `payload`/
  `metadata` replaced with `{"truncated": true}` when over limit, minimal
  `LogEntry` fallback when the serialized entry exceeds
  `max_ws_message_bytes`). WebSocket error triggers enqueue from that returned
  bounded copy; manual `/api/v1/analyze/{user_id}` uses entries from the
  bounded log buffer. Handler validation requires a dict, `LogEntry.
  model_validate` succeeds, `entry.user_id == user_id`, and `entry.level` is
  an actionable ERROR/FATAL/CRITICAL string; stored fields exceeding bounded
  log limits, malformed types/keys or over-size canonical payload fail
  non-retryably with `Invalid job payload` (or `Job payload exceeds limits`
  for canonical over-size; do not truncate on read).
- `review_branch`: `{user_id, registration_target, branch: str, base_branch:
  str}`; both non-empty strings <=255 characters.
- `review_pr`: `{user_id, registration_target, pr: dict}`. Normalize a
  `PRInfo` JSON dict to allowlisted keys only: `pr_id` <=256, `pr_number`
  int (not bool) `0 <= pr_number <= 2**63 - 1`, `title` <=500, `description` <=10000, `source_branch`/
  `target_branch` <=255, `author` <=256, `repo_url` <=2048, `created_at`
  serialized ISO <=64, and integer `files_changed`/`additions`/`deletions`
  clamped >=0; string fields are strings (empty title/description/id/branches/
  repo_url allowed as existing PRInfo/webhook accepted them), truncated before
  enqueue to the bounds above. Handler uses strict `truncate=False` and
  rejects bounds/`PRInfo.model_validate` failures non-retryably without
  truncating stored fields.
- `review_commit`: `{user_id, registration_target, repo_url: str, ref: str,
  before_sha: str, commit_sha: str, commit_message: str, author: str}`.
  Required: non-empty `repo_url` <=2048, non-empty `ref` <=2048, non-empty
  `commit_sha` <=128 (trigger rejects invalid/overlong latest commit id by
  logging and skipping enqueue while returning the normal received response),
  `commit_message` must be a string (empty allowed); overlong values are
  truncated to 10000 at trigger. Optional `before_sha` defaults to `""`,
  <=128 (trigger truncates longer optional value); optional `author` defaults
  to `""`, <=2048 (trigger truncates longer optional value). Trigger
  extraction of commit author: if latest commit `author` is a dict, use its
  string `name` value (else `""`); if it is a string, use that string;
  missing/None/other types -> `""`, then truncate to 2048. `before_sha`
  omitted/None/non-str -> `""` then truncate to 128. Stored non-string or
  over-bound values fail strict handler validation (`Invalid job payload`).
  Existing push payloads/tests that omit `before` and commit author must
  continue to work.
- `checkout_attach`: `{user_id, registration_target, reason: str,
  broadcast: bool}`; `reason` in `register|sync|attach`; `broadcast` bool.
- `checkout_pull`: `{user_id, registration_target, reason: str}`; `reason`
  in `sync|periodic`.

### Idempotency keys

Use existing unique `JobStore.idempotency_key`:

- `review_commit`: `f'review_commit:{user_id}:{registration_target}:
  {sha256(commit_sha.encode()).hexdigest()}'`; a duplicate webhook delivery for
  the same service lifecycle and commit returns the existing job without a
  second run. Raw commit SHA input is never stored in `idempotency_key`.
- `review_pr` webhook: `f'review_pr:{user_id}:{registration_target}:
  {pr_number}:{sha256(head_sha.encode()).hexdigest()}'` when
  `pull_request.head.sha` is a non-empty string <=128; otherwise `None` (each
  delivery creates a job, preserving existing behavior). Raw head SHA input is
  never stored in `idempotency_key`. Manual PR and branch review requests
  create a new job per request (no idempotency key), so users can request fresh
  reviews.
- `checkout_attach` initial registration and manual-sync-without-checkout:
  unique request key `f'checkout_attach:{user_id}:{registration_target}:
  {uuid4().hex}'` (or no key). This avoids a stale terminal job suppressing a
  delete/re-register with the same target/`created_at`; registration creation
  is already insert-only so duplicate register requests fail before enqueue.
- `checkout_pull` manual sync: no idempotency key (one job per request).
- `checkout_pull` periodic loop: `f'periodic_pull:{user_id}:
  {registration_target}:{int(interval_seconds)}:{int(time.time() //
  max(1, interval_seconds))}'` to dedupe workers per interval bucket;
  adjacent-bucket duplicates at clock boundaries are serialized by the H7
  checkout lock, and a same-target recreate may wait until the next bucket.
- `analyze_log`: one job per detected error log entry (no cross-entry dedupe).

## 2. Store and report-idempotency changes

`src/database/job_store.py` (SQLite and `PgJobStore`):

- `claim_next(..., scope_keys=...)` keeps H6 publication strictness and
  generalizes scope for other kinds: filter keys to non-empty strings
  (`[k for k in scope_keys if isinstance(k, str) and k]`); with keys emitted
  `((kind != 'publish_review' AND scope_key = '') OR (scope_key != '' AND
  scope_key IN (...)))`; with no keys emitted `kind != 'publish_review' AND
  scope_key = ''`. Thus publication/empty-scope jobs are never claimed by an
  empty-string key even when `scope_keys={''}`; publication jobs always
  require a matching loaded registration, empty-scope unregistered analysis
  remains claimable by any worker, and other scoped jobs are only claimed by
  workers that currently have that registration loaded.
- `expire_orphans` uses `Publication job expired` for `publish_review` jobs
  (preserving H6 contract/tests) and `Job expired` for other kinds; exhausted
  leases keep `Lease expired; retries exhausted`. SQLite and PostgreSQL use the
  same CASE/parameter logic.
- No schema change to jobs: existing columns/statuses/lease/progress/result
  bounds and `enqueue`/`enqueue_claimed`/`defer`/`fail`/`complete`/`cancel`
  semantics stay. `defer` refunds the attempt and leaves the job pending;
  retryable `JobError`/unexpected errors use `fail` with per-kind delays.

Deterministic report IDs:

- Add optional `report_id: Optional[str] = None` keyword to
  `ReportStore.insert` (`src/database/report_store.py`) and
  `PgReportStore.insert` (`src/database/pg_report_store.py`). Validate before
  any file/path/SQL work with `^[0-9a-f]{12}$` (raise `ValueError` otherwise).
  Omitted -> generate `uuid.uuid4().hex[:12]` exactly as today. Supplied ->
  use as primary key; existing callers/tests unchanged.
- `save_html_report(path, html, *, report_id=None, **metadata)` validates
  `report_id` before opening/writing the file and verifies report ownership/
  type before reusing a row. If `report_id` is supplied and
  `get_report_store().get(report_id)` returns an existing row, require
  `record.user_id == metadata.get('user_id', '')` and
  `record.report_type == metadata.get('report_type', 'analysis')`; on match
  return that ID without writing a new file, on mismatch raise
  `ValueError('Report ID conflict')` (never return another user's/type's
  report). Otherwise write/flush/fsync and call `insert(..., report_id=
  report_id)`. If insert raises: unlink only the newly written file; re-fetch
  `store.get(report_id)` (preserving the original exception if that lookup
  itself raises); if a row now exists perform the same ownership/type check
  and return its ID (or raise the conflict), otherwise re-raise the original
  exception. Existing tests for unindexed/collision files remain. Crash between
  file fsync and DB insert may leave an orphan HTML file (no duplicate indexed
  report row); automatic orphan-file cleanup is out of scope.
- EmailService.send_analysis_email(..., report_id: Optional[str] = None)` calls
  `_save_report(..., report_id=report_id)`. `_save_report` validates/checks an
  existing row first (user_id must match and report_type must be
  `'analysis'`, otherwise `ValueError('Report ID conflict')`) and returns
  `(record.file_path, record.report_id)` for that existing row. Otherwise it
  generates a filename, calls `save_html_report`, then re-fetches the returned
  ID's record and returns `(record.file_path, record.report_id)` from the store
  (so a concurrent existing-row race still returns the actual existing path,
  never a nonexistent generated path). `analyze_error(user_id, log_entry, *,
  report_id: Optional[str] = None)` forwards the ID (default None preserves
  existing direct-call behavior). Change `_save_report`'s save log to report-ID
  only/static text (no file path/error-type-derived filename). `_save_review`
  in `src/main.py` accepts
  `report_id: Optional[str] = None`, requires matching user_id/report_type
  `'review'` on any existing row (else `ValueError('Report ID conflict')`),
  returns the existing `record.report_id` string when valid, and otherwise
  passes the ID to `save_html_report` and returns its string ID. Report-
  producing handlers use `_existing_job_report(job, user_id, expected_type)` to
  fetch/validate deterministic rows; a cross-user/type mismatch raises
  non-retryable `JobError('Report ID conflict')`, and handlers map save-helper
  `ValueError('Report ID conflict')` to that same non-retryable error.
- `_job_report_id(job)` = `hashlib.sha256(job.job_id.encode('utf-8')).
  hexdigest()[:12]`. Report-producing handlers check
  `_existing_job_report(job, user_id, expected_type)` before AI/GitHub/
  notification work: a matching user/type row returns `{'status':
  'completed', 'report_id': report_id, 'resumed': True}` with no side
  effects; wrong user/type raises non-retryable `JobError('Report ID
  conflict')`. This makes indexed report creation
  replay-idempotent across retries/crashes. Email/dashboard/WS notifications
  remain best-effort: a crash after report persistence can skip them, and
  GitHub comments before report persistence are protected only by their
  existing dedupe markers.

## 3. Generic executor, analysis outcome and result contracts

Refactor `_execute_claimed_job` in `src/main.py` to dispatch by `job.kind`
while keeping H6 `_JobContext` lease heartbeat/progress, cancellation,
checkpoint and completion machinery:

- `PUBLISH_JOB_KIND` runs `_execute_publication_payload` and retains exact H6
  result handling/errors (`pushed`/`already_pushed`, `Publication failed`,
  checkpoint/lease/notification/route-lock behavior unchanged).
- New kinds dispatch to `_execute_analysis_payload`,
  `_execute_review_branch_payload`, `_execute_review_pr_payload`,
  `_execute_review_commit_payload`, `_execute_checkout_attach_payload`,
  `_execute_checkout_pull_payload`. An unknown kind's dispatch helper raises
  non-retryable `JobError('Unsupported job kind')`, which the top-level
  executor catches in its normal `JobError` handling, records the job `failed`
  with static `last_error='Unsupported job kind'`, and returns
  `{'status': 'failed'}` (worker claims only `DURABLE_JOB_KINDS`, so unknown
  pending rows are not claimed and expire via orphan cleanup).
- Non-publication result handling: dict result with `status` in
  `('completed', 'skipped')` calls `store.complete(...)`; `status == 'failed'`
  calls `store.fail(..., retryable=False, result=result)` with static
  last_error `'Job failed'`; `status == 'lease_lost'` abandons without write;
  non-dict/missing status fails non-retryably with last_error
  `'Invalid job result'`. Unexpected exceptions and retryable `JobError` use
  `store.fail(..., retryable=True)` with class-only/static error text;
  non-retryable `JobError` fails immediately with its static message.
  Per-kind delays/attempts: checkout kinds use `CHECKOUT_ATTACH_RETRY_DELAYS`
  and enqueue with `CHECKOUT_ATTACH_MAX_ATTEMPTS`; analysis/review use
  `JOB_RETRY_DELAYS` and `JOB_MAX_ATTEMPTS`; publication keeps `JOB_*`.
  Generalize internal log wording from `Publication ...` to `Job ...` where
  not pinned by H6 tests, keeping logs class/field-only.
- Add `JOB_DEFER_TIMEOUT_SECONDS = 3600` and `JobDeferred(Exception)` with
  non-negative delay. Handler raises for busy/deferred checkout work; executor
  checks lease ownership. If `time.time() - job.created_at <
  JOB_DEFER_TIMEOUT_SECONDS` -> calls `store.defer(job_id, owner, delay)`
  (attempt refunded, pending, no result; no failure attempt consumed) and
  returns `{'status': 'deferred'}`. If `defer` returns False -> returns
  `{'status': 'lease_lost'}`. If `defer` raises -> log bounded class-only
  warning, write nothing further, return `{'status': 'deferred'}` (running
  lease expires/recovery reclaims). If deferral age reaches
  `JOB_DEFER_TIMEOUT_SECONDS` (permanent missing mapping, poisoned lock, etc.),
  call `store.fail(job_id, owner, 'Job deferral timeout', retryable=True,
  retry_delays=<per-kind delays>)` so deferral becomes a bounded retryable
  failure consuming attempts and eventually terminal `failed` with static
  last_error `'Job deferral timeout'`; return `{'status': 'failed'}`. Deferred
  jobs retry via normal worker polling/`available_at` before that deadline.
- Cancellation keeps H6 behavior: executor task cancellation (e.g. lifespan
  shutdown of live manager/background task) calls `store.defer(..., 0)` and
  re-raises; handler-internal `CancelledError` records non-retryable failure
  (`Publication cancelled` for publication; `Job cancelled` for
  non-publication) and returns `{'status': 'cancelled'}` (live re-raises).
- Live wrappers `_run_claimed_job(job_id, claim_owner, attempted)` fetch and
  verify status running/lease owner, set attempted, and call
  `_execute_claimed_job(..., mode='live')`. Each H8 trigger generates a unique
  claim owner `f'{WORKER_ORIGIN}:{uuid4().hex}'` for its `enqueue_claimed`
  call and schedules `_run_claimed_job` only when the returned job has
  `status == 'running'` and `lease_owner == claim_owner`; if an idempotent
  enqueue returns an existing job not running for this new unique claim owner,
  do not schedule another runner. If the response aborts before the background
  task starts, the
  claimed job remains `running`; its 120-second lease expires and the recovery
  worker reclaims it (test this lease-recovery path; do not add a publication-
  style response cleanup requirement).
- Recovery worker `_job_worker_loop` claims `kinds=DURABLE_JOB_KINDS` with
  `scope_keys=set(user_registrations.keys())`. `_run_recovery_job(job)` keeps
  H6 publication lock/local-claim handling only for `PUBLISH_JOB_KIND`; other
  kinds directly call `_execute_claimed_job(job, mode='recovery')`. The worker
  executes jobs sequentially inline (existing H6 behavior; long AI/review/
  clone/pull jobs can delay other recovery on that worker; multi-worker scale
  is documented, not changed). Orphan cleanup/error logs are class-only and do
  not label non-publication jobs as publication jobs.

`analyze_error` structured outcome and safe errors:

- Change `analyze_error(user_id, log_entry, *, report_id=None)` to always
  return a dict outcome and adapt `_analyze_if_current`/callers to ignore or
  forward it: success -> `{'status': 'completed', 'report_id': report_id}`;
  non-repo source `error_ignored` -> `{'status': 'skipped', 'reason':
  'non_repo_source'}` after sending existing `error_ignored` WS message;
  identity mismatch/replacement early returns -> `{'status': 'skipped',
  'reason': <registration_changed|registration_replaced>}`; outer exception ->
  if registration identity is no longer current, return skipped with
  `_registration_skip_reason` and send no `analysis_failed`; otherwise log
  `Error in analysis pipeline: <ExceptionClass>` (class only, no message/
  traceback), send `analysis_failed` with static payload `{'error':
  'Analysis failed'}` when identity still current, and return `{'status':
  'failed', 'retryable': True, 'reason': 'analysis_error'}` (transient AI/
  network/report-store failures retry under job policy; deterministic payload
  failures are handled before calling it). H8 trigger/handler/analysis logs
  must be static text, counts, user IDs or exception class names only: remove
  raw log-message snippets, exception strings, `traceback.print_exc()`,
  `detected_error.error_type`/message/source-file/evidence-derived log values,
  raw webhook repo URL/ref/commit-message text, and invalid-log WS
  `details=str(e)` (use static text/class name); retain existing static
  notification messages pinned by tests. Existing
  direct-call tests that ignore the return value and mock `analyze_error`
  (`patch.object(main, 'analyze_error')` produces an AsyncMock object, or
  explicit None) remain supported: handler treats any non-dict
  `analyze_error` outcome (None, AsyncMock or other non-dict) as skipped
  `analysis_no_result` (non-terminal completion, no retry); real
  `analyze_error` always returns a dict.
- `_execute_analysis_payload`: validate payload/log entry and resolve
  registration per the two-layer rules (empty target allowed only when no
  local registration). Check `_existing_job_report(job, user_id, 'analysis')`;
  a matching report returns resumed completed and wrong user/type raises
  non-retryable `JobError('Report ID conflict')`. Call `analyze_error(user_id,
  log_entry, report_id=_job_report_id(job))`. If result is None -> skipped `analysis_no_result`. If completed ->
  completed with report_id. If skipped -> skipped with reason. If failed ->
  FIRST check `_existing_job_report(job, user_id, 'analysis')`: if the
  deterministic report exists return completed (`resumed: True`) with its
  report_id without retry/raise; only when it is absent raise retryable
  `JobError('Analysis failed', retryable=result.get('retryable', True))`
  (last_error static `'Analysis failed'`; no exception text). Also check the
  report after a failed outcome that came back with an empty/other
  report_id.

Handler contracts for reviews/checkout:

- All review handlers validate normalized payload/target, resolve/capture the
  current registration object and verify target eligibility first, then
  perform the deterministic-report early check: a missing or target-different
  registration returns skipped `registration_changed` (never resumed/completed
  with an old report); a same-target replacement before the attempt is
  eligible as documented in section 1 and may resume an existing valid report for
  the same user/type. Handlers pass only that captured
  object to `_review_changes`/checks and re-check identity at every checkpoint
  below, including immediately after report persistence and before
  `_notify_review`; if `_review_changes` returns None, return skipped with
  `_registration_skip_reason` or `review_unavailable` if the captured
  object/target is still current; never dereference None. If identity is lost
  after report persistence, skip notification/comment/broadcast and return
  skipped with the appropriate reason (the already-indexed report row remains
  for the same user_id; no duplicate is created; an email already started
  before replacement cannot be retracted).
- `review_branch`: require token from current registration (`access_token or
  repo_token`) else non-retryable failure `'No GitHub token available'`;
  fetch `get_branch_diff(owner, repo, branch, base_branch, token)`; falsy ->
  skipped `no_diff`; re-check identity; build existing `PRInfo` and call
  `_review_changes`; handle None; re-check identity; save review with
  deterministic report ID and existing title/repository metadata; re-check
  identity; call `_notify_review` (best-effort); re-check identity; broadcast
  existing `review_complete` dashboard event; return completed with
  `report_id` and score.
- `review_pr`: exact current token resolution
  `registration.access_token or registration.repo_token or ""` for comment
  posting; fetch `github_service.get_pr_diff(registration, pr_number)` (its
  own default-token fallback inside the service stays unchanged); falsy ->
  skipped `no_diff`; re-check identity; `_review_changes`; handle None;
  re-check identity; post PR comment with existing marker
  `_review_comment_marker('pr', str(pr_number))` (failure logged
  class-only/ignored as today); re-check identity; save review report
  (deterministic ID, title `PR Review: #<number>`, repository
  `registration.repo_url`); re-check identity; `_notify_review`; re-check
  identity; send existing `review_complete` WS message; return completed with
  `report_id`.
- `review_commit`: exact current token resolution
  `registration.access_token or registration.repo_token or
  github_service.default_token or ""` with existing placeholder rejection
  (no valid token -> non-retryable failure `'No GitHub token available'`); parse owner/repo from payload
  `repo_url`; fetch `get_commit_diff(owner, repo, commit_sha, token)`; falsy ->
  skipped `no_diff`; re-check identity; build existing `PRInfo`/commit review
  from payload fields (optional author/before already normalized);
  `_review_changes(registration, diff, pr_info, before_sha, commit_sha)`;
  handle None; re-check identity; post commit comment with existing marker
  `_review_comment_marker('commit', commit_sha)` (failure logged class-only/
  ignored); re-check identity; save report (deterministic ID, title
  `Code Review: <commit_message[:60]>`, repository `repo_url`); re-check
  identity; `_notify_review`; re-check identity; send/broadcast existing commit
  completion event; return completed with `report_id`.
- `checkout_attach`: validate target, resolve current registration object and
  call `_try_attach_registered_checkout(registration)` (H7 lock/identity/
  failure accounting). `attached`/`existing` -> if outcome is `attached` and
  payload `broadcast` true, best-effort send existing dashboard `connection`
  message `Repository cloned for <uid>` (not for `existing`); return completed
  with `outcome: 'attached'|'existing'` (no path/token). `skipped_identity` ->
  skipped with `_registration_skip_reason`. `deferred` -> `JobDeferred(
  CHECKOUT_ATTACH_DEFER_SECONDS)`. `failed` -> retryable `JobError('Checkout
  attach failed')` (H7 failure state was already incremented; job retries use
  `CHECKOUT_ATTACH_RETRY_DELAYS`/3 attempts). Manual sync resets matching H7
  failure state before enqueueing a new job.
- `checkout_pull`: validate target, resolve current registration object; if
  missing/changed -> skipped; a current `user_repos` mapping counts only when
  present and `local_path` is non-empty: if missing/empty path and
  `reason == 'periodic'` -> `JobDeferred(CHECKOUT_ATTACH_DEFER_SECONDS)` (do
  not lose the interval when another worker holds the checkout mapping);
  `reason == 'sync'` -> skipped `not_attached` (never call `pull_repository`
  with an empty checkout path). Otherwise use an internal
  outcome helper around `_run_checkout_operation`/`pull_repository` returning
  `pulled`, `not_applied`, `deferred`, or `skipped_identity` without changing
  `_pull_registered_checkout`'s bool contract. Check identity after lock
  acquisition and after the pull before cache invalidation/result: `deferred`
  -> `JobDeferred(CHECKOUT_ATTACH_DEFER_SECONDS)`; identity loss -> skipped
  `registration_changed`/`registration_replaced`; `not_applied` (dirty
  checkout, wrong branch, origin mismatch or pull error; `pull_repository`
  only returns bool) -> completed skipped `{'status':'skipped','reason':
  'pull_not_applied'}` with no retry; `pulled` -> capture pre-pull
  `commit = repo_info.latest_commit or 'head'` when the mapping exists and,
  after the verified pull with captured registration/data still current,
  delete `ast:repo:{uid}:{commit}` best-effort, return `{'status':'completed',
  'pull':'pulled'}`.
  Deferral consumes no attempt and records no result until the
  `JOB_DEFER_TIMEOUT_SECONDS` deadline: the executor's explicit timeout path
  calls `store.fail(..., 'Job deferral timeout', retryable=True, ...)`, consumes
  attempts, and eventually ends `failed` with static `last_error='Job
  deferral timeout'`. Separately, unexpected helper/lock exceptions use the
  generic exception-class/static retry errors, and `checkout_pull` has no
  custom `{'status':'failed'}` handler result. Exact terminal outcomes:
  completed/pulled, skipped/pull_not_applied, skipped/registration_changed,
  skipped/registration_replaced, skipped/not_attached; no `unchanged` result.
  Unexpected helper/lock exceptions use generic retry policy.

## 4. Trigger integration and compatibility

- WebSocket `/ws/logs/{user_id}` error path: validate/add_log then use the
  bounded entry returned by `manager.add_log`; after non-actionable filtering,
  normalize payload (target hash if local registration exists; target `''`
  and scope `''` if no registration), then exact ordering:
  `enqueue_claimed` -> `await manager.send_message(... error_received)` ->
  `manager.schedule(_run_claimed_job(...))` (shutdown cancels/defers as above)
  so errors cannot overtake `error_received`. Enqueue/validation
  failure logs class-only warning and sends `analysis_failed` static message
  instead of running in-process; no `error_received` for an unpersisted job.
  Normal path keeps existing error_received -> analysis events including
  unregistered analysis (`registration=None` and target `''`), preserving
  stress/load tests. Do not log raw log text/tokens.
- Manual `POST /api/v1/analyze/{user_id}`: keep rate limit, registration route
  check, no_errors response, last-5 actionable error selection. Enqueue one
  claimed `analyze_log` job per error and schedule `_run_claimed_job` via
  background_tasks (preserves awaited ASGI timing/tests). Payload validation
  error -> cancel any already-claimed jobs for this request best-effort and
  HTTP 400 `Invalid job payload`/`Job payload exceeds limits`; job-store
  failure -> cancel any already-claimed jobs for this request best-effort and
  HTTP 503 `Job queue unavailable`. Response keeps status/message/error_count
  (optional additive `job_ids`).
- `POST /api/v1/review/{user_id}/branch`: keep JSON/body/branch/token
  validation and registration route checks; normalize/enqueue claimed
  `review_branch` job and background task before returning queued. Payload
  validation -> 400; job-store failure -> 503 `Job queue unavailable`.
- `POST /api/v1/review/{user_id}/pr`: keep existing Pydantic validation/
  response shape/registration checks; normalize/enqueue claimed `review_pr`
  job/background task. Payload validation -> 400; store failure -> 503 `Job
  queue unavailable`.
  Shared `_queue_pr_review` used by webhook accepts the normalized payload/job
  and stores no registration credentials, session tokens or registration email
  fields in job data; bounded PR input fields may contain arbitrary input
  text.
- GitHub webhook `push`: keep signature/event/payload/rate validation and
  review only latest commit behavior. Deterministic trigger policy: if matched
  local user and latest commit has valid non-empty string id <=128, string
  message (overlong string truncated <=10000 before enqueue; missing/
  non-string message skips enqueue), non-empty string `repo_url` and `ref`
  each <=2048, normalize optional `before`/author defaults (truncate to their
  bounds), enqueue claimed `review_commit` with idempotency key including
  registration target, and schedule background task; duplicate returns
  existing job without second run. Required fields `repo_url`, `ref` and
  `commit_sha` are neither replaced nor truncated: missing, wrong-type or
  overlong required values and any malformed commit entry log a class-only
  warning and skip enqueue. All malformed/missing/oversize trigger payloads
  return the normal `200 {"status":"received","event":"push","commits":...,
  "matched_user":...}` response; only job-store enqueue errors return 503 `Job
  queue unavailable` (webhook retryable). Never copy registration credentials/session tokens/
  registration email fields into payload/logs; logs use static text, counts,
  user IDs or exception class names only.
- GitHub webhook `pull_request` on `opened`/`synchronize`/`reopened`: keep
  matched local user lookup/existing action handling; build bounded PRInfo
  payload (if construction/validation fails log class-only and skip enqueue,
  return normal `200 {"status":"received"}` response with no job). Enqueue
  claimed `review_pr` with head-SHA idempotency key when
  `pull_request.head.sha` is non-empty string <=128, else no key; schedule
  background task; duplicate returns existing. Only store error -> 503 `Job
  queue unavailable`.
- Registration clone `POST /api/v1/register`: keep validation, insert-only
  conflict behavior, registration event, viewer creation and response shape.
  After registration saved/published, normalize/enqueue claimed
  `checkout_attach` reason register, broadcast true, unique request key, and
  schedule `_run_claimed_job` in background_tasks (preserves baseline awaited
  ASGI/TestClient timing). If job enqueue fails after registration saved, raise
  HTTP 503 `Clone job queue unavailable`; persisted registration remains
  available for manual/event sync. Handler performs checkout lock/attach
  attempt; deferred/retryable failures remain durable jobs (not H7 local retry
  scheduler for this job).
- Manual sync `POST /api/v1/repo/{user_id}/sync`: keep 404 unknown user and
  status `queued` response. Before enqueue: pop matching
  `_checkout_attach_failures[user_id]`; pop `_checkout_attach_requests[user_id]`
  (clear pending local H7 marker); leave any already-running
  `_checkout_attachment_tasks[user_id]` task untouched to finish/cancel itself
  and share the H7 lock with the durable job (do not cancel/poison a holder
  from the route); if mapping with local path exists enqueue claimed
  `checkout_pull` reason sync, else claimed `checkout_attach` reason sync
  broadcast false with unique request key. Schedule `_run_claimed_job` via
  background_tasks. Ordering: apply the synchronous cleanup before enqueue;
  enqueue validation -> 400; store failure -> 503 `Job queue unavailable` with
  cleanup remaining applied and no job created. Deferred/failed outcomes remain durable jobs;
  H7 lock still serializes with local scheduler and publication remains
  outside that lock as documented.
- Periodic pull loop: each interval tick enqueues pending `checkout_pull` jobs
  via `store.enqueue` for local registrations with checkout mappings present
  and `local_path` non-empty using the bucket key, then logs; enqueue errors
  log bounded class-only warnings and continue. Worker loop executes them, not the loop task.
  `GIT_PULL_INTERVAL=0` disables scheduling; no direct
  `_pull_registered_checkout` call remains in the loop; cache invalidation
  moves to the handler.
- H7 local coalesced attachment scheduler, startup snapshot attach,
  registration event/reconciliation scheduling, and review checkout fallback
  remain intact for those paths; H8 durable `checkout_attach`/`checkout_pull`
  jobs cover explicit registration clone, manual sync and periodic pulls.
  Queued jobs for a deleted service remain scope-unclaimable and expire via
  orphan cleanup.

## 5. Tests and allowlist

Add focused tests (extend `tests/test_durable_jobs.py` or add
`tests/test_durable_nonpublication.py`) and update affected existing tests:

- JobStore/PgJobStore scope filter for non-publication scoped jobs, empty
  scope claimable only for non-publication kinds, publication empty scope still
  blocked, wrong/empty registration keys blocked including `scope_keys={''}`
  against publication; update the exact
  fake-PG `claim_next`/`expire_orphans` SQL/params assertions in
  `tests/test_durable_jobs.py` for the generalized scope clause and orphan
  CASE; add SQLite/Pg parity.
- Report stores SQLite/PG explicit `report_id` validation/insert; idempotent
  `save_html_report` existing-row no-file-write, failed-insert cleanup,
  original-exception preservation when follow-up lookup fails, ownership/type
  conflict rejection, orphan-file caveat; deterministic `_job_report_id`;
  analysis/review retry after report exists returns resumed with no duplicate
  report/AI/GitHub/notification side effects; failed `analyze_error` outcome
  that still has a deterministic report row returns completed/resumed without
  retry/raise; `_save_report` existing-row and concurrent-insert branch returns
  the actual stored `file_path`, not a generated nonexistent path; cross-user/
  wrong-type report ID collision returns non-retryable `Report ID conflict`.
- Analysis: automatic WS error enqueues before `error_received`, normal/
  failure events, unregistered user analysis completes (stress/load tests);
  enqueue/validation failure sends static `analysis_failed`; manual endpoint
  persists one job per actionable error, preserves timing/response, store
  failure 503/cancels claimed jobs, and validation failure 400 cancels
  already-claimed jobs; register clone enqueue store failure after
  persisted registration returns 503 `Clone job queue unavailable` with no job
  and registration remains available for manual sync; shutdown cancellation
  leaves pending job attempts refunded; identity replacement skips without report including
  same-`created_at` delete/re-register; `error_ignored` non_repo_source
  skipped; transient AI/report-store failure returns retryable and job retries
  with bounded delays, then fails with static last_error; malformed log_entry
  fails non-retryably; oversized stored payloads return non-retryable `Invalid
  job payload`/`Job payload exceeds limits`; overlong stored payload fields
  fail strict `truncate=False` validation instead of being silently truncated;
  captured H8 `server` logger logs and H8 failure WS payloads
  (`analysis_failed`, invalid-log errors) contain no exception strings or
  input-derived raw text; retained
  normal `analysis_complete`/`review_complete`/dashboard `error`/log payloads
  and bounded `error_ignored.source_file` keep their documented content; test
  focuses assertions on the failure/error payloads and stored job fields, not
  all WS traffic; unregistered job stays recoverable (empty scope).
- Reviews: branch/PR/commit API and webhook enqueue/background execution,
  reports/results and dashboard/WS messages; webhook commit/PR head-SHA
  idempotent duplicate does not run twice; review keys include registration
  target; missing diff -> skipped; missing token/invalid payload terminal
  failures; comment post failure still saves report; `_review_changes` None
  handling for all three kinds; identity replacement during diff/AI review
  skips side effects (same-`created_at` re-register test preserved);
  metadata-only token rotation before recovery uses latest token; unexpected
  errors retry with bounded attempts/delays; handler cancellation semantics
  and class-only `last_error`; push payloads omitting `before`/author work;
  review branch/PR API and push/PR-webhook store failures return 503 `Job queue
  unavailable` while malformed/oversize push and PR-webhook trigger payloads
  return normal 200 (`matched_user` for push, `/received/` for PR) with no job
  (PR-webhook oversize case uses a non-truncatable field such as
  `pr_number > 2**63 - 1`; add an assertion that overlong PR strings are
  truncated and enqueued); push commit-message overlong truncation vs required-field skip
  and `before`/author defaults normalize; PR/commit/report idempotency keys
  include registration target and hash raw SHA input; update
  `tests/test_delivery_logging.py` expectations if direct analyze_error
  outcomes/log text changed.
- Checkout: register clone durable job preserves initial awaited timing and
  broadcasts `Repository cloned` only on attached; unique request key allows
  same-target delete/re-register clone; attach deferred uses `store.defer`
  (attempt refunded/no failure consumed); attach retryable failure uses H7
  delays/attempts and manual sync reset; pull manual/periodic results exact
  terminal outcomes, false pull skipped no retry, deferred no attempt,
  missing repo periodic defers (multiworker mapping affinity test), sync
  missing repo skips, deleted/changed/replaced registration skips, cache
  invalidation after captured identity check; periodic loop enqueues one job
  per user/bucket without direct pulls and handles store errors. Update
  `tests/test_distributed_state.py` tests that expect local
  `_checkout_attachment_tasks` after manual sync/register (notably
  `test_manual_sync_deferred_attach_retries_independent_of_workers`) to assert
  pending durable jobs; leave H7 direct scheduler/event/reconcile tests intact.
  Add a periodic missing-mapping/poisoned-lock deferral test with
  `JOB_DEFER_TIMEOUT_SECONDS` monkeypatched small and short retry delays
  asserting the job eventually terminal-fails with `'Job deferral timeout'`
  instead of pending forever; add same-target replacement-before-retry
  documentation test (in-flight replacement still discarded), webhook
  commit-message truncation vs required-field skip tests, and manual sync
  enqueue store failure -> 503 `Job queue unavailable` with cleanup applied and
  no job created.
- Worker: claims all `DURABLE_JOB_KINDS`, dispatches publication via H6 path
  and non-publication directly, recovers pending/expired-lease nonpub jobs
  including response-abort-before-background-task lease expiry, shutdown
  deferral for each kind, `JobDeferred` defer false/raise behavior, unknown
  kind direct-executor non-retryable failure, malformed/oversize stored payload
  static error messages, malformed result failure, sequential worker
  documented behavior, and logs/stored fields contain no registration/session
  tokens or registration email fields (scan `subject_id`, `idempotency_key`,
  `payload_json`, `progress_json`, `result_json`, `last_error`, and captured
  H8 `server` logger/email-service save logs across all triggers/handlers,
  allowing bounded user-supplied input text only inside declared payload
  fields).
- Fixture/doc cleanup: add concrete autouse cleanup in `tests/conftest.py`
  clearing the active SQLite `JobStore` rows before/after each test so
  module-scoped `offline_server` jobs do not leak into later tests (plus
  keeping manager/task cleanup); update stale in-memory/ephemeral wording in
  `docs/WORKFLOW.md` (manual analysis/outbox) and check/update
  `docs/VALIDATION_SYSTEM.md` and other docs.

Allowlist: `docs/development/H8_DURABLE_JOBS.md`, `src/main.py`,
`src/database/job_store.py`, `src/database/report_store.py`,
`src/database/pg_report_store.py`, `src/services/email_service.py`,
`tests/test_durable_jobs.py` (and/or new H8 test file),
`tests/conftest.py`, `tests/test_distributed_state.py`,
`tests/test_server_lifecycle.py`, `tests/test_review_commit.py`,
`tests/test_delivery_logging.py`, `tests/test_stress_load.py`,
`tests/test_dashboard_api.py`, `tests/test_workload.py` only if needed for
job-store timing, plus docs updates in `README.md`, `docs/ARCHITECTURE.md`,
`docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/WORKFLOW.md`,
`docs/VALIDATION_SYSTEM.md`, `docs/development/PRODUCTION_HARDENING.md`,
`docs/development/ROADMAP.md`, `docs/development/STATUS.md`. No changes to H6
publication result/lock contracts, H7 distributed-state guarantees, or files
outside this list.

Acceptance: focused H8 tests, full `scripts/verify.py --suite all`, healing
`scripts/verify.py --suite healing`, integration
`scripts/verify_integration.py all ...` (all 10 lanes), and a fresh
zero-context implementation review READY against this spec before local commit.
