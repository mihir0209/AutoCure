# H6 durable publication outbox and recovery

Status: revised for independent spec review. Baseline H5 commit
`5d9f9425b0a72f8d4f85137ccfdb667998b02388` (tree
`2ae6d930b8a49728d0fcdc4d2ed3bf124907feb3`).

Scope: add a SQLite/PostgreSQL durable job store and use it as a publication
outbox for explicit apply-fix publications (stored analysis report or validated
batch fixes). Live requests keep synchronous background execution and H5
publication lock/claim/response semantics, while persisting job intent before
running; a lifespan worker recovers pending/expired/orphaned jobs after crashes
or restarts. Repository publication checkpoints expected-commit identity before
pushing and replays idempotently after crashes, even if the base branch moved.

Non-goals/no H7: no durable queue for analyses, branch/PR/commit reviews,
clone/sync, periodic pulls or non-publication notifications (remain existing
in-process background tasks/schedulers); no cross-worker registration sync
(job claims are restricted to workers whose loaded `user_registrations` contain
the job's `scope_key`/user_id); no Redis cluster; no guaranteed notification
delivery (broadcast/email are at-most-once/best-effort via persisted
side-effect marker; a crash can lose the notification); no hosted CI push, live
provider credentials or deployment changes.

## 1. Durable job store

`src/database/job_store.py` provides SQLite (`data/jobs.db`) and PostgreSQL
(`jobs` table) stores behind `JobStore`, `PgJobStore` and `get_job_store()`
(`reset_job_store_for_tests()` for tests), selected by `DatabaseConfig.type`
like the token/report stores. `src/database/schema.sql` includes the mirror
`jobs` table. SQLite DDL is transactional/idempotent; PostgreSQL schema creation
serializes concurrent worker startup on a dedicated autocommit connection
holding `SELECT pg_advisory_lock(hashtext('autocure_job_schema'))` around
`CREATE TABLE IF NOT EXISTS jobs` and indexes, with finally unlock/close (same
literal copied connection-dict pattern as PgAuthManager; `test_pg_connections`
adds `PgJobStore`). Both stores use parameterized SQL and bounded values; PG
single-statement methods may use autocommit `_conn()` (`%s`), SQLite uses
`?`/transactions. Multi-statement atomic methods (`enqueue_claimed`) MUST run
in one transaction on both backends: SQLite `BEGIN IMMEDIATE` insert+update
with rollback on any error; PostgreSQL uses a dedicated connection with
`autocommit=False` (or explicit `BEGIN`/`COMMIT`) for INSERT+UPDATE, rollback
on any error/idempotency conflict before returning/fetching the existing
record/raising, so a failure between statements cannot leave an orphan pending
job; tests inject a failure between INSERT and UPDATE and assert no job row
remains.

Table `jobs` columns (SQLite/PG equivalents; PG `DOUBLE PRECISION`/`BIGINT`
where SQLite uses `REAL`/`INTEGER`):

- `job_id TEXT PRIMARY KEY` (uuid4 hex)
- `kind TEXT NOT NULL`
- `subject_id TEXT NOT NULL DEFAULT ''` (stored `report_id` or empty for batch)
- `scope_key TEXT NOT NULL DEFAULT ''` (publication user_id)
- `idempotency_key TEXT UNIQUE` (nullable; multiple NULL rows allowed)
- `payload_json TEXT NOT NULL` (canonical JSON object; secret-free)
- `progress_json TEXT NOT NULL DEFAULT ''` (bounded canonical JSON checkpoint)
- `status TEXT NOT NULL` in `pending|running|succeeded|failed|cancelled`
- `attempts INTEGER NOT NULL DEFAULT 0`
- `max_attempts INTEGER NOT NULL DEFAULT 3`
- `available_at REAL NOT NULL`
- `lease_owner TEXT NOT NULL DEFAULT ''` (unique per-claim owner token)
- `lease_expires_at REAL`
- `last_error TEXT NOT NULL DEFAULT ''` (bounded UTF-8 truncation <=1024)
- `result_json TEXT NOT NULL DEFAULT ''` (bounded canonical JSON <=16384 bytes)
- `created_at REAL NOT NULL`, `updated_at REAL NOT NULL`,
  `finished_at REAL`
- indexes `idx_jobs_claim(status, available_at)` and
  `idx_jobs_subject(kind, subject_id, status)`.

`JobRecord` exposes those fields plus parsed `payload`/`progress`/`result`
helpers (invalid stored JSON yields empty dict in read helpers). Bounds:
`last_error` sanitized/truncated <=1024 UTF-8 bytes via `truncate_text`;
canonical JSON result/progress bounded <=16384 bytes, oversized result/progress
stored as canonical `{"truncated":true}` (never raw unbounded text). Store
methods (identical parity):

- `enqueue(kind, payload, *, subject_id='', scope_key='', idempotency_key=None,
  available_at=None, max_attempts=3) -> JobRecord`: validate non-empty kind,
  payload is a JSON-serializable dict whose canonical compact `ensure_ascii=True`
  UTF-8 JSON encoding is <= `config.max_request_bytes` else
  `ValueError("Job payload exceeds limits")`; `max_attempts` int 1..10 else
  ValueError; `idempotency_key` non-empty str or None; creates pending job with
  attempts=0/current time. SQLite/PG idempotency conflict returns the existing
  job record unchanged (no duplicate).
- `enqueue_claimed(kind, payload, *, subject_id='', scope_key='',
  idempotency_key=None, max_attempts=3, owner, lease_seconds) -> JobRecord`:
  atomically inserts pending and claims for `owner` (running, attempts=1,
  lease_expires_at=now+lease, lease_owner=owner) in one transaction;
  idempotency conflict returns existing record unchanged (caller inspects
  status). Used by the HTTP route so no other worker can claim between
  enqueue and claim.
- `get(job_id) -> Optional[JobRecord]`.
- `active_publication(report_id, *, now=None, max_age_seconds=86400) ->
  Optional[JobRecord]`: empty report_id None; otherwise first
  `kind='publish_review'`, `subject_id=report_id`, status in
  `('pending','running')`, `updated_at > now - max_age_seconds` ordered
  created_at. Stale/orphaned jobs older than max age are not returned (they are
  terminalized by `expire_orphans`).
- `expire_orphans(*, now=None, max_age_seconds=86400) -> int`: terminalize all
  pending/running jobs with `updated_at <= now - max_age_seconds` as failed,
  `last_error='Publication job expired'`, cleared lease, finished_at=now,
  regardless of kind/scope/attempts; returns count. Also terminalize running
  jobs whose `lease_expires_at <= now` and attempts >= max_attempts as failed
  `'Lease expired; retries exhausted'` regardless of claim filters/scope.
  Called at every worker-loop iteration before claim.
- `claim_next(owner, lease_seconds, *, kinds=None, scope_keys=None) ->
  Optional[JobRecord]`: first run expired-retries cleanup above (so out-of-
  scope exhausted rows terminalize); then atomic select+claim one claimable job
  (`pending` with available_at<=now, or `running` with non-null
  lease_expires_at<=now) and attempts < max_attempts ordered by
  available_at, created_at. `kinds` filters kind IN; `scope_keys` excludes
  `publish_review` jobs whose scope_key is not in the set (non-publication kinds
  still eligible). Claim sets status running, lease_owner=owner,
  lease_expires_at=now+lease, attempts+1, updated_at=now; PostgreSQL uses
  `UPDATE ... WHERE job_id = (SELECT ... FOR UPDATE SKIP LOCKED) RETURNING ...`,
  SQLite uses `BEGIN IMMEDIATE` select/update. None if none.
- `claim_job(job_id, owner, lease_seconds) -> Optional[JobRecord]`: atomic
  transition for an existing pending job with available_at<=now and
  attempts<max_attempts (same fields/increment); no stealing running leases.
- `renew_lease(job_id, owner, lease_seconds) -> bool`: update
  lease_expires_at/updated_at only where running and lease_owner=owner; else
  False.
- `owns_lease(job_id, owner) -> bool`: read-only check running and
  lease_owner=owner (lease fence before side effects); store errors propagate.
- `set_progress(job_id, owner, progress: dict) -> bool`: only running/owner;
  encode bounded progress (`{"truncated":true}` if oversized) and update
  progress_json/updated_at; False otherwise. Expected commit checkpoint stores
  tree, parent, and SHA-256 digest of the Git-derived commit message (never the
  unbounded message itself), so valid up-to-`max_request_bytes` messages are
  representable.
- `complete(job_id, owner, *, result=None) -> bool`: only running/owner; status
  succeeded, bounded result_json (default `{}`), last_error cleared, lease
  cleared, finished_at/updated_at=now.
- `fail(job_id, owner, error, *, retryable=True, retry_delays=(5,30,120),
  result=None) -> str`: caller must be running owner else return `''`. Persist
  bounded `last_error` (never tokens; type/message sanitized/truncated) and
  bounded `result_json` (if result provided; default `{}` when terminal failed,
  preserved/empty on retry; same 16384-byte rule as complete). If retryable and
  attempts < max_attempts: status pending, available_at=now+retry_delays[
  min(attempts-1,len-1)], lease cleared, updated_at=now, return `'pending'`.
  Otherwise status failed, finished_at/updated_at=now, lease cleared, return
  `'failed'`.
- `defer(job_id, owner, delay) -> bool`: only running/owner; status pending,
  available_at=now+max(0,delay), lease cleared, updated_at=now, refund claim
  attempt (`attempts=max(0,attempts-1)`). Used for lock contention/Redis
  fallback wait and graceful task/loop cancellation.
- `cancel(job_id, owner=None) -> bool`: terminal cancelled only where status
  in pending/running and (owner is None or lease_owner=owner); clears lease,
  sets finished_at/updated_at=now, last_error cleared; False terminal/no match.
- `list_jobs(*, status=None, kind=None, limit=100) -> list[JobRecord]`
  (bounded 1..500).

All store errors propagate; tests cover SQLite and fake/real PG parity (PG
stateful fake cursor for lease SQL plus real PG integration in
`integration/stores.py` for schema/roundtrip/idempotency/claim/lease).

## 2. Publication outbox integration (`src/main.py`)

Constants (module-level, monkeypatchable tests):
`PUBLISH_JOB_KIND='publish_review'`, `JOB_LEASE_SECONDS=120`,
`JOB_HEARTBEAT_SECONDS=30`, `JOB_POLL_SECONDS=1.0`, `JOB_MAX_ATTEMPTS=3`,
`JOB_RETRY_DELAYS=(5, 30, 120)`, `JOB_LOCK_RETRY_SECONDS=5`,
`JOB_ORPHAN_SECONDS=86400`.

Claim ownership: every publication claim uses a fresh unique owner token
`f"{WORKER_ORIGIN}:{uuid4().hex}"` (`claim_owner`). Apply route generates it
before acquiring the H5 publication lock; distributed lock owner, renewal
owner, response cleanup lock owner, job lease owner (`lease_owner`), heartbeat,
complete/fail/defer/cancel/progress owner, and local claim ownership all use
that token (H5 lock-owner test updated to expect the `WORKER_ORIGIN:` prefix/
token; event origin remains `WORKER_ORIGIN`). Delete route uses
`f"{WORKER_ORIGIN}:delete:{uuid4().hex}"` lock owner; apply/recovery/delete
never share owner strings. Local claims remain in `_publishing_reports` plus
`_publishing_claim_owners: dict[str, str]`; cleanup discards the set entry and
pops the map entry when the map owner matches (or no map owner for direct H5
tests), preventing a lost-lease task from removing a recovered claim while not
leaving stale map entries. A local claim is held only when `report_id` is in
`_publishing_reports`; stale map entries without set membership are ignored/
removed. Lifespan shutdown and test fixtures MUST clear
`_publishing_claim_owners` alongside `_publishing_reports` so re-entering
lifespan in the same process cannot leave stale owner mappings blocking later
compatible cleanup.

Helpers: `_active_publication_job(report_id)` calls
`active_publication(report_id, max_age_seconds=JOB_ORPHAN_SECONDS)` and returns
job or raises bounded internal `JobStoreUnavailable`; apply/delete map that to
HTTP 503 `Publication queue unavailable`. `_report_publishing(report_id)` uses
a non-raising variant catching job-store/Redis errors (bounded log), returning
True if local claim, non-stale active publication job (same
`max_age_seconds=JOB_ORPHAN_SECONDS`), or Redis lock exists; Redis errors still
fall back local as H5.

Apply route (`apply_fix_proposal`):
- Existing validations remain. Extended fix validation: optional `explanation`
  when present must be str; optional `line_number` when present and not None
  must be int >=1 (booleans invalid). Error message stays HTTP 400 `Each fix
  requires a file, original code and suggested code`. Build secret-free payload
  after branch/commit validation, before acquiring lock:
  - stored report_id: `{"kind":"publish_review","user_id":user_id,
    "report_id":report_id,"branch_name":branch_name,
    "commit_message":commit_message,"base_branch":registration.base_branch or
    "main","registration_target":_publication_target(registration)}`. Stored
    proposals are re-read from report at execution and passed to
    `publish_fixes` unchanged (preserving stored fields such as `line_number`/
    explanation, existing dashboard API assertions).
  - batch: same with `"report_id": null` plus `"fixes":[...]` where each fix
    copies normalized string `target_file`/`original_code`/`suggested_code`,
    optional string `explanation`, optional int `line_number` (>=1); extras
    dropped. Normalized fixes used for batch payload revalidation and push.
  - canonical payload JSON size > config.max_request_bytes raises HTTP 400
    `Publication payload exceeds limits` before acquire. Never include tokens,
    cookies or raw secrets.
- Stored report validation order (initial and post-acquire synchronous
  recheck): report exists/wrong user/type -> 404; `fix_status == 'pushed'` ->
  409 `This report already has a review branch`; active publication job -> 409
  `This report is already being published`; local `_publishing_reports` -> same
  409; blocker -> 409 blocker; stored proposals validated. Job-store errors in
  active check -> HTTP 503 `Publication queue unavailable` (after H5 lock
  cleanup if acquired).
- Existing H5 lock acquisition (`owner=claim_owner`) and revalidation stay. In
  existing post-acquire protected try, after revalidation:
  `job_store.enqueue_claimed(PUBLISH_JOB_KIND, payload, subject_id=report_id
  or '', scope_key=user_id, max_attempts=JOB_MAX_ATTEMPTS, owner=claim_owner,
  lease_seconds=JOB_LEASE_SECONDS)`. Add local claim owner and start renewal
  using `claim_owner`. Any error after lock acquire/enqueue cancels owned job
  best-effort, releases H5 Redis lock owner-checked (`claim_owner`), cancels
  renewal, discards local claim only if owner matches, re-raises (job-store
  errors mapped 503 `Publication queue unavailable`; H5 HTTP errors preserved).
  Response/factory errors covered by same protected block.
- Return `_PublicationResponse(..., lock_redis=lock_redis,
  renewal_task=renewal_task, lock_owner=claim_owner, job_id=job.job_id,
  job_owner=claim_owner, job_attempted=attempted_ref)`; direct constructions
  without fields keep H5 defaults (`lock_owner=WORKER_ORIGIN`, no job cleanup).
- Background `_run_claimed_publication_job(job_id, claim_owner, lock_redis,
  report_id, job_attempted)` (only when job created) sets attempted=True and
  runs shared executor with route-held H5 lock/renewal; wrapper finally releases
  H5 Redis lock owner-checked `claim_owner` if report_id (idempotent with
  response finally). `_PublicationResponse.__call__` finally keeps H5 cancel-
  renewal/release-lock/owner-checked local claim cleanup using stored
  `lock_owner` and additionally if `job_id/job_owner` and `not job_attempted`
  (failed send skipped Starlette backgrounds) calls `job_store.cancel(job_id,
  job_owner)` best-effort.

Shared publication executor / error contracts:
- Define a job execution context (`JobContext` or equivalent) created by
  `_execute_claimed_job` with `job_id`, `owner`, `job_store`, parsed current
  `progress` dict, `lease_lost` flag, `ensure_lease()` lease-fence callback, and
  `persist_progress(progress: dict) -> bool` callback calling owner-checked
  `job_store.set_progress(job_id, owner, progress)`:
  - `False` return (lease lost) sets `lease_lost`;
  - store exceptions propagate and are classified retryable by the executor.
  `_execute_publication_payload(payload, *, context)` receives this context
  (not just a bare callback).
  - `publish_fixes(on_expected=...)` uses a separate `on_expected(state)`
    callback that merges the new expected state into `context.progress`
    candidate `states` (preserving existing `notify_started` and <=8 newest
    states), calls `context.persist_progress(merged)`; `False`/lease lost
    aborts via `PublicationCheckpointError` and executor reports
    `lease_lost`, while store exception propagates retryable.
  - Notification marker persistence uses `context.persist_progress(
    {**progress, "notify_started": true})` directly (no `on_expected` state
    merge involved).
- `_execute_publication_payload(payload, *, context) -> dict`: validate
  payload schema; resolve local `registration = user_registrations.get(user_id)`
  and `user_repos` checkout (missing -> retryable `JobError('Registration/
  checkout not ready')`); verify `_publication_target(registration) ==
  registration_target` and base branch equals payload base (mismatch -> terminal
  `JobError('Registration changed before publication')`); resolve token, reject
  empty/placeholder terminal. Resolve fixes: stored report re-fetch (404/
  missing/wrong/type, blocker, invalid/empty proposals, branch == base ->
  terminal errors; preserve stored proposals dicts) or batch normalized;
  `fix_status == 'pushed'` -> return `{"status":"already_pushed"}` without
  Git/notifications and without changing `notify_started`. Call
  `publish_fixes(... replay_state=progress, on_expected=context merge callback
  above)`; preserve existing push failure/exception handling (`commit_sha=None`;
  log class/type only/no tokens) except `PublicationCheckpointError` classified
  retryable unless `context.lease_lost` -> `lease_lost` without report failure.
- Side-effect ordering and marker gating (same for success and failure):
  - Success path: call `ensure_lease()`; if lease lost return
    `{"status":"lease_lost"}` with no side effects. If stored report, update
    report branch info pushed. Then if `context.progress.get("notify_started")`
    is not true: persist merged `notify_started: true` progress via
    `context.persist_progress`; False -> lease_lost (no broadcast/email);
    store exception -> retryable failure; only if newly persisted and lease
    still held broadcast fix pushed and send optional email (caught error
    handling). If marker already true (recovery), skip broadcast/email.
  - Failure path (business push failure): call `ensure_lease()`; lease lost ->
    `{"status":"lease_lost"}` no side effects. Update stored report failed.
    Then apply the identical notification marker rule: persist
    `notify_started: true` under lease; if already true skip; only newly
    persisted + lease held broadcasts the failed event (failure path broadcasts
    only; no failure email, matching baseline H5); persist failure False ->
    lease_lost, store exception -> retryable. This prevents duplicate success or
    failure notifications after crashes/replays and accepts lost notification
    if crash occurs before/around marker.
  - Return bounded `{"status":"pushed"|"failed"|"already_pushed"|
    "lease_lost","branch_url":...,"compare_url":...}`; no tokens/secrets in
    result/errors/logs.
- Job executor wrapper (`_execute_claimed_job(job, *, mode live|recovery,
  route_lock_resources=None)`):
  - Runs handler in a child asyncio task and a heartbeat task renewing lease
    every JOB_HEARTBEAT_SECONDS. Heartbeat `renew_lease` False or exception ->
    bounded warning, set explicit `lease_lost` flag/event, cancel handler child
    task, stop heartbeat (never silently die and leave handler running).
    Heartbeat and handler child tasks are always cancelled/awaited in finally.
    `ensure_lease` callback calls `renew_lease(job_id, owner,
    JOB_LEASE_SECONDS)`; False/exception sets `lease_lost` and returns False.
  - Cancellation classification order: (a) if `lease_lost` is set (heartbeat
    or lease fence lost/canceled handler), bounded log and return
    `{"status":"lease_lost"}`/do NOT fail, defer, complete, or affect report/
    lock/claim; both live background and recovery loop continue normally (no
    CancelledError propagation); (b) else if the wrapper/current task is itself
    cancelling (`asyncio.current_task().cancelling() > 0`, request abort or
    lifespan shutdown), best-effort `defer(job_id, owner, 0)` then re-raise;
    (c) else handler child task itself raised CancelledError, mark terminal
    failed `fail(..., 'Publication cancelled', retryable=False)`; live
    background wrapper re-raises CancelledError preserving existing request
    propagation, recovery worker loop logs and continues (never exits loop).
  - Exception/catch-all handling: a dedicated outer `except Exception` in
    `_execute_claimed_job` catches unexpected failures anywhere in validation/
    store/service/executor/complete/fail (for example report-store
    OperationalError, get_github_service OSError, or store outage during
    fail), logs bounded class-only error, and if lease is not lost performs
    best-effort retryable `job_store.fail(job_id, owner, type_name,
    retryable=True, retry_delays=JOB_RETRY_DELAYS)` inside its own
    try/except; never propagates store errors out of the executor and never
    records business result/report side effects. Classified errors:
    retryable `JobError`/`PublicationCheckpointError` ->
    `fail(..., retryable=True, retry_delays=JOB_RETRY_DELAYS)`; terminal
    `JobError`/malformed payload -> `fail(..., retryable=False)`; business push
    failure result -> fail terminal with bounded result (`status`, URLs) and
    `last_error='Publication failed'` (no retry); success -> `complete(result)`;
    `lease_lost` -> log bounded, neither complete nor fail. Complete/fail false
    (lease lost) logs bounded warning; never touches another owner's lock/claim.
- Recovery worker loop (`_job_worker_loop`) started as owned lifespan task after
  registrations/checkouts loaded/attached, included in shutdown
  cancellation/gather list:
  - Each loop: wrap the whole iteration (`expire_orphans`, claim, executor) in
    try/except Exception with bounded class-only log + sleep poll so no
    unexpected error can kill the task. Call `job_store.expire_orphans(
    max_age_seconds=JOB_ORPHAN_SECONDS)` (failures logged bounded);
    `claim_next(f"{WORKER_ORIGIN}:{uuid4().hex}", JOB_LEASE_SECONDS,
    kinds=(PUBLISH_JOB_KIND,), scope_keys=set(user_registrations))`; None ->
    sleep JOB_POLL_SECONDS; store errors -> bounded warning + sleep. The only
    intended task exit is actual loop-task cancellation (check
    `asyncio.current_task().cancelling() > 0` when CancelledError reaches the
    loop); handler-originated CancelledError is terminal/isolated by executor
    and loop continues.
  - Stored report_id: sync local-claim check before any execution: local claim
    is held when `report_id in _publishing_reports`. Any set membership is a
    conflict (defer job `JOB_LOCK_RETRY_SECONDS`, refund attempt, continue)
    unless `_publishing_claim_owners.get(report_id)` exists and equals the
    current claim owner; a missing map owner on a set membership is still a
    conflict (protects direct H5/tests and set-only claims). Only ignore/remove
    stale map entries whose report_id is absent from `_publishing_reports`.
    Applies both Redis and Redis-less single-worker fallback. Then acquire
    distributed lock:
    Redis None (single-worker) or Redis exception with config.workers == 1 ->
    bounded warning and proceed local-claim-only (no renewal/release), matching
    H5 single-worker fallback; Redis present lock held (False) -> defer
    JOB_LOCK_RETRY_SECONDS; Redis present exception with config.workers > 1 ->
    defer JOB_LOCK_RETRY_SECONDS. Lock-acquired path: add local claim map owner
    claim_owner, start renewal using claim_owner; execute payload; finally
    cancel renewal, release lock owner-checked claim_owner, discard local claim
    and owner map if owner matches. Redis-less/single-worker Redis-error fallback
    also adds `_publishing_reports` and `_publishing_claim_owners[report_id] =
    claim_owner` and removes both owner-matched in finally, but starts no
    renewal and releases no Redis lock.
  - Batch: local claim check for report_id absent (no report lock); execute
    directly under job lease.
  - Store failures in loop log bounded warning and sleep poll without crashing;
    handler-originated CancelledError fails terminal and loop continues; actual
    loop cancellation defers 0 and re-raises after heartbeat cleanup.
- Existing `_analyze_if_current`/clone/sync/review and `_periodic_pull_loop`
  remain unchanged.

Delete route: existing H5 checks plus active publication job checks before and
after lock acquisition; active -> 409 existing delete publication message;
job-store error -> 503 `Publication queue unavailable` with acquired lock
released. Meta/list use non-raising `_report_publishing`.

Orphan/operator behavior: jobs older than JOB_ORPHAN_SECONDS ignored by active
checks and terminalized by expire_orphans regardless of scope; expired running
jobs at/past max attempts terminalize before scope filtering. Operators inspect
`jobs.db`/`jobs` table and may call `JobStore.cancel(job_id)` to unblock stale
jobs; docs runbook.

## 3. Idempotent Git publication replay (`src/services/github_service.py`)

`publish_fixes` keeps existing positional call compatibility; add keyword
parameters `replay_state: Optional[dict] = None` and `on_expected=None`.
`on_expected(state: dict)` may be sync or async; exact contract: return `None`
or `True` = success; return `False` or raise = abort before push by raising
dedicated `PublicationCheckpointError` (exported; cause preserved); callback
errors are never swallowed by the existing Git `except (OSError,
subprocess.SubprocessError, SyntaxError, ValueError)` block (explicit
`except PublicationCheckpointError: raise` or callback invoked outside).
`state` fields: `tree` (Git `^{tree}`), `parent` (first parent `^`), and
`message_sha256` (SHA-256 hex digest of exact Git `log -1 --format=%B` bytes of
the locally computed expected commit); never raw unbounded message. Progress
checkpoint format is `{"states": [state, ...], "notify_started": bool}`
(handler merges new state into existing candidate list, deduplicates, preserves
newest <=8 candidates, preserves notify_started; accepts legacy single state
dict too); `replay_state` may be that progress dict or one state. Keeping prior
candidate states lets an old in-flight push that lands after a retry/base
change still be recognized. Tests cover callback return False and raise
aborting with no push and propagating PublicationCheckpointError, and progress
preserving candidate list + notification marker.

Replay/reconciliation flow:
- Validate branch ref format/origin/checkout identity as existing. Parse remote
  branch with exact refname equality: `git ls-remote --heads -- <repo_url>
  refs/heads/{branch}`; accept only a single line whose ref field equals
  `refs/heads/{branch}` exactly (ignore/reject suffix matches; malformed/
  multiple lines -> None).
- Fetching for replay/reconciliation MUST NOT use shared checkout `FETCH_HEAD`
  (single checkout-wide file can be overwritten by concurrent periodic pull/sync
  or another publication). Both fetch forms MUST pass
  `--no-write-fetch-head`: fetch the exact `ls-remote` commit SHA using
  `git fetch --no-tags --no-write-fetch-head -- <repo_url> <sha>` (or, if a
  server/transport rejects fetching an arbitrary SHA, fetch the branch refspec
  with `--no-write-fetch-head` into a unique private temporary ref outside
  `refs/heads/` and `refs/remotes/`, inspect that commit object, and delete the
  temporary ref in finally); verify the object exists and inspect/resolve that
  fetched commit SHA directly (never re-read `FETCH_HEAD` and return the fetched
  commit SHA rather than a possibly stale `ls-remote` SHA). No shared
  FETCH_HEAD writes occur in either form; tests exercise both exact-SHA and
  temporary-ref fallback with concurrent FETCH_HEAD/pull interference.
- If remote branch exists at initial check: only when `replay_state` contains
  one or more valid candidate states (each tree/parent/message_sha256 non-empty
  strings; digest hex) safely fetch the exact remote commit as above, compute
  remote commit tree/parent/message digest via Git-derived fields, compare
  against any candidate state; only if a candidate matches AND
  `_origin_matches(cwd, repo.repo_url)`/push origin AND
  `self.repos.get(user_id) is repo`, return fetched remote sha without
  pushing/creating local branch/remote refs. Mismatch/fetch/parse failure/
  missing or malformed replay_state -> None (never overwrite). Replay check
  occurs before fetching/recomputing against current base so advanced base is
  tolerated.
- If remote branch absent: existing fetch base/compute expected commit logic
  runs; derive new expected state via Git from expected local commit, call
  `on_expected(new_state)` (handler persists merged candidate states) before
  push; failure aborts with no push. Then existing force-with-lease push /
  porcelain `*` created check runs unchanged.
- Post-push race reconciliation: after any push that does not return a created
  ref (non-`*` porcelain result, existing-ref result, or handled Git
  exception; excluding callback/publication-checkpoint errors), re-query the
  exact remote ref and safely fetch that exact commit as above (no shared
  FETCH_HEAD), compare its tree/parent/message digest to the new expected state
  OR any prior candidate state supplied in `replay_state`. If it matches and
  origin/checkout identity checks pass, return that fetched remote sha as
  success instead of None. This handles a cancelled/deferred attempt whose
  uncancellable `git push` thread lands while recovery also pushes
  (force-with-lease blocks overwriting but the losing identical attempt must
  still reconcile to success, never a false terminal failure), and prevents a
  later fresh job with no checkpoint from seeing an unreconciled existing
  branch. If no candidate matches return None. Existing Git errors preserved;
  no credentials logged.
- Tests local bare/non-bare remotes cover first publish unchanged; replay same
  sha/no new refs/commits; replay after base branch advances; long commit
  message >16KiB digest replay; candidate-list retention/old-base candidate
  matching; different fixes/message existing branch -> None; suffix-match
  refname ignored; missing/malformed replay_state -> None; origin/repo identity
  enforcement; callback False/raise aborts/prepush; crash-recovery job replay
  marks report pushed once; concurrent FETCH_HEAD/pull interference does not
  break replay (no shared FETCH_HEAD writes); and a cancelled slow in-flight
  push racing a recovery push where old push creates branch first and recovery
  reconciles to success/pushed rather than failed.

## 4. Docs/tests/allowlist

Docs README/ARCHITECTURE/OPERATIONS/PRODUCTION_HARDENING/WORKFLOW/
DEVELOPMENT/VALIDATION_SYSTEM/ROADMAP: H5 commit `5d9f942` baseline; H6
status/features; remove stale "no durable job queue/outbox" claims for
publication jobs while explicitly documenting still-ephemeral jobs
(analysis/reviews/clone/sync/periodic pulls), jobs DB inspection/retry/cancel
operator runbook, publication checkpoint/replay and at-most-once/best-effort
notification caveat (broadcast/email marker; crash can lose notification),
lease/heartbeat/recovery timing, scope-key local registration claim limitation,
orphan expiry, four-server operations drill recovery semantics, and existing
multi-worker/container rules. `.dockerignore` adds
`!src/database/job_store.py`; container test asserts job_store allowlist.
`tests/conftest.py` offline_server patches `job_store._store` to temporary
`JobStore` and resets it.

New `tests/test_durable_jobs.py` (plus allowlisted existing test updates):
- Job store SQLite roundtrip/enqueue/get/idempotency conflict/active
  publication/max-age exclusion/expire_orphans/claim_job/claim_next filters
  kinds/scope/available/expired lease/attempts exhaustion cleanup even out of
  scope/renew/owns_lease/complete/fail retryable backoff/terminal with result
  preserved/set_progress bounds+long-message digest contract/defer refunds
  attempt/cancel owner/terminal no-op/list bounds/payload size/max_attempts
  validation/result bounds/error truncation; fake/real PG parity, advisory SQL,
  concurrent claim one winner, PG/SQLite enqueue_claimed failure between
  INSERT/UPDATE rolls back with no orphan row; test_pg_connections literal
  params; integration stores schema/roundtrip.
- Publication outbox tests: stored report apply persists job before background
  executed; success/failure job/report states including failed job result;
  batch payload normalized keys `target_file`/`original_code`/
  `suggested_code`/`explanation`/`line_number` and invalid explanation/
  line_number 400/oversized payload 400;
  stored proposals passed unchanged to publish_fixes; active job blocks
  duplicate apply/delete and sets publishing true without Redis/local claim;
  validation ordering 404→pushed 409→active 409→local 409→blocker; failed
  response send cancels owned job and releases H5 lock/claim/renewal;
  claim/factory failure cleanup; unique per-claim owner stale same-process task
  cannot complete/fail/release recovered lease/lock/local claim OR overwrite
  recovered pushed report with failed status/side effects (lease fence before
  report/broadcast/email); heartbeat renews and lost-lease/exception sets
  lease_lost/cancels handler child task (neither fail nor defer, loop
  continues, even when owner still matches); task cancellation defers pending
  while handler-originated CancelledError fails terminal (live re-raises
  preserving existing test, worker loop continues); unexpected report-store/
  service/store-fail exceptions in executor are caught/logged/retried and
  never kill executor/recovery loop; monkeypatched JOB_RETRY_DELAYS and
  validate JOB_RETRY_DELAYS and JOB_ORPHAN_SECONDS honored; explicit updates to
  H5 `publish_fixes` mock signatures in `tests/test_distributed_operations.py`
  and `tests/test_server_lifecycle.py` to accept/assert new kwargs plus existing
  dashboard_api mock/proposal assertions; H5 tests updated for unique lock
  owner/cancellation contract; owner-matched cleanup pops
  `_publishing_claim_owners` and stale map-only entries never block recovery;
  shutdown/fixture clear of both local maps; batch recovery after persisted
  `notify_started` skips duplicate broadcast/email while crash before marker
  remains best-effort; failure-path marker gating prevents duplicate failed
  notifications; set-only local claim conflict defers recovery; JobContext
  progress persistence/on_expected merge contracts tested. `src/database/
  job_store.py` is staged (`git add`/
  intent-to-add) before running `test_container_config.py`/full verification so
  the git-derived dockerignore allowlist sees the new source file.
- Recovery worker tests: pending job recovered on lifespan; expired running
  lease reclaimed/completed; lock contended defers/refunds then runs; single-
  worker Redis exception proceeds local fallback while local claim owned by
  another task defers; multi-worker Redis error defers; scope-key worker B
  without registration does not claim A job; orphan stale/out-of-scope
  exhausted terminalized; store error logs/sleeps loop; malformed payload
  terminal bounded; batch recovery; handler-originated CancelledError loop
  continues; loop task cancellation defers pending; failed send no background
  recovery; checkpoint callback failure retries without report failed.
- Git replay tests per section 3 including >16KiB message.
- Operations crash drill exact four-server sequence (no integration/drill.py
  change): #1 seed server existing; #2 crash-after-push leaves durable running
  job with progress; #3 read-only reject-guard observer verifies no early
  publish call (retry_calls=0), report pending, publishing=true active job;
  record reconcile, simulate lease expiry by updating jobs.db
  lease_expires_at=0 (reconciled_rows=1; during this step report remains
  pending and no report reconcile happens); #4 writable normal server runs
  recovery worker replaying stored checkpoint without pushes/ref changes and
  updating report pushed/job succeeded; wait for job terminal (succeeded) and
  publishing=false before duplicate apply returns 409 pushed
  (duplicate_status=409); final branch/ref/rows verified. Crash instrumentation
  accepts new publish_fixes kwargs. Allowed updates integration/operations.py,
  integration/serve.py, tests/test_operations_drill.py.
- Existing full H5 publication/metadata/lifecycle/integration tests updated
  only where unique lock owner/cancellation/durable publishing contract
  intentionally changes; full/healing/integration verification passes.

Allowed files (bounded H6): `docs/development/H6_DURABLE_PUBLICATION.md`,
`docs/WORKFLOW.md`, `docs/DEVELOPMENT.md`, `docs/VALIDATION_SYSTEM.md`,
`docs/development/ROADMAP.md`, `.dockerignore`, `README.md`,
`docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`,
`docs/development/PRODUCTION_HARDENING.md`, `src/database/job_store.py`,
`src/database/schema.sql`, `src/main.py`, `src/services/github_service.py`,
`tests/conftest.py`, `tests/test_durable_jobs.py`,
`tests/test_distributed_operations.py`, `tests/test_server_lifecycle.py`,
`tests/test_dashboard_api.py`, `tests/test_pg_connections.py`,
`tests/test_container_config.py`, `tests/test_operations_drill.py`,
`integration/stores.py`, `integration/operations.py`, `integration/serve.py`.

Acceptance:
- Focused new/updated tests pass; full `scripts/verify.py --suite all`;
  healing `scripts/verify.py --suite healing`; integration
  `scripts/verify_integration.py all --pg-bin ... --redis-server ...
  --browser-path ...`; fresh independent READY implementation review before
  local commit; no remote push.
