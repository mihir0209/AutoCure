# AutoCure runtime architecture

AutoCure has two entry points with different effects. The FastAPI application analyzes streamed logs and saves proposals for review. The local CLI runs a bounded test command around a single Python source edit. Both can use the same Python AST patcher.

## Server process

`quickstart.py` checks local dependencies, supplies defaults, then calls `main()` from [src/main.py](../src/main.py). `python src/main.py` starts the same app using direct server defaults. `src.main:app` is the ASGI entry point. `src/main_new.py` forwards older imports. The default is one application worker; H5 allows `AUTOCURE_WORKERS` 1..32 with PostgreSQL and authenticated Redis. H7 synchronizes persisted registrations, owners and local checkouts across workers through authoritative token-store reads, `registration` events and a 10-second reconciliation loop; registration creation is insert-only so duplicate cross-worker creates conflict, and clone/pull maintenance uses a Redis checkout lock with local lock/poisoning and bounded retries. Live service/dashboard sockets, active connections and in-memory log buffers remain per-worker (H5 mirrors log/dashboard/service events); H6 publication Git operations are not serialized by the checkout maintenance lock. Dashboard auth sessions are persisted in the auth database and bridged events/publication locks coordinate across workers when Redis is healthy.

| Component | Responsibility |
| --- | --- |
| `ConnectionManager` in `src/main.py` | Owns per-worker service and dashboard sockets, recent logs, local broadcasts, scheduled analysis tasks and Redis event bridge publish/subscribe helpers. |
| Auth stores in [src/auth.py](../src/auth.py) and [pg_auth.py](../src/database/pg_auth.py) | Persist users and SHA-256-hashed `auth_sessions` rows (SQLite `auth.db` or PostgreSQL `auth_sessions`) shared across restarts and workers. |
| [LogAnalyzer](../src/services/log_analyzer.py) | Extracts the exception, source frame and request context. Replay markers keep synthetic requests out of analysis. |
| [ASTService](../src/services/ast_service.py) and [ASTTraceService](../src/services/ast_trace_service.py) | Use Tree-sitter grammars to find syntax nodes, source context and references. `/api/v1/languages` lists mappings and loaded parsers. |
| [AIAnalyzer](../src/services/ai_analyzer.py) | Produces an initial diagnosis and, if eligible, proposals. Hosted providers can request more repository context. Mock mode reads the actual source with `ASTPatcher`. |
| [ConfidenceValidator](../src/services/confidence_validator.py) | Records optional HTTP replay evidence and computes the proposal threshold. [Validation details](VALIDATION_SYSTEM.md) explain the scoring. |
| [EmailService](../src/services/email_service.py) and [report store](../src/database/report_store.py) | Write and index the analysis report, then optionally deliver mail. Review tasks share the same report index. |
| [GitHubService](../src/services/github_service.py) | Clones and synchronizes repositories, fetches diffs and publishes approved changes on a new review branch. |

### Event flow

1. A sender connects to `/ws/logs/{user_id}`. A new socket replaces the previous one for that ID. Each valid JSON frame becomes a `LogEntry` associated with the URL's ID. In production the handshake requires an authenticated session (same-origin cookie or `Authorization: Bearer <session_token>`), a service ID visible to that account, and a same-host Origin when Origin is present; service sockets are bound by token hash for revocation. Trusted-local remains permissive.
2. The server keeps up to 2,000 entries per ID and broadcasts log summaries on `/ws/dashboard`. Every ten minutes it clears buffers without error-level entries. Clearing a buffer manually also requests removal of its Redis copy.
3. Actionable errors enter `analyze_error`. If a checkout exists, the source must map to a file in it. The analyzer uses available AST context and a shared conversation for diagnosis and proposal generation. An unavailable trace can leave the report with less context.
4. The report writer flushes a new HTML file before inserting its metadata. If indexing raises an error, it removes the new file. The service receives the analysis outcome over its current connection. Reports remain available after disconnection.

### Registration and checkout lifetime

Registration queues a shallow clone. Startup reloads registrations and checks existing clones. Attachment requires one `origin` fetch URL exactly matching the registration, the registered branch checked out and a readable HEAD commit. The server preserves local edits. The application and Git service share one checkout map. A clone can join the map only if its original registration is still current.

Manual analysis, branch and PR review, and publication routes capture the registration before FastAPI reads the request body. They check its identity again after reading the body or waiting for a rate limit. Removing and recreating the same ID, even with identical settings, invalidates the earlier request. Queued analyses and reviews check the registration before starting and after asynchronous steps. A webhook identifies its registration from the repository URL in the parsed payload.

Error analysis runs without Git operations. A sync request, an enabled pull schedule or a code review can refresh an attached checkout. Pulls require a clean checkout on the registered branch with a matching `origin` and use fast-forward only. A successful pull refreshes commit metadata and invalidates the repository index.

### Review branch publication

When an analysis has a checkout, the report store records `publication_target`, a SHA-256 fingerprint of the registered URL and base branch. Both SQLite and PostgreSQL add the column on startup. Existing reports and analyses without a checkout get an empty value. Their proposals stay readable and require fresh analysis before publication. The fingerprint identifies the destination. The current contents of the fetched base determine whether the edits still match.

The [explicit publication path](WORKFLOW.md#publish-a-review-branch) checks the fetch and push URLs separately. Git receives the registered URL directly for pull, fetch and push. The server builds one commit from tracked regular files in a temporary index, excluding staged, unstaged and untracked work. A lease requires the review ref to be absent. Git must report creation of that ref in its porcelain output, except that H6 checkpointed replay accepts a pre-existing ref only when it matches the expected commit candidates (tree, parent and commit-message digest) after an interrupted or racing attempt. The push disables automatic tag following.

Both publication routes reserve a stored `report_id` before sending `queued`. H5 uses a distributed Redis lock (`PUBLISH_LOCK_PREFIX` + report id, 300-second TTL renewed every 100 seconds while held, unique per-claim owner-checked release) so a second publication or deletion on any worker receives HTTP 409 until the response and background task finish; the `publishing` metadata/list flag checks local state, durable active publication jobs and the Redis lock. H6 persists an explicit publication job in `jobs` (SQLite `data/jobs.db` / PostgreSQL `jobs`) before execution, with a unique claim owner, 120-second lease, 30-second heartbeat, retry backoff (5/30/120, max 3 attempts), orphan expiry (24 hours) and lifespan/periodic recovery. A failed response cancels the owned job; cancellation/shutdown defers it; crashes leave a pending/expired job that a worker with the locally loaded registration claims and replays using checkpointed expected-commit candidates (tree, parent, message SHA-256) before pushing, so a branch already created by a racing/crashed attempt reconciles without duplicate commits or false failure. The DB stores `fix_status` and the attempted branch; broadcast/email use a persisted `notify_started` marker (at-most-once/best-effort). In single-worker mode with Redis present but failing, publication logs a warning and uses the local claim only (deferring when another local owner holds the claim); multi-worker Redis lock errors return HTTP 503 `Publication lock unavailable` or defer recovery. After acquiring, apply and delete re-fetch/revalidate under the lock to close races. Operators inspect/retry/cancel stale `jobs` rows; after an interrupted server process, check the remote branch as well as the report before forcing manual changes.

## Storage and startup

Configuration loads once per process. Set `AUTOCURE_DATA_ROOT` before importing the app. It defaults to the project root. Templates and static assets come from `src/` even with a separate data root.

### H4 bounds, webhooks and deployment hardening

`src/request_limits.py` provides pure ASGI `BodyLimitMiddleware` (request/upload byte limits; independent 413 replacement even when routes catch read errors), UTF-8 byte-limited log sanitization and outgoing dashboard frame bounds, ZIP validation (`orig_filename`+effective names, traversal/drive/UNC/empty segments/trailing-slash rules, duplicates, encrypted/symlink, entry count/file/total/ratio), webhook HMAC helper and a thread-safe local sliding-window limiter. `utils/cache.check_rate` uses Redis when healthy and falls back to the local limiter when Redis is unavailable/errors, denying on limiter failure (never fail-open); 429 responses return `{"detail":"Rate limit exceeded"}` with `Retry-After: 60` across login, uploads, analysis, production API mutations and production webhooks. Production webhooks require `GITHUB_WEBHOOK_SECRET` (503 if unset), valid `sha256=` signature (401) and `push`/`pull_request`/`ping` events (400 otherwise); trusted-local keeps optional secret/unsigned behavior. `/api/v1/logs/server` limits `limit` 1..1000 and reads only the bounded tail. Compose uses a non-root UID 10001 image, read-only rootfs, cap-drop ALL, no-new-privileges, `/tmp` tmpfs, resource limits and required Redis `REDIS_PASSWORD`/`REDISCLI_AUTH`; its service sets `AUTOCURE_WORKERS=1` by default. H4's single-container Redis password plumbing is deployment hardening; H5 adds persistent sessions, the Redis event bridge, distributed publication lock and explicit multi-worker guards. H6 adds the durable publication outbox/recovery described below; H8 extends that outbox/recovery to non-publication analysis, review, clone/sync and periodic-pull jobs, while live sockets/log buffers remain per-worker. H7 adds cross-worker registration/owner/checkout synchronization described below.

### H5 distributed sessions, event bridge and workers

SQLite `auth_sessions(token_hash PRIMARY KEY, username, expires_at REAL)` and PostgreSQL `auth_sessions(... expires_at DOUBLE PRECISION)` store only SHA-256 token hashes; raw session tokens stay in HttpOnly cookies. Login/get/delete/password/delete-user/bootstrap all use DB rows (with an H1-compatible local mirror), so restarts and workers share sessions. PostgreSQL startup serializes schema/seed on a dedicated autocommit connection holding `pg_advisory_lock(hashtext('autocure_auth_schema'))`; bootstrap uses a separate `autocure_bootstrap` advisory lock, commits the admin rotation before the fallible legacy scan, and revokes only sessions for the changed admin and newly disabled legacy usernames. Repeated/no-op startup preserves live sessions.

`src/distributed.py` provides the `autocure:events` pub/sub channel, JSON envelope `{origin, kind, payload}`, fire-and-forget publication, and atomic Redis Lua lock helpers. When Redis is connected, each lifespan starts one subscriber task that validates envelopes, skips its own `WORKER_ORIGIN`, dispatches dashboard/log/service/revocation events to local-only helpers and retries with bounded backoff (0.2..5s) on Redis errors; shutdown cancels/awaits it and closes its pubsub before `redis_service.close()`. Revocation events carry token hashes so delayed delivery never closes a newly logged-in token's socket. Dashboard log ingress broadcasts once; remote log events update only the bounded local log buffer/error flag and never re-publish, write the Redis log buffer or trigger analysis. `AUTOCURE_WORKERS` guards require PostgreSQL, non-empty `REDIS_PASSWORD` after strip and no `UVICORN_RELOAD`; multi-worker startup fails closed if Redis initialization/auth cannot produce a connected client. Per-worker live state: service/dashboard sockets, active connection counts/log buffers and in-memory notification tasks remain process-local; periodic pull ticks enqueue durable deduplicated `checkout_pull` jobs (H8) rather than pulling directly; no Redis cluster.

### H6 durable publication outbox and recovery

`src/database/job_store.py` defines SQLite (`data/jobs.db`) and PostgreSQL (`jobs`, mirrored in `schema.sql`) outbox jobs with `job_id`, `kind`, `subject_id`, `scope_key`, idempotency key, bounded JSON payload/progress/result, status (`pending/running/succeeded/failed/cancelled`), attempts/max attempts, availability, unique lease owner, lease expiry, bounded last error and timestamps. PostgreSQL schema startup serializes on `pg_advisory_lock(hashtext('autocure_job_schema'))`; `enqueue_claimed` is transactional on both backends (PG uses a dedicated non-autocommit connection and rolls back any error/conflict). Claims use atomic DB transitions (`FOR UPDATE SKIP LOCKED` on PG); lifecycle/complete/fail/defer/cancel/progress all require the unique per-claim owner token; claims can filter kind and `scope_keys` so publication jobs are only claimed by workers whose loaded `user_registrations` include the job's user_id.

`apply_fix_proposal` builds a secret-free publication payload (stored report id re-reads proposals unchanged; batch fixes retain only normalized `target_file`/`original_code`/`suggested_code`/optional string `explanation`/optional integer >=1 `line_number`) bounded by `max_request_bytes`. Validation order is report 404, pushed 409, active job 409, local claim 409, blocker 409; active-job checks and metadata/list flags use non-stale jobs plus local/Redis state (job-store outage returns 503 `Publication queue unavailable` for apply/delete, while metadata/list fall back). The route uses a fresh `claim_owner = WORKER_ORIGIN:uuid`, acquires the H5 lock with that owner, enqueues+claims the job atomically, adds the local claim owner/renewal and runs the background executor. Failures before returning the response cancel the owned job and release lock/claim/renewal; a failed send skips backgrounds and cancels the un-attempted job. Executors run a child handler + heartbeat task; `lease_lost` (heartbeat False/error or lease-fence failure) abandons without fail/defer/side effects; actual request/task cancellation defers the job pending with attempt refund; handler-originated `CancelledError` fails it terminal (live wrapper re-raises, recovery loop continues); unexpected exceptions are caught, logged by class only and retried with backoff; complete/fail are owner-checked. Side effects require a lease fence and a persisted `notify_started` progress marker; success broadcasts/emails and failure broadcasts only (no failure email), never duplicating on replay and accepting lost notifications on crash.

A lifespan worker loop expires orphans/out-of-scope exhausted leases, claims eligible jobs and recovers pending/expired running jobs. Stored-report recovery checks local claim ownership first, acquires the distributed lock with the unique claim owner (single-worker Redis errors fall back to local-claim-only; multi-worker errors/lock contention defer with attempt refund) and runs the same executor. `GitHubService.publish_fixes` checkpoints expected commit identity (`tree`, first `parent`, SHA-256 of Git `%B` commit message) in a candidate list before push; replay/reconciliation never uses shared `FETCH_HEAD` (fetches exact SHA or a unique temporary ref with `--no-write-fetch-head`, removed in finally), parses exact `ls-remote` refnames, compares Git-derived fields against any candidate and preserves origin/checkout identity, so base-branch advancement or a racing push still reconciles to success. H8 extends the same outbox/recovery to non-publication jobs (automatic/manual analysis, branch/PR/commit reviews, explicit clone/sync and periodic pulls); live sockets/log buffers remain per-worker and there is no Redis cluster.

### H7 cross-worker registration and checkout synchronization

SQLite/PostgreSQL token stores add insert-only `create_registration` (existing `save_registration` remains upsert), so `POST /api/v1/register` returns 409 across workers without overwriting a row a stale worker has not yet seen; `DELETE /api/v1/user/{user_id}` is authoritative against the shared store. Local registration create/delete and remote sync/reconciliation serialize under a loop-local registration state lock that is reset per lifespan/fixture; successful local create unconditionally captures any stale local service socket and clears old log buffers/error flags before closing outside the lock. Successful register/delete publish secret-free `registration` events `{action, user_id}` on `autocure:events`; receivers validate payloads, read the authoritative shared store, replace identity on changes, preserve repo mapping/socket/log buffers only for token/email/notification/owner-only updates with unchanged URL/base/created_at, close stale sockets and clear buffers for other changes/deletes, and never infer deletion from store errors. Malformed post-read rows and corrupt-token/snapshot read errors log class/field-only warnings and leave local state unchanged. A multi-worker lifecycle task polls shared registrations every 10 seconds (`REGISTRATION_SYNC_SECONDS`) for missed events, removes absent rows, applies changed rows and schedules checkout attachment.

Checkout clone/pull maintenance uses `_checkout_lock`: a per-user local `asyncio.Lock` (bounded wait, reference-counted with pruning and poisoned tombstones retained until shutdown) plus Redis `autocure:checkout:<user_id>` lock (300-second TTL, 100-second renewal, unique owner, owner-checked release); multi-worker Redis errors/busy wait skip/defer fail-closed, single-worker Redis errors fall back to local lock only. Checkout operations run in holder tasks shielded from caller cancellation; cancellation after grant leaves the Redis lock to TTL and poisons the local tombstone, while worker shutdown cancels/awaits sync, attachment and holder tasks and clears maps. Attachment coalesces one latest-registration task per user (R1 pending -> R2 replaces work), deferred/busy outcomes retry after `CHECKOUT_ATTACH_DEFER_SECONDS` without consuming attempts, and real failures get at most 3 attempts with `CHECKOUT_ATTACH_RETRY_DELAYS` backoff/reset on registration change or manual `/sync`. Initial register/sync attempts keep baseline awaited ASGI timing through H8 durable `checkout_attach`/`checkout_pull` jobs (see H8 below); H7 local coalescing remains for registration-event/reconciliation scheduling, startup attach and review checkout fallback. `_review_changes` continues baseline no-repo fallback. H6 publication Git operations are deliberately outside this lock: publication uses the per-report H6 lock and temporary staging, so pull/attach or another report's publication may overlap with Git-lock contention; operators retry/reconcile as needed. Live sockets/log buffers/active connection state remain per-worker.

### H8 durable non-publication jobs

`src/main.py` reuses the H6 SQLite/PostgreSQL `jobs` outbox and recovery worker for `analyze_log`, `review_branch`, `review_pr`, `review_commit`, `checkout_attach` and `checkout_pull` (publication `publish_review` remains unchanged). Registered jobs use `scope_key = user_id`; unregistered WebSocket analysis uses `scope_key = ''` and is claimable by any worker, while publication and empty-scope claims remain guarded by the generalized H6 scope filter. Payloads are bounded/normalized strictly at triggers and stored reads, contain only allowlisted fields (no registration credentials/session tokens/email), and `subject_id`/webhook idempotency keys store hashes/counts rather than raw input. Every H8 trigger enqueues-and-claims with a unique `WORKER_ORIGIN:uuid` owner and schedules the live executor only for that owner; crash/response aborts leave a running job whose lease expires and is recovered by the lifespan worker.

Handlers validate the 64-hex registration target against the current local registration before work, pass only the captured object to H7/AI helpers, re-check identity at every side-effect checkpoint, and remain safe against in-flight replacement (`registration_changed`/`registration_replaced`). Review and analysis jobs derive their report ID from `sha256(job_id)[:12]`; existing matching reports resume completed with no duplicate AI/GitHub/notification side effects, while wrong-user/type report-ID collisions fail non-retryably with `Report ID conflict`. `_save_report`/`_save_review`/`save_html_report` reuse matching rows and reject conflicts; the email-service save log is report-ID-only. Deferred checkout work raises `JobDeferred`, refunds attempts via `store.defer`, and becomes a bounded retryable failure (`Job deferral timeout`) once past `JOB_DEFER_TIMEOUT_SECONDS`, eventually terminal with that static error. Executor result handling treats non-publication `completed`/`skipped` as succeeded, `failed` as static `Job failed`, invalid results as `Invalid job result`, and retryable/unexpected failures with per-kind delays. Confirmed registration/sync clone failures, periodic pull buckets and review/analysis triggers use static/class-only logs; WebSocket enqueue failures send static `analysis_failed`. H8 leaves H6 publication result/lock semantics and H7 synchronization guarantees intact.

### H3 encrypted token storage and key management

`src/token_crypto.py` uses Fernet/MultiFernet (`enc:v1:` prefix, randomized authenticated ciphertext) for repository/access tokens in SQLite `registrations.repo_token` and PostgreSQL `token_registrations.repo_token`. Writes encrypt non-empty tokens; empty tokens remain empty and do not resolve a key. Legacy Base64 rows are decoded and re-saved as `enc:v1:` in the same read transaction/cursor before returning; malformed/tampered/wrong-key rows raise generic `TokenCryptoError` and fail closed (startup `_load_registrations()` fails before serving; auth/report files stay intact). Production `AUTOCURE_TOKEN_KEY` is required and validated at config load (startup config error before files); trusted-local uses that env override or lazily creates `data/token.key` (mode 0600 best effort) atomically with cleanup/race handling. `AUTOCURE_TOKEN_KEY_PREVIOUS` (comma-separated) enables rotation: decrypt with primary/previous keys, new writes use primary; validate all keys before key creation. Config secret fields use `repr=False` and errors never echo keys/tokens. Active rows and DB-only dumps are protected without the key; full trusted-local data-root backups include `data/token.key` and must be protected as credentials. Legacy migration bytes can persist in WAL/free pages/dead tuples until offline checkpoint/VACUUM maintenance. H3 does not add H4 bounds/rate limits/webhooks; H5 later adds persistent sessions, the Redis event bridge/publication lock and multi-worker guards; H6 adds the durable publication outbox/recovery while other jobs and sockets remain per-worker/ephemeral; H8 later moves non-publication jobs onto the same durable outbox.

### H2b production access control and CSRF/CORS

In `production` profile, `SecurityMiddleware` runs inside CORS and before route handlers: CSRF cookie bootstrap and double-submit validation (`X-CSRF-Token` header; hidden `csrf_token` form field for login), production `/signup` and docs/OpenAPI 404s, session authentication from the `session_token` cookie, admin-only default-deny mutation policy, service/report ownership via non-empty owner matching (`owner` non-empty and `uid == username` or `owner == username`; legacy empty-owner services hidden from viewers), and JSON 401/403/404 failures without leaking credentials or report contents. Report list/stats and logs/connections/summary/status/repos endpoints scope to `_visible_user_ids` for production viewers; Reports/Logs templates use backend scoping only in production while trusted-local keeps the per-user filter. `_get_user` uses middleware `request.state.user` in production (fails closed) and cookie lookup in trusted-local.

Production cookies are host-only `HttpOnly; SameSite=lax; Path=/` with `Secure` by default (`AUTOCURE_COOKIE_SECURE=0` is an explicit local HTTP-testing override); login, signup and logout share set/clear helpers. Production logout is a CSRF-protected `POST /logout` HTML form (duplicate/missing/bad form tokens rejected 403; GET returns 405), and revocation closes both dashboard and service-log sockets bound to session token hashes. Production CORS defaults to same-origin (no cross-origin origins); `CORS_ORIGINS` must list explicit origins and wildcards fail startup. Admin-only viewer provisioning is `POST /api/v1/users` / `DELETE /api/v1/users/{username}` (reserved `admin`, sessions revoked on delete). Dashboard `/ws/dashboard` in production is admin-only, verifies session cookie and Origin when present, and closes bound sockets on logout/login rotation/deletion; production `/ws/logs/{user_id}` verifies authenticated session cookie or `Authorization: Bearer <session_token>`, registered/visible service ownership and Origin before accepting, binds sockets to session token hashes, and closes them on revocation. `/visualizer` validates `?repo=` identifiers, JSON-escapes injected values, enforces production viewer visibility, and injects a same-origin CSRF-safe fetch wrapper before the module bundle. The React visualizer and dashboard `api()` helper add `X-CSRF-Token`. Trusted-local retains permissive API/WebSocket behavior, wildcard CORS, signup/viewer creation and no CSRF requirement. H2b does not encrypt repository tokens (H3) or bound requests/uploads/rate limits/webhooks (H4); H5 later adds DB-persisted sessions, Redis revocation/event bridging and multi-worker guards; H7 adds cross-worker registration/owner/checkout sync while live sockets/logs remain per-worker; H9 secures production `/ws/logs/{user_id}` with session/ownership/Origin checks and token-hash service-socket revocation, and replaces GET `/logout` with a CSRF-protected POST form (trusted-local remains permissive).

### Runtime profiles and H2a startup guard

`AUTOCURE_PROFILE` is `production` by default and accepts only `production` or `trusted-local`. Quickstart sets `trusted-local` if unset; explicit production is preserved. `runtime_profile.validate_profile_settings` runs before logger/services/database/auth/template imports: invalid profile, host/truth flags, non-loopback production bind without `AUTOCURE_BIND_NON_LOOPBACK=1`, or missing/weak bootstrap credentials fail with `AutoCure configuration error:` before log/data/report/auth files or listeners are created. `trusted-local` requires a loopback host (`127.0.0.1`, `::1`, `localhost`) except exact `SERVER_HOST=0.0.0.0` with `AUTOCURE_TRUSTED_LOCAL_CONTAINER=1` for Compose.

Production requires `AUTOCURE_BOOTSTRAP_ADMIN_USERNAME` (default `admin`, 3–64 `[A-Za-z0-9_.-]`) and `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD` (12–256 chars, case-insensitive different from username). After validation, auth-manager construction and `ensure_production_bootstrap` run in one guarded block before app/listener creation; DB/connection/bootstrap errors produce `AutoCure bootstrap error: <ClassName>` exit 1 with no exception detail or credentials. Bootstrap creates/rotates the named admin (H1 formatted hash), disables other enabled rows whose password verifies as their username, and (H5) revokes sessions only for the changed admin and newly disabled legacy usernames; an idempotent no-op startup preserves sessions. The admin rotation/session revocation is committed before the fallible legacy scan, so a scan failure leaves the rotated admin committed while legacy rows remain active. Production registrations and `/signup` do not create viewer accounts (public signup returns 404); H2b adds admin-only viewer provisioning, production authentication/ownership, API/WebSocket authorization, CSRF and CORS controls. Trusted-local keeps admin/admin seeding, signup and automatic viewer creation.

The `users`/`auth_users` schema gains additive `disabled` (`0`/`false` default); legacy rows migrate active, disabled rows cannot log in, `list_users`/`get_user_by_username` expose `disabled`, and missing-column fake rows are treated active. Changing bootstrap username leaves the previous admin row active with its prior password and role until manually removed; partial bootstrap failure may leave the admin rotated while legacy rows remain active. Back up `auth.db`/`auth_users` before upgrades; rolling back H2a to H1 requires restoring a pre-H2a backup because H1 ignores `disabled` and bootstrap enforcement.

H2a originally left the login admin hint/signup markup and wildcard CORS warnings; H2b removes the hint, hides signup in production, enforces production auth/CSRF/CORS/docs policy and viewer provisioning, while validators still warn for default JWT/DB-encryption secrets/missing provider keys and Compose remains explicitly trusted-local rather than production.

| Data | SQLite under `data/` | PostgreSQL table |
| --- | --- | --- |
| Dashboard accounts | `auth.db` | `auth_users` |
| Service registrations, owners and repository tokens | `tokens.db` | `token_registrations` |
| Report metadata, proposals and publication outcomes | `reports.db` | `store_reports` |
| Durable outbox jobs | `jobs.db` | `jobs` |

### Dashboard authentication and sessions

Dashboard accounts use PBKDF2-HMAC-SHA256 password hashes in the versioned
format `pbkdf2_sha256$600000$salt$digest`. Successful login transparently
upgrades legacy 120,000-iteration bare-hex rows to the formatted hash and salt;
malformed or unsupported hash formats are rejected. H5 persists sessions as
SHA-256 token hashes in SQLite/PostgreSQL `auth_sessions` rows with an absolute
eight-hour TTL (`28800` seconds), shared across restarts and workers; raw tokens
live only in HttpOnly cookies (an in-process mirror exists only for H1
compatibility and is pruned on expire/delete). Successful login/signup revokes
only prior sessions for that account, and logout, password change, user deletion
and scoped bootstrap changes revoke affected sessions; revocation events carry
token hashes so delayed Redis delivery cannot close a new login's socket.

Old pre-H1 code cannot verify formatted hashes. There is no in-place downgrade;
back up `auth.db` or `auth_users` before upgrading and restore that backup if
code must be rolled back.

Both backends use the filesystem for `reports/` HTML, `repos/` checkouts, `logs/` and `temp/`. Back up the report files along with the database. The report index stores absolute paths. Registration removal drops the mapping and disconnects the active client. It does not erase past reports or the checkout.

For PostgreSQL, create a database, select `DB_TYPE=postgres` and set `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD` and `DB_NAME`. The four stores initialize their own tables. [schema.sql](../src/database/schema.sql) also defines tables for the wider data model. Compose runs that script when creating a fresh PostgreSQL volume. It is not a migration to rerun on an existing database.

The server allows two seconds to initialize Redis and can proceed without it in single-worker mode; cache lookups miss, the event bridge stays off and rate limiting falls back to a bounded local sliding window. With `AUTOCURE_WORKERS>1`, startup requires PostgreSQL and authenticated Redis and fails closed if Redis initialization/auth does not yield a connected client. Redis supports cache lookups, recent log copies, distributed rate limits, the H5 `autocure:events` event bridge (origin-filtered dashboard/log/service/revocation/registration events) and distributed publication/checkout locks with TTL renewal. SQLite or PostgreSQL holds the durable application records (including `auth_sessions` and `jobs`). The FastAPI lifespan cancels/awaits owned tasks including registration sync, checkout attachment/holder tasks, the Redis subscriber and publication recovery worker, clears live per-worker connection state/local publication claim maps/checkout lock state and closes Redis on shutdown. Registration/owner/checkout readiness converges across workers through H7; publication and non-publication outbox jobs survive restarts and are recovered by eligible workers; live notifications remain best-effort.

### Docker Compose

For a **fresh, trusted-local** [Compose project](../docker-compose.yml), copy
[.env.example](../.env.example) to `.env`, set a nonempty `DB_PASSWORD` and run
`docker compose up --build --wait`. Keep `.env` private. Shell values take
precedence over the file. The app and PostgreSQL 16 share `DB_NAME`, `DB_USER`
and `DB_PASSWORD`. The app requires nonempty `REDIS_PASSWORD` and uses the
packaged Redis 7.4 on database 0 with `--requirepass`/`REDISCLI_AUTH`
authentication. Neither dependency publishes a host port. The dashboard listens on
`127.0.0.1:9292` on the host. When changing `AUTOCURE_HOST_PORT`, update
`PUBLIC_URL` too. Use a current Docker Engine (28 or newer) for loopback port
isolation. Anyone with access to this host or network of containers must be
trusted. The image runs as non-root UID/GID 10001, Compose uses a read-only
root filesystem, drops capabilities, enables `no-new-privileges`, mounts a
bounded `/tmp` tmpfs and requires `REDIS_PASSWORD` with Redis `--requirepass`
authentication; it runs a single Python worker by default (`AUTOCURE_WORKERS=1`;
multi-worker requires PostgreSQL, authenticated Redis and `UVICORN_RELOAD=false`;
registrations/owners/checkouts synchronize through H7, while live sockets/log
buffers and publication-vs-checkout Git contention remain as documented above). Bind data
directories must be writable by UID 10001 (`chown -R 10001:10001`).

Compose waits for both services to become healthy. The app entrypoint requires
a real `SELECT 1` and Redis `PING` before launching. The container health check
repeats these operations and checks HTTP liveness. An outage can mark a running
container unhealthy; this alone does not cause Compose to restart it. Use
`docker compose stop` for a graceful shutdown. See the [verification
scope](VALIDATION_SYSTEM.md#verification-scope) for the limits of these checks.

#### Upgrading an existing project

1. Before replacing anything, record the current project name (`docker compose ls`),
   Compose files, image IDs, private settings, named volumes and actual source
   and destination of every bind. Retain the old images under local rollback
   tags. Stop new work, allow writes to finish and stop the old stack. Preserve
   a consistent offline backup of PostgreSQL, Redis and all five binds together.
   Keep the backup private; it includes credentials and source. Verify a copy
   can be restored into separate storage before upgrading.
2. Use the **same project name** (`docker compose -p NAME ...`), project
   directory and database credentials. Changing `.env` does not change a role
   password in an existing volume. Confirm the existing database and both
   volumes before startup. Do not replay the first-run SQL. Refer to services
   by Compose service name; container names are now project-specific.
3. Confirm `logs`, `temp`, `repos`, `data` and `reports` map to the original
   directories under `/app` inside the container. The standard stack fixes
   `AUTOCURE_DATA_ROOT=/app`. If your previous root was different, **stop**
   until you have explicitly restored the original absolute paths and root via
   a reviewed local override. Stored report filenames include the full path.
4. Check each existing checkout as the image user in a disposable copy:
   `docker compose run --rm --no-deps --entrypoint git autocure -C /app/repos/USER/REPO status`.
   Resolve ownership differences on the copy first. The image no longer marks
   all repositories safe. A green health check cannot confirm checkout access.
5. Bring up the replacement stack and verify an old login, registration,
   checkout, report and its HTML. For rollback, stop the new stack, restore
   the saved images and configuration with the same project name. In a private
   copy of the previous configuration **replace** the old all-interface port
   mapping with `127.0.0.1:9292:9292`. Inspect `docker compose config` locally
   before startup; confirm that only the app publishes a port, on loopback.
   Never share the resolved output: it contains credentials. Start against
   restored copies of the complete pre-upgrade snapshot. Preserve the
   newer state separately for reconciliation. Never run `down --volumes` on a
   project with user data.

## Local verification

[autocure.py](../autocure.py) dispatches to [healing/cli.py](../src/healing/cli.py). `ASTPatcher` selects an exact Python expression and compiles the candidate. `RegressionVerifier` runs the command inside a `PatchTransaction` under a workspace lease. The transaction records the original bytes and a manifest outside the checkout, checks the target again before replacing it, and verifies the final state. It can preserve recovery evidence if it cannot safely finalize.

Tests run as the caller. Linux uses a child subreaper and Windows uses a Job Object. Both must establish that descendants have stopped before the transaction can certify its final state. The CLI does not require a dashboard, an AI provider or Git publication. See the [healing contract](HEALING.md) for exact modes and limits.
