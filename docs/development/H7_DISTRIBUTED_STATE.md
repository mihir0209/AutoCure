# H7 cross-worker registration and checkout synchronization

Status: READY after independent spec review; H11 later supersedes the
per-worker live service socket/log-buffer non-goal with Redis leases/durable
lists while preserving H7 registration/checkout contracts. Baseline H6 commit
`a689b8e25fb5b662c370ae1103b75bf9940ba4a1` (tree
`8514921f276c55d822ee4baa2c6b21c654310764`).

Scope: make persisted service registrations, registration owners and local
checkouts converge across workers without sticky routing or restarting every
worker. Workers already share PostgreSQL (`AUTOCURE_WORKERS>1`) and an
authenticated Redis event bridge; H7 adds registration-change events with an
authoritative shared-store read, conflict-safe registration creation, a bounded
periodic reconciliation loop, and a per-registration checkout maintenance lock
so workers do not clone or pull the same checkout concurrently. Local
registration create/delete behavior and H5/H6 events, sessions and publication
jobs remain compatible.

Non-goals/no H8: no durable queue for analyses, branch/PR/commit reviews,
clone/sync or periodic pulls (remain existing in-process background tasks; H8
is separate); no change to publication outbox semantics; no guaranteed
delivery for dashboard/log/service-message events; no cross-worker ownership
of live service WebSocket connections, open dashboard sockets or in-memory log
buffers (H5 continues mirroring log, dashboard and service-message events, and
connection/log-buffer state remains per-worker; H11 later supersedes that live
socket/log-buffer limit with Redis leases/durable lists); no cross-worker checkout file
deletion; no Redis cluster; no hosted CI, live provider credentials or
deployment changes. Checkout maintenance locking explicitly does not serialize
H6 publication Git operations (`publish_fixes`); see section 3.

## 1. Registration event, authoritative sync and conflict-safe create/delete

Constants in `src/main.py`:

- `REGISTRATION_EVENT_KIND = 'registration'`
- `REGISTRATION_SYNC_SECONDS = 10.0`
- `CHECKOUT_LOCK_PREFIX = 'autocure:checkout:'`
- `CHECKOUT_LOCK_TTL = 300`
- `CHECKOUT_RENEW_SECONDS = 100`
- `CHECKOUT_LOCK_WAIT_SECONDS = 30.0`
- `CHECKOUT_LOCK_POLL_SECONDS = 0.1`
- `CHECKOUT_ATTACH_MAX_ATTEMPTS = 3`
- `CHECKOUT_ATTACH_RETRY_DELAYS = (5.0, 30.0, 120.0)`
- `CHECKOUT_ATTACH_DEFER_SECONDS = 5.0`

### Shared-store conflict-safe operations

Add `create_registration(...)` to both token stores with the same argument
signature as `save_registration(...)` (`user_id, email="", repo_url="",
repo_token="", base_branch="main", notification_email=None, owner="",
created_at=None`) and encrypted-token encoding matching the existing store:

- SQLite `TokenStore.create_registration`: insert a new row only; if `user_id`
  already exists return `False` (catch `sqlite3.IntegrityError` or use
  `INSERT OR IGNORE`, no update). Return `True` only when a row was inserted.
- PG `PgTokenStore.create_registration`: `INSERT ... ON CONFLICT (user_id) DO
  NOTHING RETURNING user_id` (dedicated/autocommit connection matching store
  style); return `True` iff a row was returned.
- Keep existing `save_registration` upsert behavior unchanged for existing
  callers/tests/migrations.
- `_create_registration(reg, owner)` in `src/main.py` calls
  `get_token_store().create_registration(...)`.

### Registration state serialization

Module-level `_registration_state_lock: Optional[asyncio.Lock] = None` with a
small `_registration_lock()` accessor creates the lock lazily and **lifespan
startup resets it to a fresh `asyncio.Lock()` for that loop; lifespan shutdown
and the offline test fixture set it back to `None`**. This avoids Python 3.12
binding a contended lock to an earlier event loop across sequential
`asyncio.run`/TestClient/lifespan cycles.

The lock serializes every authoritative transition: local create, local delete,
event-driven sync and reconciliation. While holding the lock, operations
perform the bounded synchronous shared-store read/write followed by synchronous
in-memory map updates; they do not await socket close, event publish, checkout
scheduling or Network/Git work inside the lock. Async follow-up (publishing the
event, closing a captured service WebSocket, scheduling attachment) runs after
releasing the lock. This prevents a stale reconciliation snapshot or delayed
event from removing a concurrent local create or resurrecting a just-deleted
registration.

### Event contract and publishing

Event contract (Redis channel `autocure:events`, existing envelope
`origin/kind/payload` from `src/distributed.py`):

- Payload is exactly a dict containing `action` in `('upsert', 'delete')` and
  `user_id` as a string of length 1..128 matching the existing registration
  pattern `[\w-][\w.-]*`. Extra keys are ignored; tokens, repo URLs, emails and
  owners are never placed in the event.
- After a successful local create (`POST /api/v1/register`, after DB insert and
  local maps update) call `_publish_registration_event('upsert', user_id)`.
  After a successful local delete (`DELETE /api/v1/user/{user_id}`, after
  shared-store deletion and local cleanup) call
  `_publish_registration_event('delete', user_id)`. The helper calls
  `manager._publish(REGISTRATION_EVENT_KIND, {...})`; Redis absence or publish
  failure is fire-and-forget/logged by existing helpers and must not change the
  HTTP response. No event is emitted when registration validation or storage
  deletion fails (400/404/409/503).
- `_event_subscriber` keeps its existing origin skip; `_apply_remote_event`
  handles `kind == 'registration'` by validating the payload shape above and
  calling `await _sync_registration_from_store(user_id)`; it explicitly unpacks
  the returned `(changed, socket_to_close)`, and after the helper releases the
  state lock disconnects and best-effort closes `socket_to_close` outside the
  lock (and lets the helper schedule any missing checkout attach after lock
  release). Malformed payloads log one bounded warning and leave local state
  unchanged. Unhandled sync exceptions propagate to `_event_subscriber` (which
  already logs bounded and continues); the periodic loop retries.

### Local create conflict behavior

`POST /api/v1/register` after field validation acquires
`_registration_state_lock`, captures local old state for the same user if any
(a worker may be stale after a remote delete), and calls
`_create_registration(registration, owner)`. That insert-only DB operation is
the authoritative conflict check across workers; no local-dict-only duplicate
check is used:

- If `create_registration` returns `False`: HTTP 409 `User already registered`;
  no local map change and no event.
- If it returns `True`: normalize/replace local registration identity with the
  request registration (`user_registrations[user_id] = registration`,
  `_registration_owners[user_id] = owner`), clear any stale local repo mapping
  (`user_repos.pop(user_id, None)`) and reset checkout attach failure state for
  the new identity. Unconditionally capture any local service WebSocket and
  clear `manager.log_buffers[user_id]`/`manager._has_errors[user_id]` under the
  lock on every successful local create (H5 log events or a socket may exist
  on a worker even without a local registration row; old service logs must not
  be analyzed against the new registration/checkout), release the lock, then
  disconnect the captured stale socket and best-effort close it outside the
  lock, publish the `upsert` event, perform
  existing trusted-local viewer-account creation behavior, and schedule the
  initial checkout attach through the section 3 FastAPI `BackgroundTasks`
  wrapper (which awaits the first attempt and hands deferred/failed retries to
  `_schedule_checkout_attach`; no untracked direct clone).
  Storage errors map to HTTP 503 `Registration could not be saved` as today.
- Cross-worker duplicate creates therefore return 409 on every worker even
  before their local maps have received the event; stale local rows are
  replaced only when the authoritative insert succeeds.

### Local delete conflict behavior

`DELETE /api/v1/user/{user_id}` acquires `_registration_state_lock` and calls
`get_token_store().delete_registration(user_id)` regardless of whether the
local dict has the ID yet:

- Store deletion exception -> HTTP 503 `Registration could not be deleted`.
- Deleted `True` -> remove local state through the shared removal helper,
  capture local service WebSocket to close after releasing the lock, publish
  `delete` event, return existing success response.
- Deleted `False` and local registration present -> HTTP 409
  `Registration is missing from storage` (preserve existing mismatch behavior).
- Deleted `False` and local registration absent -> HTTP 404 `User not found`.
- No event on 404/409/503.

### Authoritative sync helper

`async _sync_registration_from_store(user_id)` returns a small result
`(changed: bool, socket_to_close: Optional[WebSocket])`:

- Acquire `_registration_state_lock`; read one registration from the shared
  token store (`get_token_store().get_registration(user_id)`) synchronously
  while holding the lock. A store read exception (including a corrupt encrypted
  token decryption failure) propagates without changing local state and is
  logged bounded by the caller; never infer deletion from a read failure.
- If the row is `None`, run the removal helper unconditionally (even when no
  local registration row exists, clear any `manager.log_buffers`/
  `manager._has_errors` entries and capture any local service WebSocket) and
  return `(changed, captured_socket)` (or `None` socket when none). If the row exists, normalize `created_at` using
  `_fix_datetime_str` and construct a fresh `UserRegistration(**info)` after
  copying and popping `owner`; do not mutate caller-owned dicts. A malformed
  post-read row (Pydantic/datetime validation failure) logs a bounded
  field/class-only warning and leaves current local state unchanged, including
  leaving an existing registration in place. (Corrupt-token decryption errors
  occur inside the store read and are the read-exception case above.)
- `_registration_owners[user_id]` is set to the stored owner string (`''` when
  absent). Compare candidate registration `model_dump()` and owner with the
  existing local object. If identical, do nothing (no object replacement, no
  checkout reschedule, no failure-state reset).
- If missing or changed, replace `user_registrations[user_id]` with the new
  object (new identity so existing stale-task checks
  `user_registrations.get(uid) is not registration` fail closed). Preserve the
  existing local repo mapping, service socket and log buffers only for an
  exact metadata-only diff: `repo_url`, `base_branch` and `created_at` equal,
  and only `repo_token`/`access_token`/`email`/`notification_email` and stored
  owner differ. On any other identity change—including a missed-delete
  re-registration with the same URL/base but a new `created_at` or any other
  field change—clear `user_repos.pop(uid, None)`, reset checkout attach failure
  state, AND synchronously capture/remove `manager.log_buffers[uid]` and
  `manager._has_errors[uid]` plus capture any local service WebSocket for
  disconnect/close outside the lock (an old service connection must not keep
  streaming logs analyzed under the replaced registration/checkout). Clear
  failure state/reschedule attachment when the new identity has no local repo
  mapping. Return `(changed, captured_socket)` from the apply/sync path so
  callers synchronously disconnect the stale socket immediately after releasing
  the state lock, then `await` its best-effort close. Reconciliation
  synchronously disconnects every captured socket for all changed/removed rows
  immediately after applying map updates and releasing the lock (so no cleared
  buffer remains attached to a live socket), then awaits all closes.
- Release the lock before scheduling attachment (section 3) or awaiting the
  captured service WebSocket close; return `(changed, captured_socket)` to the
  caller so socket close happens outside the lock. Never block event/reconcile
  handling on clone/pull.
- Removal helper: `_remove_local_registration_locked(user_id)` synchronously
  removes `user_registrations`, `_registration_owners`, `user_repos`,
  `manager.log_buffers` and `manager._has_errors` entries, cancels/removes
  pending attachment request/failure/task markers for the user, and returns
  any local service WebSocket to close. The async wrapper disconnects and
  best-effort closes that socket (same behavior as the existing local delete
  route). Never delete files from disk. In-flight analysis/review tasks still
  check registration identity before side effects and become no-ops; queued
  publication jobs for a deleted registration remain subject to H6
  scope/expiry rules and are not claimed by workers that no longer hold the
  scope.

### Secret-safe logging

Every new warning/error in this phase logs only bounded class names, field
names, IDs or counts (for example
`"Stored registration validation failed for %s"` or
`"Registration sync failed: %s", type(exc).__name__`). Never log exception
messages/reprs, Pydantic input values, tokens, repo URLs, emails, event
payloads or checkout contents. Tests capture logs on malformed rows/events/read
errors and assert secrets/tokens/URLs are absent.

## 2. Periodic reconciliation and lifespan loop

`async _reconcile_registrations(*, attach_checkout=True)`:

- Acquire `_registration_state_lock`; read all registrations once from the
  shared token store (`get_token_store().get_all_registrations()`) while
  holding the lock. A store read exception (including one corrupt-token
  decrypt failure) logs a bounded class-only warning and returns without
  mutating local state; no partial snapshot is applied.
- Apply every current row through the same apply helper used by event sync
  (owner, datetime normalization, changed-object replacement, repo clear rules,
  malformed-row skip with field/class-only warnings while valid rows apply).
  Remove local registrations whose IDs are not present in the snapshot.
  Everything inside the lock is synchronous map/DB work.
- Release the lock, then collect attachment work for every applied current
  registration without a local `user_repos` mapping, subject to attachment
  coalescing/backoff/lock behavior in section 3, and close removed sockets.
  Repeating reconciliation is idempotent for unchanged rows; unchanged
  registrations do not reset failure/backoff counters.
- Reconciliation is the recovery path for missed Redis events, a worker
  reconnect gap, or a checkout clone that failed/was busy earlier.

`async _registration_sync_loop()`:

- Started as an owned lifespan task only when `config.workers > 1`, after
  startup registration loading and initial checkout attachment loop, and after
  iterating a snapshot `list(user_registrations.items())` for startup attach (so
  concurrent events cannot mutate the dict during iteration). The event
  subscriber stays owned by lifespan as today; startup attach re-checks
  registration identity after awaits.
- Loop: sleep `REGISTRATION_SYNC_SECONDS`, call `_reconcile_registrations()`
  inside `try/except` with bounded class-only warning; CancelledError with
  `current.cancelling() > 0` re-raises, otherwise logs bounded and continues.
- The lifespan shutdown cancellation/gather list includes this task,
  `_checkout_attachment_tasks` values, `_checkout_holder_tasks` and
  `manager.tasks`. Cancelling/awaiting all of them and then clearing every
  module map/set (`_registration_state_lock = None`, local locks/refcounts,
  attachment requests/tasks, failure state, holder task set) leaves no
  registration sync tasks, checkout locks or attachment markers after
  shutdown; tests assert no lingering tasks/maps.

## 3. Checkout maintenance lock, coalescing and failure bounds

Checkout maintenance operations (`prepare_checkout`/attach and
`pull_repository`) mutate a shared checkout path and must be serialized per
`user_id` across local and remote callers. H6 publication (`publish_fixes`) is
deliberately outside this lock: it continues to use per-report H6 publication
locks and temporary-index/ref staging; documentation explicitly states that a
publication for one report may overlap another report's publication or a
checkout maintenance operation for the same user, so residual Git lock
contention can fail a publication (operator retry/replay applies; H6 replay
reconciles a branch that landed). Tests assert publication is not blocked by a
held checkout lock and document this residual, rather than claiming global
checkout serialization for publication.

- Module-level local state: `_checkout_local_locks: Dict[str, dict]` where each
  entry holds a per-registry `{"lock": asyncio.Lock, "refs": int,
  "poisoned": bool}` (so no separate global count dict; injected
  `local_locks` registries are fully independent), `_checkout_holder_tasks: set`,
  `_checkout_attach_requests: Dict[str, UserRegistration]`,
  `_checkout_attachment_tasks: Dict[str, asyncio.Task]`,
  `_checkout_attach_failures: Dict[str, dict]`, and
  `_registration_state_lock: Optional[asyncio.Lock]`. Lifespan startup resets
  the registration state lock; lifespan shutdown and offline fixtures clear all
  local maps/sets and set the state lock to `None`. Local lock entries are
  reference-counted inside the active registry: increment `refs` before
  waiting; in `finally` decrement non-poisoned entries and pop the entry from
  that same registry only when `refs == 0` and `poisoned` is false. Poisoned
  entries are retained tombstones (never popped on `refs == 0`) until shutdown/
  fixture reset so a later caller cannot recreate an unpoisoned lock while a
  cancelled holder's thread may still be mutating the checkout. Local
  acquisition is bounded by `CHECKOUT_LOCK_WAIT_SECONDS` (using
  `asyncio.wait_for` on the local lock acquire); timeout yields `False`
  (deferred) without recording a failure or poisoning the entry.
- Async context manager `_checkout_lock(user_id, *, local_locks=None)` yields
  `True` when the caller may perform the checkout operation and `False` when it
  must skip/defer (`local_locks` defaults to `_checkout_local_locks`; tests pass
  two independent dicts to simulate two workers):
  - Acquire the per-user local `asyncio.Lock` first (always, including single
    worker), using the active registry entry/refcount and pruning as above.
  - Resolve `redis = _active_redis()`. If Redis is active, acquire
    `CHECKOUT_LOCK_PREFIX + user_id` with a unique owner
    `f"{WORKER_ORIGIN}:{uuid4().hex}"` via existing `acquire_lock` TTL
    `CHECKOUT_LOCK_TTL`. Poll on `CHECKOUT_LOCK_POLL_SECONDS` until
    `CHECKOUT_LOCK_WAIT_SECONDS` if busy. When acquired, start a renewal task
    (`CHECKOUT_RENEW_SECONDS` -> `renew_lock` with same key/owner/TTL). Renewal
    returning False/raising logs one bounded class-only warning and stops the
    renewal loop. Existing Git timeouts bound the current operation: clone +
    inspect worst case ~165s (120s clone + inspect steps), pull worst case
    ~120s (15+15+15+60+15s), both below `CHECKOUT_LOCK_TTL=300`, so the
    operation continues and performs owner-checked release at the end. Redis
    key loss (restart/flush/eviction/failover making renewal False because the
    key disappeared) cannot revoke an already running threaded Git process:
    this residual is explicitly documented (workers must not flush/evict lock
    keys during active checkouts), renewal still stops/logs bounded, owner-
    checked release safely no-ops if the key is gone, and no database-wide
    lock is claimed. In `finally` cancel/await renewal and owner-checked
    `release_lock`.
  - Redis errors: when `config.workers > 1`, log a bounded class-only warning
    and yield `False` (fail closed: never clone/pull unlocked on a multi-worker
    deployment). When `config.workers <= 1`, log bounded warning and continue
    with only the local lock (same single-worker fallback principle as H5).
  - If Redis is absent: `config.workers > 1` is not a valid startup state, but
    defensively yield `False`; single worker proceeds with local lock.
  - Deferred/busy outcomes are not failures: `_run_checkout_operation(user_id,
    operation)` returns a distinct `_CHECKOUT_DEFERRED` sentinel when
    `_checkout_lock` yields False (busy lock timeout, Redis fail-closed,
    multi-worker Redis absence) so callers never count skipped work as an
    attachment failure attempt. Only real operation results/errors after the
    lock is acquired are failures.
  - Cancellation/shutdown semantics: checkout operations run in a holder task
    (`_run_checkout_operation(user_id, operation)`) that owns the lock context
    and awaits the operation; the caller awaits `asyncio.shield(holder)`. If
    the caller is cancelled while a threaded Git call is in flight, the holder
    keeps running to completion (bounded by Git timeout), releases the lock
    only after the operation finishes, and the caller still receives
    `CancelledError`. Holder tasks are tracked in `_checkout_holder_tasks` with
    done-discard; lifespan shutdown cancels/awaits them. Cancellation while
    still waiting to acquire the local or Redis lock is normal cleanup:
    decrement/release the waiter's local reference, do not poison and do not
    remove another active holder's entry, and yield no acquired lock.
    Cancellation after the lock was granted (holder itself cancelled while a
    `to_thread` Git call may still be running) skips owner-checked Redis
    release (leave key to TTL expiry, bounded 300s; other workers defer) and
    marks the active local registry entry `poisoned=True` as retained tombstone
    without pruning; all subsequent `_checkout_lock` calls on that registry/
    user yield `False` before any operation until shutdown/fixture reset clears
    the registry. Normal exceptions/failures release locks normally. Tests
    cover caller cancellation (lock held until fake Git completes), holder
    cancellation after grant (no early Redis release; TTL expires; local
    tombstone poisons later attempts), cancellation while waiting (no poison,
    no prune of active holder), and release after normal errors.
- Attachment helper contract:
  - Internal `_try_attach_registered_checkout(registration)` returns an outcome
    with status `'attached'`, `'existing'`, `'skipped_identity'`, `'deferred'`
    or `'failed'` plus optional `RepositoryInfo`; the compatibility wrapper
    `_attach_registered_checkout(registration)` returns `RepositoryInfo` for
    attached/existing and `None` otherwise. Entry checks: unless
    `user_registrations.get(uid) is registration` return `skipped_identity`
    with `None`; if identity current and `user_repos.get(uid)` exists return
    `existing` with it. Otherwise run `prepare_checkout` through
    `_run_checkout_operation`; a `_CHECKOUT_DEFERRED` sentinel returns
    `deferred` without recording a failure attempt (no counter increment, no
    backoff). After acquiring the lock re-check identity before calling
    `prepare_checkout` and again before assigning `user_repos[uid]`; identity
    mismatch returns `skipped_identity` and never touches or returns another
    registration's mapping. `_try_attach_registered_checkout` is the single
    owner of failure accounting: on `prepare_checkout` `None`/exception it
    increments the bounded failure attempt and returns `failed`; other callers
    never double-count. On success clear failure state and return `attached`.
    Caller cancellation does not write stale state.
  - Failure state is keyed by/guarded with registration identity: before
    reading, incrementing, clearing or scheduling any
    `_checkout_attach_failures` entry (and after `prepare_checkout` returns or
    raises in `_try_attach_registered_checkout`/scheduler), check
    `user_registrations.get(uid) is registration`; if not current, ignore/discard
    the stale result without touching the new identity's failure/backoff state.
    Test a slow old attempt failing after delete/replace cannot poison the new
    identity's retry state; test_review_commit must monkeypatch
    `CHECKOUT_LOCK_WAIT_SECONDS`, `CHECKOUT_LOCK_POLL_SECONDS`,
    `CHECKOUT_ATTACH_DEFER_SECONDS` and retry delays small so replacement POST
    background first attempt does not block up to 30s against httpx's default
    timeout while stale clone holds the lock.
  - Coalesced scheduling `_schedule_checkout_attach(registration)`: if the
    registration is not current return; store `_checkout_attach_requests[uid] =
    registration`; if no live attachment task exists for `uid`, create one
    tracked task. The task loop pops the latest requested registration, checks
    current identity and existing repo mapping/failure backoff, runs
    `_try_attach_registered_checkout`; if another request arrives while running
    it loops again for the latest request before exiting (so an R1 pending task
    followed by R2 replaces work with R2); in `finally` remove its own entry
    only if it is still the mapped task, and schedule a fresh task if a request
    arrived after the final pop but before removal (single-threaded loop guard).
    Deferred outcomes do not increment attempts or record failure; the task
    keeps the current request pending, sleeps `CHECKOUT_ATTACH_DEFER_SECONDS`
    (rechecking identity/current request; cancellation exits promptly) and
    retries until it acquires the lock or a real failure/identity change occurs,
    so repeated busy outcomes and crashed-holder TTL expiry eventually succeed
    without exhausting failure attempts. Reconciliation also reschedules
    missing repos after lock release/TTL. Failure backoff: real failed attempts
    per registration identity allow at most `CHECKOUT_ATTACH_MAX_ATTEMPTS`
    automatic attempts with delays from `CHECKOUT_ATTACH_RETRY_DELAYS` between
    them; the scheduler keeps the current request pending and sleeps the
    indexed retry delay before the next attempt while attempts remain, and
    after exhaustion stops automatic rescheduling until the registration
    identity changes (changed sync/upsert resets) or manual `/sync` resets the
    failure state. Base-branch changes that leave an unusable existing checkout
    therefore fail boundedly instead of retrying every 10 seconds; manual
    `/sync` or re-registration can retry after operator repair. Tests use
    monkeypatched zero/small delays and assert one increment per real failure,
    no double count by wrapper, and the bounded eventual stop/reset. Update
    allowlisted `tests/test_review_commit.py::test_late_clone_cannot_replace_a_
    new_registration` for the bounded stale-holder lock deferral (replacement
    registration may complete first attempt as deferred and become ready via
    scheduler retry; test waits/polls readiness instead of assuming immediate
    attachment while a stale clone holds the same user's local lock).
  - Local register create preserves baseline readiness/background timing:
    `POST /api/v1/register` keeps a FastAPI `BackgroundTasks` wrapper that
    performs the first attachment attempt awaited via the same shared
    `_try_attach_registered_checkout` helper/outcome rules, so ASGI/TestClient
    response completion still means the first clone/inspect attempt finished
    and existing immediate status/readiness/log tests remain valid. If that
    attempt is `attached`/`existing`, broadcast existing dashboard event if
    required and clear failure state; if it is `deferred` or retryable
    `failed`, hand the current registration to `_schedule_checkout_attach` so
    retries/backoff run via the coalescing scheduler without blocking the
    response (the helper already counted the failure once; the wrapper never
    increments again, and the scheduler applies `CHECKOUT_ATTACH_RETRY_DELAYS`
    delays/exhaustion for real failures). Local delete removes/cancels the pending
    request/tracked retry task marker via the removal helper; an in-flight
    first attempt still re-checks registration identity after awaits before
    writing repo state, so delete-safe behavior holds even though Starlette
    background tasks themselves are not force-cancelled. No untracked direct
    `prepare_checkout` path remains; no secrets logged.
- `_pull_registered_checkout(registration)` (used by manual `/sync`, periodic
  pull loop and `_review_changes`): verify identity; run
  `get_github_service().pull_repository(uid, token=registration.repo_token)`
  through `_run_checkout_operation` (`_checkout_lock`); if deferred/busy return
  `False` without recording attachment failure attempts (callers keep existing
  checkout for read-only review; periodic/sync retry later). Re-check identity
  after acquiring before pull; on success update existing pull timestamp
  behavior inside GitHubService; release in `finally`. Manual `/sync` returns
  `{"status":"queued"}`; its background task clears failure state and uses the
  pull/attach path; busy or failed sync preserves existing checkout. For a
  missing repo, `/sync`'s background task performs the first attach attempt
  awaited through the same shared `_try_attach_registered_checkout` helper
  (preserving baseline ASGI/TestClient sync timing) and hands `deferred` or
  retryable `failed` outcomes to `_schedule_checkout_attach` regardless of
  `config.workers` or periodic-pull settings, guaranteeing retries independent
  of worker count; an initialized repo
  pull deferred by a busy lock returns queued/preserves checkout and can be
  retried manually/periodically. Periodic
  pull loop iterates a local snapshot, skips entries whose registration
  changed/sync busy, and continues on errors. `_review_changes` uses the pull
  helper unless busy (then continues with existing checkout); for a missing
  repo it performs the first `_try_attach_registered_checkout` attempt, hands
  `deferred` or retryable `failed` to `_schedule_checkout_attach`, and
  continues the review with no repo path (baseline fallback) while retries
  proceed in the background.

## 4. Tests and docs/allowlist

New `tests/test_distributed_state.py` (plus allowlisted existing updates):

- Token-store create contract: SQLite and fake/real PG parity tests for
  `create_registration` returning True only on insert, False on duplicate
  without modifying existing row/token/owner; encrypted token roundtrip matches
  `save_registration`; `save_registration` upsert behavior unchanged.
- Event publishing: local register emits `upsert` event payload exactly
  `{action:'upsert', user_id}` with no token/URL/email; local delete on
  `DELETE /api/v1/user/{user_id}` emits `delete` after successful store
  deletion; failed validation/404/409/503 emits no event; Redis absent/failure
  does not affect responses; cross-worker duplicate create returns 409 and
  preserves original row/owner/token without publishing a later overwrite.
- Event apply: `_apply_remote_event('registration', ...)` validates action/
  user_id and rejects malformed payloads with secret-safe bounded warning;
  upsert loads registration+owner from shared token store; store read exception
  leaves local state unchanged; corrupt token vs malformed post-read Pydantic/
  datetime row are separate tests (both leave locals unchanged, bounded warning
  without token/URL/email values); delete removes local registration/owner/
  repo/log buffers/_has_errors and best-effort closes local service WebSocket
  without deleting files; upsert event for a row that is already deleted
  removes it; delete event for a re-registered row applies upsert; unchanged
  sync is idempotent (same object identity, no checkout reschedule); changed
  row creates new identity, updates owner/token metadata, clears repo/socket/log
  buffers on any non-metadata-only change (URL/base/created_at/other fields) and
  preserves mapping/socket/logs only for token/email/owner-only updates,
  schedules attach when repo missing; row-delete sync with no local row still
  clears stale logs/socket; stale in-flight
  task check fails for old identity after replacement.
- Concurrency/startup: reconcile/local-mutation interleaving test (hold/yield
  at sync boundary with a concurrent local create/delete and assert no
  resurrection/removal after lock serialization; sync result carries captured
  socket and closure happens outside the lock); startup attach loop with an
  event arriving during an awaited `prepare_checkout` uses snapshot and does
  not raise dictionary-changed error; local delete cancels pending local clone
  marker and the queued task cannot reattach stale registration; local register
  first attempt still completes before ASGI response/readiness assertions
  (existing tests unchanged for normal case) while deferred/failed first
  attempt delegates to coalesced background retry; local create unconditionally
  clears old log buffers/_has_errors under the lock and disconnects/closes any
  captured local service socket outside the lock; changed upsert closes old service socket/clears old log buffers on
  any non-metadata-only identity change including missed-delete same-URL/base
  re-registration with new created_at; reconciliation synchronously disconnects
  every captured socket before awaiting any closes; manual `/sync` missing-repo first attempt awaited
  then deferred attach retries through scheduler independent of worker
  count/periodic settings; `/review` missing-repo fallback hands retries to
  scheduler; slow old failed attempt after identity replacement cannot touch
  new failure backoff; two
  sequential event loops/TestClient lifespan cycles with contended
  registration-state lock succeed after startup/fixture reset (no loop-bound
  `RuntimeError`).
- Reconciliation/lifespan: `_reconcile_registrations` adds missing DB rows,
  removes absent local rows, preserves locals on snapshot read error/corrupt
  token, skips malformed post-read row while applying valid rows, schedules
  attachments for missing repos and is idempotent; `_registration_sync_loop`
  polls, survives reconciliation exceptions, logs bounded, and re-raises task
  cancellation; lifespan starts it only for workers>1 and cancels/awaits sync
  loop, attachment tasks, holder tasks and manager tasks at shutdown, then
  clears all module maps/sets/state lock (test asserts no lingering tasks/locks/
  markers); update/replace superseded H5 test
  `test_multi_worker_registration_state_is_process_local` to assert new sync
  behavior.
- Checkout locking: local lock serializes overlapping calls and prunes
  per-registry reference-counted entries; two independent local lock registries
  plus shared FakeLockRedis simulate two workers (second yields False while
  first holds) and assert their counts/pruning do not interfere; Redis key/
  owner/TTL acquired, renewed and released owner-checked; busy lock waits then
  yields False without calling `prepare_checkout`/`pull_repository`; renewal
  False/exception (key intact and key deleted/restarted) logs bounded once and
  owner-checked release safely no-ops/succeeds; multi-worker Redis error yields
  False and logs bounded; single-worker Redis error falls back local; normal
  exception releases lock; caller cancellation keeps holder/lock until fake
  threaded Git completes then releases; holder cancellation does not
  early-release Redis lock and lets TTL govern, marks the active local registry
  entry poisoned without pruning and subsequent local attempts yield False;
  remote attach identity mismatch
  returns None and leaves current mapping untouched; coalescing R1-pending -> R2
  scheduled attaches R2 once R1 yields/exits; deferred/busy attach outcomes
  (repeated lock busy then release, crashed-holder key TTL expiry, transient
  multi-worker Redis fail-closed then recovery) do not increment failure
  attempts and eventually succeed; bounded attachment retries only for real
  failures (base-branch-change failure stops after max attempts, counter not
  reset by unchanged reconciliation, reset by changed identity/manual sync);
  pull helper used by sync/periodic/review and returns False/skips while lock
  busy; publication execution is not blocked by held checkout lock (documented
  residual).
- Secret-safe logging: malformed events/rows/read errors/runtime warnings
  captured and asserted free of tokens, repo URLs, emails and exception text.
- Existing H5/H6 tests adjusted only where task/map cleanup, mock signatures or
  the superseded process-local registration expectation require it; explicitly
  update `tests/test_server_lifecycle.py::test_registration_survives_restart_
  and_store_failures` to patch `create_registration` (the route's new
  authoritative insert method) and any new checkout-task lifecycle assertions;
  all existing full/healing/integration lanes remain green.

Docs README/ARCHITECTURE/OPERATIONS/PRODUCTION_HARDENING/DEVELOPMENT/ANALYSIS
status files: update `docs/development/STATUS.md`, `docs/development/ROADMAP.md`
and other hardening docs with H6 commit `a689b8e` baseline; H7
status/features; remove stale claims that registrations/owners/checkouts
require restart/sticky routing or are strictly worker-local; document
registration event + authoritative DB read + 10-second multi-worker
reconciliation, conflict-safe create/delete, checkout maintenance lock/
coalescing/bounded retries/pruning, publication non-serialization residual,
retained per-worker live connection/log/dashboard/notification caveats (the
live connection/log-buffer limits are later superseded by H11), and H7
non-goals. New spec file in allowlist.

Files allowed: `src/main.py`, `src/database/token_store.py`,
`src/database/pg_token_store.py`, new `tests/test_distributed_state.py`,
`tests/conftest.py` (fixture cleanup of all new module state/lock reset),
`tests/test_distributed_operations.py` (update/rename superseded process-local
test and add sync/task expectations), `tests/test_server_lifecycle.py`
(required update of save/create mock target and checkout task lifecycle
expectations), `tests/test_review_commit.py` (required late-clone replacement
readiness wait for bounded stale-holder lock deferral), `README.md`, `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`,
`docs/WORKFLOW.md` (if needed), `docs/DEVELOPMENT.md`,
`docs/development/PRODUCTION_HARDENING.md`, `docs/development/ROADMAP.md`,
`docs/development/STATUS.md`, and `docs/development/H7_DISTRIBUTED_STATE.md`.
No schema, dependency, container or integration fixture changes expected.
Offline fixture teardown must clear: `_registration_state_lock = None`,
`_checkout_local_locks`, `_checkout_holder_tasks`, `_checkout_attach_requests`,
`_checkout_attachment_tasks`, `_checkout_attach_failures` (alongside existing
maps).
