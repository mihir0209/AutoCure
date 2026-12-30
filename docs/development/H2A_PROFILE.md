# Phase H2a — Runtime profiles, startup guards and production credential bootstrap

Status: proposed for independent review. Builds on committed H1
(`ec8e1d0847e422587e4d5e157c857b719f89d36d`, tree
`a58fc448ade7b48abd6e41ccb0f39b71cd381da1`). H1 remains the trusted-local
release candidate baseline; H2a is a startup/credential checkpoint, **not** a
production-readiness claim. H2b (HTTP/WebSocket authorization, CSRF/CORS,
ownership), H3 (token encryption), H4 (input limits/webhooks/deployment) and
H5 (distributed operation) remain separately unapproved.

## Root problem and explicit limits

The trusted-local release currently has no runtime profile boundary: direct
startup defaults can bind all interfaces, seed `admin/admin`, create
`uid/uid` viewer accounts and accept ambient configuration. H2a introduces an
explicit trusted-local profile for quickstart/tests and a default production
profile that fails closed before side effects unless a loopback listener (or
explicit non-loopback opt-in) and a strong bootstrap admin credential are
configured, and disables legacy default `password == username` accounts.

H2a does **not** add endpoint authentication/ownership, CSRF/CORS, cookie
`Secure` policy, logout-route changes, webhook verification, input/rate
limits, token encryption, new dependencies or container runtime changes. It
does disable public `/signup` and automatic `uid/uid` viewer creation in
production; production viewer provisioning is deferred to H2b. Do not expose
production profile to untrusted clients until H2b+ complete.

## Alternatives considered

| Alternative | Decision |
| --- | --- |
| Default `trusted-local`, opt-in production | Rejected. Default production fails closed; quickstart explicitly selects trusted-local. |
| Warnings only / implicit mode | Rejected. Warnings cannot prevent default credentials; configuration failure occurs before side effects. |
| Auto-seed `admin/admin` in production | Rejected. Production requires `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD`, rotates the bootstrap admin, and never seeds defaults. |
| Delete legacy viewer rows automatically | Rejected. Additive `disabled` column disables legacy `password == username` rows without deleting reports/registrations. |
| New `src/runtime_profile.py` in container | **Chosen** for pure quickstart-safe helpers; add explicit `.dockerignore` exception and contract test (no new dependencies, no Dockerfile/runtime change). |
| Weak-password list shorter than minimum length | Rejected as dead code; enforce length 12..256 and password != username, with no redundant weak list in H2a. |

## Risks and limits

- H2a leaves API/WebSocket routes unauthenticated and trusted-local `admin/admin`
  usable until H2b; production `/signup` is disabled and no viewer-provisioning
  endpoint exists until H2b.
- Production bootstrap rotates the named admin on each start and clears
  in-memory sessions. If `AUTOCURE_BOOTSTRAP_ADMIN_USERNAME` changes, the old
  username row remains active with its prior password and `role='admin'` unless
  its password equals its username; H2a does not delete/disable a previous
  bootstrap identity. Operators must keep the bootstrap username stable or
  manually remove/disable the old admin row (backup first; no UI until H2b).
- SQLite commits the bootstrap upsert/rotation before scanning/disabling legacy
  rows; PostgreSQL autocommit has the same partial-progress behavior. A late
  failure may leave the bootstrap admin rotated/created while legacy accounts
  remain active (partial credential state, not only partial schema). Startup
  never serves requests after failure; rerun with corrected environment and
  inspect auth rows.
- Configuration failure creates no logs/data/reports/DB files or listener;
  bootstrap failure may leave configured directories/partial schema/partial
  credential state but never a listener/socket.
- H1 rollback constraint remains: pre-H1 code cannot verify formatted hashes;
  back up `auth.db`/`auth_users` and restore backup on downgrade.
- Legacy rows default active after additive migration; only production
  bootstrap disables `password == username` accounts.
- New `src/runtime_profile.py` must be added to `.dockerignore` exact allowlist
  and staged before container/index tests; no runtime container behavior
  changes.
- **H2a→H1 rollback risk:** H1 code ignores the additive `disabled` column, so
  running H1 code against an H2a database after rollback would let disabled
  legacy accounts authenticate again and would remove production bootstrap
  enforcement. Stop writers and restore a pre-H2a `auth.db`/`auth_users` backup
  when rolling back H2a to H1; there is no in-place H2a→H1 downgrade.
- Known deferred posture in H2a: `login.html` still displays the trusted-local
  `admin / admin` hint and signup link (the link returns 404 in production);
  `src/utils/validators.py` still warns rather than fails on default JWT/DB
  encryption secrets, wildcard CORS or missing provider keys; Compose remains
  explicitly trusted-local, not production. These are H2b/H4 scope and must be
  documented without adding template/validator changes to H2a.

# H2a implementation specification

## Exact file ownership allowlist

Create:

- `docs/development/H2A_PROFILE.md`
- `src/runtime_profile.py`
- `tests/test_runtime_profile.py`

Modify:

- `docs/development/PRODUCTION_HARDENING.md`
- `.dockerignore`
- `src/config.py`
- `src/main.py`
- `src/auth.py`
- `src/database/pg_auth.py`
- `src/database/schema.sql`
- `quickstart.py`
- `tests/conftest.py`
- `tests/test_launchers.py`
- `tests/test_container_config.py`
- `tests/test_verification_runner.py`
- `integration/worker.py`
- `integration/serve.py`
- `scripts/verify.py`
- `docker-compose.yml`
- `.env.example`
- `README.md`
- `docs/ARCHITECTURE.md`
- `docs/OPERATIONS.md`

Delete: none. Do not change any other file (including `tests/test_auth_hardening.py`).

## 1. Pure profile helpers (`src/runtime_profile.py`) and config (`src/config.py`)

`src/runtime_profile.py` imports only stdlib `re`, `dataclasses`, `types`
(`SimpleNamespace`) and `typing`; no filesystem/DB/network/logger/config imports:

- `PROFILES = ("production", "trusted-local")`, `LOOPBACK_HOSTS = ("127.0.0.1",
  "::1", "localhost")`, `USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")`.
- `class StartupConfigurationError(ValueError)`.
- `@dataclass(frozen=True) class RuntimeSettings: profile: str; host: str;
  bind_non_loopback: bool; trusted_local_container: bool;
  bootstrap_admin_username: str; bootstrap_admin_password: str`.
- `parse_truth(value, name)`: trim whitespace; `""`, `"0"` -> False; `"1"` ->
  True; else raise `StartupConfigurationError(f"{name} must be 0 or 1")`.
- `validate_profile_settings(config) -> RuntimeSettings`: exact steps:
  1. `profile = str(config.profile).strip()`; require in `PROFILES`, else
     `StartupConfigurationError("AUTOCURE_PROFILE must be production or
     trusted-local")`.
  2. `host = str(config.server.host).strip().lower()`; empty -> raise
     `StartupConfigurationError("SERVER_HOST must not be empty")`;
     `bind_non_loopback = parse_truth(config.bind_non_loopback,
     "AUTOCURE_BIND_NON_LOOPBACK")`; `trusted_local_container =
     parse_truth(config.trusted_local_container,
     "AUTOCURE_TRUSTED_LOCAL_CONTAINER")`.
  3. `trusted-local`: reject `bind_non_loopback=True` (`AUTOCURE_BIND_NON_LOOPBACK=1
     is not allowed in trusted-local`); allow host in `LOOPBACK_HOSTS`, plus
     exact `0.0.0.0` only when `trusted_local_container=True`; else raise
     `trusted-local requires a loopback listener`; return raw stripped
     bootstrap username/unchanged password (unused).
  4. `production`: if host not in `LOOPBACK_HOSTS` and not `bind_non_loopback`
     raise `StartupConfigurationError("production non-loopback listener
     requires AUTOCURE_BIND_NON_LOOPBACK=1")`.
  5. Production bootstrap: call `validate_bootstrap_credentials(config.bootstrap_admin_username,
     config.bootstrap_admin_password)` (below); return fields.
- `validate_bootstrap_credentials(username, password) -> tuple[str, str]`:
  `username = str(username).strip()` (strip only username; password unchanged);
  require `USERNAME_RE.fullmatch(username)`; require `isinstance(password,str)`
  and `12 <= len(password) <= 256` and `password.casefold() !=
  username.casefold()`; on failure raise `StartupConfigurationError("Invalid
  bootstrap credentials")` (never include values); return `(username,password)`.
- `validate_profile_env(env) -> tuple[Optional[RuntimeSettings], list[str]]`:
  read defaults from env with `get` (profile default production, host
  127.0.0.1, bind/container `""`, bootstrap username admin, password `""`);
  build a minimal namespace (`server=SimpleNamespace(host=...)`) and call
  `validate_profile_settings`; catch `StartupConfigurationError` and return
  `(None, [str(exc)])`; success `(settings, [])`. Never raises for validation
  errors and has no side effects.
- `src/config.py` imports these helpers (re-export names for callers);
  `SystemConfig` adds `profile: str = "production"`, `bind_non_loopback: str =
  ""`, `trusted_local_container: str = ""`, `bootstrap_admin_username: str =
  "admin"`, `bootstrap_admin_password: str = ""`; `ServerConfig.host` default
  changes to `"127.0.0.1"`. `load_config()` reads raw env values
  (`os.getenv("AUTOCURE_PROFILE","production")`, `AUTOCURE_BIND_NON_LOOPBACK`,
  `AUTOCURE_TRUSTED_LOCAL_CONTAINER`, `AUTOCURE_BOOTSTRAP_ADMIN_USERNAME`
  default `admin`, `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD` default `""`,
  `SERVER_HOST` default `127.0.0.1`) without trimming/validation/secret logs;
  existing port/config parsing remains. Module-level `config = get_config()`
  unchanged (dotenv load only on config import).

## 2. Quickstart and main call order/error handling

- `quickstart.py`: add `sys.path.insert(0, str(ROOT / "src"))` before importing
  `runtime_profile` (this makes pure helpers importable before prerequisites;
  no config/logger/database import). `check_prerequisites()` after loading
  `.env` and applying existing defaults (`DB_TYPE=sqlite`, `AI_PROVIDER=mock`,
  `SERVER_HOST=127.0.0.1`, email off, pull 0) does
  `os.environ.setdefault("AUTOCURE_PROFILE", "trusted-local")` (explicit
  production preserved), runs existing prerequisite checks in current order
  with safe raw `SERVER_PORT` int parsing (existing message; no new `DB_PORT`
  validation—config load failures are caught below), then calls
  `validate_profile_env(os.environ)` and appends any returned issue(s) after
  existing issues; prints all issues to stderr in list order and returns False
  without files/directories. `check_prerequisites()` imports no config/app/DB;
  a failed prerequisite check returns before any config import.
- `quickstart.py main()` after checks pass imports `from config import
  get_config, validate_profile_settings` and `from runtime_profile import
  StartupConfigurationError` inside `try/except (ValueError, ImportError,
  StartupConfigurationError)`; on failure prints `Cannot load configuration:
  <exc>` to stderr and returns 1 with no files; on success validates
  `runtime = validate_profile_settings(config)` (same catch), assigns
  `config.profile = runtime.profile`, `config.server.host = runtime.host`, and
  prints existing `AutoCure on http://... (...)` line. Then **for `--check`,
  return 0 here before importing `main`**; normal startup continues via
  `from main import main as serve; serve()`. Thus successful `--check` imports
  config to validate and print (preserving existing output) but never imports
  `main`/app, opens no DB, creates no files or listener; only
  `check_prerequisites()` is config-free.
- `src/main.py` exact order:
  1. standard/typing imports and `sys.path.insert` stay first.
  2. `try:` import `get_config, validate_profile_settings` from `config`,
     `from runtime_profile import StartupConfigurationError`; `config =
     get_config()`; `runtime = validate_profile_settings(config)` `except
     Exception as exc: raise SystemExit(f"AutoCure configuration error:
     {exc}") from None`. No logger/services/database/auth/template import or
     file creation occurs before this succeeds.
  3. After validation, import existing logger/models/services/database modules
     and `from auth import SESSION_TTL_SECONDS, get_auth_manager` (remove the
     old top-level line 52 import); create `logger = setup_colored_logger(
     "server")`.
  4. Assign `config.profile = runtime.profile`, `config.server.host =
     runtime.host`, `PROFILE = runtime.profile`.
  5. One bootstrap block: `try: _auth = get_auth_manager(profile=runtime.profile);
     if runtime.profile == "production": _auth.ensure_production_bootstrap(
     runtime.bootstrap_admin_username, runtime.bootstrap_admin_password) except
     Exception as exc: raise SystemExit(f"AutoCure bootstrap error:
     {type(exc).__name__}") from None`. Remove old `_auth = get_auth_manager()`
     at the later app setup line; no exception text/password in stderr.
  6. Build FastAPI app/middleware/routes as before; existing later
     `config = get_config()` (same cached object) may remain idempotently.
- Configuration failure guarantees no log/data/reports/auth/DB files or
  listener; bootstrap failure may leave dirs/schema/partial credential state
  but no listener/socket and never serves.
- In `register_user` wrap automatic viewer creation
  `_auth.create_user(user_id, user_id, role="viewer")` in `if PROFILE ==
  "trusted-local":`; production skips it. `page_signup` and
  `page_signup_submit` when `PROFILE == "production"` raise
  `HTTPException(status_code=404, detail="Not Found")` before any template/
  account work; trusted-local preserves existing signup behavior.

## 3. Auth schema, disabled flag, constructors and bootstrap

Both `auth.py::AuthManager` and `database/pg_auth.py::PgAuthManager`:

- `User` dataclass adds `disabled: bool = False` after `created_at`.
- Define helper `row_disabled(row) -> bool`: try `return bool(row["disabled"])`
  catching `(KeyError, IndexError, TypeError)` and returning False. This
  supports mapping-like/`sqlite3.Row` rows and existing H1 fake dict rows
  lacking `disabled`; tuple rows are not passed to `row_disabled`. Use it in
  `verify_user`, `list_users`, `get_user_by_username`; these three methods
  retain `psycopg2.extras.RealDictCursor` on PostgreSQL. Tuple/default cursors
  are used only by `ensure_production_bootstrap`. Output
  `User(..., disabled=row_disabled(row))`; `verify_user` returns `None`
  immediately for disabled rows before hash check; otherwise H1 hash
  verification/rehash unchanged (updates only hash/salt). `create_user` inserts
  active default (disabled 0/false).
- Schema migration:
  - SQLite `_init_db` after CREATE TABLE checks
    `PRAGMA table_info(users)` columns; if `disabled` absent executes
    `ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0`; commit.
  - PostgreSQL `_ensure_schema` after CREATE TABLE executes `ALTER TABLE
    auth_users ADD COLUMN IF NOT EXISTS disabled BOOLEAN NOT NULL DEFAULT FALSE`;
    update `src/database/schema.sql` `auth_users` CREATE with
    `disabled BOOLEAN NOT NULL DEFAULT FALSE`.
- Constructors: `AuthManager(db_path=_AUTH_DB, *, now=time.time, profile=None)`,
  `PgAuthManager(*, now=time.time, profile=None)`. **Before** any directory
  creation, file/DB open or `_ensure_schema`/`_seed_admin`, resolve
  `profile = profile if profile is not None else getattr(get_config(),
  "profile", "trusted-local")`; require `isinstance(profile,str)` and
  `profile.strip() in PROFILES` else raise `ValueError("Invalid auth
  profile")`; set `self.profile = profile.strip()`, `self._now = now`,
  `self._sessions = {}`. Then existing init; seed admin/admin only when
  `self.profile == "trusted-local"` and user table empty (production
  constructor never seeds).
- `get_auth_manager(profile=None)` resolves requested profile: if `profile` is
  None use `getattr(get_config(),"profile","trusted-local")`; require
  `isinstance(requested,str)` and strip it, requiring stripped value in
  `PROFILES` else raise `ValueError("Invalid auth profile")`. Use the stripped
  value for both manager construction and cache comparison. If cached `_mgr`
  exists and `getattr(_mgr,"profile",None) != profile` raise
  `ValueError("Auth manager profile mismatch")`; else create with
  `profile=profile` and cache/return.
- `ensure_production_bootstrap(username, password) -> None` in both managers:
  call `username, password = runtime_profile.validate_bootstrap_credentials(
  username, password)` first (invalid -> ValueError "Invalid bootstrap
  credentials", no echo, no DB/session change); compute H1 hash and execute SQL
  using the returned stripped username/password. SQLite connection transaction:
  `SELECT id FROM users WHERE username=?`; if exists `UPDATE users SET
  password_hash=?, salt=?, role='admin', disabled=0 WHERE username=?`, else
  `INSERT INTO users (username, password_hash, salt, role, disabled,
  created_at) VALUES (?, ?, ?, 'admin', 0, ?)`; `commit()`. Then
  `SELECT id, username, password_hash, salt FROM users WHERE username != ?`
  (bootstrap username) `fetchall()`; for each row if
  `verify_password(row[1], row[2], row[3])[0]` true execute
  `UPDATE users SET disabled=1 WHERE id=?`; `commit()`; close connection; call
  `close_all_sessions()`. PostgreSQL uses `%s` placeholders and default tuple
  cursor (`fetchone`/`fetchall` tuples), `closing(c)`, `autocommit=True` (no
  explicit `commit()` calls), with exact statements:
  `SELECT id FROM auth_users WHERE username = %s`; if exists
  `UPDATE auth_users SET password_hash=%s, salt=%s, role='admin',
  disabled=FALSE WHERE username=%s`, else `INSERT INTO auth_users (username,
  password_hash, salt, role, disabled, created_at) VALUES (%s, %s, %s,
  'admin', FALSE, %s)`; `SELECT id, username, password_hash, salt FROM
  auth_users WHERE username != %s` `fetchall()`; for each row where
  `verify_password(row[1], row[2], row[3])[0]` true
  `UPDATE auth_users SET disabled=TRUE WHERE id=%s`; close sessions after DB
  work. Logs only sanitized error class via caller; no credential/hash logging.

## 4. Environment compatibility and Compose

Scrub list (case-insensitive env key matching): remove keys whose `.upper()`
is in `{"AUTOCURE_PROFILE", "AUTOCURE_BIND_NON_LOOPBACK",
"AUTOCURE_TRUSTED_LOCAL_CONTAINER", "AUTOCURE_BOOTSTRAP_ADMIN_USERNAME",
"AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD"}`; preserve `AUTOCURE_WS*`, data roots and
other test env.

- `tests/conftest.py`: scrub those five before app imports; set
  `AUTOCURE_PROFILE=trusted-local`; keep existing data root and defaults.
- `integration/worker.py`: in existing scrub section include those five keys
  case-insensitively before setting worker env; set
  `AUTOCURE_PROFILE=trusted-local` with existing per-lane env values.
- `integration/serve.py`: after existing env checks, using only `os.environ`
  call `os.environ.setdefault("AUTOCURE_PROFILE", "trusted-local")` before
  setting `SERVER_HOST`/`SERVER_PORT` and importing `main`; if resulting
  profile != `trusted-local` raise `RuntimeError`. Other bootstrap/bind keys
  are removed by worker scrub; if present in mocked env, preserve existing
  mocked test behavior (only profile checked here).
- `scripts/verify.py _child_environment`: scrub those five keys then set
  `AUTOCURE_PROFILE=trusted-local` alongside existing child defaults.
  `tests/test_verification_runner.py` contamination test adds conflicting H2a
  keys (mixed-case variants) and asserts they are absent and profile is
  trusted-local.
- `tests/test_launchers.py`: in
  `test_quickstart_defaults_overrides_and_bad_configuration` only, scrub the
  five H2a env keys (case-insensitive) from the constructed `env` dict before
  launching subprocess checks; keep existing assertions unchanged; all new
  profile/bootstrap assertions live in `tests/test_runtime_profile.py`.
- `docker-compose.yml` app environment adds `AUTOCURE_PROFILE: trusted-local`,
  `AUTOCURE_TRUSTED_LOCAL_CONTAINER: "1"`, `AUTOCURE_BIND_NON_LOOPBACK: "0"`
  (explicit environment overrides env_file); `tests/test_container_config.py`
  asserts all three plus existing keys. `.dockerignore` adds
  `!src/runtime_profile.py` next to other explicit `src` entries and
  `tests/test_container_config.py` requires it. Container/index tests require
  staging all H2a files before running `tests/test_container_config.py` /
  `scripts/verify_containers.py` so `src/runtime_profile.py` is in
  `git ls-files`/index; no Dockerfile or image runtime change.
- `tests/test_pg_connections.py` and `tests/test_integration_runner.py` remain
  unchanged; constructor/serve fallback tests cover them.

## 5. Tests and acceptance

Create `tests/test_runtime_profile.py` with pure/subprocess/temp fixtures (no
listeners/network):

- pure config: profile default/production/trusted-local/invalid/whitespace;
  host trim/lower/empty/loopback/wildcard; bind/container truth parsing;
  trusted-local loopback/container/non-loopback matrix; production loopback vs
  non-loopback bind matrix; `validate_bootstrap_credentials` username regex/strip,
  password 12/256/no-strip/username equality/casefold and no value echoed;
  `validate_profile_env` return shape/issue text; config raw fields/default host
  `127.0.0.1`; `runtime_profile` imports no config/logger/DB side-effect modules.
- quickstart subprocess `--check`: default output `127.0.0.1:9292 (sqlite,
  mock)`, explicit production preserved/validated, invalid profile appended
  after existing `SERVER_PORT`/`DB_TYPE`/`AI_PROVIDER` errors, non-integer
  `SERVER_PORT` behavior (no traceback/files; DB_PORT config-load error caught
  if reached), no files/dirs; dependency-failure `--check` returns before
  config import; successful `--check` validates/prints through config then
  returns before importing `main`.
- startup guard subprocess: tests scrub the five H2a env keys so absent
  profile/bootstrap uses the real default `production`; invalid profile/host/
  bootstrap/truth values fail `AutoCure configuration error:` exit 1 before
  creating logs/data/reports/DB files; absent-profile default production
  without bootstrap fails closed before files/listener; missing/invalid
  bootstrap fails before listener; SQLite/PG bootstrap exceptions convert
  `AutoCure bootstrap error: <ClassName>` exit 1 without password/values;
  partial bootstrap failure (fake error during legacy scan) leaves bootstrap
  rotated/legacy active but no listener; trusted-local container host rules;
  production bootstrap creates admin, rotates legacy admin/admin (old
  fails/new works), disables legacy `uid/uid` viewer rows, preserves/does not
  disable unrelated active users, clears sessions; changing bootstrap username
  leaves old admin active with old password/role and docs note manual cleanup;
  production `/signup` GET/POST returns 404 and registration does not
  auto-create viewer; trusted-local signup/viewer behavior kept.
- SQLite/PG migrations/constructors/managers: SQLite legacy DB without
  `disabled` migrates rows active; fake PG schema records `ALTER TABLE`;
  schema.sql mirror contains disabled; **production constructor on an empty
  SQLite and PostgreSQL DB inserts no default admin** while trusted-local
  constructor still seeds `admin/admin`; bootstrap creates/rotates only the
  configured admin; invalid constructor profile raises `ValueError("Invalid
  auth profile")` before directory/file/connection side effects;
  `verify_user`/list/get handle missing `disabled` rows via `row_disabled`
  (H1 fake rows compatible; RealDictCursor retained), disabled active rows
  return None; `get_auth_manager` profile forwarding/strip/mismatch error;
  `ensure_production_bootstrap` invalid credentials reject no echo/no DB change
  and use stripped validated username/password; fake PG cursor tuples/`%s`,
  autocommit/no commit, bootstrap upsert/scan/disable and session clearing;
  create_user active default.
- compatibility: `tests/test_auth_hardening.py` remains unmodified/passing;
  container env keys + `.dockerignore` exception + `.env.example` commented
  H2a keys assertion; verify env scrub; conftest scrub preserving AUTOCURE_WS;
  `serve()` absent-profile default injection and explicit production rejection;
  existing `test_pg_connections.py`, `test_integration_runner.py` pass unchanged.

Acceptance commands (repo root, full 3.12 unless noted):

```sh
git add <H2a allowlisted files>  # required before container/index tests; no commit yet
python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider \
  tests/test_runtime_profile.py tests/test_auth_hardening.py \
  tests/test_dashboard_api.py tests/test_server_lifecycle.py \
  tests/test_launchers.py tests/test_container_config.py \
  tests/test_verification_runner.py tests/test_pg_connections.py \
  tests/test_integration_runner.py
python scripts/verify.py --suite all
python scripts/verify.py --suite healing   # Python 3.14 environment
python scripts/verify_integration.py all --pg-bin <PG_BIN> \
  --redis-server <REDIS_SERVER> --browser-path <PLAYWRIGHT_BROWSERS_PATH>
```

Documentation required content: `README.md` root problem/profile distinction
(production default vs quickstart trusted-local), direct-server default
`SERVER_HOST` table change `0.0.0.0` → `127.0.0.1`, production bootstrap env,
production `/signup` disabled/no provisioned viewers until H2b, no production
access-control claim yet, and deferred stale login-template/validator warnings
limitations. `.env.example` appends exactly these commented lines so copying it
never overrides quickstart's trusted-local default or supplies bootstrap
secrets:

```sh
# H2a runtime profile (commented: quickstart keeps trusted-local)
# AUTOCURE_PROFILE=production
# AUTOCURE_BIND_NON_LOOPBACK=0
# AUTOCURE_TRUSTED_LOCAL_CONTAINER=0
# AUTOCURE_BOOTSTRAP_ADMIN_USERNAME=admin
# AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD=
```

`tests/test_container_config.py` asserts those exact commented lines exist and
no uncommented H2a profile/bootstrap assignment is present. `docs/ARCHITECTURE.md`
covers profiles/guard order/bootstrap/disabled column/H2b deferral.
`docs/OPERATIONS.md` covers bootstrap rotation/old-admin manual cleanup/
partial-state recovery/backup/rollback/H2a→H1 restore-pre-H2a-backup warning/
H1 note and deferred limitations (login hint/signup link, validator warnings,
trusted-local Compose). `PRODUCTION_HARDENING.md` status links H1 committed and
H2a proposed. Fresh independent spec review required before implementation and
fresh implementation review before commit/push; do not combine H2a with H2b+.
