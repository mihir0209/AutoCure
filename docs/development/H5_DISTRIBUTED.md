# H5 persistent sessions, Redis event bridge, publication lock and multi-worker guards

Status: revised for independent spec review. Baseline H4 commit
`9b2e1bf85b92abb7da7b04335b1582a95d42d165` (tree
`cfc52a938eac58e282783bcb884e3fe8f4ce09a9`).

Status: historical H5 contract; H11 supersedes the per-worker live service
socket and log-buffer limits noted below with Redis leases/durable lists while
preserving the session/event/lock and single-worker fallback contracts.

Scope: persist auth sessions in the auth DB for restart/multi-worker sharing;
add idempotent bootstrap scoped session revocation; add Redis event bridge for
dashboard/log/service/revocation events; add distributed publication lock with
renewal and response-failure release; require PostgreSQL + authenticated Redis
for any `workers > 1`; fail startup if multi-worker Redis init/auth fails.
Non-goals/no H6: no durable crash-recoverable job queue/outbox, no Redis cluster.
Multi-worker limits explicitly documented/tested: registrations/owners/user_repos
/active connections are process-local snapshots loaded at startup; job/update
routes require the accepting worker to have the registration (use sticky routing
or restart all workers after registration changes); repo checkouts are
per-worker/local (do not point multiple workers at one checkout for writes);
periodic pull runs per worker unless one worker/disabled; active status is
per-worker. No cross-worker registration sync is added. (H11 later supersedes
the live service socket/log-buffer per-worker limits with Redis leases/durable
lists; H7 later supersedes registration synchronization limits.)

## 1. Persistent sessions and bootstrap

SQLite `_init_db`: `CREATE TABLE IF NOT EXISTS auth_sessions (token_hash TEXT
PRIMARY KEY, username TEXT NOT NULL, expires_at REAL NOT NULL)`; PG
`_ensure_schema`: `auth_sessions(token_hash TEXT PRIMARY KEY, username TEXT NOT
NULL, expires_at DOUBLE PRECISION NOT NULL)`; mirror table in
`src/database/schema.sql`. Tokens remain random `new_session_token()`; DB stores
only SHA-256 hex hash. Exact parity:
- `create_session(user)`: purge rows with `expires_at <= self._now()` and
  mirror expired entries; insert hash/username/now+SESSION_TTL_SECONDS; SQLite
  uses `_conn`+commit+close; PG uses `_conn()` autocommit cursor with `%s` and no
  `commit()`; return raw token. Keep a local `self._sessions[token] =
  (user, expires)` compatibility mirror for H1 private-dict tests and prune it
  on purge/delete.
- `get_session(token)`: None/empty/non-str -> None; hash token; query DB by
  hash; missing or `expires_at <= now` -> delete row/mirror and None; load user
  from DB by username; missing or disabled -> delete session and None; return
  current User (not identity-cached). Update mirror.
- `delete_session(token)`, `delete_user_sessions(username)`, `close_all_sessions`:
  delete matching DB rows and mirror; no other users affected.
- H2a bootstrap idempotence/scoping and partial progress: validate inputs,
  compute desired admin hash, inspect existing admin/legacy candidates. If admin
  already role admin, disabled false and `verify_password(password, hash,
  salt)[0]` true, do not rewrite it; otherwise update/insert admin row and
  commit/autocommit it immediately (preserving H2a partial-progress contract:
  a later legacy-scan failure leaves the rotated admin committed and legacy
  rows still active). Then scan other users and disable those whose password
  verifies as username, commit/autocommit each batch; errors propagate after
  admin commit. Serialize concurrent PG bootstrap on one dedicated
  autocommit connection holding `SELECT pg_advisory_lock(hashtext('autocure_
  bootstrap'))` until finally-unlock/close; SQLite uses existing connection
  semantics (multi-worker requires PG; single-worker SQLite no cross-process
  lock needed). Revoke sessions only for affected users: admin sessions only
  when admin row was actually created/changed; SQLite deletes admin session
  rows and commits them on the same connection immediately after the admin
  commit and before the fallible legacy scan; PG autocommit deletes them
  immediately; each legacy disabled-user session delete is also committed
  immediately (SQLite) or autocommitted (PG) with that disable batch so a
  later scan failure cannot roll back already-committed admin/legacy
  revocations. Legacy users disabled during scan get their sessions revoked for
  those usernames only; no-op startup calls no session purge. Second worker/no-op
  startup preserves sessions. Existing H2a partial-progress tests remain valid
  unchanged (fake SQLite `_conn` wrappers forward execute/commit/close as
  before; `tests/test_runtime_profile.py` PG fake/cursor updated for
  auth_sessions SQL, admin lookup, advisory lock SQL and session assertions
  changed from object identity to active username/role preserved for an
  unaffected active user row; revocation assertions specifically cover changed
  admin and disabled legacy usernames, updating line-506 expectation;
  `tests/test_auth_hardening.py` PG fakes updated similarly). Rotation/disable
  revokes affected users' sessions. Legacy scan query filters enabled rows only
  (`disabled = FALSE` PG / `disabled = 0` SQLite) and revokes sessions only for
  usernames actually transitioned enabled -> disabled, so repeated/no-op
  workers do not rewrite or revoke already-disabled rows.

## 2. Config and multi-worker startup

`SystemConfig.workers: int = 1`; `load_config` parses `AUTOCURE_WORKERS`
(None/"" ->1; strip digits only 1..32 else ValueError `AUTOCURE_WORKERS must be
between 1 and 32`). Any `workers > 1`: require `DB_TYPE == "postgres"` else
ValueError `AUTOCURE_WORKERS>1 requires DB_TYPE=postgres`; require
`REDIS_PASSWORD` non-empty after strip else ValueError
`AUTOCURE_WORKERS>1 requires authenticated Redis`; require
`UVICORN_RELOAD` not truthy (`1`/`true`) else ValueError
`AUTOCURE_WORKERS>1 cannot be combined with reload`. Startup guard before
files/imports. `main()` computes reload; passes `workers=config.workers` to
`uvicorn.run` (add kwarg all calls) and app target `'main:app'` when reload or
workers>1 else app. Lifespan when workers>1 calls `await
redis_service.initialize()` and requires `redis_service._initialized and
redis_service.redis is not None`, else raise RuntimeError (startup fails before
serving); RedisClient auth failure propagates fail-closed. Trusted-local
workers default 1; >1 also obeys PG+authenticated Redis guard. `.env.example`
comments `# AUTOCURE_WORKERS=1` + production requirements; container
tests/asserts; scrub `AUTOCURE_WORKERS` mixed-case in conftest/test_runtime/
test_access/test_launchers/worker/verify and add to contamination tests
(test_verification/test_integration/test_request_limits).

## 3. Distributed helpers/event bridge/publication lock

`src/distributed.py` pure stdlib/asyncio:
`EVENTS_CHANNEL="autocure:events"`, `PUBLISH_LOCK_PREFIX="autocure:publish:"`,
`worker_origin()` random hex, `envelope(origin, kind, payload)->dict`.
`publish_event(redis, origin, kind, payload)->bool`: None redis -> False;
`await redis.publish(EVENTS_CHANNEL, json.dumps(envelope))` -> True; any
exception logs bounded type name and returns False (never raises).
`acquire_lock(redis, key, owner, ttl=300)->bool`: `SET key owner NX EX ttl`;
returns True acquired, False held; Redis exception raises (caller maps to 503).
`renew_lock(redis, key, owner, ttl=300)->bool`: atomic Lua compare-PEXPIRE or
GET-and-PEXPIRE script (`if get==owner then expire`); returns False lost/error.
`release_lock(redis, key, owner)->bool`: atomic Lua compare-and-DEL; False if
not owner/error. `lock_exists(redis,key)->bool` catches errors False.

- `src/main.py`: PG schema/seed race: `PgAuthManager.__init__` uses one
  dedicated autocommit connection (psycopg2.connect with copied literal
  connection dict) holding `SELECT pg_advisory_lock(hashtext('autocure_auth_
  schema'))` around `_ensure_schema()` and `_seed_admin()` until finally
  unlock/close, serializing CREATE TABLE IF NOT EXISTS auth_sessions/existing
  tables/indexes and seed across fresh/upgraded multi-worker startup; bootstrap
  later uses separate `autocure_bootstrap` lock. SQLite init stays transactional
  `_init_db`. `tests/test_pg_connections.py` is added to allowed files and
  updated: constructor connects once/closes once for schema+seed lock (explicit
  `_conn()` test still asserts literal parameters/closure/one close); runtime-
  profile PG no-seed constructor test patches the lock/startup helper so the
  "no connection" assertion remains meaningful; auth-hardening `_fake_pg_manager`
  supplies a fake lock-capable connection. Test simultaneous PG worker schema
  startup/advisory SQL.

`src/main.py`: `WORKER_ORIGIN=uuid4().hex`. ConnectionManager:
- `dashboard_tokens` maps WebSocket -> SHA-256 hex of session token (not raw).
- `add_log(user_id, log_entry, *, publish=True)`: sanitize/buffer as H4; if
  `publish` and Redis available schedule `publish_event` kind `log` with exact
  payload `{"user_id": <truncated str>, "entry": <sanitized LogEntry
  model_dump(mode="json") bounded to max_log_message_bytes/max_ws_message_bytes>}`.
  `publish=False` remote path performs no publish, no Redis buffer write
  (`_redis_buffer` skipped when publish=False), no analysis/broadcast. Ingress
  `/ws/logs` keeps existing explicit `broadcast_dashboard({"type":"log",...})`
  as the single dashboard log frame source; remote `log` event validates
  payload dict with str user_id and entry dict, rebuilds
  `LogEntry.model_validate(entry)` (invalid -> ignore/log bounded) and applies
  only bounded local buffer + `_has_errors` via `add_log(..., publish=False)`
  without another dashboard frame, analysis, Redis buffer write or republish.
- `broadcast_dashboard(data)`: local bounded send as H4, then if Redis available
  schedule `publish_event(origin, "dashboard", data)`; remote `dashboard` event
  calls local-only `_broadcast_dashboard_local`.
- `send_message(user_id,message)`: local send as existing then publish kind
  `service_message` payload `{user_id, message: message.model_dump(mode='json')}`;
  remote applies local-only send_message.
- Revocation uses token hashes: publish kind `close_dashboard_tokens` payload
  `{token_hashes:[...]}`; remote closes matching local dashboard sockets and,
  since H9, matching production service-log sockets; no raw tokens/payloads
  logged. `page_logout` (now POST+CSRF in production, GET 405) computes hash of
  token before delete, local-closes both socket classes for that hash, publish
  hash; login rotation/delete collect revoked token hashes returned by auth
  helper `revoked_session_hashes(username)` before
  delete_user_sessions/delete_user, close local user/token for dashboard and
  service sockets, publish hashes. Delayed events only close sockets whose token
  hash was revoked, never a new login's token. Publish failures never fail
  logout/login/delete. Multiple call sites include login route, signup route,
  dashboard login rotation, logout, delete user.
- Subscriber: lifespan when Redis available (or workers>1 required) starts one
  dedicated task with `redis_service.redis.pubsub(ignore_subscribe_messages=
  True)` subscribing EVENTS_CHANNEL; parse JSON, validate envelope dict/origin/
  kind/payload; skip if `origin == WORKER_ORIGIN` before dispatch; malformed/
  unknown kinds log bounded warning/count and continue; dispatch
  dashboard/log/service_message/close_dashboard_tokens via local-only helpers;
  exceptions per message caught/continue. On Redis connection error/missing
  pubsub, close pubsub and retry with bounded backoff (0.2..5s) until cancelled;
  never republish received events. Shutdown cancels subscriber, closes its own
  pubsub, awaits cancellation before `redis_service.close()`, and subscriber
  cleanup never clears or mutates the shared `redis_service.redis` client;
  shutdown still calls `redis_service.close()` afterward as existing. When
  Redis unavailable single-worker, no subscriber/publish; existing behavior
  unchanged.
- Publication lock: `async _report_publishing(report_id)` returns True if local
  `_publishing_reports` or (Redis available and `lock_exists`); Redis errors
  fall back local state. Exact Redis-error contract for acquire/release:
  workers>1 -> acquire exception returns HTTP 503 `Publication lock unavailable`;
  single-worker with Redis present logs bounded warning and proceeds with the
  local claim only (no renewal/release because lock not acquired). Acquired ->
  start renewal task every 100s (`renew_lock`, stop if False). Apply route:
  after all existing validations/checks `acquire -> synchronous local
  `_publishing_reports` recheck -> re-fetch report and revalidate existence/
  user/type/fix_status/blocker/proposals -> set local claim -> start renewal ->
  return _PublicationResponse`. Acquire `PUBLISH_LOCK_PREFIX+report_id` owner
  WORKER_ORIGIN ttl=300; held -> 409 `This report is already being published`.
  After any awaited acquire attempt, including a caught single-worker Redis
  error, re-check `_publishing_reports` synchronously (409 if claimed). All
  post-acquire apply checks (local recheck, re-fetch/revalidation, errors) run
  in try/except that cancels renewal and releases the acquired Redis lock
  owner-checked before raising/returning errors; ownership transfers only when
  the route returns `_PublicationResponse` (its finally releases). Delete uses
  the same `acquire -> sync local recheck -> re-fetch existence -> delete ->
  finally release` sequence; any post-acquire delete failure also releases the
  lock owner-checked (no leak until TTL). `_PublicationResponse.__call__` finally cancels
  renewal, releases Redis lock owner-checked if acquired, removes local claim
  (covers failed send/background exception/cancel); background publication
  final also releases/idempotent. Meta/list `publishing` use `await
  _report_publishing`. Delete route atomically closes the delete/apply race:
  after report-exists check, acquire the same publication lock when Redis is
  available (held -> 409 existing publication message; workers>1 Redis error ->
  503; single-worker Redis error warns/proceeds local); also reject if local
  `_publishing_reports`; delete report inside try while lock held, release
  owner-checked lock in finally (or local set removed); after awaited acquire
  (including single-worker Redis-error fallback) synchronously re-check
  `_publishing_reports` and re-fetch report existence before deleting (404/409
  as appropriate), closing delete/apply races. Existing publishing tests
  remain.

## 4. Docs/tests

Docs README/ARCHITECTURE/OPERATIONS/PRODUCTION_HARDENING: H4 commit `9b2e1bf`,
H5 status/features; remove in-memory-session/one-worker/no-password/single
process stale claims; document multi-worker requirements (Postgres +
authenticated Redis, workers 1..32, no reload), persistent sessions/bootstrap
scoping, event bridge, publication lock/TTL renewal, and explicit per-worker
limitations from scope. `.dockerignore` add `!src/distributed.py`.
`docker-compose.yml` add `AUTOCURE_WORKERS: "1"`; keep WEB_CONCURRENCY note or
replace; container tests assert workers=1 and distributed allowlist.

Tests new `tests/test_distributed_operations.py`: SQLite/PG sessions round-trip
sharing/two managers/restart/revocation/expiry injected now/disabled+deleted
user rejection/empty token/hash-only raw DB/bootstrap idempotent second startup
preserves sessions rotation/disable revokes affected only; config workers
bounds/guards/reload conflict/env scrub/.env/container; distributed helper
envelope/publish no-redis/error false/lock acquire-held-release wrong owner
Lua-equivalent fake/real? offline fake redis for atomic methods semantics;
event bridge fake redis/pubsub: origin skip, malformed/unknown ignored, bounded
dashboard/log/service/close dispatch, remote log no dashboard/publish/redis
buffer/analysis, revoked token hash only closes matching old socket not new,
publish errors don't fail logout/login, subscriber retry/cancel cleanup order;
uvicorn target/workers/reload mocked and subprocess import `'main:app'` with
src path; publication lock double worker conflict/release on response failure/
renewal heartbeat/lost owner/delete/meta/list publishing flags/Redis error
single vs multi; multi-worker registration limitation test (worker B lacks
registration -> documented 404/behavior). Update `tests/test_auth_hardening.py`
H1 private `_sessions` assertions to persisted-row/behavior/equivalent mirror
and fake PG cursor/connection to support auth_sessions SQL (`SELECT/INSERT/
DELETE/UPDATE`, disabled/deleted user retrieval) while preserving hash/cookie/
revocation assertions; update `tests/test_runtime_profile.py` fake PG session
identity assertion to compare username/role fields; update
`tests/test_request_limits.py` scrub mixed workers. Integration
`integration/redis_checks.py` add real Redis two-manager? At least event
publish/subscribe and publication lock acquire/release/TTL semantics using real
Redis and cleanup; scrub workers. Acceptance same full/healing/integration
commands plus new tests and `scripts/verify_containers.py` optional Docker/Linux;
fresh spec READY before implementation, fresh implementation READY before local
commit; no push.

Allowed files: new `docs/development/H5_DISTRIBUTED.md`,
`src/distributed.py`, `tests/test_distributed_operations.py`; modified
`src/auth.py`, `src/database/pg_auth.py`, `src/database/schema.sql`,
`src/config.py`, `src/main.py`, `.dockerignore`, `.env.example`,
`docker-compose.yml`, `README.md`, `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`,
`docs/development/PRODUCTION_HARDENING.md`, `tests/conftest.py`,
`tests/test_runtime_profile.py`, `tests/test_access_control.py`,
`tests/test_launchers.py`, `tests/test_verification_runner.py`,
`tests/test_integration_runner.py`, `tests/test_request_limits.py`,
`tests/test_auth_hardening.py`, `tests/test_pg_connections.py`,
`tests/test_container_config.py`,
`integration/worker.py`, `integration/redis_checks.py`, `scripts/verify.py`.
