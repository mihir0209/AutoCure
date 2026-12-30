# H2b production access control, CSRF/CORS and viewer provisioning

Status: revised for independent spec review. Baseline: H2a commit
`8428d96e7da702d478f5d0e557876ecfa35e6764` (tree
`e81f3b10914678f6c9734a65b1d9dba7a70f7f64`) on `hardening/phase-1-auth`.
Trusted-local behavior remains unchanged.

## Scope and non-goals

H2b closes production access control left open by H2a:

- production authentication/authorization middleware and ownership scoping;
- admin-only viewer provisioning and service ownership;
- production CSRF double-submit protection and cookie policy (`Secure`,
  `HttpOnly`, `SameSite=lax`, `Path=/`, host-only, no `Domain`);
- production CORS defaults and wildcard rejection;
- production docs/OpenAPI disablement;
- production admin-only dashboard WebSocket session + origin authorization;
- stale login hint/signup markup cleanup and visualizer CSRF header support.

H2b does not encrypt repository tokens (H3), add request/upload/rate-limit
bounds or webhook signature policy (H4), or make sessions/jobs/sockets
distributed (H5). Trusted-local API permissions, CSRF, signup and viewer
creation stay unchanged so quickstart, existing tests and integration lanes
keep working. Production log-ingestion WebSocket `/ws/logs/{user_id}` was
initially left as a service endpoint without session auth (H4 bounds/H5
distributed), and `GET /logout` was initially accepted as a safe-method residual.
H9 closed both: production `/ws/logs/{user_id}` now requires a session cookie or
`Authorization: Bearer <session_token>`, registered/visible service ownership,
same-host Origin when present, and token-hash socket binding/revocation; logout
is a CSRF-protected `POST /logout` form (GET returns 405). H10 adds scoped
admin-provisioned `Authorization: Bearer acs_...` service tokens with hash-only
SQLite/PostgreSQL storage and token-kind socket isolation (token sockets survive
human logout/login rotation, close on token/service/user deletion). H11 adds
Redis-backed global live service-socket leases (replacement close events,
aggregated connection snapshots) and durable Redis log buffers when Redis is
active; single-worker/no-Redis local fallback remains. Trusted-local remains
permissive.

## 1. Pure access-control helpers

Create `src/access_control.py` using only stdlib + `runtime_profile` (no
config, logger, database, FastAPI or filesystem imports):

- `parse_cors_origins(raw, profile) -> list[str]`:
  - non-`str` and non-`None` `raw` raises
    `ValueError("CORS_ORIGINS must list explicit origins")`.
  - `raw` None/empty/only-commas: `["*"]` for `trusted-local`
    (`profile.strip()`), `[]` for `production`/other (same-origin only).
  - split on commas/strip; drop empty entries; if any entry is `*`: trusted-local
    returns `["*"]`, production raises
    `ValueError("CORS_ORIGINS wildcard is not allowed in production")`.
  - validate every entry with `urllib.parse.urlsplit`: reject whitespace,
    `*`, query, fragment, userinfo (`username`/`password`), path (must be
    empty, not `/`), missing hostname, malformed/out-of-range port (must be
    1..65535), wildcard host labels (`*` anywhere in hostname), and non-http(s)
    schemes; production additionally requires `https` or `http` only for
    exact loopback hostnames `127.0.0.1`, `localhost`, `::1` (no
    `localhost.evil.com`). Violations raise
    `ValueError("CORS_ORIGINS must list explicit origins")`. Return normalized
    `scheme://netloc` entries (scheme/host lowercased) deduplicated in order.
- `parse_cookie_secure(raw, profile) -> bool`: None/empty ->
  `profile.strip() == "production"`; `"0"` false; `"1"` true; otherwise
  `ValueError("AUTOCURE_COOKIE_SECURE must be 0 or 1")`.
- `generate_csrf_token() -> str`: `secrets.token_urlsafe(32)`.
- `csrf_matches(cookie_value, supplied_value) -> bool`: both must be non-empty
  `str`; encode UTF-8 and compare with `hmac.compare_digest(bytes, bytes)`.
  Equal non-ASCII strings return True; non-string/empty/mismatched return False
  and never raise.
- `SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})`.
- `is_docs_path(path) -> bool`: `/docs`, `/redoc`, `/openapi.json`,
  `/docs/oauth2-redirect`, `/api/v1/openapi.json`.
- `is_public_path(path) -> bool`: `/health`, `/login`, `/logout`, `/signup`,
  `/favicon.ico`, `/api/v1/webhook/github`, or starts `/static/`.
  `/signup` is handled as a production 404 before CSRF; in trusted-local it is
  public. Public request handling skips auth/admin/ownership steps.
- `is_api_path(path) -> bool`: starts `/api/`, `/upload/`, `/parse/` or equals
  `/languages`.
- `is_admin_only(method, path) -> bool`:
  - True for `GET`/`HEAD` `/api/v1/logs/server`;
  - for unsafe methods return False only for viewer-safe computation endpoints:
    `POST /upload/zip`, `/upload/file`, `/parse/code`,
    `/api/v1/parse/code`, `/api/v1/parse/file`, `/api/v1/visualize/repo`, and
    `POST /api/v1/repo/{user_id}/ast`; True for every other unsafe path
    (default-deny mutations);
  - False for other safe methods.
- `service_id_from_path(path) -> Optional[str]`: extract id for
  `/api/v1/user/{id}` (not `/api/v1/users`), `/api/v1/repo/{id}/...` (not
  `/api/v1/repos/...`), `/api/v1/logs/{id}`, `/api/v1/fix/apply/{id}`,
  `/api/v1/review/{id}/...`; None otherwise.
- `report_id_from_path(path) -> Optional[str]`: match
  `/api/v1/reports/{report_id}` optionally followed by `/proposals` or `/view`;
  return None for `/api/v1/reports/stats` and list path.
- `validate_account_credentials(username, password) -> tuple[str, str]`:
  require both are `str` before stripping; strip username only; require
  `^[A-Za-z0-9_.-]{3,64}$`; reject reserved username `admin`
  (casefold) because auth backends protect that row from deletion; password
  `12 <= len <= 256` and `password.casefold() != username.casefold()`; failures
  raise `ValueError("Invalid username or password policy")` never echoing
  values.
- `valid_websocket_origin(origin, host) -> bool`: True when origin is absent
  (`None`/empty); otherwise reject `null`, whitespace, non-http(s), userinfo,
  non-empty path (including `/`), query, fragment, missing hostname, invalid
  port; parse host with `urlsplit("//" + host)` and reject whitespace,
  userinfo, path/query/fragment/invalid port in the Host header. Comparison:
  lowercase hostnames must match; origin port is explicit or the origin
  scheme default (80 http / 443 https); Host port is explicit, or when absent
  the origin scheme default (so bare `Host: example.com` matches both
  `http://example.com` and `https://example.com`, while `Origin:
  https://example.com` + `Host: example.com:80` is False and `Origin:
  http://example.com` + `Host: example.com:443` is False). False on malformed
  input.

## 2. Configuration, startup and env scrubbing

In `src/config.py`:

- `load_config` reads `profile = os.getenv("AUTOCURE_PROFILE", "production")`
  once; `ServerConfig.cors_origins` default changes from `["*"]` to `[]`;
  `load_config` sets it via
  `parse_cors_origins(os.getenv("CORS_ORIGINS"), profile)`; `SystemConfig`
  adds `cookie_secure: bool = True` (safe direct-construction default) and
  `load_config` sets it via
  `parse_cookie_secure(os.getenv("AUTOCURE_COOKIE_SECURE"), profile)`.
  Direct `ServerConfig()`/`SystemConfig()` defaults are `[]`/True; trusted-local
  loader supplies `["*"]`/False. Invalid values raise `ValueError` during
  `get_config()`; `main.py` and `quickstart.py` already convert import failures
  into `AutoCure configuration error:`/`Cannot load configuration:` exit 1
  with no files/dirs. Startup subprocess with `CORS_ORIGINS=*` or invalid
  `AUTOCURE_COOKIE_SECURE` fails production config guard before logger/auth;
  trusted-local accepts `CORS_ORIGINS=*` (default) and direct production
  defaults are same-origin (`[]`) and secure cookies (`True`).
- `.env.example` appends exactly:

```sh
# H2b security (commented: production defaults to same-origin and Secure cookies)
# CORS_ORIGINS=https://autocure.example.com
# AUTOCURE_COOKIE_SECURE=1
```

`tests/test_container_config.py` asserts these commented lines and no
uncommented assignment.
- Extend case-insensitive scrub lists for new env keys `CORS_ORIGINS` and
  `AUTOCURE_COOKIE_SECURE` in `tests/conftest.py`, `tests/test_runtime_profile.py`
  `_clean_env`/`H2A_KEYS` companion set, `integration/worker.py`,
  `scripts/verify.py` `_child_environment`; update
  `tests/test_verification_runner.py` contamination test to inject mixed-case
  new keys and assert removal + trusted-local defaults; add the same two keys
  to the case-insensitive scrub set in `tests/test_launchers.py`. No host value
  may contaminate trusted-local tests.
- Add `!src/access_control.py` to `.dockerignore` (same policy as H2a runtime
  helper) because `.dockerignore` is an exact tracked-file allowlist.

## 3. Production middleware and routing policy

In `src/main.py`, module globals after bootstrap: `PROFILE =
runtime.profile`, `COOKIE_SECURE = config.cookie_secure`. Middleware evaluates
`PROFILE` and `COOKIE_SECURE` dynamically per request so tests can monkeypatch
`main.PROFILE = "production"`/`main.COOKIE_SECURE = True`. Add application
`SecurityMiddleware` before `CORSMiddleware` (last added is outermost; CORS
stays outermost). Trusted-local passes through unchanged (except login
template cleanup/token display rules below).

Production request order:

1. CSRF cookie bootstrap first: read `csrf_token` cookie; if missing/empty
   generate one and remember it; set `request.state.csrf_token`. Attach cookie
   to every production response (including early docs/signup 404, 401/403 and
   redirects) with `httponly=False`, `samesite="lax"`, `secure=COOKIE_SECURE`,
   `path="/"`, `max_age=SESSION_TTL_SECONDS`. This happens before any early
   response return; failed login/CSRF responses retain the same token.
2. If `is_docs_path(path)` return JSON 404 `{"detail": "Not Found"}`.
   Construct app with `docs_url=None, redoc_url=None, openapi_url=None` when
   production starts; middleware also covers monkeypatched production.
3. If production and path `/signup` (GET/POST): return 404
   `{"detail": "Not Found"}` before CSRF/auth.
4. CSRF validation: for unsafe methods (`not SAFE_METHODS`) except public
   `/api/v1/webhook/github` and form routes `/login`, `/signup`, `/logout` (each
   route validates its own form CSRF token; `/signup` production already returned
   404), require `X-CSRF-Token` header matching request cookie via `csrf_matches`;
   failure JSON 403 `{"detail": "CSRF token missing or invalid"}`.
5. For `is_public_path(path)` continue without auth/admin/ownership (webhook,
   health, login GET, logout, static, trusted-local signup). `/login` POST
   validates form `csrf_token` in production inside the route (failure renders
   login template HTTP 403 `Invalid CSRF token`), then authenticates. H9 adds
   POST `/logout` with the same 403 template on missing/invalid/duplicate form
   CSRF (GET returns 405), and production `/ws/logs/{user_id}` validates session,
   ownership and Origin before accepting and binds service sockets to token
   hashes for revocation.
6. Resolve session from `session_token` cookie via `_auth.get_session`. If
   missing/invalid: API paths (`is_api_path`) return JSON 401
   `{"detail": "Authentication required"}`; other paths redirect 302 `/login`.
   Set `request.state.user`. Pages `/`, `/connections`, `/logs`, `/reports`,
   `/integration`, `/visualizer` are therefore protected. `_get_user(request)`
   returns `request.state.user` in production (fails closed when absent); it
   reads the cookie only in trusted-local, preserving local permissive
   fallback semantics (`caller is None` remains admin-like only for
   trusted-local). Production helpers `_visible_user_ids(None)` and
   admin checks treat `None` as unauthenticated/empty, never admin.
7. If `is_admin_only(method, path)` and role != `admin`: JSON 403
   `{"detail": "Admin role required"}`.
8. Service ownership: define `_visible_user_ids(user) -> set[str]`: admin ->
   set of registered ids; viewer -> ids where `_registration_owners.get(uid)`
   is **non-empty** and (`uid == username` or owner == username). This single
   predicate applies everywhere in production: legacy empty-owner
   registrations are hidden and inaccessible to every viewer even if
   `uid == username`. Apply it consistently in service path middleware,
   `/api/v1/repos/registered`, `/api/v1/connections`, `/api/v1/dashboard/summary`,
   `/api/v1/logs` and `/api/v1/status`; if `service_id_from_path(path)` returns
   id and caller is viewer and id not in `_visible_user_ids(caller)` -> JSON
   404 `{"detail": "User not found"}`. Admin sees all; trusted-local unchanged.
9. Report ownership: if `report_id_from_path(path)` returns id and caller is
   viewer, load report; missing or `rec.user_id not in _visible_user_ids(caller)`
   -> JSON 404 `{"detail": "Report not found"}`. `/api/v1/reports/stats` is
   excluded by `report_id_from_path` and handled by its route. Admin bypasses
   (route 404 still applies).
10. Body/query ownership: production `POST /api/v1/visualize/repo` and
    `POST /api/v1/parse/file` validate a provided `user_id` in the JSON body:
    if present and not `isinstance(str)` return JSON 400
    `{"detail": "Invalid user_id"}`; if viewer and not in
    `_visible_user_ids(caller)` return JSON 404 `{"detail": "User not found"}`
    before touching repositories/files; admin bypass. Existing path-specific
    GET/POST handlers also check as needed so no viewer reads admin-owned
    source/AST/logs/reports.
    `GET /api/v1/logs` filters `manager.log_buffers` to visible ids for viewers
    (`Request` param; admin all; trusted-local unchanged).
    `GET /api/v1/dashboard/summary` uses visible ids and computes
    `total_reports` via `store.count_for_user(uid)` sum (no global
    `store.stats()` for viewers).
    `GET /api/v1/repos/registered` viewer filter keeps only
    `owner` non-empty and (`uid == username` or `owner == username`); admin sees
    all; trusted-local unchanged.
    `GET /api/v1/status` scopes `active_connections`, `registered_users` and
    `repositories_synced` to `_visible_user_ids` for production viewers; admin
    and trusted-local keep global counts.
11. Authentication/authorization failures never echo credentials, tokens or
    report contents. CORS is `config.server.cors_origins` (empty = no
    cross-origin, never wildcard with credentials in production); trusted-local
    keeps wildcard/credentials.

Cookie helpers: `_set_session_cookie(response, token)` sets
`httponly=True, samesite="lax", path="/", max_age=SESSION_TTL_SECONDS,
secure=COOKIE_SECURE`, no `Domain`; `_clear_session_cookie(response)` deletes
cookie with same path/secure/httponly/samesite plus `max_age=0`/expired.
Login, signup and logout all use these helpers.

New user provisioning routes (admin only in production via middleware; in
trusted-local require an authenticated admin cookie when present, else 403;
body object required):

- `POST /api/v1/users`: JSON object `{username, password}` (role always
  `viewer`); validate via `validate_account_credentials`; non-object body or
  invalid creds -> 400 `{"detail": "Invalid username or password policy"}`
  (no echo); duplicate -> 409 `{"detail": "User already exists"}`; create via
  `_auth.create_user(username, password, role="viewer")`; return 201
  `{username, role:"viewer", created_at}` (no password/hash).
- `DELETE /api/v1/users/{username}`: 404 unknown; 400 if target role is admin
  (protect admin/bootstrap identities); `_auth.delete_user(id)` returns bool;
  if False return 409 `{"detail": "User could not be deleted"}` without
  claiming success; on True sessions are revoked, `await
  manager.close_dashboard_for(username)`, return `{status:"deleted",
  username}`. Production dashboard WS is admin-only so viewers normally have
  none; helper remains safe. Viewer provisioning validation reserves username
  `admin`, preventing creation of an undeletable legacy-protected row under a
  custom bootstrap admin name.
- Existing `GET /api/v1/users` keeps admin-all/viewer-self filtering.

Report list/stats scoping in production (routes add `Request`):

- `GET /api/v1/reports`: viewer with `user_id` query outside visible set ->
  404; when provided `user_id` is visible, iterate only that id; otherwise
  iterate all `_visible_user_ids(caller)`. For viewer combine
  `store.list_reports(user_id=uid, report_type=..., error_type=...,
  limit=10**9, offset=0)` over that id set, sort by `created_at` descending,
  apply `offset`/`limit`, and set `total = sum(store.count(user_id=uid,
  report_type=..., error_type=...))`. Admin/trusted-local keep existing store
  call and response shape.
- `GET /api/v1/reports/stats`: admin/trusted-local return `store.stats()`.
  Viewer with no visible reports returns exact zero shape:
  `{"total":0,"total_reports":0,"by_type":{},"by_severity":{},
  "avg_confidence":0.0,"unique_error_types":0,"total_proposals":0,
  "latest_report_at":null}`. Viewer with visible reports aggregates from
  `store.list_reports(user_id=uid, limit=10**9, offset=0)` over visible ids:
  `total`/`total_reports` count; `by_type` counts of `report_type`;
  `by_severity` counts of `severity`; `avg_confidence = min(100,
  100 * sum(float(r.confidence))/n)` (0.0 if none); `unique_error_types =
  len(set(r.error_type))`; `total_proposals = sum(r.proposals_count or 0)`;
  `latest_report_at = max(r.created_at)` or None. Works identically for SQLite
  and PostgreSQL through existing `list_reports`/`count`.
- Metadata/proposals/view reads use middleware report-ownership 404 for
  viewers; viewer DELETE is rejected 403 by step 7 (admin-only) before report
  ownership, while admin DELETE retains route-level 404. No report store method
  changes needed.

Dashboard WebSocket `/ws/dashboard`: production accepts only authenticated
`admin` sessions. Resolve `session_token` cookie; absent/invalid/viewer ->
close code 1008 without `add_dashboard` (document real Uvicorn handshake
denial is HTTP 403; TestClient exposes close/refusal). When `Origin` header is
present require `valid_websocket_origin(origin, host header)` else close 1008.
On accept call `manager.add_dashboard(websocket, username=admin.username,
token=session_token)`; manager tracks `dashboard_users: Dict[WebSocket, str]`
and `dashboard_tokens: Dict[WebSocket, str]`, removes entries on disconnect,
and provides `close_dashboard_for(username)` and
`close_dashboard_for_token(token)` which close matching sockets. Production
dashboard sockets are bound to the exact session token: `page_logout` deletes
the session then awaits `close_dashboard_for_token(token)`; admin login
rotation calls `delete_user_sessions(username)` then awaits
`close_dashboard_for(username)` before creating the new session; deleting a
user/revoking sessions calls `close_dashboard_for(username)`. Lifespan shutdown
clears socket and tracking maps (`dashboard_users`/`dashboard_tokens`).
Trusted-local keeps any-session/anonymous behavior existing tests expect;
handshake denial does not broadcast connection events.

H9 extends the same revocation model to production service ingestion:
`ConnectionManager` tracks socket-keyed `service_tokens` (hash only),
`service_users` (account username), `service_ids` (service ID) and H10
`service_kinds` (`session` or `service_token`), installed only for production
authenticated sockets; `close_service_for(username)` matches only
`service_users` and skips `service_token` sockets, while
`close_service_for_token_hashes`/`close_service_for_token` close token-bound
service sockets with code 1008 and preserve log buffers.
`close_dashboard_tokens` remote events close matching dashboard and service
sockets; `page_logout`, login rotation and signup close session-bound sockets,
while user deletion closes both classes using atomic session/service-token
hashes returned by `delete_user_with_revoked_hashes`. Lifespan shutdown clears
all service metadata maps including `service_kinds`.
Production `/ws/logs/{user_id}` pre-validates Origin (`valid_websocket_origin`),
session cookie or strict Bearer header (any `Bearer acs_...` enters the
service-token branch with no cookie/session fallback), and `_visible_user_ids`
ownership; H10 service tokens bind `ServiceToken` records to an active account,
must match the URL service ID and registration, and revalidate after `accept()`
before synchronous map/metadata registration; all failures reject with 1008
before accept. See `H9_SECURITY_RESIDUALS.md` and `H10_SERVICE_TOKENS.md`.
H11 live-state semantics use Redis leases (`autocure:live:connection:*`) and
durable Redis log lists (`autocure:logs:*`) when Redis is active, with local
fallback; production visibility scoping for `/logs`/`/connections`/summary/
status is unchanged and now reads aggregated durable state.

Pages/templates/frontend:

- `page_visualizer` validates optional `repo` query against the service-ID
  regex `^[\\w-][\\w.-]*$`; invalid values return HTTP 400 `Invalid repo
  identifier` and are never reflected. In production a viewer `repo` outside
  `_visible_user_ids` returns 404. Repo interpolation into the auto-load script
  uses `json.dumps(repo)` with `<`, `>`, `&` escaped as Unicode escapes (never
  raw single-quote replacement), preventing `</script>` breakout. Tests send
  `?repo=</script><script>alert(1)</script>` and assert 400/no reflection.
- `_render_template` injects defaults `show_signup=(PROFILE != "production")`,
  `production_ui=(PROFILE == "production")` and
  `csrf_token=getattr(request.state, "csrf_token", "")` without overriding
  explicit context. `login.html` removes hardcoded `Admin: admin / admin`; the
  signup link block renders only `{% if show_signup %}`; login and signup forms
  include `<input type="hidden" name="csrf_token" value="{{ csrf_token }}">`
  when token is present. `page_login_submit`/`page_signup_submit` accept
  `csrf_token: str = Form("")`; production login validates form token against
  cookie before authenticating (failure 403 template with error, same token
  cookie retained); trusted-local skips. Login/signup success use cookie
  helpers.
- `page_visualizer` (both repo/no-repo branches) injects a small
  same-origin fetch-wrapper script when `PROFILE == "production"` **before the
  first `<script type="module"` tag and before the auto-load script** (prepend
  wrapper then autoload immediately before the first module script tag; if no
  module tag, before `</head>`): wraps `window.fetch`; resolves requested URL
  against `location.href` via `new URL`; only when resolved origin equals
  `location.origin` and method is not GET/HEAD/OPTIONS reads `csrf_token`
  cookie; merges `X-CSRF-Token` into existing `Headers`/object/array input
  without overwriting an existing value; never sends token cross-origin. If
  token absent or trusted-local, fetch proceeds unchanged. React visualizer
  bundle is covered without editing minified assets; tests assert wrapper
  appears before the first `<script type="module"` tag and before autoload in
  production HTML, absent in trusted-local, and wrapper source includes origin
  check/header merge.
- `src/templates/reports.html`: only when `production_ui` is true
  (`PROFILE == "production"`), for viewer role do not force
  `user_id=<USER_NAME>` or disable the filter to the username; omit the
  automatic user filter (leave empty/placeholder) so `/api/v1/reports` returns
  all visible owner-scoped services; admin filter behavior unchanged and
  trusted-local keeps existing forced-username behavior.
- `src/templates/logs.html`: only when `production_ui` is true, for viewer
  role do not assume only service `USER_NAME`; populate the user dropdown from
  `/api/v1/connections` visible service ids (plus an empty "All visible
  services" option, no server-log option) and load `/api/v1/logs` when no
  service is selected so backend scoping remains authoritative; admin and
  trusted-local behavior unchanged (trusted-local viewer keeps existing
  username-only dropdown/live filter).
- `src/static/js/app.js` `api()` adds `X-CSRF-Token` from `csrf_token` cookie
  for same-origin non-safe methods when token exists; no cookie -> unchanged.

## 4. Existing H2a tests and compatibility

Add `tests/test_runtime_profile.py` to allowlist. Update its production
signup/viewer test: production `/signup` GET/POST still 404 (before CSRF), and
production registration must log in as admin (GET `/login` CSRF cookie + form
login with token) and send matching `X-CSRF-Token` on `POST /api/v1/register`;
assert no viewer auto-created; trusted-local assertions unchanged. Extend its
`_clean_env` scrub list with new env keys. Keep `tests/test_auth_hardening.py`,
`tests/test_pg_connections.py`, `tests/test_integration_runner.py` unchanged.

## 5. Documentation

- `README.md`: replace H2a deferred-production wording with H2b production
  controls (auth/ownership, admin viewer provisioning, CSRF, CORS same-origin
  default, Secure cookies require HTTPS/reverse proxy, docs disabled, admin-only
  dashboard WS). H3 closed token encoding, H4 added input/rate/webhook bounds,
  H5 added distributed sessions/Redis/multi-worker, H7 added distributed state,
  H8 added durable non-publication jobs, H9 closed service-ingestion WS
  auth/ownership/Origin/revocation binding plus POST+CSRF logout, and H10 added
  admin-provisioned hash-only service tokens and client Bearer support.
  Trusted-local quickstart behavior unchanged.
- `docs/ARCHITECTURE.md`: H2b section with middleware order, public/admin/
  viewer matrix, CSRF double-submit, cookie policy, CORS, ownership/scoping,
  admin WS, visualizer CSRF wrapper, viewer Reports/Logs template behavior
  (production scoping vs trusted-local username filter), trusted-local
  differences.
- `docs/OPERATIONS.md`: production TLS reverse proxy for Secure cookies, CORS
  explicit origins, admin login, viewer create/delete API, `AUTOCURE_COOKIE_SECURE=0`
  only local HTTP testing, viewer password recreation, remaining limits;
  retain H2a bootstrap notes.
- `docs/development/PRODUCTION_HARDENING.md`: record H2a committed locally
  `8428d96` and H2b status; H3–H5 separately reviewed.

## 6. Tests and acceptance

`tests/test_access_control.py` pure tests:

- CORS defaults trusted-local/production; explicit origins; wildcard reject in
  production; invalid query/fragment/userinfo/wildcard host/whitespace/path/
  non-http/out-of-range port/`http://localhost.evil.com` production reject;
  loopback http allowed production; dedupe/normalize/whitespace profile;
  non-string raw raises explicit-origins ValueError; direct `ServerConfig()`/
  `SystemConfig()` defaults `[]`/`cookie_secure=True`, `load_config()` gives
  trusted-local `["*"]`/false and production `[]`/true.
- cookie secure defaults/overrides/invalid; CSRF generation/length, match,
  equal non-ASCII true, mismatch/non-ASCII-different/None/non-string/empty
  false; account credential boundaries 12/256/11/257, username regex/strip/
  casefold, non-string username/password, reserved `admin` reject (including
  custom bootstrap admin), no echo; WS origin absent/same/default-port/scheme
  mismatch/cross-host/port mismatch/null/malformed/path/query/fragment/userinfo/
  invalid port/malformed host; policy helpers public/docs/api/admin
  default-deny/viewer computation exceptions/service id/report id excluding
  stats; `parse_cors_origins` invalid types.
- env scrub: conftest subprocess probe with mixed-case `CORS_ORIGINS`/
  `AUTOCURE_COOKIE_SECURE` + AUTOCURE_WS preserved -> keys removed or set
  trusted defaults; `scripts/verify.py._child_environment` removes mixed-case
  new keys; `integration.worker.isolated_environment` removes them;
  `tests/test_launchers.py` scrub includes new keys.

Production config/startup tests:

- subprocess `main.py` with `CORS_ORIGINS=*` production and invalid cookie
  secure fail `AutoCure configuration error:` exit 1, no data root/files;
  trusted-local wildcard accepted; config default production origins `[]`,
  cookie secure true; trusted-local origins `["*"]`, cookie secure false.
- active CORS middleware in fresh production subprocess (TestClient app import
  with explicit `CORS_ORIGINS=https://allowed.example`): preflight
  `OPTIONS /api/v1/status` with allowed Origin + `Access-Control-Request-Method`
  returns `Access-Control-Allow-Origin: https://allowed.example` and
  credentials/header behavior; disallowed Origin returns no
  `Access-Control-Allow-Origin`; production default with no origins allows no
  cross-origin header (no wildcard). Trusted-local keeps wildcard.
- middleware via `offline_server` monkeypatch `main.PROFILE="production"` and
  `main.COOKIE_SECURE=True` with `TestClient(main.app, base_url="https://testserver")`:
  `/health` public; unauthenticated page 302 /login; unauthenticated API 401
  explicitly including `/languages` JSON 401 not redirect; docs,
  `/api/v1/openapi.json`, `/redoc` 404 with CSRF cookie attached; `/signup`
  GET/POST 404 before CSRF with CSRF cookie attached; `/api/v1/webhook/github`
  unsigned reaches route (not 401/403, no CSRF cookie requirement after
  bootstrap); CSRF cookie attached on early 401/403/404/redirect; login GET
  hidden token + cookie; login POST missing/wrong form token 403 no session;
  failed login retains token; valid login admin sets HttpOnly/Secure/
  SameSite=lax/Max-Age/Path=/ no Domain; authenticated `/api/v1/users` works;
  logout expires cookie (Max-Age=0/expired, secure attrs) and session revoked;
  signup cookie helper in trusted-local includes configured secure flag test.
- CSRF API: unsafe request with no/wrong header 403; matching cookie+header
  succeeds; non-ASCII header false 403 not 500.
- Admin/viewer matrix (always send CSRF header on mutations so 403 asserts
  `"Admin role required"`, not CSRF): admin creates viewer 201; duplicate 409;
  invalid body/non-string fields 400 generic; viewer login succeeds; viewer
  GET `/api/v1/users` sees only self; viewer cannot delete admin (and direct
  API target admin 400) or create/delete users, register, sync, apply-fix,
  review branch/PR, delete service/log/report, logs/server (403); viewer
  cannot GET admin-owned service path/user/repo/logs/visualize/branches or
  body-user_id parse/file/visualize (404), non-string body `user_id` (400),
  cannot see admin repository in `/api/v1/repos/registered` including a
  legacy empty-owner row whose `uid == viewer.username` (hidden and 404 on
  service path for viewer), `/api/v1/logs` list filtered, `/api/v1/status` and
  `/api/v1/dashboard/summary` report/log/connection/repo/user counts filtered,
  `/api/v1/connections` filtered; viewer can GET allowed computation
  `/api/v1/languages`, parse code etc and own service/report; admin sees all.
  Admin registration sets owner admin; viewer service with non-empty matching
  owner is visible; admin creates and deletes viewer -> 200 then
  login/session rejected 401; admin delete viewer token revoked; viewer named
  `admin` rejected 400 under custom bootstrap admin.
- Report scoping: admin creates report metadata for admin and viewer services
  via existing store insert/report save; tests adjust `created_at` directly in
  the test SQLite `reports` table with `sqlite3` to obtain distinct ordering
  (store APIs are unchanged and not in the allowlist) with varied types/
  severity/confidence/proposals/created_at; admin list/stats unchanged equal
  `store.stats()`; viewer with two visible services sees combined report list
  with pagination, filtered totals, visible `user_id` query returning only that
  service, outside-visible `user_id` -> 404; viewer stats exact zero shape and
  filtered exact values (total/by_type/by_severity/avg_confidence capped/
  unique_error_types/total_proposals/latest_report_at); viewer
  metadata/proposals/view admin report 404; viewer `/api/v1/reports/stats`
  returns 200 not intercepted; trusted-local unscoped.
- Production WS: admin with session cookie + same Origin connects and receives
  events; viewer cookie rejected; missing cookie rejected; cross-origin admin
  rejected; handshake failure does not broadcast; logout closes/revokes the
  admin dashboard socket so subsequent broadcasts are not received; login
  rotation closes old admin socket; `manager.close_dashboard_for(username)`/
  `close_dashboard_for_token(token)` unit coverage and lifespan clears maps.
- Login/signup templates: no hardened admin hint; production hides signup link
  & has hidden token; trusted-local shows signup link; visualizer production
  HTML has wrapper before first module tag/autoload script and rejects
  `?repo=</script><script>...` payloads (400, no reflection), wrapper source
  has same-origin check/header merge, trusted-local lacks wrapper; reports/logs
  templates apply production-only viewer scoping (trusted-local keeps forced
  username/live filter); static app.js source contains csrf cookie header
  logic; docs/env assertions in container test.
- Existing acceptance suite including updated tests/test_runtime_profile.py,
  test_dashboard_api/test_server_lifecycle/test_launchers/test_container_config/
  test_verification_runner/test_pg_connections/test_integration_runner.

Commands:

```sh
git add <H2b allowlisted files>
python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider \
  tests/test_access_control.py tests/test_runtime_profile.py \
  tests/test_auth_hardening.py tests/test_dashboard_api.py \
  tests/test_server_lifecycle.py tests/test_launchers.py \
  tests/test_container_config.py tests/test_verification_runner.py \
  tests/test_pg_connections.py tests/test_integration_runner.py
python scripts/verify.py --suite all
python scripts/verify.py --suite healing
python scripts/verify_integration.py all --pg-bin <PG_BIN> \
  --redis-server <REDIS_SERVER> --browser-path <PLAYWRIGHT_BROWSERS_PATH>
```

Fresh independent spec review must return READY before implementation; fresh
independent implementation review READY before local commit. No push.

## Allowed files

New: `docs/development/H2B_ACCESS.md`, `src/access_control.py`,
`tests/test_access_control.py`.

Modified: `.dockerignore`, `.env.example`, `src/main.py`, `src/config.py`,
`src/templates/login.html`, `src/templates/signup.html`,
`src/templates/reports.html`, `src/templates/logs.html`,
`src/static/js/app.js`,
`README.md`, `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`,
`docs/development/PRODUCTION_HARDENING.md`, `tests/conftest.py`,
`tests/test_runtime_profile.py`, `tests/test_verification_runner.py`,
`tests/test_container_config.py`, `tests/test_launchers.py`,
`integration/worker.py`, `scripts/verify.py`.
