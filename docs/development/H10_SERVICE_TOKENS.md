# H10 production service ingestion tokens and provisioning

Status: READY after independent spec re-review; implementation complete locally.
Baseline H9 commit `ab0923686a468630f5df5431025a466c27ca79b4`.

Completion evidence (2026-12-30): fresh zero-context implementation review
returned READY after addressing redaction, ValueError mapping, binding-order,
username-cap and test-coverage findings. Focused H10 tests:
`tests/test_h10_service_tokens.py` 11 passed and `tests/test_websocket_client.py`
6 passed (Node client tests 4 passed). Local commit
`74acc3773d247c6e6cc073c923e910b754faa709` (tree
`45193a28a743a6850da3369cd16a6886cae7afe0`). Full
`scripts/verify.py --suite all`:
artifact
`test-results/verification/20261230T002732.355727Z-661f8e7cddf549c9844c03e48177633b`
(1404 passed, 4 skipped, 9 warnings; Node 4 passed). Healing
`scripts/verify.py --suite healing`: artifact
`test-results/verification/20261230T003900.725923Z-442c6c62b73e46379c74dc0757b3ec4d`
(165 passed, 1 skipped). Integration `scripts/verify_integration.py all ...`:
artifact
`test-results/integration/20261230T005146Z-fe29a6fe61484364a52eaf8e1fbeab35`
(all 10 lanes passed: sqlite, postgres, redis, clients, browser, providers,
smtp, recovery, operations, workload). Committed locally only; not pushed.

Scope: give production log senders a scoped, rotatable credential for
`/ws/logs/{service_id}` without sharing a human session token or cookie. Add
hash-only service-token storage in the SQLite/PostgreSQL auth stores, admin-only
HTTP provisioning/rotation/revocation with serialized token mutations,
production WebSocket authentication by `Authorization: Bearer acs_...`,
cross-worker revocation using the existing token-hash close event, and
Python/Node client support for sending the token. Trusted-local WebSocket/logout
behavior stays permissive and unchanged.

Non-goals: no OAuth/OIDC, user login changes, service-token expiry policy,
multi-token or multi-service tokens, browser UI for token management,
service-token access to HTTP APIs or `/ws/dashboard`, repository-token
rotation, Redis cluster, hosted CI, live provider credentials, deployment
changes, or H11 live-socket ownership/durable log buffers. No change to H1-H9
session/socket contracts other than the service-token socket kind and
revocation lifecycle described below.

## 1. Service-token format and auth-store APIs

Constants/helpers in `src/auth.py`:

- `SERVICE_TOKEN_PREFIX = "acs_"`
- `new_service_token()` returns
  `SERVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)` (ASCII, 47 chars, URL-safe
  body).
- `valid_service_token_format(token) -> bool` is the format-validation helper:
  it returns `True` only for a non-empty `str` starting with
  `SERVICE_TOKEN_PREFIX`, length `<= 128`, and no whitespace.
  `verify_service_token` uses it to validate input, while the WebSocket
  handshake selects the service-token branch by any `Bearer acs_...` prefix
  (section 3), rejecting malformed values rather than falling back to session
  auth; a `Bearer acs_...` value that fails verification is never treated as a
  session token.
- Tokens are stored/compared only through their lowercase SHA-256 hex digest
  (same digest as `main._token_hash`); raw tokens are never stored, logged, or
  emitted in events.

Add dataclass `ServiceToken` in `src/auth.py`:

```
@dataclass
class ServiceToken:
    service_id: str
    username: str
    token_hash: str
    created_at: str
```

Storage parity in `src/auth.py` `AuthManager._init_db` (SQLite) and
`src/database/pg_auth.py` `_ensure_schema` (PostgreSQL), plus mirror tables in
`src/database/schema.sql`:

```
CREATE TABLE IF NOT EXISTS service_tokens (
    token_hash TEXT PRIMARY KEY,
    service_id TEXT NOT NULL UNIQUE,
    username   TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_service_tokens_username
    ON service_tokens(username);
```

(`CREATE TABLE`/`CREATE INDEX IF NOT EXISTS` on both stores; PostgreSQL uses
the same column names/types; `created_at` is UTC ISO-8601 text.) One active
token per service ID; `service_id` and `username` must be non-empty strings.

Transaction rules (all token mutations must be serialized and atomic across
SQLite/PostgreSQL):

- SQLite uses a dedicated `AuthManager._tx_conn()` helper: connect with
  `isolation_level=None`, row factory `sqlite3.Row`, `PRAGMA busy_timeout=10000`,
  execute `BEGIN IMMEDIATE`, yield connection, `COMMIT` on success and
  `ROLLBACK` on exception, closing the connection in `finally`. Existing
  `_conn()` methods remain unchanged for non-transactional reads/existing
  behavior.
- PostgreSQL keeps `_conn()` (`autocommit=True`) for existing reads/behavior and
  adds a dedicated `PgAuthManager._tx_conn()` context manager using a connection
  with `autocommit=False`, yielding it and calling `commit()` on success /
  `rollback()` on exception (closing in finally), mirroring
  `database.job_store` transaction handling. Existing PostgreSQL fake
  connections/cursors in `tests/test_auth_hardening.py` and
  `tests/test_distributed_operations.py` gain `commit`/`rollback` and the new
  SQL branches needed to keep existing/candidate tests accurate.
- Every mutation below acquires a single serialization lock inside its
  transaction before reading/writing service tokens: PostgreSQL
  `SELECT pg_advisory_xact_lock(hashtext('autocure_service_token_mutations'))`;
  SQLite `BEGIN IMMEDIATE` provides the equivalent write serialization. All
  deletes use `DELETE ... RETURNING token_hash` and return every hash actually
  deleted, so concurrent rotate/rotate, rotate/revoke, delete-vs-rotate and
  user-delete-vs-rotate cannot lose a deleted hash.

Implement exact same-signature methods on both `AuthManager` and
`PgAuthManager`:

- `rotate_service_token(service_id: str, username: str) -> tuple[str, list[str]]`
  - Validates both are non-empty strings with `len(service_id) <= 128`
    (no extra username-length cap beyond the API account policy), else raises
    `ValueError`.
  - In one serialized transaction: run
    `DELETE FROM service_tokens WHERE service_id = ?/%s RETURNING token_hash`
    to collect every existing hash for `service_id`, insert the new
    token_hash/service_id/username/UTC ISO timestamp, commit. On any exception
    roll back (old token remains active and no new row is committed). Returns
    `(raw_token, old_hashes)` in delete-result order; old_hashes is empty when
    creating the first token.
- `verify_service_token(token: str) -> Optional[ServiceToken]`
  - Returns `None` immediately unless `valid_service_token_format(token)`.
  - Computes the hash, joins `service_tokens` with the auth users table, and
    returns the record only when the hash exists, the bound user exists, and
    the user is not disabled. Uses `hmac.compare_digest` on the stored hash
    before returning. Missing/invalid/disabled returns `None`.
  - SQLite joins `users` (`disabled` column default 0); PG joins `auth_users`
    (`disabled = FALSE`). Exact SQL uses bound parameters only.
- `revoke_service_token(service_id: str) -> list[str]`
  - In one serialized transaction: `DELETE FROM service_tokens WHERE service_id
    = ... RETURNING token_hash`; commit and return all deleted token hashes
    (empty when none existed; idempotent).
- `revoked_service_token_hashes(username: str) -> list[str]`
  - Read-only helper returning current token hashes bound to `username` without
    deleting them; non-string/empty username returns `[]`.
- `delete_user_with_revoked_hashes(user_id: int) -> tuple[bool, list[str], list[str]]`
  - In one serialized transaction: select the non-`admin` username (return
    `(False, [], [])` if missing/admin), `DELETE FROM service_tokens WHERE
    username = ... RETURNING token_hash`, `DELETE FROM auth_sessions WHERE
    username = ... RETURNING token_hash`, delete the user row, commit; on any
    exception roll back so user, sessions and tokens remain unchanged. Returns
    `(deleted, session_hashes, service_hashes)`. Also removes any matching
    in-memory `_sessions` entries after commit.
- `delete_user(user_id: int) -> bool` preserves its existing bool contract by
  delegating to `delete_user_with_revoked_hashes(user_id)[0]`.
- `ensure_production_bootstrap` continues disabling legacy users; disabled
  users' tokens fail `verify_service_token`. Existing user/session methods and
  return values are unchanged.

## 2. Provisioning and revocation HTTP API

Add routes in `src/main.py`:

- `POST /api/v1/repo/{user_id}/service-token`
- `DELETE /api/v1/repo/{user_id}/service-token`

Validation: require `valid_service_id(user_id)` and `len(user_id) <= 128` and
`user_id in user_registrations`, else return 404 `"Service not found"`. In
production the existing `SecurityMiddleware` policy makes both admin-only and
requires `X-CSRF-Token`; unauthenticated requests get existing 401/403 JSON
behavior, viewers get 403, and missing/invalid CSRF gets existing 403. No new
middleware exemption is added. Trusted-local keeps existing permissive route
behavior (no auth/CSRF requirement). Catch `ValueError` from auth-store methods
and return 400 `"Invalid service or account"`; unexpected auth-store failures
return 503 `"Service token store unavailable"` without changing registration
state.

Resolve the token binding account: `caller = _get_user(request)`; use
`caller.username` when present, otherwise the registration owner
(`_registration_owners.get(user_id)`) when non-empty, otherwise `'admin'`.
Verify via `_auth.get_user_by_username(username)` that the candidate exists and
is not disabled; if not, try `'admin'` (must exist and be active); if no active
account exists return 503 `"Account unavailable"`.

Provisioning must coordinate with registration lifecycle using the existing
`_registration_lock()`:

- `POST` acquires `_registration_lock()` for the registration check + token
  rotation; if service disappeared during lock wait, return 404.
- `DELETE` acquires `_registration_lock()` for registration check + token
  revocation.

`POST` behavior:

1. Inside the lock after checking registration, call
   `_auth.rotate_service_token(user_id, username)`.
2. Re-check the authoritative token-store registration
   (`get_token_store().get_registration(user_id)`) after rotation. If it is
   missing (cross-worker delete race), call
   `_auth.revoke_service_token(user_id)` to revoke the just-issued token and the
   old hashes already deleted by rotation, close/publish the old hashes (the new
   raw token was never returned and no socket can have used it), and return 404;
   on repeatable read failure compensate the same way and return 503. If the
   compensating revoke itself raises, still close/publish the old hashes, log
   only the exception class, and return 503; the new token was never returned.
   This bounds the residual multi-worker deletion-vs-provisioning race to a
   narrow window after this re-check; a token row orphaned by that window is
   unusable once the registration is gone and is revoked by the next
   registration create/delete.
3. If old hashes exist, `await manager.close_service_for_token_hashes(old_hashes)`
   (closing matching service sockets code `1008`) and publish them with
   `_publish_revoked(old_hashes)` after the local await (outside the lock if
   needed). Use hashes only; never publish/log the raw token.
4. Return HTTP 200 JSON:
   `{"service_id": user_id, "token": raw_token, "binding_account": username}`
   with `Cache-Control: no-store`. The raw token appears only in this response;
   rotation invalidates the previous token immediately. No GET endpoint returns
   the raw token.

`DELETE` behavior:

1. Inside the lock after checking registration, call
   `hashes = _auth.revoke_service_token(user_id)`.
2. If hashes exist, `await manager.close_service_for_token_hashes(hashes)` and
   `_publish_revoked(hashes)`; local/remote sockets bound to the hash close with
   `1008` and existing H9 helpers preserve log buffers.
3. Return HTTP 200 JSON `{"service_id": user_id, "revoked": bool(hashes)}`.
   Repeated deletes are idempotent. Token rotation/revocation never clears log
   buffers.

Lifecycle integration:

- Registration creation (`POST /api/v1/register`): inside the registration lock,
  first read the authoritative registration
  (`get_token_store().get_registration(user_id)`, read error -> 503). If it
  already exists, preserve duplicate behavior: return 409 through the existing
  `_create_registration`/duplicate path without touching service tokens,
  sockets or events. If absent, call `_create_registration`; if it returns
  `False` (cross-worker insert race), return existing 409 without touching
  service tokens, sockets or events. Only when `created` is `True`, immediately
  call `_auth.revoke_service_token(user_id)` while still holding the lock to
  remove any stale token row from a previous registration instance (preventing
  re-registration resurrection) and carry returned hashes for close/publish.
  If that revocation fails, attempt compensation by deleting the just-created
  registration from the shared store (and local maps if already applied) and
  return 503; log only the exception class if compensation also fails. On
  success, preserve existing registration behavior/response; after lock
  release, close/publish the stale-token hashes **before** publishing the
  registration `upsert` event so remote workers process hash revocation
  (`1008`) before registration sync. Cross-worker delivery order remains
  best-effort because `_publish` schedules independent fire-and-forget tasks
  (existing H5 contract); call/schedule order is what H10 guarantees. No raw
  token is involved.
- Registration deletion (`DELETE /api/v1/user/{user_id}`): inside the
  registration lock, read the authoritative registration
  (`get_token_store().get_registration(user_id)`, read error -> 503).
  - If it exists (including a store-present/local-absent registration): call
    `_auth.revoke_service_token(user_id)` first (auth-store failure -> 503 with
    registration untouched); carry returned hashes to close/publish regardless
    of the subsequent delete outcome; then call
    `get_token_store().delete_registration(user_id)` preserving existing H7
    mapping (exception -> 503, `True` -> delete local state, `False` with local
    entry -> 409 else 404). If delete raises/returns false after revocation,
    still close local matching sockets via
    `manager.close_service_for_token_hashes(hashes)` and publish hashes via
    `_publish_revoked` before returning the existing 503/409/404 status; perform
    that failure-path close/publish after releasing `_registration_lock`
    (matching H7's no-await-in-lock rule).
  - If authoritative store says missing: skip pre-revocation and still call
    `delete_registration` to preserve existing H7 behavior (exception -> 503;
    `False` -> 409 if local entry exists else 404). If a raced delete returns
    `True`, also revoke the token and carry hashes.
  - After lock release for successful deletion: retain existing local socket
    disconnect/close code `1000` and existing log-buffer clearing for
    registration deletion; call `manager.close_service_for_token_hashes(hashes)`
    for any local bound socket not removed by existing cleanup; publish revoked
    hashes via `_publish_revoked` **before** `_publish_registration_event` for
    the delete so remote workers close token sockets with `1008` before
    registration cleanup (call/schedule order; cross-worker delivery remains
    best-effort under H5). Token revocation alone (rotation/DELETE endpoint)
    preserves log buffers.
  - Accepted residual: `_registration_lock()` is process-local, so a provision
    `POST` on another worker that already read a soon-deleted registration can
    race deletion after the post-rotation re-check. The orphan row cannot
    authenticate once registration absence is synchronized and is cleaned by the
    next registration create/delete; no cross-worker registration-token lock is
    added in H10.
- User deletion (`DELETE /api/v1/users/{username}`): replace the separate
  `revoked_session_hashes` snapshot + `delete_user` call with
  `deleted, session_hashes, service_hashes = _auth.delete_user_with_revoked_hashes(user.id)`.
  If not `deleted`, return 409. Close dashboard sockets for username, close
  session-bound service sockets (`close_service_for` skips token-bound sockets),
  and close both socket classes for the atomic union `session_hashes +
  service_hashes`; publish that union via `_publish_revoked`. Hash-only,
  no raw tokens.
- Logout/login rotation/signup continue closing only session-bound sockets
  (section 3); service-token sockets remain open until token/service/user
  revocation or deletion. Bootstrap/other existing auth/session flows do not
  publish service-token hashes; disabled users fail token verification at
  handshake. Existing already-open sockets are closed on explicit token/service/
  user revocation or account deletion; a direct out-of-band DB disable does not
  proactively close sockets.

## 3. Connection metadata and production WebSocket authentication

Extend `ConnectionManager` token-binding metadata with:

- `service_kinds: Dict[WebSocket, str]` where `'session'` is the default for
  existing H9 production session-bound service sockets and `'service_token'`
  marks H10 service-token sockets.
- `register_connection(..., username=None, token=None, auth_kind='session')`:
  when both non-empty `username` and `token` are supplied, set all four maps
  (`service_tokens` hash, `service_users` username, `service_ids` user_id,
  `service_kinds` normalized to `'service_token'` only when
  `auth_kind == 'service_token'`, else `'session'`). Trusted-local/unbound
  sockets still get no service metadata. `_remove_service_metadata` and
  `disconnect` remove `service_kinds` alongside the existing three maps;
  replacement cleanup removes it for the previous socket; lifespan shutdown
  clears `service_kinds`.
- `close_service_for(username)` continues to match only `service_users` but
  skips sockets whose `service_kinds` is `'service_token'`. It is the
  session-revocation helper used by logout/login rotation/signup. Service-token
  sockets are closed only by token/service/user revocation via
  `close_service_for_token_hashes` (which closes any socket whose token hash
  matches, regardless of kind) or explicit user deletion hash list.
  `close_service_for_token_hashes` / `close_service_for_token` retain code
  `1008`, disconnect-before-close, metadata cleanup, log-buffer preservation and
  no dashboard disconnection broadcast behavior.

Production `/ws/logs/{user_id}` handshake in `src/main.py`:

1. Validate Origin with `valid_websocket_origin(origin, host)` before reading
   credentials; failure closes `1008` pre-accept.
2. Extract credential with the existing strict single `Authorization: Bearer`
   rule or `session_token` cookie (no query token, no duplicate/blank header,
   no cookie fallback when an Authorization header is present or malformed).
   Preserve H9 behavior for session tokens.
3. Branch on credential source plus prefix:
   - If the credential came from `Authorization: Bearer` and
     `token.startswith(SERVICE_TOKEN_PREFIX)`, treat it exclusively as a service
     token even when `valid_service_token_format(token)` is false (for example
     overlong/malformed `acs_...`): reject `1008` pre-accept without falling
     back to any cookie or session token. Otherwise verify via
     `_auth.verify_service_token(token)`, then fetch
     `account = _auth.get_user_by_username(record.username)`; reject `1008`
     unless the record exists, `record.service_id == user_id`,
     `user_registrations.get(user_id)` exists, the bound account exists/enabled,
     and `user_id in _visible_user_ids(account)`.
   - An invalid/revoked/wrong-service service token never falls back to the
     cookie or to session-token interpretation. Cookie credentials beginning
     with `acs_` (or any cookie credential) never enter the service-token branch.
   - Accepted handshake uses that active bound account and calls
     `register_connection(..., username=account.username, token=<raw service
     token>, auth_kind='service_token')`.
4. If the credential is a cookie or a non-`acs_` Bearer token, preserve H9
   session authentication: `_auth.get_session(token)` and
   `_visible_user_ids(session_user)` check; accepted handshake calls
   `register_connection(..., username=session_user.username,
   token=session_token, auth_kind='session')`.
5. After `await websocket.accept()`, rerun the same credential-kind validation
   helper (re-`verify_service_token`/re-fetch account/recheck registration and
   visibility, or re-`get_session`/visibility) immediately before the
   synchronous `register_connection`; if invalid, close `1008` and return
   without installing maps/metadata/events. Keep the H9 previous-socket
   close/guard, connection events only after successful registration, and
   accepted logger line containing only bounded `user_id`.
6. Existing service-message/dashboard/log event behavior and trusted-local
   unauthenticated permissive connection path remain unchanged. Log-buffer
   behavior is unchanged by H10 (H11 addresses shared/durable buffers).
   `/ws/dashboard` remains admin session-cookie only; a service token in
   Authorization or cookie is not accepted there.

## 4. Python and Node client token support

Update bundled ingestion clients without changing default trusted-local use:

- Python `src/websocket_client/python_client.py`:
  - Add a pure-ish helper `_connect_headers(token)` returning
    `{"Authorization": "Bearer " + token}` for non-empty string token, else
    `None`; and `_connect_kwargs(connect_callable, token)` that inspects
    `inspect.signature(connect_callable).parameters` and returns
    `{"additional_headers": headers}` when that parameter exists, otherwise
    `{"extra_headers": headers}` (for websockets 12/13), with empty dict when
    no token. This handles websockets >=12 signatures without `TypeError`.
  - `LogStream` and `SelfHealerClient` accept optional keyword `token=None` and
    pass those kwargs to `websockets.connect` while keeping its existing
    `open_timeout`/`close_timeout`. Pass a dedicated non-propagating logger to
    `websockets.connect` (e.g. `logging.getLogger('autocure.websocket_client')`
    with `propagate=False` and `NullHandler` or equivalent) so client handshake
    DEBUG logs cannot emit Authorization headers through root/application
    logging; tests configure root DEBUG and assert the raw token is absent from
    captured logs/errors. Keep token out of `last_error`, logs and serialized
    entries.
  - `src/websocket_client/autocure_handler.py`: `AutoCureHandler` accepts
    optional `token=None` and passes it to its stream; `attach_autocure(...,
    token=None)` uses `token or os.getenv('AUTOCURE_SERVICE_TOKEN')` and passes
    it through `_AttachedHandler`/`SelfHealerClient`. Existing adapter dedupe
    and close behavior unchanged.
- Node `src/websocket_client/js_client.js`:
  - `SelfHealerClient` constructor accepts optional `token` option; when
    non-empty string, `connect()` passes
    `{ headers: { Authorization: 'Bearer ' + token } }` to `ws` along with
    existing handshake timeout; absent token sends no Authorization header.
    Never log/emit token or include it in `lastError`/queue data.
  - `src/websocket_client/autocure_handler.js`: `attach(options)` forwards
    `token: options.token || process.env.AUTOCURE_SERVICE_TOKEN` when present.
- Existing `createClient`/direct adapters keep working with no token. Update
  docs examples to show provisioning and `token`/`AUTOCURE_SERVICE_TOKEN`; tests
  prove headers on real local WebSocket peers in both languages and no token
  emission in error/queue/log behavior.

## 5. Tests and docs

Add `tests/test_h10_service_tokens.py` (or split auth/client tests consistently
with repository style) covering:

- SQLite auth store: token format/helper, hash-only table + username index
  (raw absent), rotation replaces old hash and returns old hashes, old/new
  verification, revoke idempotence/returned hashes,
  `revoked_service_token_hashes`, disabled/missing user rejection, `delete_user`
  removes tokens and returns bool, `delete_user_with_revoked_hashes` returns
  atomic session/service hashes, schema table/index created.
- Transaction/failure/race branches: insert failure during rotate rolls back so
  old token remains active/rows unchanged; delete failure rolls back user/
  sessions/tokens; SQLite concurrent rotate/rotate, rotate/revoke and
  delete-user-vs-rotate tests assert all actually deleted hashes are returned
  and no deleted token remains valid; PG fake tests assert transaction
  commit/rollback, advisory lock query, and exact SQL branches.
- PostgreSQL parity via updated fake PG in
  `tests/test_distributed_operations.py` and auth fake in
  `tests/test_auth_hardening.py` for schema, rotate/verify/revoke/hash-only,
  disabled user reject, delete-user atomic cleanup and existing PG auth tests
  updated for the new transaction helper.
- Production HTTP provisioning: admin create/rotate/delete succeeds with
  no-store response and hash-only DB; unauthenticated/viewer/CSRF failures
  unchanged; unknown/overlong service 404; invalid store args 400; store failure
  503; account resolution (caller, owner fallback, admin fallback, missing
  active account 503) and `binding_account`; duplicate registration returns 409
  with token row, sockets and events unchanged; two-worker pre-check race where
  `_create_registration` returns false leaves winner token/socket/events
  untouched; create-side revocation failure compensates/returns 503; store-
  present/local-absent registration delete and delete-after-revoke failure
  close/publish hashes and preserve 503/409/404 mapping; re-registration after
  delete revokes old token and rejects it; post-rotation authoritative re-check
  compensates a concurrent delete; user delete uses atomic returned hashes and
  publishes them; trusted-local remains permissive.
- Production WS service-token matrix: valid Bearer token accepted with no
  cookie (Origin absent and same-host valid), wrong service ID/wrong service
  registration/revoked/rotated/disabled/missing-account/account-invisible token
  rejected 1008 pre-accept; overlong/malformed `acs_` Bearer rejected with no
  session/cookie fallback even when a valid session cookie is present;
  cookie/query/session fallback rejection rules; service token rejected on
  `/ws/dashboard` and HTTP APIs; existing session token and H9 tests unchanged;
  post-accept revocation/rotation/delete/account disable/registration loss
  revalidation; metadata kind/hash/user/service; rotation/revocation/delete
  closes local and remote sockets via hash-only event, preserves log buffers;
  service-token sockets survive logout/login rotation/signup/session close but
  close on user deletion via atomic returned token hashes; registration delete
  retains existing buffer clear + socket close 1000 locally and publishes hash
  close before registration delete event; registration create publishes stale
  token hash close before registration upsert; dashboard/connection events and
  lifespan cleanup; privacy scan for raw tokens in logs (application and
  root-DEBUG websockets client logs)/DB/events/responses.
- Client tests: Python helper selects `additional_headers` and `extra_headers`
  for fake signatures matching both websockets branches, real client/adapters
  send Bearer when token/env set and no header when unset, root DEBUG logs omit
  token; Node client/attach send Authorization header when token/env set and no
  header when unset; no token leakage in errors; existing client tests green.
- Update docs: `README.md`, `docs/OPERATIONS.md`, `docs/ARCHITECTURE.md`,
  `docs/HANDLER_INTEGRATION.md`, `docs/WORKFLOW.md`, `docs/DEVELOPMENT.md`,
  `docs/VALIDATION_SYSTEM.md`, `docs/development/H2B_ACCESS.md`,
  `docs/development/H9_SECURITY_RESIDUALS.md` (H10 extends H9 auth),
  `docs/development/PRODUCTION_HARDENING.md`, `docs/development/ROADMAP.md`,
  `docs/development/STATUS.md`, `src/templates/integration.html`.

Allowlist: `docs/development/H10_SERVICE_TOKENS.md`, `src/auth.py`,
`src/database/pg_auth.py`, `src/database/schema.sql`, `src/main.py`,
`src/websocket_client/python_client.py`,
`src/websocket_client/js_client.js`,
`src/websocket_client/autocure_handler.py`,
`src/websocket_client/autocure_handler.js`,
`src/websocket_client/client.test.js`, new H10 tests,
`tests/test_websocket_client.py`, `tests/test_distributed_operations.py`,
`tests/test_auth_hardening.py`, `tests/test_server_lifecycle.py` (if needed),
`src/templates/integration.html`, and the docs files listed above. No changes
to H1-H9 contracts, trusted-local auth behavior, or unrelated files.

Acceptance: focused H10 tests plus affected H9/auth/distributed/websocket tests;
full `scripts/verify.py --suite all`; healing
`scripts/verify.py --suite healing`; all 10 integration lanes
(`scripts/verify_integration.py all ...`); fresh zero-context implementation
review READY against this spec before local commit; commit locally without
pushing. Update `docs/development/STATUS.md` and this spec with completion and
verification artifact paths before commit; include local commit hash and
artifacts in final handoff.
