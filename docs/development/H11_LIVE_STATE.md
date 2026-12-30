# H11 cross-worker live service sockets and durable log buffers

Status: READY after independent spec re-reviews; implementation complete and
verified locally (pending local commit).
Baseline H10 commit `74acc3773d247c6e6cc073c923e910b754faa709`.

Scope: finish H5/H7's delegated live-state limits for multi-worker deployments
that use PostgreSQL and authenticated Redis. When Redis is available, enforce
one global live service WebSocket owner per service ID across workers with a
lease, heartbeat, replacement close event and Redis-backed connection snapshot;
store each service's bounded recent log buffer (last 2000 full `LogEntry`
values) in Redis (AOF-backed in Compose) so any worker or restart reads the same
buffer; expose aggregated connection/log counts/status in existing API routes.
When Redis is unavailable in single-worker/trusted-local operation, preserve the
existing local `ConnectionManager` maps and behavior exactly.

Non-goals: no Redis cluster; no guaranteed event delivery/ordering beyond H5's
best-effort bridge; no durable dashboard sockets; no cross-worker checkout,
job or registration semantics changes (H7/H8 remain authoritative); no change
to H9/H10 auth, service-token formats, socket revocation codes or logout
contracts; no change to legacy `RedisService.buffer_log`/`get_buffered_logs`
direct-buffer API semantics used by existing checks; no hosted CI, live
provider credentials, deployment/Compose changes or log-buffer TTL policy beyond
explicit clear/delete; no new external dependencies.

## 1. Distributed live-connection helpers

Add to `src/distributed.py` (pure async Redis helpers, no FastAPI imports):

- `LIVE_CONNECTION_KEY_PREFIX = 'autocure:live:connection:'`
- `LIVE_CONNECTION_TTL_SECONDS = 60`
- `LIVE_CONNECTION_HEARTBEAT_SECONDS = 20`
- `live_connection_key(service_id: str) -> str` returns prefix + service_id.
- Lua-backed helpers using `redis.eval(script, 1, key, ...)`:
  - `claim_live_connection(redis, service_id, value: str, ttl: int) -> tuple[Optional[str], Optional[int]]`:
    atomically reads prior value and its `PTTL` (ms), sets key to new value
    with `EX ttl`, and returns `(previous_value, previous_pttl_ms)` (previous
    value None and PTTL `<0` when absent). Redis/argument errors propagate.
  - `restore_live_connection(redis, service_id, claimed_value: str,
    previous_value: Optional[str], previous_pttl_ms: Optional[int]) -> bool`:
    atomically restores a superseded claim rollback only when current value
    equals `claimed_value`. A valid prior exists only when `previous_value` is
    a non-None string and `previous_pttl_ms` is an int `> 0`; then restore with
    `PSETEX previous_pttl_ms previous_value`. If prior is absent/invalid
    (`None`, non-string, `PTTL` missing/None/`<=0`), delete the claimed key
    (only when current still equals claimed_value). Return True/False; Redis
    errors propagate. This prevents a stale claimant from erasing a newer
    owner's lease during post-claim guard failure.
  - `renew_live_connection(redis, service_id, value: str, ttl: int) -> bool`:
    atomically `EXPIRE`s only if current value equals `value`; returns
    True/False; Redis errors propagate.
  - `release_live_connection(redis, service_id, value: str) -> bool`:
    compare-delete only if current value equals `value`; returns True/False;
    Redis errors propagate.
- Connection value JSON is built in `main.py` with exactly
  `{connection_id, worker, user_id, connected_at}` (no tokens, hashes,
  usernames, emails, repo data or IPs), `json.dumps(..., sort_keys=True,
  separators=(',', ':'))`, bounded UTF-8 byte length
  `len(value.encode('utf-8')) <= 1024` for claim build/prior-value parsing and
  snapshot reads; `worker = WORKER_ORIGIN`; `connected_at` is the UTC ISO string
  of `WebSocketConnection.connected_at`.
- `LIVE_CLOSE_EVENT_KIND = 'close_service_connection'`; event payload is exactly
  `{user_id: service_id, connection_id: previous_connection_id}` (strings only,
  no credentials). Malformed/oversized prior JSON is logged with a bounded
  warning and ignored (new claim still succeeds); `connection_id` must be
  non-empty string `<= 64` chars and `user_id` valid service ID `<= 128` chars.

## 2. Live socket claim, replacement, heartbeat and release

`ConnectionManager` additions in `src/main.py`:

- `register_connection(..., connection_id: Optional[str] = None)` uses the
  supplied non-empty string connection ID (`len <= 64`, else `ValueError`) when
  present; callers in tests/other paths keep generated `uuid4`.
- `live_claims: Dict[WebSocket, tuple[str, str]]` maps local socket -> claimed
  `(service_id, serialized_value)`. Lifespan shutdown awaits/clears remaining
  claim releases and clears this map with existing maps. `_remove_service_metadata`
  does NOT drop `live_claims` by itself; `disconnect()` must capture/pop the
  claim and schedule the compare-delete release **before** calling
  `_remove_service_metadata()` and **before** the stale-socket early return so
  normal disconnects release the lease (a stale socket compares its old value
  and cannot delete the new owner's key). Replacement via `register_connection`
  leaves the old socket's claim until that old socket's own `disconnect()`
  releases it.
- Distributed mode helper: `_active_redis()` non-None means Redis is available;
  `config.workers > 1` requires Redis (H5 startup already fails without it).
  Redis failure handling during claim:
  - `workers > 1`: fail closed — if `_active_redis()` is None or claim raises,
    if the socket is still current disconnect local maps (suppress dashboard
    disconnection), close socket code `1011`, emit no connection/dashboard event
    and do not enter receive loop; if the socket was already replaced/revoked
    during the claim await, only return. If a Redis client exists and claim
    raised after a possible server application, best-effort compare-delete the
    new value only (never touching a newer owner) before closing.
  - `workers == 1` and Redis active but claim raises: log bounded warning with
    exception class only, continue local without a claim/heartbeat; local
    fallback behavior preserved.
  - Redis unavailable (`_active_redis() is None`) and `workers == 1`: skip
    distributed claim/heartbeat entirely; trusted-local/single-worker behavior
    unchanged.

`ConnectionManager.connect(websocket, user_id, *, username=None, token=None,
connection_id=None)` accepts the optional connection ID, calls `accept()` +
`register_connection(..., connection_id=connection_id)`, closes any local
previous socket with code `1000`, keeps the bounded connection log, and returns
`(previous, connection_id)`. Trusted-local `websocket_logs` uses that returned
`connection_id` and runs the same claim/guard/event logic below when Redis is
active; no-auth trusted-local behavior remains otherwise unchanged.

Handshake claim flow (production after H9/H10 auth/revalidation, and
trusted-local after `manager.connect`) before emitting the connection
log/dashboard event or entering the receive loop:

1. If Redis is active (or `workers > 1`), build the claim value using the new
   connection ID and call `claim_live_connection` with
   `LIVE_CONNECTION_TTL_SECONDS`.
2. After the claim await, first verify
   `manager.websockets.get(user_id) is websocket` and
   `manager.active_connections.get(user_id).connection_id == connection_id`.
   If not (revocation/local replacement won during await), call
   `restore_live_connection(redis, user_id, value, previous_value,
   previous_pttl_ms)` (restoring any prior owner value/TTL, or deleting
   only this value when no prior owner existed); do not store a claim,
   parse/publish no previous close event, and return without
   connection/disconnection events or loop. Redis rollback error logs class
   only (lease expires within TTL).
3. Only when still current: store `live_claims[websocket] = (user_id, value)`;
   if the returned previous value is valid JSON and has a different
   `connection_id` (validated per section 1), publish exactly one
   `close_service_connection` event via `manager._publish` (no tokens/hashes).
4. Claim failure handling follows the mode rules above; never disconnect/close a
   newer socket that replaced this one during the await.
5. `manager.renew_live_claims(redis)` iterates local `live_claims`: for each
   current local connection calls `renew_live_connection` inside its own
   `try/except` so one Redis failure does not skip renewing remaining claims;
   if renewal returns False (lease lost/key gone), disconnects locally first
   (suppresses disconnection broadcast), best-effort closes socket code `1000`,
   removes claim and keeps log buffers; Redis exceptions log class only and
   keep that socket/claim for next heartbeat.
   Stale claim entries whose socket is no longer `manager.websockets[user_id]`
   are released compare-delete and removed without closing the current socket.
6. Lifespan starts a heartbeat task when Redis is active:
   sleep `LIVE_CONNECTION_HEARTBEAT_SECONDS` (20) then
   `await manager.renew_live_claims(redis)`. Shutdown order (with Redis client
   still open): first drain/await pending service log write chains
   (`flush_all_service_log_writes`) and tracked pending claim-release work
   (`drain_pending_claim_releases`, including claims popped by `disconnect()`
   before cancellation), then cancel/await the heartbeat task, then directly
   `await manager.release_live_claims(redis)` (not via `schedule`) to
   compare-delete remaining local claims, then cancel/await any remaining
   `manager.tasks`, then clear maps, then close Redis. Redis expires keys
   within TTL if shutdown release fails.
7. `disconnect(user_id, websocket)` pops any `live_claims` value for that socket
   immediately after entry (before metadata removal and stale early return) and
   records `(service_id, value)` in a manager pending-release set plus schedules
   a compare-delete release task via `manager.schedule` guarded against no
   running loop; successful task completion removes the pending entry; lifespan
   `drain_pending_claim_releases` awaits/executes tracked entries before task
   cancellation so no release is lost. Stale replacement sockets never delete
   the new owner's key because release compares the exact serialized value.

Remote event handling in `_apply_remote_event`:

- `kind == LIVE_CLOSE_EVENT_KIND` validates payload shape (valid service ID
  `<= 128`, connection ID non-empty str `<= 64`; extra keys ignored) and, when
  `manager.active_connections[user_id].connection_id` matches the payload,
  disconnects that local socket first (suppressing dashboard `disconnection`
  broadcast), best-effort closes it with code `1000`, preserves log buffers and
  does not affect a newer local connection. No match is a no-op; malformed
  payload logs one bounded warning.
- Existing H5/H7/H9/H10 event kinds and revocation codes (`1008`) remain
  unchanged. A `registration` delete/identity replacement still removes local
  sockets/buffers per H7; H11 claim release schedules cleanup.

## 3. Durable service log buffers in Redis

Extend `src/database/redis_service.py`:

- `PREFIX_SERVICE_LOGS = "autocure:logs:"`; key is
  `autocure:logs:<service_id>`.
- `append_service_log(user_id: str, entry: dict, max_entries: int = 2000) -> int`:
  JSON-serialize the full bounded entry
  (`ensure_ascii=False, default=str, separators=(',', ':')`) and pipeline
  `rpush` + `ltrim(key, -max_entries, -1)` (keep newest 2000, oldest->newest);
  no `EXPIRE` (AOF/volume persistence; bounded by trim). Return list length.
  Redis errors propagate; input serialization errors propagate.
- `get_service_logs(user_id: str, limit: Optional[int] = None) -> list[dict]`:
  `lrange` last `limit` entries (`-limit..-1`) or all (`0..-1`), parse JSON
  objects in oldest->newest order; malformed entries skipped with bounded
  warning; Redis errors propagate.
- `clear_service_logs(user_id: str) -> int`: `delete(key)`.
- Keep legacy `buffer_log`/`get_buffered_logs`/`clear_log_buffer`
  (`logs:<user>:<repo>`, 1000 cap, 1h TTL) unchanged for existing direct tests.
- Add safe wrappers in `src/utils/cache.py`: `append_service_log`,
  `get_service_logs`, `clear_service_logs`; return `0`/`None`/`False` on
  unavailable Redis or exceptions (log debug without entry payloads), mirroring
  existing cache wrappers. `get_service_logs` returns `None` on
  unavailable/error, `list[dict]` (possibly empty) on success so callers can
  distinguish authoritative empty from fallback.

`ConnectionManager` log behavior / reads:

- `add_log(user_id, log_entry, publish=True)` keeps updating the local
  `log_buffers` mirror (last 2000) and `_has_errors` synchronously for
  compatibility/tests/fallback. Only when `publish=True` (local WebSocket
  ingress) and `_active_redis()` is present, schedule persistence of the full
  bounded entry via `cache.append_service_log`; keep a `RuntimeError` guard for
  synchronous tests/callers with no running loop (close/ignore coroutine, do
  not fail `add_log`). Remote `log` events (`publish=False`) continue updating
  the local mirror but must not write Redis again (no duplicates). Stop calling
  the legacy `_redis_buffer`/`utils.cache.buffer_log` subset path from ingress.
- Ordered per-service writes: maintain a per-service write chain/tail task so
  scheduled appends and clears for the same `user_id` execute strictly in
  enqueue order (never concurrent/reordered). Track a sticky
  `_log_write_failed` marker (storing the latest/max failure sequence across
  repeated failures) for a service when any Redis append fails; do NOT clear it
  on a later successful append (a lost earlier entry remains only in local
  mirror); clear it only when a successful explicit clear or best-effort
  registration clear succeeds and no failure occurred after that clear's
  boundary. Provide
  `async ConnectionManager.flush_service_log_writes(user_id)` awaiting the
  current tail (including all appends scheduled before the call; catches task
  exceptions and logs class only) and `flush_all_service_log_writes()` for
  shutdown.
- `async def get_service_logs(user_id: str) -> list[LogEntry]`: `await
  manager.flush_service_log_writes(user_id)` first so immediate post-send GETs
  see the full latest entries (no empty/stale race). When `_active_redis()` is
  present and the service is not marked write-failed, call
  `cache.get_service_logs(user_id)` (no limit), validate each dict with
  `LogEntry.model_validate`; a successful list is authoritative even when empty
  (malformed entries skipped, logs class/count only, no payload). If Redis is
  unavailable, wrapper returns `None`, or the service write-failed marker is
  set, fall back to the local `log_buffers.get(user_id, [])`. No Redis active:
  return local list. Provide `async def has_service_errors(user_id)` deriving
  ERROR/FATAL/CRITICAL from the full authoritative list.
- Clear boundary/generation: each local `add_log` gets a monotonic per-service
  sequence number. Creating a clear synchronously captures a
  `clear_boundary` (current sequence) and installs the clear link as the next
  chain link **before** the first await (any append scheduled after clear starts
  chains behind clear; pre-clear appends drain before it). On successful clear,
  remove only local buffer entries with sequence `<= clear_boundary` (entries
  appended while clear was in flight remain in local mirror and Redis), recompute
  `_has_errors` from remaining local entries, and clear the sticky failure
  marker only if its failure sequence `<= clear_boundary` (post-boundary
  failures keep marker). On failed clear, local entries/marker remain untouched.
- `async def clear_service_logs(user_id: str, *, publish: bool = True,
  best_effort: bool = True) -> bool`: installs the clear link/boundary as above
  and the endpoint awaits that link's result. Exactly one Redis delete is
  attempted per clear path:
  - Explicit (`best_effort=False`) when Redis active: if
    `cache.clear_service_logs` returns False, log warning class only and return
    False without clearing local entries/marker or publishing so endpoint can
    respond 503 `"Log store unavailable"`. On success clear local entries per
    boundary and marker (if pre-boundary), and publish `CLEAR_LOGS_EVENT_KIND =
    'clear_service_logs'` `{user_id}` (valid service ID str `<= 128`; malformed
    remote payloads ignored) once; do not perform a second delete. When Redis is
    inactive, clear local entries/marker per boundary and publish as before.
  - Best-effort cleanup (registration lifecycle): attempt Redis delete once;
    if it returns False log warning class only and return False without clearing
    local entries/marker or publishing (stale Redis key remains until a later
    successful clear/delete). If Redis inactive or delete returns True, clear
    local entries/marker per boundary and publish clear event when requested.
    Remote clear handler clears local entries/marker only (shared Redis key
    already cleared by initiator). New appends scheduled after clear chain after
    clear and are retained locally and in Redis.
- `periodic_flush_all()` remains local auto-flush compatibility when Redis is
  unavailable, but is a no-op for clearing buffers while Redis is active
  (durable buffers persist across workers/restarts until explicit clear,
  registration delete/identity replacement or Redis key deletion). Explicit
  `flush_logs(force=True)` local helper remains for existing tests; API clear
  uses the async method.

API/lifecycle integration:

- `GET /api/v1/logs` (async) gathers candidate IDs from local `log_buffers`
  keys plus `user_registrations`, applies existing production/trusted-local
  visibility filtering, reads each via `await manager.get_service_logs(uid)`
  (awaiting pending writes), takes last `limit` per service, adds `user_id`,
  sorts descending by timestamp and returns `{"logs": ...}` with existing
  shape/limit.
- `GET /api/v1/logs/{user_id}` (async) returns
  `{"user_id", "total_logs": len(logs), "has_errors": derived error bool,
  "logs": [log.model_dump() for log in logs[-limit:]]}`; existing auth/path
  scoping unchanged.
- `DELETE /api/v1/logs/{user_id}` (async) uses
  `await manager.clear_service_logs(user_id, publish=True, best_effort=False)`;
  if Redis active and clear fails return 503 `{"detail":"Log store unavailable"}`
  without clearing local buffers/publishing; otherwise return existing
  `{"status":"cleared","user_id":...}`. Log clear events propagate local mirror
  clears to other workers.
- Registration lifecycle/identity clearing: extend the H7 internal helpers so
  the lock-protected apply/remove paths report `cleared`/`identity_replaced`
  distinctly from metadata-only updates (`preserve=True`):
  - `_apply_registration_locked`/detailed sync helper returns a clear flag true
    only for local create or identity replacement (not metadata-only updates);
    `_sync_registration_from_store` keeps its existing `(changed, socket)`
    public two-tuple (optional internal detailed helper returns the extra flag)
    so H7 contracts/tests stay compatible.
  - Durable Redis logs are cleared only by the authoritative local
    register/re-register and unregister routes and explicit DELETE endpoint.
    Local registration routes clear durable logs after lock release
    (`await manager.clear_service_logs(uid, publish=True, best_effort=True)`)
    before publishing registration upsert/delete events, and always after
    disconnecting/closing any invalidated local sockets so late frames cannot
    append after the clear. Authoritative-delete clear flag is true even when
    no local row existed (store-only delete still clears any stale Redis logs).
  - Remote `registration` events, `_sync_registration_from_store` and
    `_reconcile_registrations` never delete shared Redis logs: when their
    clear/identity-replaced flag is true (or delete), they disconnect/close
    invalidated local sockets first and then clear **local mirrors only**
    (`log_buffers`/`_has_errors`/marker); a delayed upsert/reconcile on another
    worker must not wipe logs being written by the authoritative worker.
    Metadata-only upserts preserve both local and Redis logs. H9/H10 token
    revocation closes sockets without clearing log buffers.
- `get_logs`/`get_all_logs`/clear/status paths must never log raw log entry
  payloads, credentials or session/service tokens; existing privacy rules stay.

## 4. Aggregated connection visibility

Add `async ConnectionManager.connection_snapshot() -> dict[str, dict]`:

- If Redis active: iterate `scan_iter(match='autocure:live:connection:*',
  count=100)` (or equivalent async scan), `GET` each key, reject raw value
  strings longer than `1024` bytes before parsing, parse JSON; validate suffix
  is a valid service ID `<= 128` matching JSON `user_id`, `connection_id`
  non-empty str `<= 64`, `worker` and `connected_at` non-empty strings bounded
  (`worker <=128`, `connected_at <=64`; malformed warnings never include payload
  values). Include valid values as `{connection_id, worker, connected_at}` (no
  credentials). Redis scan/read errors log class only and fall back to local
  snapshot.
- When Redis is active and `config.workers == 1`, merge local
  `active_connections` entries that have no `live_claims` entry (single-worker
  claim-failure fallback) into the snapshot so `/status`, `/connections` and
  `/user/{id}` still report those sockets connected; claimed local sockets are
  already represented by Redis values.
- If Redis unavailable: return local `active_connections` keyed by service ID
  with `{connection_id, worker: WORKER_ORIGIN,
  connected_at: connected_at.isoformat()}`.
- Update existing endpoints to use this snapshot (async):
  - `/api/v1/connections`: `status`/`last_connected_at` derive from snapshot
    instead of local `active_connections`; report/report fields/visibility/
    response shape unchanged.
  - `/api/v1/dashboard/summary`: `active_connections` count, `total_logs` and
    `total_errors` derive from visible snapshot/durable logs; candidate UIDs
    include registrations, local buffer keys and snapshot keys; role scoping
    unchanged.
  - `/api/v1/status` (`active_connections` count, viewer/admin visibility) and
    `/api/v1/user/{user_id}` `connected` bool derive from snapshot. Any other
    existing API count reading local `active_connections` updates likewise.
- Local no-Redis tests must produce the exact same JSON results as before.

## 5. Tests, integration and docs

Add focused tests `tests/test_h11_live_state.py` plus updates to existing
suites/integration:

- Pure helpers: claim sets TTL/returns previous; renew only matching value;
  release compare-delete; malformed/oversized previous JSON handling; Redis
  exception propagation.
- Ownership: two manager/socket instances claim same service with different
  connection IDs; first gets replacement close event; remote event closes only
  matching old connection code 1000/disconnect-before-close/no dashboard
  disconnection/buffer preserved; stale event for old ID cannot close new
  socket; heartbeat renew keeps matching lease, lost/replaced lease closes local
  socket 1000 and preserves buffers, one failed renew does not skip other
  claims, Redis heartbeat error keeps socket; disconnect captures/schedules
  lease release before metadata removal and stale-socket early return, and
  replacement stale socket compare-release cannot delete new owner key; claim
  failure workers>1 (including `_active_redis() is None`) closes 1011/no events,
  workers==1 logs warning and continues local with snapshot/API still showing
  connected; post-claim revocation/replacement rollback uses
  `restore_live_connection` (restores previous value with PSETEX when current
  equals claimed value and prior TTL is positive; otherwise deletes claimed
  value only when still current; no-match returns False leaving newer owner
  untouched) without events or previous close event; trusted-local Redis-active
  connect claim/replacement; supplied `connection_id` >64 raises ValueError;
  claim exception with Redis client compare-deletes own value only; restore
  invalid-prior cases (None/0/negative TTL/missing TTL) delete claimed key and
  no-match returns False; lifespan cancellation/release order, clears live
  claims and cancels heartbeat.
- Durable logs: RedisService append/get/trim/clear full-entry JSON and
  malformed-entry skipping; cache wrappers return None/false on unavailable
  (clear returns True on absent key); ingress writes full entry once in enqueue
  order, remote `log` event no duplicate write; immediate post-send GET sees
  entry via awaited write chain; append failure marks service write-failed
  sticky across later successful appends until clear boundary success and reads
  fall back local; reads authoritative across two managers sharing Redis
  including full fields, total/has_errors/limit/order; fallback local when Redis
  unavailable/error/write failed; clear is chained before subsequent appends,
  awaits pending writes, clears both mirrors via event, explicit DELETE fails
  503 on active Redis clear failure with one delete attempt; send-then-clear,
  clear-then-send and concurrent clear-in-flight-plus-send preserve post-boundary
  entries and local mirror; periodic_flush no-op while Redis active;
  registration delete/recreate clears Redis from authoritative routes while
  remote/reconcile identity replacement clears local mirrors only and
  metadata-only upsert preserves logs and store-only delete clears stale Redis;
  best-effort registration clear failure retains local/marker and publishes
  nothing; explicit successful clear performs exactly one delete; clear-event
  malformed/oversized payloads ignored; clear-after-socket-close ordering; API
  endpoints and visibility/scoping; privacy scan (raw log messages/tokens
  absent from logs/events where not declared payload).
- Snapshot/API: connection snapshot from Redis across managers, malformed JSON/
  invalid service ID/mismatched user_id/overlong fields/oversized raw value
  skipped, unclaimed single-worker local merge, Redis read error fallback local;
  `/connections`, `/dashboard/summary`, `/status`, `/user` counts/status across
  workers; no-Redis JSON parity with existing tests.
- Real Redis integration checks in `integration/redis_checks.py`: exercise new
  claim/renew/release/restore helpers (including restore compare/no-match and
  PSETEX TTL), service log append/get/trim/clear with real authenticated Redis,
  assert pre-restart durable log key survives the existing Redis save/restart
  with exact newest full entry and `TTL == -1`, and assert app ingress writes
  only the new full-entry key (no legacy `logs:<uid>:` writes); update
  `integration/container_probe.py` and app checks to read the newest entry with
  `LINDEX autocure:logs:<uid> -1` (oldest->newest `rpush` order), assert no
  legacy `logs:<uid>:` writes, update stale-state assertions to reject leftover
  `autocure:logs:<USER>` and `autocure:live:connection:*` keys as well as legacy
  keys, while legacy direct `buffer_log` checks keep their
  `logs:<user>:<repo>` semantics.
- Update docs: `README.md`, `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`,
  `docs/DEVELOPMENT.md`, `docs/VALIDATION_SYSTEM.md`,
  `docs/development/H2B_ACCESS.md`, `docs/development/H5_DISTRIBUTED.md`,
  `docs/development/H7_DISTRIBUTED_STATE.md`,
  `docs/development/H8_DURABLE_JOBS.md` (update historical non-goal wording to
  note H11 supersedes durable live service sockets/log buffers),
  `docs/development/PRODUCTION_HARDENING.md`, `docs/development/ROADMAP.md`,
  `docs/development/STATUS.md`, `src/templates/integration.html`, removing the
  "live sockets/log buffers remain per-worker" limits and documenting Redis
  lease TTL/heartbeat, best-effort close-event ordering, durable log
  retention/clear semantics and fallback behavior.

Allowlist: `docs/development/H11_LIVE_STATE.md`, `src/distributed.py`,
`src/database/redis_service.py`, `src/utils/cache.py`, `src/main.py`, new H11
tests, `tests/test_distributed_operations.py`/`tests/test_distributed_state.py`/
`tests/test_h9_security_residuals.py`/`tests/test_h10_service_tokens.py`/
`tests/test_server_lifecycle.py`/`tests/test_request_limits.py` (existing fake
Redis/expectation updates only if required), `integration/redis_checks.py`,
`integration/container_probe.py`, `src/templates/integration.html`, and the
docs files listed above. No changes to H1-H10 auth/token/session/login/logout
contracts, clients, jobs/registration semantics or unrelated files.

Acceptance: focused H11 tests plus affected existing suites; full
`scripts/verify.py --suite all`; healing `scripts/verify.py --suite healing`;
all 10 integration lanes `scripts/verify_integration.py all ...`; fresh
zero-context implementation review READY against this spec before local commit;
commit locally without pushing. Update `docs/development/STATUS.md` and this
spec with completion/verification artifact paths before commit; include local
commit hash and artifacts in final handoff.

## Completion

Verified locally on Windows, 2026-12-30:
- Focused/affected tests: 17 H11 tests and 116 affected-suite tests passed.
- Full `scripts/verify.py --suite all`:
  `test-results/verification/20261230T052045.606177Z-f879ae80392c4c8c8e1cfe4154454a8a/verification.json`
  (1421 passed, 4 skipped, 9 warnings; Node 4 passed).
- Healing `scripts/verify.py --suite healing`:
  `test-results/verification/20261230T053218.528063Z-20df85e43bae4cb8bd9beed75f9b3f89/verification.json`
  (165 passed, 1 skipped).
- All 10 integration lanes `scripts/verify_integration.py all ...`:
  `test-results/integration/20261230T054207Z-771dffd45f7340e09eac3498726d9080/integration.json`
  (sqlite, postgres, redis, clients, browser, providers, smtp, recovery,
  operations, workload all passed).
- Fresh zero-context implementation review: READY (no blocking/major findings).
- Committed locally as `f21636331329cec4060cd2143600e8c12444b356` (tree
  `0268ae87ea47231e5d0c8e551e2918cc9c723088`); not pushed.
