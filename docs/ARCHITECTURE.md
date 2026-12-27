# AutoCure runtime architecture

AutoCure has two entry points with different effects. The FastAPI application analyzes streamed logs and saves proposals for review. The local CLI runs a bounded test command around a single Python source edit. Both can use the same Python AST patcher.

## Server process

`quickstart.py` checks local dependencies, supplies defaults, then calls `main()` from [src/main.py](../src/main.py). `python src/main.py` starts the same app using direct server defaults. `src.main:app` is the ASGI entry point. `src/main_new.py` forwards older imports. Run one application worker because active sockets, recent logs, dashboard sessions and background tasks live in that process.

| Component | Responsibility |
| --- | --- |
| `ConnectionManager` in `src/main.py` | Owns service and dashboard sockets, recent logs, broadcasts and scheduled analysis tasks. |
| [LogAnalyzer](../src/services/log_analyzer.py) | Extracts the exception, source frame and request context. Replay markers keep synthetic requests out of analysis. |
| [ASTService](../src/services/ast_service.py) and [ASTTraceService](../src/services/ast_trace_service.py) | Use Tree-sitter grammars to find syntax nodes, source context and references. `/api/v1/languages` lists mappings and loaded parsers. |
| [AIAnalyzer](../src/services/ai_analyzer.py) | Produces an initial diagnosis and, if eligible, proposals. Hosted providers can request more repository context. Mock mode reads the actual source with `ASTPatcher`. |
| [ConfidenceValidator](../src/services/confidence_validator.py) | Records optional HTTP replay evidence and computes the proposal threshold. [Validation details](VALIDATION_SYSTEM.md) explain the scoring. |
| [EmailService](../src/services/email_service.py) and [report store](../src/database/report_store.py) | Write and index the analysis report, then optionally deliver mail. Review tasks share the same report index. |
| [GitHubService](../src/services/github_service.py) | Clones and synchronizes repositories, fetches diffs and publishes approved changes on a new review branch. |

### Event flow

1. A sender connects to `/ws/logs/{user_id}`. A new socket replaces the previous one for that ID. Each valid JSON frame becomes a `LogEntry` associated with the URL's ID.
2. The server keeps up to 2,000 entries per ID and broadcasts log summaries on `/ws/dashboard`. Every ten minutes it clears buffers without error-level entries. Clearing a buffer manually also requests removal of its Redis copy.
3. Actionable errors enter `analyze_error`. If a checkout exists, the source must map to a file in it. The analyzer uses available AST context and a shared conversation for diagnosis and proposal generation. An unavailable trace can leave the report with less context.
4. The report writer flushes a new HTML file before inserting its metadata. If indexing raises an error, it removes the new file. The service receives the analysis outcome over its current connection. Reports remain available after disconnection.

### Registration and checkout lifetime

Registration queues a shallow clone. Startup reloads registrations and checks existing clones. Attachment requires one `origin` fetch URL exactly matching the registration, the registered branch checked out and a readable HEAD commit. The server preserves local edits. The application and Git service share one checkout map. A clone can join the map only if its original registration is still current.

Manual analysis, branch and PR review, and publication routes capture the registration before FastAPI reads the request body. They check its identity again after reading the body or waiting for a rate limit. Removing and recreating the same ID, even with identical settings, invalidates the earlier request. Queued analyses and reviews check the registration before starting and after asynchronous steps. A webhook identifies its registration from the repository URL in the parsed payload.

Error analysis runs without Git operations. A sync request, an enabled pull schedule or a code review can refresh an attached checkout. Pulls require a clean checkout on the registered branch with a matching `origin` and use fast-forward only. A successful pull refreshes commit metadata and invalidates the repository index.

### Review branch publication

When an analysis has a checkout, the report store records `publication_target`, a SHA-256 fingerprint of the registered URL and base branch. Both SQLite and PostgreSQL add the column on startup. Existing reports and analyses without a checkout get an empty value. Their proposals stay readable and require fresh analysis before publication. The fingerprint identifies the destination. The current contents of the fetched base determine whether the edits still match.

The [explicit publication path](WORKFLOW.md#publish-a-review-branch) checks the fetch and push URLs separately. Git receives the registered URL directly for pull, fetch and push. The server builds one commit from tracked regular files in a temporary index, excluding staged, unstaged and untracked work. A lease requires the review ref to be absent. Git must report creation of that ref in its porcelain output. The push disables automatic tag following.

Both publication routes reserve a stored `report_id` on the application event loop before sending `queued`. A second publication or deletion of that report receives HTTP 409 until the response and its background task finish. The `publishing` flag reflects this reservation in one worker. A failed response or cancellation releases it. The database stores `fix_status` and the attempted branch. After an interrupted server process, check the remote branch as well as the report before retrying.

## Storage and startup

Configuration loads once per process. Set `AUTOCURE_DATA_ROOT` before importing the app. It defaults to the project root. Templates and static assets come from `src/` even with a separate data root.

### H4 bounds, webhooks and deployment hardening

`src/request_limits.py` provides pure ASGI `BodyLimitMiddleware` (request/upload byte limits; independent 413 replacement even when routes catch read errors), UTF-8 byte-limited log sanitization and outgoing dashboard frame bounds, ZIP validation (`orig_filename`+effective names, traversal/drive/UNC/empty segments/trailing-slash rules, duplicates, encrypted/symlink, entry count/file/total/ratio), webhook HMAC helper and a thread-safe local sliding-window limiter. `utils/cache.check_rate` uses Redis when healthy and falls back to the local limiter when Redis is unavailable/errors, denying on limiter failure (never fail-open); 429 responses return `{"detail":"Rate limit exceeded"}` with `Retry-After: 60` across login, uploads, analysis, production API mutations and production webhooks. Production webhooks require `GITHUB_WEBHOOK_SECRET` (503 if unset), valid `sha256=` signature (401) and `push`/`pull_request`/`ping` events (400 otherwise); trusted-local keeps optional secret/unsigned behavior. `/api/v1/logs/server` limits `limit` 1..1000 and reads only the bounded tail. Compose uses a non-root UID 10001 image, read-only rootfs, cap-drop ALL, no-new-privileges, `/tmp` tmpfs, resource limits and required Redis `REDIS_PASSWORD`/`REDISCLI_AUTH`; H4's single-container Redis password plumbing is deployment hardening, while H5 owns distributed authenticated Redis/multi-worker sessions/jobs/sockets. H4 does not distribute sessions/jobs/sockets (H5).

### H3 encrypted token storage and key management

`src/token_crypto.py` uses Fernet/MultiFernet (`enc:v1:` prefix, randomized authenticated ciphertext) for repository/access tokens in SQLite `registrations.repo_token` and PostgreSQL `token_registrations.repo_token`. Writes encrypt non-empty tokens; empty tokens remain empty and do not resolve a key. Legacy Base64 rows are decoded and re-saved as `enc:v1:` in the same read transaction/cursor before returning; malformed/tampered/wrong-key rows raise generic `TokenCryptoError` and fail closed (startup `_load_registrations()` fails before serving; auth/report files stay intact). Production `AUTOCURE_TOKEN_KEY` is required and validated at config load (startup config error before files); trusted-local uses that env override or lazily creates `data/token.key` (mode 0600 best effort) atomically with cleanup/race handling. `AUTOCURE_TOKEN_KEY_PREVIOUS` (comma-separated) enables rotation: decrypt with primary/previous keys, new writes use primary; validate all keys before key creation. Config secret fields use `repr=False` and errors never echo keys/tokens. Active rows and DB-only dumps are protected without the key; full trusted-local data-root backups include `data/token.key` and must be protected as credentials. Legacy migration bytes can persist in WAL/free pages/dead tuples until offline checkpoint/VACUUM maintenance. H3 does not add H4 bounds/rate limits/webhooks or H5 distributed sessions/sockets.

### H2b production access control and CSRF/CORS

In `production` profile, `SecurityMiddleware` runs inside CORS and before route handlers: CSRF cookie bootstrap and double-submit validation (`X-CSRF-Token` header; hidden `csrf_token` form field for login), production `/signup` and docs/OpenAPI 404s, session authentication from the `session_token` cookie, admin-only default-deny mutation policy, service/report ownership via non-empty owner matching (`owner` non-empty and `uid == username` or `owner == username`; legacy empty-owner services hidden from viewers), and JSON 401/403/404 failures without leaking credentials or report contents. Report list/stats and logs/connections/summary/status/repos endpoints scope to `_visible_user_ids` for production viewers; Reports/Logs templates use backend scoping only in production while trusted-local keeps the per-user filter. `_get_user` uses middleware `request.state.user` in production (fails closed) and cookie lookup in trusted-local.

Production cookies are host-only `HttpOnly; SameSite=lax; Path=/` with `Secure` by default (`AUTOCURE_COOKIE_SECURE=0` is an explicit local HTTP-testing override); login, signup and logout share set/clear helpers. Production CORS defaults to same-origin (no cross-origin origins); `CORS_ORIGINS` must list explicit origins and wildcards fail startup. Admin-only viewer provisioning is `POST /api/v1/users` / `DELETE /api/v1/users/{username}` (reserved `admin`, sessions revoked on delete). Dashboard `/ws/dashboard` in production is admin-only, verifies session cookie and Origin when present, and closes bound sockets on logout/login rotation/deletion. `/visualizer` validates `?repo=` identifiers, JSON-escapes injected values, enforces production viewer visibility, and injects a same-origin CSRF-safe fetch wrapper before the module bundle. The React visualizer and dashboard `api()` helper add `X-CSRF-Token`. Trusted-local retains permissive API/WebSocket behavior, wildcard CORS, signup/viewer creation and no CSRF requirement. H2b does not encrypt repository tokens (H3), bound requests/uploads/rate limits/webhooks (H4), or distribute sessions/jobs/sockets (H5); `/ws/logs/{user_id}` remains a trusted-network service endpoint and `GET /logout` is a documented forced-logout residual.

### Runtime profiles and H2a startup guard

`AUTOCURE_PROFILE` is `production` by default and accepts only `production` or `trusted-local`. Quickstart sets `trusted-local` if unset; explicit production is preserved. `runtime_profile.validate_profile_settings` runs before logger/services/database/auth/template imports: invalid profile, host/truth flags, non-loopback production bind without `AUTOCURE_BIND_NON_LOOPBACK=1`, or missing/weak bootstrap credentials fail with `AutoCure configuration error:` before log/data/report/auth files or listeners are created. `trusted-local` requires a loopback host (`127.0.0.1`, `::1`, `localhost`) except exact `SERVER_HOST=0.0.0.0` with `AUTOCURE_TRUSTED_LOCAL_CONTAINER=1` for Compose.

Production requires `AUTOCURE_BOOTSTRAP_ADMIN_USERNAME` (default `admin`, 3–64 `[A-Za-z0-9_.-]`) and `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD` (12–256 chars, case-insensitive different from username). After validation, auth-manager construction and `ensure_production_bootstrap` run in one guarded block before app/listener creation; DB/connection/bootstrap errors produce `AutoCure bootstrap error: <ClassName>` exit 1 with no exception detail or credentials. Bootstrap creates/rotates the named admin (H1 formatted hash), clears sessions and disables other rows whose password verifies as their username; other rows remain. Production registrations and `/signup` do not create viewer accounts (public signup returns 404); H2b adds admin-only viewer provisioning, production authentication/ownership, API/WebSocket authorization, CSRF and CORS controls. Trusted-local keeps admin/admin seeding, signup and automatic viewer creation.

The `users`/`auth_users` schema gains additive `disabled` (`0`/`false` default); legacy rows migrate active, disabled rows cannot log in, `list_users`/`get_user_by_username` expose `disabled`, and missing-column fake rows are treated active. Changing bootstrap username leaves the previous admin row active with its prior password and role until manually removed; partial bootstrap failure may leave the admin rotated while legacy rows remain active. Back up `auth.db`/`auth_users` before upgrades; rolling back H2a to H1 requires restoring a pre-H2a backup because H1 ignores `disabled` and bootstrap enforcement.

H2a originally left the login admin hint/signup markup and wildcard CORS warnings; H2b removes the hint, hides signup in production, enforces production auth/CSRF/CORS/docs policy and viewer provisioning, while validators still warn for default JWT/DB-encryption secrets/missing provider keys and Compose remains explicitly trusted-local rather than production.

| Data | SQLite under `data/` | PostgreSQL table |
| --- | --- | --- |
| Dashboard accounts | `auth.db` | `auth_users` |
| Service registrations, owners and repository tokens | `tokens.db` | `token_registrations` |
| Report metadata, proposals and publication outcomes | `reports.db` | `store_reports` |

### Dashboard authentication and sessions

Dashboard accounts use PBKDF2-HMAC-SHA256 password hashes in the versioned
format `pbkdf2_sha256$600000$salt$digest`. Successful login transparently
upgrades legacy 120,000-iteration bare-hex rows to the formatted hash and salt;
malformed or unsupported hash formats are rejected. Sessions are random opaque
tokens held only in process memory with an absolute eight-hour TTL (`28800`
seconds), so a server restart logs all dashboard users out. Successful
login/signup invalidates all prior sessions for that account, and logout,
password change and user deletion also invalidate affected sessions.

Old pre-H1 code cannot verify formatted hashes. There is no in-place downgrade;
back up `auth.db` or `auth_users` before upgrading and restore that backup if
code must be rolled back.

Both backends use the filesystem for `reports/` HTML, `repos/` checkouts, `logs/` and `temp/`. Back up the report files along with the database. The report index stores absolute paths. Registration removal drops the mapping and disconnects the active client. It does not erase past reports or the checkout.

For PostgreSQL, create a database, select `DB_TYPE=postgres` and set `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD` and `DB_NAME`. The three stores initialize their own tables. [schema.sql](../src/database/schema.sql) also defines tables for the wider data model. Compose runs that script when creating a fresh PostgreSQL volume. It is not a migration to rerun on an existing database.

The server allows two seconds to initialize Redis and can proceed without it; cache lookups miss and rate limiting falls back to a bounded local sliding window. Redis supports cache lookups, recent log copies and distributed rate limits. SQLite or PostgreSQL holds the durable application records. The FastAPI lifespan cancels owned tasks, clears live connection state and closes Redis on shutdown. In-process jobs have no durable queue (H5).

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
authentication; it runs a single Python worker (multi-worker is H5). Bind data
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
