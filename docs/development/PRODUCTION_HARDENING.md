# Production hardening roadmap

Phase H1 is committed locally as `ec8e1d0847e422587e4d5e157c857b719f89d36d`
(tree `a58fc448ade7b48abd6e41ccb0f39b71cd381da1`), H2a as
`8428d96e7da702d478f5d0e557876ecfa35e6764` (tree
`e81f3b10914678f6c9734a65b1d9dba7a70f7f64`), H2b as
`c3778e9090ca1059db4aff4002509709b604cb24` (tree
`c76b0593b7294c44addfe937e4b84c39a70ac8de`), H3 as
`64ae9b9220d64a2dfc8b7222f83732a6abb290dd` (tree
`80375cfc422b4118b825e01d0af0ddde364447d9`), H4 as
`9b2e1bf85b92abb7da7b04335b1582a95d42d165` (tree
`cfc52a938eac58e282783bcb884e3fe8f4ce09a9`), H5 is committed locally as
`5d9f9425b0a72f8d4f85137ccfdb667998b02388` (tree
`2ae6d930b8a49728d0fcdc4d2ed3bf124907feb3`), H6 is committed locally as
`a689b8e25fb5b662c370ae1103b75bf9940ba4a1` (tree
`8514921f276c55d822ee4baa2c6b21c654310764`), H7 is committed locally as
`9ee1deda1429eec4c30611e78e25a465f7c21074` (tree
`2564a86bf93b69473df67b3115972ccc6e7a397f`) per
[H7_DISTRIBUTED_STATE](H7_DISTRIBUTED_STATE.md), H8 as
`42ee5e4b9c1a6b549832ae1bfd44ea9a160e6e68` (tree
`a85c1b52601d8e3e71c62323e0de39a8238406da`) per
[H8_DURABLE_JOBS](H8_DURABLE_JOBS.md), H9 as
`ab0923686a468630f5df5431025a466c27ca79b4` (tree
`2afa1803786f68e22f5a44ae6b2abf68d50d9a5c`) per
[H9_SECURITY_RESIDUALS](H9_SECURITY_RESIDUALS.md), H10 as
`74acc3773d247c6e6cc073c923e910b754faa709` (tree
`45193a28a743a6850da3369cd16a6886cae7afe0`) per
[H10_SERVICE_TOKENS](H10_SERVICE_TOKENS.md), and H11 as
`f21636331329cec4060cd2143600e8c12444b356` (tree
`0268ae87ea47231e5d0c8e551e2918cc9c723088`) per
[H11_LIVE_STATE](H11_LIVE_STATE.md). H7 added cross-worker
registration/owner/checkout synchronization via authoritative token-store
events, reconciliation and checkout maintenance locks; H8 added durable
SQLite/PostgreSQL non-publication jobs for analysis, branch/PR/commit review,
explicit clone/sync and periodic pulls; H9 closed log WS/logout residuals, H10
added hash-only service ingestion tokens, and H11 added cross-worker live
service-socket leases and durable log buffers.
H6 added the durable SQLite/PostgreSQL publication outbox,
lease/heartbeat/recovery, active-job visibility and checkpointed
replay-idempotent Git branch publication. H5 added persistent hashed DB
sessions, scoped bootstrap revocation, the Redis event bridge, distributed
publication lock and explicit multi-worker guards. The completed trusted-local
roadmap is in [ROADMAP](ROADMAP.md). These phases are bounded security
checkpoints, not production-readiness claims; H8 extends durable recovery to
non-publication jobs; H11 later adds Redis live service-socket leases/status
and durable log buffers while dashboard sockets/local fallback remain
per-worker, and publication Git work is not serialized by the checkout lock;
Redis cluster support and hosted validation remain out of scope, and nothing
in this branch is published remotely.

## Why this smaller first slice

The earlier combined profile/access-control draft was rejected as too broad
and under-specified across profiles, middleware, all routes, CSRF/CORS,
bootstrap, sender credentials, webhook and input policy. This H1 slice hardens
the existing authentication primitives without changing access-control policy
or deployment semantics. It creates a small, testable checkpoint and avoids
touching integration fixtures or container staging.

Deferred to later separately reviewed phases:

- **H2a:** runtime profiles, startup guards, production bootstrap and legacy
  account disabling — [H2A_PROFILE](H2A_PROFILE.md).
- **H2b:** remaining production authorization/ownership matrix, CSRF/CORS,
  remaining cookie policy (`Secure`, domain, CSRF interaction), dashboard
  WebSocket authorization, viewer provisioning and login-template cleanup.
- **H3:** encrypted repository-token storage and key management — [H3_TOKEN_ENCRYPTION](H3_TOKEN_ENCRYPTION.md).
- **H4:** request/upload/ZIP/log/WebSocket bounds, fail-closed rate limiting,
  webhook policy and deployment/container hardening — [H4_LIMITS_WEBHOOKS](H4_LIMITS_WEBHOOKS.md).
- **H5:** persistent DB-backed sessions/scoped bootstrap, Redis event bridge,
  distributed publication lock and authenticated-Redis/PostgreSQL multi-worker
  guards — [H5_DISTRIBUTED](H5_DISTRIBUTED.md). Explicit non-goals: no Redis
  cluster and no cross-worker registration/checkout/active-status sync (H7
  later adds registration/owner/checkout sync).
- **H6:** durable SQLite/PostgreSQL publication outbox for explicit apply-fix
  publications, lease/heartbeat/orphan recovery, active-job visibility,
  checkpointed replay-idempotent Git publishing and four-server recovery drill
  — [H6_DURABLE_PUBLICATION](H6_DURABLE_PUBLICATION.md). Explicit non-goals:
  no durable queue for analysis, branch/PR/commit review, clone, sync or
  periodic jobs; no cross-worker registration sync (H7 later), Redis cluster,
  hosted CI or live provider validation.
- **H7:** cross-worker registration/owner/checkout synchronization via
  authoritative token-store events, insert-only conflict-safe create/delete,
  10-second multi-worker reconciliation and checkout maintenance lock/retry
  bounds — [H7_DISTRIBUTED_STATE](H7_DISTRIBUTED_STATE.md). Explicit non-goals:
  no cross-worker live service sockets/log buffers, no publication Git
  serialization, Redis cluster, hosted CI or live provider validation.
- **H8:** durable SQLite/PostgreSQL non-publication jobs for automatic/manual
  analysis, branch/PR/commit reviews, explicit clone/sync and periodic pulls,
  reusing the H6 outbox/worker with deterministic report IDs, strict payloads,
  bounded deferrals, scoped claims and privacy-safe errors — [H8_DURABLE_JOBS](H8_DURABLE_JOBS.md).
  Explicit non-goals: no change to H6 publication semantics or H7 sync
  guarantees, no guaranteed email/dashboard/WS delivery, H11 adds durable live
  service sockets/log buffers via Redis while dashboard sockets remain local;
  no Redis cluster, hosted CI or live provider validation.

## Alternatives considered for H1

| Alternative | Decision |
| --- | --- |
| Keep 120,000-iteration PBKDF2, non-constant compares, unbounded sessions and seven-day cookies | Rejected. This slice fixes hash verification, upgrade-on-login, session expiry/revocation and cookie lifetime with bounded changes. |
| Persist sessions in SQLite/PostgreSQL or adopt JWTs now | Rejected for H1 (H1 kept memory sessions to bound the slice). H5 later persists SHA-256 hashed tokens in `auth_sessions` rows; JWTs/stateless revocation are still not adopted. |
| Fold H1 into the rejected broad profile/access-control specification | Rejected. Authentication primitives are independently testable and must not wait for the larger route/profile/CSRF design. |
| Add a new `src/security.py` module or new dependencies | Rejected. Shared helpers live in existing `src/auth.py`; only the already-installed standard library is needed. No `.dockerignore`, container or image change is required. |
| Use `hashlib.scrypt` instead of PBKDF2 | Rejected for H1. `scrypt` is standard-library in Python 3.12, but its memory-hard parameters need new configuration/sizing and cross-platform memory-cost tests; adopting it changes the stored-format/version decision. PBKDF2-HMAC-SHA256 600,000 iterations is a bounded upgrade of the compatible existing scheme; scrypt/Argon2id/bcrypt with pinned dependencies can be evaluated in a later hash-agility phase. |
| Use existing `bcrypt` dependency or add Argon2id (`argon2-cffi`) | Rejected for H1 for the same reason: new hash families/version, dependency/cost calibration and rehash policy broaden the slice; `cryptography` does not provide Argon2id. H1 keeps the existing PBKDF2 family with a versioned format and upgrade-on-login. |
| Use a 7-day absolute cookie/session or no automatic rotation on login | Rejected. An 8-hour absolute session TTL and invalidation of prior sessions on login reduce stale-session exposure; H5 preserves that TTL/rotation while moving session rows into the auth DB for restart/worker sharing. |

## Risks and limits

- This phase does **not** add authentication to anonymous API/WebSocket routes,
  remove `admin/admin` seeding, add profile guards, CSRF/CORS protection,
  webhook verification, input limits or token encryption. The trusted-local
  limitations in `README.md` and `docs/OPERATIONS.md` remain until later phases;
  do not describe or deploy H1 as production-ready.
- **H1 session storage (superseded by H5):** H1 kept sessions in process memory
  and lost them on restart. H5 now persists only SHA-256 token hashes in SQLite/
  PostgreSQL `auth_sessions` rows with the same eight-hour absolute TTL, shared
  across restarts and workers, and prunes expired/deleted entries. Logout/login
  rotation/password change/user deletion/bootstrap revoke affected DB rows only;
  delayed Redis revocation events close matching dashboard and service-ingestion
  sockets by token hash without closing a new login's socket. Production
  `/ws/logs/{user_id}` requires a same-origin session cookie or
  `Authorization: Bearer <session_token>`, registered/visible service ownership
  and same-host Origin when present; service sockets are bound to token hashes
  and closed with 1008 on revocation. Production logout is a CSRF-protected
  `POST /logout` form (GET 405); trusted-local remains permissive.
- **H6/H8 durable job limits:** H6 persists explicit apply-fix publication jobs
  and H8 extends the same SQLite `data/jobs.db`/PostgreSQL `jobs` outbox to
  analysis, branch/PR/commit review, clone, sync and periodic pulls with
  scoped claims (H7 synchronizes registrations/owners/checkouts, insert-only
  conflict-safe create/delete, authoritative token-store events, 10-second
  multi-worker reconciliation and checkout maintenance lock/bounded retries;
  jobs for a newly registered service wait until that worker converges).
  Unregistered analysis and other empty-scope non-publication jobs are
  claimable by any worker while publication empty-scope jobs remain blocked.
  Orphan jobs older than 24 hours are terminalized/ignored; expired running jobs
  at/past max attempts terminalize regardless of scope. H8 analysis/review
  reports use deterministic job-derived IDs and resume existing matching rows;
  conflicting report ownership/type fails with `Report ID conflict`. H8
  handlers re-check captured registration identity at side-effect checkpoints;
  deferred checkout work refunds attempts and past `JOB_DEFER_TIMEOUT_SECONDS`
  retries as `Job deferral timeout` until terminal. Email/dashboard/WS
  notifications remain best-effort; H6 publication broadcast/email retain their
  at-most-once marker. Job-store outages return HTTP 503
  `Publication queue unavailable` for apply/delete, `Job queue unavailable` for
  review/webhook/sync triggers and `Clone job queue unavailable` for clone
  triggers while metadata/list fall back; operators inspect/retry/cancel rows
  via `JobStore.list_jobs`/`JobStore.cancel` using the runbook in
  `docs/OPERATIONS.md`. No hosted CI, live provider or deployment validation is
  added by H6/H8.
- **H7 distributed registration/checkout limits:** token-store `registration`
  events carry no secrets and workers apply authoritative shared-store state;
  multi-worker reconciliation runs every 10 seconds; H11 adds Redis global live
  service-socket leases, aggregated connection status and durable Redis log
  buffers while dashboard sockets, live notification tasks and single-worker/
  no-Redis fallbacks remain local; H5 bridges events. Checkout clone/inspect/
  pull maintenance uses
  a 300-second Redis lock with 100-second renewal and local poisoning/tombstone
  on holder cancellation; busy/deferred waits do not consume failure attempts,
  real attach failures stop after 3 attempts with 5/30/120s backoff until
  registration change/manual sync, and Redis key loss/restart during a bounded
  active Git operation is a documented residual. H6 publication Git work is not
  serialized by this lock; overlapping pull/attach or another publication can
  cause Git-lock contention. Registration deletion closes local sockets/clears
  logs without deleting checkout files. No hosted CI/live provider checks are
  added by H7.
- **H8 non-publication durability limits:** job payloads/progress/results/errors
  are bounded and intentionally exclude registration tokens, session tokens and
  registration emails; declared service input text can still appear inside its
  bounded payload field (such as log message, PR/commit text), and H8 logs use
  static text/counts/user IDs/class names only. H8 jobs execute sequentially
  inline in the existing worker, so a long AI/review/clone/pull recovery job can
  delay other recovery on that worker; live notifications remain best-effort.
  Periodic pulls are deduplicated per interval bucket and can still contend for
  the H7 checkout lock; missing checkout mappings or poisoned locks defer until
  the bounded deferral timeout starts consuming retry attempts. H9 closes the
  remaining security residuals: production `/ws/logs/{user_id}` service
  ingestion auth/ownership/Origin/token-hash revocation binding and
  POST+CSRF-form logout (see [H9_SECURITY_RESIDUALS](H9_SECURITY_RESIDUALS.md)).
  H10 adds admin-only hash-only `acs_` service tokens, serialized auth-store
  transactions, token-kind socket isolation and Python/Node Bearer support (see
  [H10_SERVICE_TOKENS](H10_SERVICE_TOKENS.md)). H11 adds Redis live
  service-socket leases (60s TTL/20s heartbeat, replacement close events,
  multi-worker fail-closed 1011, single-worker unclaimed snapshot merge),
  durable full-entry log lists (`autocure:logs:<id>`, last 2000, no TTL,
  serialized writes/clears, authoritative-route clearing) and real-Redis
  integration checks; dashboard sockets/local fallback remain local. No hosted
  CI, live provider or deployment validation is added by H8/H9/H10/H11.
- Password hashing upgrades only on successful login or `change_password`;
  inactive legacy rows stay legacy until used or explicitly changed. No password
  minimum/weak-list policy change is included in H1 (H2 scope).
- Login/signup rotation invalidates all prior persisted sessions for that
  username across workers (DB rows), so other browser sessions for the same
  account are logged out on login; delayed revocation events never close the
  new login's token. This is intentional.
- Existing login default `admin/admin`, signup and local client behavior remain
  unchanged for Phase 1–6 compatibility and tests.
- **Rollback/downgrade constraint:** pre-H1 code compares the stored formatted
  string against a bare 64-hex PBKDF2 digest and therefore cannot authenticate
  accounts created or upgraded by H1. There is no in-place downgrade path.
  Before upgrading, back up the SQLite `auth.db` or PostgreSQL `auth_users`
  table (existing backup/restore guidance); to roll back code, restore that
  pre-H1 backup rather than running old code against H1 rows. `docs/OPERATIONS.md`
  must document this backup/restore requirement and H1 keeps no automatic
  downgrade/migration.
- **Login CPU and timing limits:** raising PBKDF2 from 120,000 to 600,000
  iterations increases login CPU cost roughly fivefold while fail-closed login
  throttling is deferred to H4; this is an accepted trusted-local limit until
  rate limiting is added. Absent usernames return early and legacy 120,000
  hashes take less time to verify than new 600,000 hashes; constant-time digest
  comparison does not equalize those user/hash-version timing differences. This
  timing/CPU limitation is accepted for H1 and documented for H2/H4 follow-up;
  tests do not claim full timing-attack equalization.

# Phase H1 — Password hashing, session expiry and login-cookie hardening

> Historical H1 implementation specification retained for audit. H1's
> process-memory session storage, single-worker scope and lack of cross-worker
> WebSocket revocation were later superseded by H5 ([H5_DISTRIBUTED](H5_DISTRIBUTED.md));
> use the roadmap above and H5 for current operational behavior.

## Exact file ownership allowlist

Create:

- `docs/development/PRODUCTION_HARDENING.md`
- `tests/test_auth_hardening.py`

Modify:

- `src/auth.py`
- `src/database/pg_auth.py`
- `src/main.py`
- `docs/ARCHITECTURE.md`
- `docs/OPERATIONS.md`

Delete: none. This allowlist governs tracked/source changes; the only permitted
generated artifact is the ignored sensitivity log
`test-results/hardening/h1-sensitivity.log` required by section 5. Do not
change tests other than the new test file, container files, `.dockerignore`,
integration helpers, templates, configuration/profile behavior, route
authorization, auth schemas or historical reports. Any additional tracked file
requires a revised reviewed specification.

## 1. Shared hash and session constants in `src/auth.py`

Add module-level constants and pure helpers in `src/auth.py` (using only
`hashlib`, `hmac`, `os`, `re`, `secrets`, `time` standard library modules):

- `SESSION_TTL_SECONDS = 28800` (8 hours).
- `PASSWORD_SCHEME = "pbkdf2_sha256"`,
  `PBKDF2_ITERATIONS = 600000`, `LEGACY_PBKDF2_ITERATIONS = 120000`.
- `hash_password(password: str, *, salt_hex: Optional[str] = None) -> tuple[str, str]`:
  - if `salt_hex` is `None`, generate `salt = os.urandom(32).hex()` (64
    lowercase hex chars); if provided, require a `str` matching
    `^[0-9a-f]{64}$` otherwise raise `ValueError("Invalid salt")` (test seam
    only; no API route accepts a caller-provided salt);
  - compute `digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
    salt.encode("ascii"), 600000).hex()`;
  - return `(f"{PASSWORD_SCHEME}$600000${salt}${digest}", salt)`.
- `verify_password(password: str, stored_hash: str, salt_column: str) ->
  tuple[bool, bool]` where result is `(valid, needs_rehash)`:
  - If `password`, `stored_hash` or `salt_column` is not `str`, return
    `(False, False)` without raising.
  - If `stored_hash` starts with `f"{PASSWORD_SCHEME}$"`: split on `$`; require
    exactly four parts `(PASSWORD_SCHEME, "600000", embedded_salt, digest)`,
    each of `embedded_salt`/`digest` matching `^[0-9a-f]{64}$`. Compute
    PBKDF2 with `password.encode("utf-8")`, `embedded_salt.encode("ascii")`,
    600000 iterations and compare hex digest to `digest` using
    `hmac.compare_digest`. Return `(matches, False)`. The embedded salt in a
    formatted hash is authoritative; `salt_column` is ignored for this branch.
    Malformed formatted strings or unsupported iteration counts return
    `(False, False)`.
  - Else if `stored_hash` and `salt_column` both match `^[0-9a-f]{64}$`
    (legacy rows): compute `hashlib.pbkdf2_hmac("sha256",
    password.encode("utf-8"), salt_column.encode("ascii"), 120000).hex()`;
    return `(True, True)` when `hmac.compare_digest` matches, otherwise
    `(False, False)`.
  - Otherwise return `(False, False)`.
- `new_session_token() -> str` returns `secrets.token_urlsafe(32)`.
- Do not keep the old `_hash` methods as separate alternate algorithms; both
  managers call these shared helpers.

## 2. `AuthManager` and `PgAuthManager` parity

Both `src/auth.py::AuthManager` and `src/database/pg_auth.py::PgAuthManager`
must have identical public behavior and the same signatures unless noted:

- Preserve constructors: `AuthManager(db_path: Path = _AUTH_DB, *, now:
  Callable[[], float] = time.time)` and `PgAuthManager(*, now:
  Callable[[], float] = time.time)`. Store `self._now = now`. No schema changes.
- `create_user(username, password, role="admin")` hashes with `hash_password`,
  inserts the formatted `password_hash` and `salt`, commits, returns `None`, and
  retains existing duplicate `ValueError` and validation behavior.
- `verify_user(username, password) -> Optional[User]`:
  - query user row; if absent return `None`;
  - call `verify_password(password, row.password_hash, row.salt)`;
  - if `(False, _)` return `None`;
  - if valid and `needs_rehash` is true, call `hash_password(password)` and
    persist both new `password_hash` and `salt` in that user's row (commit);
  - if valid and `needs_rehash` false, make no database write;
  - return the existing `User` dataclass unchanged.
- `change_password(user_id: int, new_password: str) -> None`:
  - query the username for `user_id`; if no row exists raise
    `ValueError("User not found")`;
  - hash `new_password` with `hash_password`; update that row's
    `password_hash` and `salt` (commit);
  - call `delete_user_sessions(username)` so all sessions for that user are
    invalidated.
- `delete_user(user_id: int) -> bool`:
  - query `SELECT username FROM users/auth_users WHERE id = ?/%s AND username
    != 'admin'`; if no row exists return `False` without deleting or changing
    sessions (preserves existing admin-protection and missing-user behavior);
  - execute `DELETE FROM users/auth_users WHERE id = ?/%s AND username !=
    'admin'`; commit; if `rowcount == 1`, call
    `delete_user_sessions(username)` and return `True`; if `rowcount != 1`,
    leave sessions unchanged and return `False`.
  - PG uses the same parameterized queries with `%s` and existing connection
    context/autocommit semantics.
- Original H1 in-memory session requirements (superseded by H5 persistent
  `auth_sessions` rows): `self._sessions: Dict[str, tuple[User, float]]`,
  initially empty, retained only as an H1 compatibility mirror in H5.
  - `create_session(user: User) -> str`: purge existing expired entries first,
    generate `token = new_session_token()`, store `(user,
    self._now() + SESSION_TTL_SECONDS)`, return token.
  - `get_session(token: str) -> Optional[User]`: return `None` for missing
    token; if `self._now() >= expiry`, remove that token and return `None`;
    otherwise return stored `User`. Expiry boundary is exactly `now >= expiry`
    (a session created at time `t` is valid for `t <= now < t + 28800`).
  - `delete_session(token: str) -> None`: remove token if present.
  - `delete_user_sessions(username: str) -> None`: remove every session whose
    stored `User.username == username`.
  - `close_all_sessions() -> None`: clear all sessions.
- `PgAuthManager` imports and reuses the exact helper functions and constants
  from `auth.py`; SQL/schema names remain `auth_users` and `%s` placeholders,
  and existing connection context managers/autocommit behavior are preserved.
  Existing `integration/stores.py` and `tests/test_pg_connections.py` remain
  unchanged and must pass.

## 3. Login, signup and logout cookie behavior in `src/main.py`

- Import `SESSION_TTL_SECONDS` from `auth` alongside `get_auth_manager`.
- `page_login_submit` on valid credentials: call
  `_auth.delete_user_sessions(user.username)` then
  `token = _auth.create_session(user)`; return 302 `/` with
  `resp.set_cookie("session_token", token, httponly=True, samesite="lax",
  max_age=SESSION_TTL_SECONDS, path="/")`. Invalid credentials keep existing
  template response with generic message and no session.
- `page_signup_submit` after successful user creation: call
  `_auth.delete_user_sessions(user.username)` then create session and set the
  same cookie attributes/max-age/path as login.
- `page_logout`: keep deleting the session token if present; clear cookie with
  `resp.delete_cookie("session_token", path="/")`; redirect remains 302 to
  `/login` as currently implemented. No new logout method or CSRF route change
  in H1.
- `_get_user`, pages and all other routes remain unchanged; session expiry is
  enforced centrally by `get_session` so an expired cookie authenticates as
  `None` and pages already redirect/deny as before.

## 4. Required documentation updates

- `docs/ARCHITECTURE.md` auth/session description must state: PBKDF2-HMAC-SHA256
  formatted hashes (`pbkdf2_sha256$600000$salt$digest`), transparent
  upgrade-on-success of legacy 120,000-iteration bare-hex hashes, eight-hour
  absolute in-memory session TTL (`28800` seconds), login/signup rotation
  invalidating prior sessions for the account, logout/password-change/user-
  deletion session invalidation, process-restart logout behavior, and the
  rollback/no-in-place-downgrade constraint.
- `docs/OPERATIONS.md` must state: back up SQLite `auth.db` or PostgreSQL
  `auth_users` before H1 upgrade; old code cannot verify H1 formatted hashes,
  so downgrade requires restoring that backup (no in-place downgrade); restart
  logs out all sessions; sessions expire after eight hours; H1 does not add
  access controls/rate limiting (trusted-local limitations still apply);
  login/password-change/user-deletion revocation behavior.
- Verification for docs: `git diff -- docs/ARCHITECTURE.md docs/OPERATIONS.md`
  contains those exact concepts and no claim that H1 makes the service
  production-ready.

## 5. Tests and acceptance

`tests/test_auth_hardening.py` must contain deterministic tests (no sleeps,
`now` supplied explicitly where time matters):

- Fixed-vector hash tests call `hash_password(password, salt_hex="00"*32)` (and
  a second non-zero salt) so the input salt is deterministic; compute an
  independent PBKDF2-HMAC-SHA256 expected digest with the documented UTF-8
  password/ASCII salt bytes at 600,000 and 120,000 iterations; assert exact
  formatted string/salt and `Invalid salt` for bad `salt_hex`; test the
  generated-salt default path returns a 64-lowercase-hex salt that verifies
  against an independently computed digest; assert `verify_password`
  `(True, False)` for new hash, `(True, True)` for legacy valid hash, and
  `(False, False)` for wrong password, malformed
  prefix/parts/hex/iteration, unsupported iteration count, non-string inputs
  and wrong legacy salt; assert embedded formatted-hash salt wins when
  `salt_column` differs.
- SQLite `AuthManager` with temporary DB: `create_user` stores formatted hash;
  manually inserted legacy row logs in successfully and is rewritten to the new
  formatted hash/salt; a wrong-password attempt leaves legacy row unchanged;
  a valid current-format login performs no database write (hash/salt row
  unchanged); `change_password` rewrites hash and invalidates all sessions; unknown user ID
  raises `ValueError("User not found")`; `delete_user` deletes a non-admin row
  and invalidates its sessions, returns False and leaves sessions intact for
  missing/admin IDs; session TTL boundary with mutable fake `now` (`expiry-1`
  valid, `expiry` invalid and removed), `delete_session`,
  `delete_user_sessions`, `close_all_sessions`, and cleanup of expired entries
  on `create_session`.
- PostgreSQL manager parity uses deterministic constructor/session tests:
  monkeypatch `pg_auth.PgAuthManager._ensure_schema` and `_seed_admin` to
  no-ops (and `pg_auth.get_config` to the existing SimpleNamespace pattern)
  with `now=fake`, then assert identical session TTL/delete/logout/rotation
  behavior on `PgAuthManager`. For `verify_user`/`change_password`/
  `delete_user`, monkeypatch `_conn` with a small in-memory fake context manager
  connection/cursor (with `autocommit=True` and recorded SQL/parameters) that
  returns scripted rows for the documented SELECTs and exposes rowcount; assert
  parameterized SQL (`%s`) on every SELECT/UPDATE/DELETE, PG autocommit
  semantics (no explicit transaction rollback; `PgAuthManager._conn` remains
  covered by existing `tests/test_pg_connections.py`), rehash-on-legacy-login
  (UPDATE params contain a formatted hash/salt verifying the new password),
  new password persistence after change_password (verify hash/salt params), and
  session invalidation/preservation on successful/failed change/delete/
  user-missing/admin cases.
  Existing `tests/test_pg_connections.py` and
  `scripts/verify_integration.py postgres` (`integration/stores.py`) also run
  unchanged against the real PostgreSQL fixture.
- HTTP/TestClient tests use `offline_server` for cookie attributes: successful
  login sets `session_token` with `HttpOnly`, `SameSite=lax`, `Max-Age=28800`,
  `Path=/`; second login for same user invalidates first session (old token
  request treated unauthenticated); logout clears cookie with `Path=/` and
  invalidates session; signup session uses same cookie attributes. For expiry
  tests, use `monkeypatch.setattr(main, "_auth", AuthManager(tmp_path /
  "auth.db", now=fake))` with a mutable fake clock and `TestClient(main.app)`
  so no production route/conftest seam is needed; old/expired cookie is
  unauthenticated and page redirects as before; restore via monkeypatch.
- Sensitivity/targeted-failure procedure is exact: export parent commit
  `3b810b0972d0af557477459adb2ff30a45c128d2` to a disposable directory with
  `git archive`, copy only `tests/test_auth_hardening.py` into it, run
  `python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider
  tests/test_auth_hardening.py`, confirm nonzero/expected failures (missing new
  helpers/behavior) and retain output in ignored
  `test-results/hardening/h1-sensitivity.log`; do not modify the archive's
  production code.
- Existing `tests/test_dashboard_api.py`, `tests/test_server_lifecycle.py`,
  `tests/test_websocket_client.py`, `tests/test_pg_connections.py` and
  `integration/stores.py` remain unmodified and must pass; no test IDs removed.

Acceptance commands from repository root (full 3.12 environment):

```sh
python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider \
  tests/test_auth_hardening.py tests/test_dashboard_api.py \
  tests/test_server_lifecycle.py tests/test_pg_connections.py
python scripts/verify.py --suite all
python scripts/verify_integration.py all --pg-bin <PG_BIN> \
  --redis-server <REDIS_SERVER> --browser-path <PLAYWRIGHT_BROWSERS_PATH>
```

Also run `scripts/verify.py --suite healing` under Python 3.14 (unchanged
healing suite). Sensitivity is verified by the exact archived-parent procedure
in section 5. No container/Compose verification is required for H1 because no
container, dependency, `.dockerignore` or Compose file changes; existing
container config tests remain unchanged. A fresh independent implementation
review is required before commit and push. H1 must not be combined with H2–H6.

After H1, separately review H2 (profiles, startup guards, bootstrap/legacy
accounts, access-control matrix, CSRF/CORS and WebSocket auth), H3 (token
encryption), H4 (input limits/webhooks/deployment) and H5 (persistent sessions,
Redis event bridge, publication lock and explicit multi-worker guards).
