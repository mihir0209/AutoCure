# H9 security residuals: log WebSocket auth and POST logout

Status: READY after independent spec re-review; implementation complete locally.
Baseline H8 commit `42ee5e4b9c1a6b549832ae1bfd44ea9a160e6e68`. H10 extends this
work with scoped hash-only service tokens (`H10_SERVICE_TOKENS.md`) while
preserving the session-token and socket contracts below.

Completion evidence (2026-12-29): fresh zero-context implementation review
returned READY; its low-severity `Mapping` validation observation in
`close_service_for_token_hashes` was fixed and covered by tests. Focused
`tests/test_h9_security_residuals.py`: 15 passed. Full
`scripts/verify.py --suite all`: artifact
`test-results/verification/20261229T172211.296302Z-525046f530e2486fa0776e37df8aa263`
(1389 passed, 4 skipped, 9 warnings; Node 3 passed). Healing
`scripts/verify.py --suite healing`: artifact
`test-results/verification/20261229T172211.485930Z-77d534d03ac843188c408720316635d1`
(165 passed, 1 skipped). Integration `scripts/verify_integration.py all ...`:
artifact
`test-results/integration/20261229T173351Z-a046b763eaa64749b5b89b1f33144631`
(all 10 lanes passed: sqlite, postgres, redis, clients, browser, providers,
smtp, recovery, operations, workload). Committed locally only; not pushed.

Scope: close the two accepted security residuals left after H2b/H8 without
changing trusted-local behavior or existing H1-H8 contracts:

1. Production log-ingestion WebSocket `/ws/logs/{user_id}` requires an
   authenticated session, ownership/visibility of `user_id`, same-host Origin
   validation when Origin is present, and binds the socket to the exact session
   token hash for revocation across workers.
2. Remove safe-method `GET /logout` and replace it with `POST /logout` using a
   CSRF-protected HTML form in production; logout/login rotation/signup/user
   deletion revoke both dashboard and service sockets bound to the session.

Non-goals: no new service credential type, session-token provisioning flow,
OAuth/OIDC, proxy authentication, CSRF redesign, instance-wide rate limiting,
cross-worker live socket ownership/routing, durable live log buffers or socket
state, Redis cluster, hosted CI, live provider credentials, or deployment
changes. No change to trusted-local permissive auth/CSRF/WebSocket behavior.
No changes to `src/websocket_client/python_client.py`,
`src/websocket_client/js_client.js`, `src/websocket_client/autocure_handler.py`
or their framework adapters; production service clients must supply a
same-origin session cookie or `Authorization: Bearer <session_token>` using a
custom client or a small transport wrapper that can set headers/cookies.

## 1. Production `/ws/logs/{user_id}` authentication, ownership and Origin

In `src/main.py`, keep the route at `@app.websocket("/ws/logs/{user_id}")`.

- Trusted-local (`PROFILE != "production"`): preserve existing behavior
  exactly: connect without session/ownership/Origin checks, no token/service
  binding metadata, no service-socket revocation; existing tests
  (`test_server_lifecycle`, workload/stress/integration clients) keep working.
- Production: before exposing a connection, validate all three conditions:
  Origin, session authentication, and ownership/visibility. Any pre-accept
  failure closes the WebSocket with code `1008` and returns before maps/log
  buffers/jobs are created. Rejection must not add `manager.websockets`,
  `active_connections`, `log_buffers`, `_has_errors`, connection/dashboard
  events, jobs, or `service_*` metadata, and must not log token/cookie/header
  values or raw user/Origin input. Existing accepted-connection logging
  (`user_id` only) remains unchanged.

Validation details:

1. **Origin**: use existing `valid_websocket_origin(origin, host)` from
   `access_control.py`. Missing/empty Origin is allowed (non-browser service
   clients). Present Origin must be a valid http/https origin matching the Host
   host/port (existing helper rules, including default ports and rejecting
   userinfo/path/query/fragment/wildcard/malformed values). `"null"` and
   cross-origin values are rejected. Same rule as dashboard WebSockets.
2. **Session token extraction**:
   - If one or more `Authorization` headers are present, require exactly one
     `Authorization` header value (case-insensitive header name) matching
     exactly one `Bearer` scheme (case-insensitive) followed by a non-empty
     token containing no whitespace; surrounding optional spaces/tabs may be
     stripped. Duplicate Authorization headers, blank header values, other
     schemes, extra whitespace inside the token, or malformed values reject.
     A present-but-malformed/unsupported Authorization header is rejected and
     must NOT fall back to a cookie.
   - Otherwise use the `session_token` cookie.
   - Query-string tokens (e.g. `?token=`) are never accepted.
   - Resolve via `_auth.get_session(token)`; invalid, expired, revoked,
     disabled or missing session rejects. Do not log the raw token.
3. **Ownership/visibility**: `user_id` must be in `_visible_user_ids(user)`:
   - admin: any currently registered service ID in `user_registrations`;
   - viewer: only registered services where the registration owner is non-empty
     and either `user_id == user.username` or `owner == user.username`
     (existing ownership rules; `_visible_user_ids` remains the single source
     of truth).
   - Unregistered, hidden, legacy empty-owner and other-user service IDs are
     rejected for viewers; unregistered IDs are rejected for admins too.

### Handshake/revocation race rule

Refactor `ConnectionManager` connection setup so metadata install never races
revocation:

- Add a synchronous, no-await `register_connection(websocket, user_id, *,
  username=None, token=None)` (or equivalent internal helper) that installs
  `websockets`, `active_connections`, `log_buffers.setdefault`, and
  bound-session metadata and returns the replaced previous socket. It must not
  await between installing maps/metadata.
- Keep `connect(websocket, user_id, *, username=None, token=None)` for
  trusted-local/existing callers: it awaits `websocket.accept()`, calls
  `register_connection`, then closes any replaced previous socket with code
  `1000` best-effort.
- Production `websocket_logs` flow:
  1. perform pre-accept validation (Origin/auth/ownership) synchronously;
  2. `await websocket.accept()` directly;
  3. immediately and synchronously revalidate the same session token via
     `_auth.get_session(token)` and recheck `user_id in _visible_user_ids(user)`;
     if invalid, best-effort close `1008` and return without installing maps,
     metadata, buffers or events;
  4. call `manager.register_connection(websocket, user_id, username=user.username,
     token=token)` with no await between revalidation and registration;
     close a captured previous socket with code `1000` best-effort; if
     `manager.websockets.get(user_id) is not websocket` (revocation completed
     during that await), close/return without emitting connection/dashboard
     events or entering the loop; otherwise emit existing connection/dashboard
     events and enter the receive loop.
- Consequently a logout/login rotation/user deletion that completes while the
  handshake awaits `accept()` is caught by step 3, and a revocation after step 4
  sees and closes the installed socket. Add a test for revocation/ownership
  invalidation during `accept()`.

## 2. Socket-session revocation binding

Extend `ConnectionManager` in `src/main.py`:

- Add socket-keyed metadata:
  - `service_tokens: Dict[WebSocket, str]` (SHA-256 token hash via existing
    `_token_hash`, never raw token),
  - `service_users: Dict[WebSocket, str]` (authenticated account username,
    never service id),
  - `service_ids: Dict[WebSocket, str]` (service `user_id`).
- `register_connection`/`connect` metadata rules:
  - Always install `service_ids[websocket]=user_id` only together with binding
    fields when production passes BOTH non-empty `username` and non-empty
    `token`: store `service_users[websocket]=username`,
    `service_tokens[websocket]=_token_hash(token)`, and
    `service_ids[websocket]=user_id`.
  - If either `username` or `token` is absent/empty (trusted-local), do NOT
    populate any of `service_tokens`, `service_users`, `service_ids` for that
    socket. Trusted-local sockets are unbound.
  - On replacement of a previous socket for the same `user_id`, remove all
    three metadata entries for the previous socket before closing it code
    `1000`.
- `disconnect(user_id, websocket)`:
  - always removes `service_tokens`, `service_users`, `service_ids` entries for
    the provided `websocket` (including a stale/replaced older socket whose
    early return must not leave metadata behind);
  - retains existing current-socket checks for `active_connections`/
    `websockets`, return value, and logging;
  - continues to preserve `log_buffers` and `_has_errors` (H4-H8 behavior; log
    buffers are not cleared by disconnect/revocation).
- Add close helpers:
  - `close_service_for(username: str)` - if `username` is not a non-empty
    string return; otherwise close only sockets where
    `service_users.get(ws) == username` (never match `service_ids`). For each
    matching socket: get its `service_ids` user_id, call
    `disconnect(user_id, ws)` to remove current connection maps/metadata, then
    best-effort `await ws.close(code=1008)` and ensure metadata removed.
  - `close_service_for_token_hashes(hashes)` - validate input is a non-string
    iterable collection (bare `str`/bytes/mapping or other non-iterable ->
    return); filter to non-empty strings (empty/no strings -> return); close
    only sockets whose `service_tokens` hash is in the set using same
    disconnect-then-close-1008 flow.
  - `close_service_for_token(token)` - hash non-empty string and delegate.
  - Keep `close_dashboard_for`, `close_dashboard_for_token_hashes`,
    `close_dashboard_for_token` contracts intact.
  - Close helpers remove only connection/metadata maps; they preserve
    `log_buffers`/`_has_errors`. Revoking removes the socket from
    `websockets`/`active_connections` before close, so the route's `finally`
    sees a stale socket and does not emit a dashboard `disconnection` event;
    tests assert this deterministic behavior.
- Local revocation call sites must close both socket classes and publish the
  same token-hash revocation event:
  - `page_login_submit` (login rotation): existing session hashes + delete all
    sessions -> close dashboard+service for username and for token hashes ->
    `_publish_revoked(revoked)`.
  - `page_signup_submit`: same.
  - `delete_dashboard_user`: same.
  - `page_logout`: when session cookie exists, delete that session -> close
    dashboard+service for that token hash -> `_publish_revoked([hash])`.
- Remote event bridge: keep event kind `"close_dashboard_tokens"` and payload
  shape `{"token_hashes": [...]}` exactly for H5/H7 compatibility. In
  `_apply_remote_event('close_dashboard_tokens', payload)`, validate hashes as
  currently (list of strings; reject otherwise without closing) and call both
  `close_dashboard_for_token_hashes(hashes)` and
  `close_service_for_token_hashes(hashes)`.
- Revocation closes bound sockets with policy code `1008`; replacement close
  remains `1000`. Raw session tokens are never stored in socket metadata,
  events, logs, job fields, or rejection/revocation/non-Set-Cookie response
  bodies - only SHA-256 hashes. Successful login rotation still returns its new
  session token in `Set-Cookie` as before. Trusted-local service sockets are
  unbound and remain open across trusted-local logout/rotation/deletion; any
  signup revocation test that expects service socket closure must inject/register
  bound metadata directly rather than changing trusted-local binding.
- Lifespan shutdown cleanup (`src/main.py` lifespan finally) must clear
  `manager.service_tokens`, `manager.service_users`, and `manager.service_ids`
  along with existing connection/dashboard maps; tests assert maps are empty
  after lifespan exit.

## 3. POST `/logout` with CSRF form and template

- Remove the `GET /logout` route. Add
  `@app.post("/logout", include_in_schema=False)` as
  `async def page_logout(request: Request)` and parse form data explicitly:
  ```
  try:
      form = await request.form()
  except Exception:
      form = None
  tokens = form.getlist("csrf_token") if form is not None else []
  ```
  (FastAPI scalar `Form` parsing must not be relied on because it collapses
  duplicate fields and does not detect duplicate values.)
- `GET /logout` (and other non-POST methods) must return FastAPI 405 Method Not
  Allowed with no session/csrf-cookie-state/socket/publish mutation side
  effects (middleware may still append its preserved `csrf_token` Set-Cookie).
- `SecurityMiddleware` production generic CSRF check (currently excludes only
  `/api/v1/webhook/github`, `/login`, `/signup` from `X-CSRF-Token` validation)
  must also exempt `/logout` from the header check because the HTML form
  submits the hidden field. The `/logout` route enforces production CSRF:
  - production requires exactly one form field named `csrf_token` whose value
    is a string and matches the `csrf_token` cookie via existing
    `csrf_matches(request.cookies.get("csrf_token", ""), tokens[0])`.
  - duplicate fields (urlencoded or multipart), mixed valid+duplicate values,
    missing field, blank/wrong/malformed value, parse failure, or header-only
    `X-CSRF-Token` (without form field) all return `403` with rendered login
    template containing error text `"Invalid CSRF token"` (same pattern as
    `page_login_submit`); do NOT delete session, clear session cookie, close
    sockets, publish revocation, or mutate state. Middleware may still append
    its normal `csrf_token` Set-Cookie with the preserved cookie value; tests
    assert session cookie/session/socket state unchanged and csrf cookie value
    preserved rather than asserting absence of Set-Cookie.
  - trusted-local: skip CSRF validation/parse errors so POST `/logout` without
    a token, duplicate fields or malformed body keeps working permissively.
- On valid logout (production or trusted-local): if `session_token` cookie
  exists, hash it, delete session (`_auth.delete_session`), close dashboard and
  service sockets for the hash, publish revoked hash; then return 302 redirect
  to `/login` and clear session cookie with existing `_clear_session_cookie`
  attributes (Path=/, HttpOnly, SameSite=lax, Max-Age=0, Secure when
  `COOKIE_SECURE`; host-only no Domain). With no session cookie still return 302
  and clear cookie. Do not clear the `csrf_token` cookie explicitly
  (middleware cookie behavior remains).
- Keep `/logout` in `access_control._PUBLIC_PATHS` so unauthenticated POST/logout
  redirect behavior remains as before and middleware does not auth-redirect it.
- Template `src/templates/base.html`: replace the sidebar `<a href="/logout">`
  with `<form method="post" action="/logout" class="logout-form">` containing
  `<input type="hidden" name="csrf_token" value="{{ csrf_token }}">` and a
  `<button type="submit" class="sidebar-link logout-button">` with the existing
  sign-out icon and `Logout` label. No template/HTML anchor to `/logout`
  remains. `_render_template` already injects `csrf_token` from
  `request.state.csrf_token` (production middleware sets it; trusted-local
  renders empty token which is allowed).
- Add minimal CSS in `src/static/css/style.css` so the form/button layout
  matches other sidebar links: `.logout-form { margin: 0; }` and a full-width,
  transparent, borderless, inheriting-font `.logout-button` (hover/focus uses
  existing `.sidebar-link` styles; mobile rules inherit `.sidebar-link`).

## 4. Documentation updates

Update residual/current-state and operator docs so no stale claims remain:

- `README.md`: production summary now says `/ws/logs/{user_id}` requires a valid
  session (same-origin cookie or `Authorization: Bearer`), ownership and Origin
  check, and logout is POST+CSRF form.
- `docs/OPERATIONS.md`: remove "still has no session auth" residual; document
  service-client Bearer/cookie requirement, ownership, Origin rule, revocation
  closure; document POST logout+CSRF.
- `docs/HANDLER_INTEGRATION.md` and `src/templates/integration.html`: document
  that trusted-local examples remain unauthenticated, while production
  `/ws/logs/{user_id}` requires the service ID to be registered/visible to the
  authenticated account and a same-origin cookie or `Authorization: Bearer`
  header (custom transport/wrapper because bundled clients do not add headers);
  Integration page displays the authenticated requirement rather than implying
  unauthenticated direct connections.
- `docs/ARCHITECTURE.md`, `docs/DEVELOPMENT.md`, `docs/WORKFLOW.md`,
  `docs/VALIDATION_SYSTEM.md` as needed for the above contracts/test command.
- `docs/development/H2B_ACCESS.md`: update residual notes/public paths/logout
  route/WS contract so H9 closes the previously accepted residuals.
- `docs/development/H5_DISTRIBUTED.md`: update `close_dashboard_tokens`
  revocation description to say it closes matching local dashboard AND
  service-log sockets (hashes only).
- `docs/development/PRODUCTION_HARDENING.md` (including stale residual lines
  `:105-107` and `:155-157`), `docs/development/ROADMAP.md`,
  `docs/development/STATUS.md`: mark H9 complete after verification, list H9
  commit/verification evidence and remaining non-goals.

## 5. Tests, allowlist and acceptance

Add focused tests in new `tests/test_h9_security_residuals.py` and update
existing tests whose GET `/logout` expectations changed:

- Production WebSocket auth matrix:
  - missing cookie/Authorization, invalid/expired/revoked/disabled session,
    unsupported scheme (`Basic`), malformed/unsupported Authorization,
    duplicate Authorization headers, blank Authorization with valid cookie (no
    fallback), malformed Authorization with valid cookie (no fallback),
    valid-but-expired Authorization with valid cookie (no fallback), query
    token only -> rejected close `1008` before accept, no connection/map/log
    buffer/job/dashboard event side effects; disabled/expired sessions can use
    local AuthManager/injected clock or auth DB update helpers in the test;
  - valid session cookie; valid `Authorization: Bearer` token; header
    precedence; trusted-local unauthenticated connection remains accepted and
    unbound across trusted-local logout;
  - Origin: missing/empty allowed, valid same-origin (including default/port
    rules) allowed, cross-origin/`null`/malformed rejected close `1008`;
  - ownership: admin registered service allowed; admin unregistered rejected;
    viewer `user_id == username` allowed; viewer owner match allowed; viewer
    empty-owner/other-user/unregistered rejected; ownership follows current
    registration map;
  - revocation/ownership invalidation during `accept()` handshake revalidation
    rejects without installing maps/metadata/buffers/jobs/events.
- Revocation binding:
  - production logout, login rotation, signup (trusted-local/direct route),
    and admin user deletion close bound service sockets with `1008`, remove
    connection/metadata maps, preserve log buffers, and suppress disconnection
    dashboard event; dashboard behavior preserved;
  - remote `close_dashboard_tokens` event closes both dashboard and service
    sockets for hashes and rejects malformed hash payloads;
  - direct helper edge cases: `close_service_for('')`/non-string no-op,
    close_service_for matches username only and does not close a socket whose
    service_id equals a different username; `_apply_remote_event` malformed
    hashes no-op;
  - replacement cleanup: connect user with token A then replace with token B;
    revoking A leaves B open, revoking B closes B; old socket metadata gone;
    published/recorded events contain hashes only, never raw tokens;
  - log privacy scoped to rejection/revocation paths: capture `server`/
    `email_service` logs while attempting rejected handshakes, logout/login
    rotation/revocation, and WebSocket error jobs: session token/Authorization/
    Origin secret markers and raw token values must not appear in rejection/
    revocation logs, socket metadata, events, job fields, or responses; accepted
    connection logs retain existing bounded `user_id` behavior (not treated as a
    secret).
  - lifespan shutdown clears `service_tokens`/`service_users`/`service_ids` and
    existing manager maps (lifecycle test asserts all empty after context exit).
- Logout:
  - GET `/logout` returns 405 and leaves session/cookie value/socket/revocation
    untouched in production and trusted-local (allow middleware csrf Set-Cookie
    with preserved value);
  - production POST missing/bad CSRF, duplicate form fields (urlencoded and
    multipart), mixed valid+duplicate, header-only token, parse failure all
    return 403 `"Invalid CSRF token"` with session cookie/session/socket/
    revocation unchanged;
  - valid hidden form token matches cookie, returns 302, clears session cookie
    with expected attrs (Path=/, HttpOnly, SameSite=lax, Max-Age=0, Secure when
    configured, no Domain), deletes session, closes dashboard+service sockets,
    preserves log buffers, publishes hash; production no-session cookie with
    valid CSRF also returns 302 clear; trusted-local POST without CSRF succeeds
    with/without session and duplicates ignored;
  - page template contains POST `/logout` form/hidden csrf input/button and no
    `/logout` anchor; rendered production page includes matching csrf token;
    trusted-local page renders logout form with empty token.
- Update existing GET `/logout` callers in `tests/test_auth_hardening.py`,
  `tests/test_access_control.py`, `tests/test_distributed_operations.py` to
  POST with form CSRF where production (and without CSRF where trusted-local)
  while preserving their existing assertions; `test_access_control.py`
  production logout currently calls GET inside dashboard WS context — update
  to fetch csrf from page cookie and POST form data.

Allowlist: `docs/development/H9_SECURITY_RESIDUALS.md`, `src/main.py`,
`src/templates/base.html`, `src/static/css/style.css`, new
`tests/test_h9_security_residuals.py`, `tests/test_auth_hardening.py`,
`tests/test_access_control.py`, `tests/test_distributed_operations.py`,
`tests/test_server_lifecycle.py` (if needed), and docs updates in `README.md`,
`docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`,
`docs/WORKFLOW.md`, `docs/VALIDATION_SYSTEM.md`, `docs/HANDLER_INTEGRATION.md`,
`docs/development/H2B_ACCESS.md`, `docs/development/H5_DISTRIBUTED.md`,
`docs/development/PRODUCTION_HARDENING.md`, `docs/development/ROADMAP.md`,
`docs/development/STATUS.md`, `src/templates/integration.html`. No changes to
H1-H8 contracts, trusted-local behavior, clients, or files outside this list.

Acceptance: focused H9 tests `tests/test_h9_security_residuals.py` plus affected
existing tests; full `scripts/verify.py --suite all`; healing
`scripts/verify.py --suite healing`; integration
`scripts/verify_integration.py all ...` (all 10 lanes); and a fresh zero-context
implementation review READY against this spec before local commit. Commit
locally without pushing/merging. Update `docs/development/STATUS.md` (and H9
spec completion note) with H9 completion and verification artifact paths before
commit; include the local commit hash and verification artifact paths in the
final handoff.
