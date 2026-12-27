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
lock. H5 adds explicit multi-worker guards and per-worker limits; there is
still no hosted production-readiness claim, durable job queue/outbox or
cross-worker registration sync. Treat backups, logs, reports, error payloads
and source as private. Keep access to their directories restricted to the
operator.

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
  WebSocket sessions close on logout and login rotation. The service
  ingestion WebSocket `/ws/logs/{user_id}` still has no session auth and must
  stay on a trusted service network; `GET /logout` can be forced cross-site
  but only clears the session in this process; H5 persists sessions in the auth
  database and bridges dashboard revocation events across workers using token
  hashes when authenticated Redis is healthy.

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
  `autocure_auth_schema` advisory lock. Keep `auth.db` or the PostgreSQL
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
- Explicit per-worker limits (no cross-worker registration sync): registrations,
  owners, `user_repos`, active service connections/status and repository
  checkouts are process-local snapshots loaded at startup. Job/update/apply
  routes require the accepting worker to hold the registration: use sticky
  routing or restart all workers after registration changes. Do not point
  multiple workers at one checkout for writes; checkouts are per-worker/local.
  Periodic pull runs per worker unless `GIT_PULL_INTERVAL=0`. Active status is
  per-worker. Dashboard/list publishing flags consult local state plus the Redis
  lock. There is no durable crash-recoverable job queue/outbox or Redis cluster
  support; inspect/retry interrupted publications manually as below.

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
- Backups: a full trusted-local data-root backup includes `data/token.key` and
  must be protected as credentials; DB-only backups/dumps omit the key and are
  unreadable for tokens without it. Rolling H3 code back to H2b cannot read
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
| Redis is unavailable | Single-worker apps run with cache misses, no event bridge and rate limits through the fail-closed local sliding-window limiter (never fail-open); publication logs a bounded warning and uses only the local claim. Multi-worker startup (`AUTOCURE_WORKERS>1`) fails closed because PostgreSQL + authenticated Redis are required; publication lock errors return 503 `Publication lock unavailable`. Pause senders if distributed buffering/counters/realtime delivery matters. Restore the intended authenticated instance and verify fresh writes. Previous in-memory logs/counters and queued distributed events may be lost; local limiter state resets on restart. Compose requires healthy password-protected Redis and PostgreSQL for startup. |
| A report is missing or its HTML cannot open | Check the database selection, absolute `file_path`, mounts, access and matching backup. Avoid deleting or recreating rows during diagnosis. |
| A proposal or notification is missing | Check the selected provider, unavailable or low-confidence result, notification settings, saved report and `email_sent`. A successful report save does not guarantee delivery. Do not disable TLS or repeatedly resubmit errors. |
| A service is detached after restart | Compare the saved registration and base branch to the actual checkout and original remote. Preserve local edits. Never point an old proposal at a replacement repository. |

`auth_sessions` rows survive restart/workers, while service connections, log
buffers, registrations/owners/checkouts, active jobs and active status remain
per-worker local state. Publication reservations use the Redis lock across
workers when available (single-worker falls back to the local claim on Redis
errors; multi-worker returns 503 on lock errors). Reconnect clients and check
which worker holds a registration after a restart. Check for lost work before
resubmitting. There is no durable job queue/outbox or automatic delivery
guarantee.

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
requirements and per-worker limits are documented above.

## Offline backup and restore

1. Stop all writers as above. Record the exact root, service IDs, expected
   report IDs, code and environment versions, Git refs, current checkout state,
   absolute paths and bind destinations. Keep credentials and configuration
   privately with the corresponding release. Preserve any pending healing
   evidence separately, including the original temporary directory location.
2. For SQLite, copy `data/` (including `auth.db`, `tokens.db`, `reports.db`,
   `token.key` when present, and any journal, WAL or shared-memory sidecars),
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

A `queued` response confirms scheduling. The application can exit after Git
creates the review ref and before the report records success. A pending row or
`publishing=false` after restart is insufficient reason to try again.

1. Pause work and stop the writers. Back up the stopped set. Record the service
   ID, report ID, original registration, base commit, expected review branch
   and proposal. Inspect the authorized remote read-only. If unavailable,
   leave the result unresolved. The local drill uses a disposable bare remote.
2. Compare the actual ref and commit ID against independent records. Verify
   the sole parent, base ref, exact changed paths, modes, reviewed bytes and
   preserved checkout including unrelated changes. Compare registration URL,
   base branch and the report's `publication_target`. An existing branch name
   by itself proves nothing. Never overwrite, delete or force-update it.
3. If any check fails, preserve both versions and investigate. If the branch
   is absent, recheck the original request, registration, base and proposal
   with the operator before any separately approved manual retry. A changed
   registration or proposal requires a new analysis and review.
4. If the exact commit exists and the row is stale, keep publication paused.
   There is no automatic repair endpoint. The SQLite drill models a reviewed,
   offline transaction: require the original report and service IDs, analysis
   type, pending state, empty branch, matching target and identical proposal
   JSON and count. Set `fix_status` to `pushed` and `branch_name` to the verified
   name only if exactly one row matches. Roll back on disagreement. Check the
   persisted row, the remote and report after restart. Exercise duplicate
   rejection only on a disposable fixture; never test by publishing again to
   a real repository.

See [local operations drills](DEVELOPMENT.md#operations-drills) for the
isolated commands, expected failures and workload limits.
