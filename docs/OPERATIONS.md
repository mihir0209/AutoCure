# Operating AutoCure locally

Use one application worker on a trusted machine by default, or `AUTOCURE_WORKERS`
1..32 only with PostgreSQL and authenticated Redis (see H5 operations below).
Keep the listener on loopback for the trusted-local profile. Development
accounts and permissive local API access make trusted-local unsuitable for a
shared or public service. Production profile requires explicit bootstrap
credentials, explicit `AUTOCURE_TOKEN_KEY`, and loopback (or
`AUTOCURE_BIND_NON_LOOPBACK=1`), disables public signup and automatic viewer
creation, enforces authenticated/ownership scoped routes, admin-only viewer
provisioning and dashboard WebSockets, CSRF double-submit protection, explicit
CORS origins, Secure host-only cookies, encrypted token storage, bounded
requests/uploads/ZIPs/logs/WebSockets, fail-closed rate limiting, persistent
DB-backed auth sessions, the Redis event bridge and distributed publication
lock. H5 adds explicit multi-worker guards and initial per-worker limits; H6 adds a
durable publication outbox with crash recovery and replay-idempotent Git
publishing; H7 synchronizes persisted registrations/owners/checkouts; H8 reuses
the durable outbox for automatic/manual analysis, branch/PR/commit reviews,
explicit clone/sync and periodic pulls with deterministic report IDs and
privacy-safe payload/logging; H9 secures production log
WebSocket auth and POST logout; H10 adds admin-only, hash-only service
ingestion tokens and client Bearer support; H11 adds Redis live service-socket
leases, aggregated connection status and durable log buffers across workers.
There is still no hosted production-readiness claim, Redis cluster support,
durable dashboard sockets/notification tasks, or guaranteed notification
delivery. Treat backups, logs, reports, error payloads and source as private.
Keep access to their directories restricted to the operator.

## Production access-control operations (H2b)

- Serve production behind an HTTPS reverse proxy so `Secure` cookies work;
  set `CORS_ORIGINS` to explicit comma-separated origins (for example
  `https://autocure.example.com`) when a separate browser origin is needed.
  `CORS_ORIGINS=*` fails production startup. `AUTOCURE_COOKIE_SECURE=0` may be
  used only for local HTTP production testing; default is `1` in production.
- Sign in at `/login`; `GET /login` sets the `csrf_token` cookie and renders a
  hidden form token. Browser API mutations send matching `X-CSRF-Token`
  headers. Production disables `/signup`, `/docs`, `/redoc` and
  `/api/v1/openapi.json`. Admin creates viewers with
  `POST /api/v1/users` `{username, password}` (12–256 characters; reserved
  username `admin`) and removes them with `DELETE /api/v1/users/{username}`
  (admin rows cannot be deleted; deletion revokes sessions). Remove and
  recreate a viewer to reset a forgotten password.
- Production viewers see only services with non-empty owner matching their
  username or service id; legacy empty-owner registrations are hidden and
  return 404. Viewers are read-only except allowed parse/visualize computation
  calls; reports/logs list pages rely on backend scoping. Admin dashboard
  WebSocket sessions close on logout and login rotation. Production service
  ingestion `/ws/logs/{user_id}` requires a valid session cookie or
  `Authorization: Bearer <session_token>`, a registered/visible service ID for
  the caller's account, and a same-host Origin when Origin is present; service
  sockets are bound to token hashes and close on logout, login rotation, user
  deletion and cross-worker revocation events. Production logout is
  `POST /logout` with a form CSRF token (GET returns 405); H5 persists sessions
  in the auth database and bridges dashboard and service-socket revocation
  events across workers using token hashes when authenticated Redis is healthy.
  Trusted-local keeps permissive WebSocket/logout behavior.
- Production senders should use H10 service tokens instead of sharing a human
  session. An admin creates/rotates a token with
  `POST /api/v1/repo/{service_id}/service-token` (sends `X-CSRF-Token`; response
  includes the raw token once with `Cache-Control: no-store` and never stores
  it) and revokes it with `DELETE /api/v1/repo/{service_id}/service-token`.
  Send it as `Authorization: Bearer acs_...` on `/ws/logs/{service_id}`; it works
  only for that service while its binding account is active/visible, never for
  HTTP APIs or `/ws/dashboard`, and rotation/revocation/deletion closes matching
  sockets with code `1008` while preserving log buffers. Token tables store only
  SHA-256 hashes; duplicate registration does not revoke a live token. Python
  clients accept `token=`/`AUTOCURE_SERVICE_TOKEN`; Node clients accept
  `token`/`AUTOCURE_SERVICE_TOKEN`. Multi-worker registration-provisioning
  races are bounded by post-rotation re-checks and cleanup on next create/delete
  (see H10 spec).
- H11 multi-worker live state: in Redis-enabled deployments, service WebSocket
  connections claim a global per-service Redis lease (`autocure:live:connection:<service_id>`,
  TTL 60s, heartbeat 20s, `{connection_id, worker, user_id, connected_at}` only);
  a new connection publishes a hash-free `close_service_connection` event so
  the previous owner closes its socket with code 1000, and `workers > 1` fails
  closed with 1011 when Redis/claim is unavailable (single-worker Redis errors
  log and continue local with unclaimed sockets still shown in snapshots).
  `/api/v1/connections`, `/dashboard/summary`, `/status` and `/user/{id}` read
  the aggregate Redis snapshot (falling back local on Redis errors). Log
  ingress persists full bounded entries to the Redis list
  `autocure:logs:<service_id>` (oldest->newest, last 2000, no TTL, AOF-backed
  in Compose); reads/clear serialize per-service appends and clear boundaries
  preserve concurrent new logs. Explicit `DELETE /api/v1/logs/{id}` clears
  Redis+local and returns 503 `"Log store unavailable"` on active-Redis delete
  failure; registration create/delete routes clear durable logs (remote sync
  and reconciliation clear local mirrors only so delayed events cannot wipe
  active logs). Sticky write-failure markers fall back to local logs until a
  successful clear; periodic auto-flush is disabled while Redis is active.
  Dashboard sockets, notification tasks and single-worker/no-Redis fallback
  remain local. H11 assumes Redis AOF/persistence as configured in Compose;
  explicit clear or registration lifecycle is the retention mechanism for
  durable service logs (no TTL).

## H4 limits, webhooks and container operations

- Bounds defaults: request 2 MiB, upload 20 MiB, ZIP 1000 entries/50 MiB
  uncompressed/5 MiB file, WebSocket 256 KiB, log message 8 KiB, code 512 KiB;
  override with `AUTOCURE_MAX_*` variables from `.env.example` (invalid values
  fail startup configuration). Oversized bodies return 413
  `{"detail":"Request body too large"}`; ZIP policy violations return 400.
- Rate limits are fail-closed: Redis is used when healthy, otherwise a bounded
  local sliding window still enforces limits and denies on limiter failure.
  Rate-limited responses return 429 `{"detail":"Rate limit exceeded"}` with
  `Retry-After: 60`. Production also limits unsafe API/upload/parse mutations.
- Production GitHub webhooks require `GITHUB_WEBHOOK_SECRET` (503 when unset),
  a valid `X-Hub-Signature-256` header (401 when missing/invalid) and
  `X-GitHub-Event` in `push`, `pull_request`, `ping` (400 otherwise); oversized
  and rate-limited requests return 413/429. Trusted-local keeps optional
  secret/unsigned webhook behavior.
- Compose requires `REDIS_PASSWORD` (also used by Redis `--requirepass` and its
  `REDISCLI_AUTH` healthcheck); the app image runs as UID/GID 10001 with
  read-only rootfs, cap-drop ALL, no-new-privileges, `/tmp` tmpfs and resource
  limits. For bind mounts, make directories writable by UID 10001 with
  `chown -R 10001:10001 data logs repos reports temp`. Compose remains
  trusted-local, not production, and sets `AUTOCURE_WORKERS=1` by default;
  multi-worker operation requires the H5 PostgreSQL + authenticated Redis guard
  below.

## H5 persistent sessions, event bridge and multi-worker operations

- Persistent auth sessions: SQLite `auth.db` / PostgreSQL `auth_sessions` store
  only SHA-256 token hashes (`expires_at` absolute 8-hour TTL). Restarts and
  workers share sessions; raw tokens remain only in cookies. Login/signup
  rotation, logout, password change, user deletion and bootstrap-revoked admin/
  legacy users invalidate only affected sessions. Bootstrap serializes with
  `autocure_bootstrap` advisory lock on PG; schema/seed startup uses a separate
  `autocure_auth_schema` advisory lock. H6 publication-job schema startup uses
  `pg_advisory_lock(hashtext('autocure_job_schema'))`. Keep `auth.db` or the PostgreSQL
  `auth_users`/`auth_sessions` tables in backups; rolling back to pre-H5 code
  ignores `auth_sessions` and forces dashboard users to log in again under the
  old session handling, so back up and clear stale rows only after confirming
  rollback.
- Multi-worker requirements: default is `AUTOCURE_WORKERS=1`. Values must be
  digits 1..32. `workers > 1` requires `DB_TYPE=postgres`, non-empty
  `REDIS_PASSWORD` after trimming, and `UVICORN_RELOAD` false; startup fails
  closed if Redis initialization/authentication fails (do not bypass with
  reload). Compose sets `AUTOCURE_WORKERS=1`; Compose remains trusted-local.
- Event bridge and locks: with authenticated Redis connected, each worker runs
  one `autocure:events` subscriber (origin skipped, malformed/unknown events
  ignored with bounded warnings, retries 0.2..5s, shutdown cancels/awaits before
  Redis close). Deployments need working pub/sub and stable Redis connectivity;
  Redis loss disables cross-worker dashboard/log/service/revocation delivery
  (single-worker still degrades gracefully; multi-worker startup fails closed).
  Publication locks use `autocure:publish:<report_id>` with 300-second TTL and
  100-second renewal; a held lock returns 409, multi-worker Redis lock errors
  return 503 `Publication lock unavailable`, and single-worker Redis lock errors
  log a bounded warning and use only the local claim. Delete/apply revalidate
  under the lock and release on failure/cancellation.
- Live state since H11 (when authenticated Redis is connected): live service
  sockets claim global Redis leases (`autocure:live:connection:<service_id>`,
  TTL 60 seconds, 20-second heartbeat); replacement publishes
  `close_service_connection` so old owners close code 1000, multi-worker claim
  failures close 1011, and single-worker Redis errors log and use local
  unclaimed sockets visible in snapshots. Durable service logs use
  `autocure:logs:<service_id>` full-entry lists (last 2000, no TTL, AOF-backed
  Compose) with serialized writes/clears; explicit clear/lifecycle removes them,
  and active-Redis explicit clear failure returns 503. Dashboard sockets, live
  notifications and single-worker/no-Redis local fallback remain process-local
  best-effort. Periodic pulls (when `GIT_PULL_INTERVAL>0`) enqueue deduplicated
  durable `checkout_pull` jobs per interval bucket and the job worker performs
  them; they no longer pull directly from the loop. Dashboard/list publishing
  flags consult local state, durable active publication jobs and the Redis lock.
  Publication and non-publication H8 jobs are durable; there is no Redis cluster
  support.

## H7 cross-worker registration and checkout synchronization operations

- Registration state: successful `POST /api/v1/register`, `DELETE
  /api/v1/user/{user_id}`, remote `registration` events (`{action, user_id}`)
  and periodic reconciliation read the shared token store authoritatively and
  update local maps under a loop-local state lock (reset per lifespan/test
  fixture). Create uses insert-only `create_registration` so duplicate creates
  return 409 without overwriting tokens/owners; delete removes local row/maps,
  clears log buffers and closes the local service socket without deleting
  checkout files. Changed upserts replace object identity; token/email/owner
  metadata-only updates with unchanged URL/base/created_at preserve the repo
  mapping/socket/log buffers, while URL/base/created_at/other changes or
  delete/removal clear repo mapping, logs/errors and close any stale service
  socket. Malformed post-read rows, corrupt-token/snapshot read errors log
  class/field-only warnings and leave local state unchanged; secret values,
  URLs, tokens, emails and exception text are never logged.
- Event/multi-worker reconciliation: workers publish secret-free registration
  events and skip their own origin; each worker with `AUTOCURE_WORKERS>1` runs
  a 10-second reconciliation loop (`REGISTRATION_SYNC_SECONDS`) that applies
  missed/changed rows, removes absent rows and schedules missing checkouts.
  `AUTOCURE_WORKERS=1` relies on startup load/events/local requests and runs no
  background reconciliation task. Inspect server logs for bounded
  `Registration sync failed`/`Stored registration validation failed`/
  `Registration reconciliation failed` class-only warnings.
- Checkout maintenance lock and retries: clone/inspect/pull operations acquire
  Redis checkout lock `autocure:checkout:<user_id>`
  (`CHECKOUT_LOCK_TTL=300`, renewal 100s, unique owner, owner-checked release)
  plus a bounded-wait reference-counted per-user local lock (poisoned
  tombstones retained until shutdown for cancelled holders). Busy waits
  use `CHECKOUT_LOCK_WAIT_SECONDS=30`; busy/deferred never consumes failure
  attempts and retries after `CHECKOUT_ATTACH_DEFER_SECONDS=5`. Real attach
  failures retry at most 3 times with `CHECKOUT_ATTACH_RETRY_DELAYS` 5/30/120
  seconds before stopping until registration change or manual `/sync`.
  `POST /api/v1/repo/{user_id}/sync` resets matching attach failure/pending
  markers and enqueues a durable `checkout_attach`/`checkout_pull` H8 job
  (handlers share the H7 lock; running local attachment tasks are left alone).
  Redis errors fail closed for
  multi-worker (deferred) and fall back to local lock for single-worker;
  Redis key loss/restart during an active pre-bounded Git operation (clone +
  inspect worst ~165s, pull ~120s vs 300s TTL) is a documented residual—do
  not flush/evict lock keys during checkouts. H6 publication Git work is not
  serialized by this lock; overlapping pull/attach/another publication can
  cause Git lock contention—retry/reconcile unsafe outcomes per H6.
- Deletion/readiness: `/status` and `/api/v1/repos/registered` reflect local
  checkout mapping (eventually ready on workers after attachment); deleting a
  registration closes local service sockets/clears logs but leaves checkout
  files on disk. In-flight analysis/review/checkout jobs check registration
  identity and stop; H11 live sockets/logs use Redis leases/durable lists (local
  mirrors are bridged/cleared via events) when Redis is healthy, with local
  fallback otherwise.

## H8 durable non-publication job operations

- Job kinds and scope: the H6 `jobs` table/outbox now also carries
  `analyze_log`, `review_branch`, `review_pr`, `review_commit`,
  `checkout_attach` and `checkout_pull` alongside `publish_review` (no schema
  change). Registered jobs set `scope_key=user_id`; unregistered WebSocket
  analysis uses `scope_key=''` and is claimable by any worker; publication
  never claims empty scope. Workers with loaded registrations claim matching
  scoped jobs plus empty-scope non-publication jobs; deleted services leave
  queued jobs unclaimable until orphan cleanup marks them failed.
- Triggers and responses: WebSocket error ingestion enqueues a claimed analysis
  job before sending `error_received` (enqueue/validation failure sends static
  `analysis_failed` with no `error_received`); manual `POST /api/v1/analyze`
  persists one job per actionable error (up to 5) and returns `job_ids`,
  cancelling already-claimed jobs on 400/503; branch/PR review endpoints and
  GitHub push/PR webhooks enqueue reviews with idempotency keys/target checks
  (malformed/oversize webhook payloads still return 200 with no job; store
  failure returns 503 `Job queue unavailable`); registration clone enqueue
  failure returns 503 `Clone job queue unavailable` after the registration was
  saved (manual/event sync can recover); manual sync resets matching local
  attach failure/pending markers before enqueuing.
- Payload/identity/privacy: payloads are bounded and strictly normalized on
  stored reads; no registration tokens, session tokens or registration email
  fields are stored in job payloads/results/progress/errors. Review/analysis
  handlers check the 64-hex registration target and re-check captured object
  identity at side-effect checkpoints (same-target metadata/token rotation
  before an attempt is eligible; in-flight replacement skips as
  `registration_changed`/`registration_replaced`). H8 logs are static/class
  only; declared service input text remains only inside bounded payload fields.
- Report idempotency: report-producing jobs use
  `report_id=sha256(job_id)[:12]`. An existing matching analysis/review report
  resumes completed without repeating AI/GitHub/notification work; wrong
  user/type collisions fail non-retryably as `Report ID conflict`; report
  stores/email save helpers reuse matching rows and log only report IDs.
- Deferral/retries/recovery: busy checkout work or periodic pulls with no
  loaded checkout mapping raise `JobDeferred`; the executor refunds attempts via
  `store.defer` without writing a failure/result until `JOB_DEFER_TIMEOUT_SECONDS`
  (3600s), after which it records retryable `Job deferral timeout` and
  eventually terminal-fails with that static `last_error` (missing mappings or
  poisoned locks cannot stay pending forever). Checkout kinds use
  `CHECKOUT_ATTACH_RETRY_DELAYS`/max attempts; analysis/review use
  `JOB_RETRY_DELAYS`/`JOB_MAX_ATTEMPTS`. Unexpected errors store only the
  exception class; task cancellation defers immediately, handler cancellation
  records `Job cancelled`/`Publication cancelled`. Response-abort claimed jobs
  recover after their 120-second lease expires; periodic pulls enqueue one
  pending job per user/interval bucket and never call Git directly.
- Notification caveat: email/dashboard/WS notifications after durable job
  completion remain best-effort; a crash after report persistence may skip
  them, and GitHub comments rely on existing dedupe markers.

## H6 durable publication outbox and recovery operations

- Storage: SQLite `data/jobs.db` or PostgreSQL `jobs` table stores publication
  jobs (status `pending|running|succeeded|failed|cancelled`, attempts/max
  attempts, lease owner/expiry, bounded JSON payload/progress/result and last
  error). `src/database/job_store.py` provides `JobStore`/`PgJobStore` and
  `get_job_store()`; `list_jobs(status=..., kind=...)` inspects rows and
  `cancel(job_id)` (operator/admin) terminalizes a stale job. Workers update
  local claim maps and durable job rows; clear a stale local claim only through
  process restart/cleanup.
- Lifecycle: apply-fix validates and persists a secret-free job before
  returning `queued`; live background execution uses a unique per-claim owner,
  120-second lease, 30-second heartbeat and lease fence before report/broadcast/
  email side effects. Pending/expired jobs are recovered by the lifespan worker
  (1-second poll, attempts backoff 5/30/120, max 3 attempts; lock contention/
  Redis fallback defers and refunds attempts). Worker claim eligibility uses
  `scope_keys` from each worker's locally loaded `user_registrations`: a job
  created on a worker with a new registration is not claimed by workers that
  do not have that registration until they restart/load it (H5 snapshot limit).
  Orphan jobs older than 24 hours are terminalized/ignored; expired running
  jobs at/past max attempts terminalize regardless of scope. Startup/shutdown
  also expire or defer in-flight jobs and clear local claim owner maps.
- Recovery/replay: each publication records candidate expected commit identity
  (`tree`, first `parent`, SHA-256 digest of Git-derived commit message) in job
  progress before pushing. Recovery/retry fetches the exact remote commit
  without shared `FETCH_HEAD` (`--no-write-fetch-head` / unique temporary ref
  removed in finally), checks exact `ls-remote` refname and origin/checkout
  identity, compares Git-derived fields against stored candidates, and
  reconciles a branch created by a crashed or racing attempt without duplicate
  pushes/commits. A mismatched existing branch returns failure without
  overwriting. Progress also stores `notify_started`: broadcast/email are
  at-most-once/best-effort (crash before marker can lose notification; crash
  after marker never duplicates it); failure path broadcasts only (no failure
  email).
- Operations: inspect `jobs.db`/`jobs` and report rows after an interruption.
  Recovery may replay automatically; do not delete/adjust job rows blindly.
  Retryable handler errors, retryable `JobError` and
  `PublicationCheckpointError` retry automatically with 5/30/120-second backoff
  up to 3 attempts; terminal `JobError`/malformed payloads fail without retry.
  Terminal failures keep a bounded `last_error`/`result`. After a terminal failure,
  resolve the cause, verify the report and remote branch, then use the normal
  report retry request (which creates a new publication job) or re-analyze if
  the source changed; do not edit job status in the database. Cancel a stale
  job with `JobStore.cancel(job_id)` only after confirming it is no longer
  appropriate, then verify the report and remote branch before retrying.
  Failed/expired jobs retain bounded `last_error`/`result` without credentials;
  never log tokens. The drill's read-only observer verifies no early retry
  while a running job remains, then simulates lease expiry and verifies
  writable-server recovery/replay and duplicate rejection.

## Runtime profile and H2a bootstrap operations

- `AUTOCURE_PROFILE` defaults to `production` for direct `python src/main.py`;
  `quickstart.py` sets `trusted-local` unless explicitly set. `trusted-local`
  requires `SERVER_HOST` loopback (`127.0.0.1`, `::1`, `localhost`); Compose
  uses explicit `AUTOCURE_PROFILE=trusted-local`,
  `AUTOCURE_TRUSTED_LOCAL_CONTAINER=1`, `AUTOCURE_BIND_NON_LOOPBACK=0` and
  remains a trusted-local deployment, not production.
- Production requires `AUTOCURE_BOOTSTRAP_ADMIN_USERNAME` (default `admin`) and
  `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD` (12–256, different from username). Each
  start creates/rotates that admin, disables other enabled accounts whose
  password equals their username, and (H5) revokes sessions only for the changed
  admin and newly disabled legacy usernames; an idempotent no-op restart keeps
  live sessions. Startup errors print only
  `AutoCure configuration error:` or `AutoCure bootstrap error: <ClassName>` and
  never serve a listener.
- Keep the bootstrap username stable or manually remove/disable the old admin
  row after changing it (back up auth first; H2b provides admin-only viewer
  provisioning APIs, not bootstrap-admin renaming UI). A partial bootstrap
  failure can leave the bootstrap admin rotated while legacy accounts are
  still active; fix the environment, restart, then inspect auth rows.
- H2a disables production `/signup` and automatic registration viewer creation;
  H2b adds admin-only viewer provisioning via `POST/DELETE /api/v1/users`,
  removes the stale login admin hint/signup markup in production, and rejects
  production wildcard CORS. Validators still warn rather than fail for default
  JWT/DB-encryption secrets and missing provider keys; Compose remains an
  explicitly trusted-local deployment.
- Before upgrading, back up SQLite `auth.db` or PostgreSQL `auth_users`. Rolling
  back H2a code to H1 requires restoring a pre-H2a backup: H1 ignores the
  `disabled` column (disabled accounts would authenticate again) and does not
  enforce production bootstrap. H1's PBKDF2 formatted-hash backup/restore rule
  also applies.

### H3 token encryption operations

- Production requires `AUTOCURE_TOKEN_KEY`: generate once with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`,
  keep it out of source/logs/backups, and restart to apply. Trusted-local
  without the env key lazily creates `data/token.key` with restrictive
  permissions; set the env key to override it. Setting a non-empty invalid or
  whitespace-only key, or invalid `AUTOCURE_TOKEN_KEY_PREVIOUS`, fails
  configuration guard with a generic error and no secret echo.
- Rotation: set the new key in `AUTOCURE_TOKEN_KEY` and old key(s) in
  `AUTOCURE_TOKEN_KEY_PREVIOUS` (comma-separated). Existing `enc:v1:` rows
  decrypt with the primary or previous keys; reads/restarts only decrypt and do
  not re-encrypt existing encrypted rows. Every existing H3 token row must be
  re-saved/re-registered (or explicitly rewritten via a maintenance operation)
  so it is encrypted with the new primary before you remove the previous key;
  removing the previous key while old-key ciphertext remains causes fail-closed
  startup/decrypt errors. Legacy Base64 rows migrate on first read. Corrupt/
  tampered/wrong-key rows fail closed at startup (`get_all_registrations`)
  before the app serves; restore the matching key, a pre-H3 backup, or
  clean/restore affected registration rows. DB files remain intact but
  token-dependent HTTP data is unavailable until recovery.
- Backups: `scripts/backup_restore.py` archives include `data/token.key` when
  present (`credentials_included` in its result and mode 0600 best effort) and
  must be protected as credentials; a full trusted-local data-root backup also
  includes it, while DB-only backups/dumps omit the key and are unreadable for
  tokens without it. Rolling H3 code back to H2b cannot read
  `enc:v1:` rows: restore a pre-H3 backup or keep H3 code with the key. Legacy
  migration bytes may remain in SQLite WAL/free pages or PostgreSQL dead tuples;
  run offline checkpoint/`VACUUM` (SQLite) or `VACUUM FULL`/secure delete
  (PostgreSQL) where residual disk hygiene matters. Never log keys/tokens.

## Start, check and stop

1. Record the code revision, Python environment, backend and absolute data
   root. Set `AUTOCURE_DATA_ROOT` before startup. A dedicated private directory
   keeps state separate from the checkout. If unset, the root is the project
   directory. Check shell and `.env` overrides before using the [local
   defaults](../README.md#start-locally): SQLite, `127.0.0.1`, mock AI,
   `ENABLE_EMAIL_NOTIFICATIONS=false` and `GIT_PULL_INTERVAL=0`.
2. Run `python quickstart.py --check`, then `python quickstart.py --yes` from
   the project root. Preflight checks configuration and prerequisites. Verify
   `GET /health` returns `healthy`, confirm the intended provider at
   `GET /api/v1/status` and check the backend in startup logs. Verify sign-in,
   repository readiness and a known saved report including its HTML. A healthy
   HTTP listener alone cannot establish that these operations work.
3. To stop, pause senders, webhooks, CLI users and other writers. Wait for
   analyses and queued publications to finish; record outstanding report IDs,
   target branches and observed commits. Stop the launcher with Ctrl+C, or use
   `docker compose stop` for the correct project. Look for `SELF-HEALING SYSTEM
   SHUTDOWN COMPLETE`. Confirm that the worker and all owned test, Git and
   other child processes have exited. A shutdown message alone does not prove
   this. If ownership or termination is uncertain, leave storage and recovery
   files in place and investigate before touching them.

## When a dependency fails

| Observation | Action |
| --- | --- |
| Quickstart or application startup fails | Check the selected interpreter, dependencies, free disk space, private directory permissions and occupied port. For PostgreSQL verify the original database, credentials and connectivity before restarting. A new empty database can hide missing data. |
| Redis is unavailable | Single-worker apps run with cache misses, no event bridge and rate limits through the fail-closed local sliding-window limiter (never fail-open); publication logs a bounded warning and uses only the local claim (or defers recovery if a local claim is held); durable publication jobs remain pending and recover when Redis/worker processing is available. H7 checkout maintenance falls back to local lock for single-worker and defers fail-closed for multi-worker; multi-worker reconciliation converges registrations/checkouts once dependencies/workers recover. H8 non-publication jobs remain durable in SQLite/PostgreSQL and recover when worker processing/dependencies are available (checkout jobs defer/bound via H7 lock and deferral timeout). Multi-worker startup (`AUTOCURE_WORKERS>1`) fails closed because PostgreSQL + authenticated Redis are required; publication lock errors return 503 `Publication lock unavailable` or defer recovery. Pause senders if distributed buffering/counters/realtime delivery matters. Restore the intended authenticated instance and verify fresh writes/job recovery. Previous in-memory logs/counters and queued distributed events may be lost; local limiter state resets on restart. Compose requires healthy password-protected Redis and PostgreSQL for startup. |
| A report is missing or its HTML cannot open | Check the database selection, absolute `file_path`, mounts, access and matching backup. Avoid deleting or recreating rows during diagnosis. |
| A proposal or notification is missing | Check the selected provider, unavailable or low-confidence result, notification settings, saved report and `email_sent`. A successful report save does not guarantee delivery. Do not disable TLS or repeatedly resubmit errors. |
| A service is detached after restart | Compare the saved registration and base branch to the actual checkout and original remote. Preserve local edits. Never point an old proposal at a replacement repository. |

`auth_sessions` rows, publication/non-publication outbox jobs and persisted
registrations/owners survive restart/workers, H7 converges local
registrations/owners/checkouts across workers, and H11 converges live service
sockets/log buffers through Redis leases/durable lists when Redis is active
(dashboard sockets, live notification tasks and local fallbacks remain
per-worker). Pending H8 jobs recover through durable job rows. Publication
reservations use the Redis lock across workers when available plus durable job
rows (single-worker falls back to local claim on Redis errors; multi-worker
returns 503 on lock errors or defers recovery). Reconnect clients and verify
checkout readiness with H7 reconciliation; check pending/failed H8 jobs and
reports before resubmitting. There is no guaranteed automatic email/dashboard
delivery or Redis cluster support.

## Authentication data and H1 upgrade rollback

Passwords use the versioned PBKDF2-HMAC-SHA256 format
(`pbkdf2_sha256$600000$salt$digest`); successful login upgrades legacy
120,000-iteration bare-hex passwords in place. Before upgrading code, back up
SQLite `auth.db` or PostgreSQL `auth_users`. Old pre-H1 code cannot verify the
new formatted hashes, so downgrading code requires restoring that backup; there
is no in-place downgrade path.

Sessions are persisted as SHA-256 token hashes in SQLite/PostgreSQL
`auth_sessions` rows and expire after eight hours, shared by restarts and
workers; raw tokens remain only in cookies. Successful login/signup invalidates
previous sessions for that account; logout, password change, user deletion and
H5 scoped bootstrap changes invalidate only affected usernames/session rows.
Rolling back to pre-H5 code ignores `auth_sessions` and logs dashboard users out
once (old in-memory sessions cannot see DB rows); back up `auth_users` and
`auth_sessions` first and delete stale rows only after confirming rollback. H4
adds login and endpoint rate limiting (local fail-closed fallback when Redis is
unavailable) and H2b adds production API access controls; trusted-local keeps
permissive API access and token encryption is H3. Login still has a higher
PBKDF2 CPU cost (600,000 iterations); H4 login throttling bounds attempts per
client IP. H5 adds the Redis event bridge and publication lock; multi-worker
requirements and per-worker limits are documented above. H6 adds durable
publication jobs and replay recovery; H11 adds Redis live-socket leases and
durable service log buffers. Rolling back H11 code ignores
`autocure:live:connection:*` leases (TTL expiry) and `autocure:logs:*` durable
lists; clear them manually if needed. Rolling back H6 code ignores `jobs.db`
rows (queued/retrying publications are not resumed by old code; inspect reports
and remote branches before reconciling/retrying manually) while leaving reports,
tokens and other stores intact.

## Offline backup and restore

1. Stop all writers as above. Record the exact root, service IDs, expected
   report IDs, code and environment versions, Git refs, current checkout state,
   absolute paths and bind destinations. Keep credentials and configuration
   privately with the corresponding release. Preserve any pending healing
   evidence separately, including the original temporary directory location.
2. For SQLite, copy `data/` (including `auth.db`, `tokens.db`, `reports.db`,
   `jobs.db`, `token.key` when present, and any journal, WAL or shared-memory
   sidecars),
   `reports/`, `repos/`
   (including `.git` and untracked files), `logs/` and `temp/` as a single
   stopped set. Include other application state stored with them. Use an
   independent destination outside the source. Preserve permissions and
   ownership. Do not follow links, junctions or external Git object stores;
   stop and resolve unexpected shared state before relying on a copy.
3. Inventory the stopped original: relative paths, file types, modes, sizes
   and SHA-256 of every file, including hidden files. Verify the backup against
   that inventory, including membership and lack of shared file links. Keep an
   untouched copy. For a dry run use an isolated machine with no outbound
   access, a separate disk and the same absolute paths. Keep email, provider
   traffic, pulls and external senders off. Registration startup can contact a
   repository. Never attach the dry run to live storage or a live remote.
4. Keep the old root aside. Restore to an empty destination at the original
   absolute location. Compare the entire restored set against the original
   inventory **before** opening SQLite, invoking Git or launching the server.
   Stop on any mismatch. On the working copy check `PRAGMA integrity_check;`
   returns `ok` for each database. Check the expected users, registrations,
   report counts and IDs, proposal contents and HTML bytes. Verify branch,
   HEAD, index and local changes. In each restored checkout run
   `git fsck --full --cache --no-dangling` and compare important staged bytes
   (`git cat-file blob :path/to/file`) to independent records. The index can
   still list an object that is missing from disk. Stop on any discrepancy.
5. Start one worker, check login and registration, open the known report and
   compare its proposal, status and HTML. Reconcile uncertain publications
   before accepting new work. If verification fails, stop all writers, retain
   the failed copy and restore the complete known-good set with its matching
   code and configuration. Recheck it before resuming service.

For PostgreSQL, coordinate an independently verified database backup and
restore with the stopped file set. Use the same role, database and absolute
paths. For Compose follow [the volume and bind-mount procedure](ARCHITECTURE.md#upgrading-an-existing-project).
Avoid `down -v` or an unplanned project-name change. These drills exercise
offline SQLite restoration and separate container persistence. PostgreSQL
point-in-time recovery and recovery after disk failure are outside their scope.

## Interrupted CLI transaction

An unresolved transaction blocks another [healing run](HEALING.md). Stop all
writers and confirm the entire test tree is gone. Keep the same user, workspace
and temporary directory settings. Preserve the CLI report, the current target
and the reported recovery directory (`autocure-recovery-…` in the system temp
directory), including `transaction.json` and `source.snapshot`. Never clear
the directory simply to unblock the next attempt.

Compare the exact target path, mode, `original_sha256` and `candidate_sha256`
against independent records. Check the snapshot bytes against the original.
If the target already matches the original bytes and mode, avoid rewriting it.
If it matches only the known candidate, an operator can restore the verified
original using a same-directory temporary file, flush and sync it, preserve
mode, recheck the unchanged target immediately before atomic replacement and
verify the resulting bytes and mode. Keep line endings and any BOM intact.
Stop on missing or inconsistent evidence, links, an unknown target, changed
permissions or any independent edit. Reconcile those changes manually on a
copy. Move the pending directory to private archival storage only after
verification. Exercise a normal rollback on a disposable copy first. A process
crash drill cannot guarantee recovery from power loss or temporary-file cleanup.

## Interrupted review publication

A `queued` response confirms durable publication scheduling in `jobs`
(SQLite `data/jobs.db` or PostgreSQL `jobs`). The application can exit after
Git creates the review ref and before the report records success. A durable
`pending`/`running` job with progress checkpoint is recovered automatically by
a worker whose loaded registrations include the service; it reconciles the
expected commit using candidate state (tree/parent/message digest) without
duplicate pushes/commits and updates the report to `pushed`. Do not manually
resubmit while an active job exists (apply/delete return 409); inspect job
status via `JobStore.list_jobs` and cancel only with `JobStore.cancel(job_id)`
after investigation.

1. Pause work and stop the writers. Back up the stopped set. Record the service
   ID, report ID, original registration, base commit, expected review branch,
   proposal and job row/status/progress. Inspect the authorized remote
   read-only. If unavailable, leave the result unresolved. The local drill uses
   a disposable bare remote.
2. Wait for the recovery worker (or restart the eligible worker) to claim an
   expired/pending job; if the job failed terminally or is orphaned, inspect
   `last_error` and preserve evidence. Never overwrite, delete or force-update
   an existing remote branch; a matching expected state is reconciled, a
   mismatch fails safely.
3. If any check fails, preserve both versions and investigate. A changed
   registration or proposal requires a new analysis and review. If the branch
   is absent and the job is terminal failed, recheck the original request,
   registration, base and proposal with the operator before any separately
   approved manual retry.
4. If the exact expected commit exists and the job/report remains stale after
   recovery is exhausted, keep publication paused and verify the report,
   job result/progress and remote ref before operator action. The SQLite drill
   models a reviewed offline recovery: a read-only observer confirms no early
   retry while the running job remains, lease expiry is simulated, and a
   writable server replays the checkpoint without new pushes or ref changes,
   marks report/job succeeded, and rejects a duplicate apply with 409. Exercise
   duplicate rejection only on a disposable fixture; never test by publishing
   again to a real repository.

See [local operations drills](DEVELOPMENT.md#operations-drills) for the
isolated commands, expected failures and workload limits.
