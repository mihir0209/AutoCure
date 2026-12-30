# H4 request bounds, fail-closed rate limits, webhook policy and deployment hardening

Status: revised for independent spec review. Baseline: H3 commit
`64ae9b9220d64a2dfc8b7222f83732a6abb290dd` (tree
`80375cfc422b4118b825e01d0af0ddde364447d9`) on `hardening/phase-1-auth`.
Trusted-local quickstart/integration behavior must remain compatible.

## Scope and non-goals

H4 adds bounded request bodies/uploads/ZIP archives/log messages/WebSockets,
fail-closed rate limiting, production GitHub webhook verification policy, and
single-container deployment hardening. It does not add distributed
sessions/jobs/sockets or multi-worker operations (H5). H4 adds single-container
Redis password plumbing/hardened Compose (`--requirepass`, required
`REDIS_PASSWORD`) using existing RedisService support; H5 owns distributed
authenticated Redis pub/sub/session/job/multi-worker operation. H4 does not
change H2b authorization or H3 token encryption semantics.

## 1. Pure limits helpers

Create `src/request_limits.py` using only stdlib (no config/logger/DB/app
imports):

- `class RequestLimitError(ValueError)` generic messages, no payloads/paths.
- `parse_limit(raw, name, default, *, minimum=1, maximum) -> int`: None or
  exact `""` returns default; otherwise `str(raw).strip()` must match
  `^[0-9]+$` (digits only; plus signs, signs, floats, internal whitespace
  rejected) and integer in inclusive bounds; invalid raises
  `ValueError(f"{name} must be between {minimum} and {maximum}")`.
- `ZipLimits` dataclass `(max_entries=1000, max_uncompressed_bytes=50*1024*1024,
  max_file_bytes=5*1024*1024, max_ratio=100)`; pure default limits helper.
- `BodyLimitMiddleware` pure ASGI `(app, *, max_request_bytes,
  max_upload_bytes, upload_paths)`: non-HTTP pass-through; upload paths
  `/upload/zip`,`/upload/file` use upload limit, others request limit; parse
  Content-Length and immediately sent ASGI 413 JSON `{"detail":"Request body
  too large"}` when integer > limit (invalid/negative ignored for fast reject,
  still counted streaming); wrap receive counting `http.request` body bytes
  (byte count includes raw UTF-8 JSON/multipart bytes); exceeding stops
  forwarding and marks `exceeded=True`; wrap send so if `exceeded`, any
  downstream `http.response.start`/body (even a 400/422 produced by route
  `except Exception` or FastAPI parser catching the read failure) is suppressed
  and replaced exactly once with the precomputed 413 JSON response; if
  exception escapes app before response, catch and send 413; ensure no double
  response; preserve within-limit messages including `more_body`. Tests include
  chunked/no-length FastAPI JSON route catching Exception and multipart upload
  returning 413.
- `validate_zip_entries(zf, limits: ZipLimits) -> list[ZipInfo]`: validate
  every entry's **both** raw `info.orig_filename` and effective
  `info.filename` (zipfile truncates NUL/replaces backslashes/unicode extra
  names can override filename): replace `\` with `/` for analysis, reject NUL,
  leading `/`, Windows drive (`^[A-Za-z]:`), UNC/empty segments (`//`), any
  `.` or `..` segment after replacement with `/`, and allow a single trailing
  `/` only for directory entries (`is_dir()` or name ending `/`; reject
  other trailing slash/malformed normalization); directory entries skip after
  validation, non-directory names must equal their normalized path. Normalize
  both raw/effective names for validation; duplicate detection uses
  `posixpath.normpath(name.rstrip("/")).casefold()` (reject duplicates).
  Reject total infolist count > `max_entries` (including directories);
  reject encrypted `flag_bits & 0x1`; reject symlink Unix mode
  `(external_attr >> 16) & 0o170000 == 0o120000`; reject
  `file_size > max_file_bytes` or `compress_size < 0`; total file_size >
  `max_uncompressed_bytes`; ratio guard non-empty file requires
  `file_size <= max(1024, compress_size * max_ratio)`; require at least one
  file; any violation raises generic `RequestLimitError("Archive exceeds
  configured limits")` or `"Invalid archive entry"`. Return validated
  ZipInfo list; caller reads only those validated names/infos. Note
  `zipfile.ZipFile` parses central directory after bounded `max_upload_bytes`
  in-memory buffer; this upload bound is the documented residual memory/CPU
  cap, followed immediately by entry validation before any member read.
- `validate_webhook_signature(secret, payload: bytes, signature) -> bool`:
  non-empty str secret, bytes payload, signature str matching
  `^sha256=[0-9a-fA-F]{64}$`; compare lowercased signature with constant-time
  `hmac.compare_digest` over `sha256=`+HMAC-SHA256 hex; False for missing/
  malformed/non-str/wrong; never raises/echoes.
- `LocalRateLimiter(max_keys=10000)`: lock-protected monotonic sliding window
  `check(key, limit_type, max_requests, window_seconds) -> (allowed, count)`;
  non-positive max_requests/window returns `(False, 0)`; prune expired; allow
  if count < max_requests, append and return count after append; else `(False,
  count)`; bounded keys evict expired then oldest when full; `reset()` clears;
  module `local_rate_limiter()` singleton and `reset_local_rate_limiter()`.
- `truncate_text(value, max_bytes) -> str`: require int max_bytes >= 0 else
  `ValueError`; None -> ""; non-str -> `str(value)` safely; truncate to a UTF-8
  encoded prefix no longer than max_bytes then decode with `errors="ignore"`
  (never splits bytes; handles lone surrogates with errors="replace" before
  truncation); result always UTF-8 encodes to <= max_bytes.

## 2. Configuration and scrubbing

`src/config.py`: SystemConfig fields with defaults `max_request_bytes=2*1024*1024`,
`max_upload_bytes=20*1024*1024`, `max_zip_entries=1000`,
`max_zip_uncompressed_bytes=50*1024*1024`, `max_zip_file_bytes=5*1024*1024`,
`max_ws_message_bytes=262144`, `max_log_message_bytes=8192`,
`max_code_bytes=512*1024` (max_code_bytes no env). `load_config` parses seven
env configs (`AUTOCURE_MAX_REQUEST_BYTES`, `AUTOCURE_MAX_UPLOAD_BYTES`,
`AUTOCURE_MAX_ZIP_ENTRIES`, `AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES`,
`AUTOCURE_MAX_ZIP_FILE_BYTES`, `AUTOCURE_MAX_WS_MESSAGE_BYTES`,
`AUTOCURE_MAX_LOG_MESSAGE_BYTES`) via `parse_limit`: request 1024..50MiB,
upload 1024..100MiB, zip entries 1..10000, zip uncompressed 1024..500MiB, zip
file 1024..50MiB, ws message 1024..10MiB, log message 128..1MiB; invalid raises
ValueError during load_config (startup config error before files/imports).
RateLimitConfig adds `login_attempts_per_minute=20`, `uploads_per_minute=20`,
`webhook_requests_per_minute=120`, `analysis_requests_per_minute=10`,
`api_mutations_per_minute=60` (positive defaults, no new env parsing).

`.env.example`: update existing Redis comments to say Compose requires
`REDIS_PASSWORD`; append exactly:

```sh
# H4 request limits (commented defaults)
# AUTOCURE_MAX_REQUEST_BYTES=2097152
# AUTOCURE_MAX_UPLOAD_BYTES=20971520
# AUTOCURE_MAX_ZIP_ENTRIES=1000
# AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES=52428800
# AUTOCURE_MAX_ZIP_FILE_BYTES=5242880
# AUTOCURE_MAX_WS_MESSAGE_BYTES=262144
# AUTOCURE_MAX_LOG_MESSAGE_BYTES=8192
```

`tests/test_container_config.py` asserts these commented lines/uncommented
absence. Extend case-insensitive env scrub for seven H4 limits in
`tests/conftest.py`, `tests/test_runtime_profile.py`,
`tests/test_access_control.py`, `tests/test_launchers.py`,
`integration/worker.py`, `scripts/verify.py`; add mixed-case assertions to
`tests/test_verification_runner.py` and `tests/test_integration_runner.py`.
Add `.dockerignore` entry `!src/request_limits.py` (exact runtime allowlist).

## 3. Middleware, endpoints and bounds

`src/main.py`: install BodyLimitMiddleware with order CORS outermost ->
SecurityMiddleware -> BodyLimitMiddleware -> app (add BodyLimit first, Security
second, CORS third). Limits from config; both profiles bounded; 413 JSON
detail. All production policy checks use module global `PROFILE` (tests
monkeypatch `main.PROFILE`), client IP helper uses `getattr(request, "client",
None)` host fallback `"unknown"` so trusted-local direct calls with
SimpleNamespace request (test_delivery_logging) stay safe.

Uploads: `/upload/zip` reads at most `max_upload_bytes + 1` (reject > 413),
calls `parse_zip_project(buffer, project_name, limits=ZipLimits(...))` (exact
keyword `limits: Optional[ZipLimits]=None`; default `ZipLimits()`); ast_visualizer
calls `validate_zip_entries` immediately after opening ZipFile before any
member read and returns `{"error": generic limit message}` for limit errors;
main upload catches `RequestLimitError`/error and returns HTTP 400 generic
detail (400 archive policy rejection, 413 only body/upload size). `/upload/file`
reads limit+1 reject >413; decode unchanged. `/parse/code` and
`/api/v1/parse/code`: body dict; preserve existing code aliases
`code/content/source/snippet/text` and non-empty string validation (missing/
empty -> existing 400 No code provided); if chosen code value is non-str or
UTF-8 encoding fails (lone surrogates caught) -> 400 `Invalid code`; UTF-8 code
length > `min(max_code_bytes, max_request_bytes)` -> 400 `Code snippet too
large`; `filename`/`file_name` if present must str len<=255 else 400; absent/
empty filename keeps existing language-based default (`code.<ext>` via existing
language logic), not literal "snippet"; over-body payloads are 413 middleware;
route-level tests send code 512KiB+1 with body <2MiB ->400 and >2MiB ->413.
`/api/v1/parse/file`: user_id/file_path must str, file_path <=1024 else 400
before repo lookup; keep traversal protections. Registration
`POST /api/v1/register`: reject repo_url >2048, base_branch >255,
email/notification_email >254, repo_token/access_token >4096, user_id len >128
or regex invalid with 400 before persistence.

Logs/WebSockets (all bounds are UTF-8 byte lengths): `ConnectionManager.add_log`
sanitizes actual LogEntry fields: free-text `message, source, source_file,
stack_trace, raw_line, api_endpoint, http_method` via
`truncate_text(..., max_log_message_bytes)`; `user_id` truncated to <=128 bytes;
`payload` and `metadata` serialized compact JSON UTF-8 and if length >
max_log_message_bytes replaced with `{"truncated": true}`; numeric
`line_number`/`response_status` coerced to bounded ints (invalid/absent -> 0;
line_number 0..1_000_000_000; response_status 0..999); serialize bounded entry
`json.dumps(entry.model_dump(mode='json'), ensure_ascii=False).encode('utf-8')`;
if length > max_ws_message_bytes, build a minimal safe entry preserving
`level` (<=32 bytes), timestamp (valid), `user_id` (<=128 bytes), and `message`
truncated so total encoded JSON <= max_ws_message_bytes (minimum 1024 config
guarantees room) with all other optional fields None/empty/0, guaranteeing
every buffered entry and outgoing dashboard log event stays bounded. Redis copy
keeps message[:500]. `/ws/logs/{user_id}` and `/ws/dashboard` inspect received
text/bytes UTF-8 byte length before JSON parse/loop; frames >
max_ws_message_bytes close code 1009, log bounded warning without payload, and
stop processing. All outgoing `broadcast_dashboard`/`send_json` frames are
serialized/bounded to <= max_ws_message_bytes UTF-8 (oversized events replaced
with small `{"type":"event_truncated","timestamp":...}`; log dashboard
user_id/source_file/message truncated; server-log broadcast loop truncates
messages with `truncate_text` before broadcast). `main()` passes
`ws_max_size=config.max_ws_message_bytes` to `uvicorn.run` (add kwarg all
calls). `/api/v1/logs/server` uses `limit: int = Query(200, ge=1, le=1000)`
(FastAPI 422 for out-of-range); small files unchanged; large files read only
tail `max_request_bytes` bytes by seeking `max(0, size - max_request_bytes)` and
decode replace (partial first line ignored by parser; test bounded tail).

Rate limiting: `utils/cache.check_rate` uses Redis if available and succeeds;
if Redis unavailable or raises, falls back to `local_rate_limiter` (enforces
counts locally; fail-closed, never open); any local/internal exception returns
`(False, 0)` and logs bounded warning. Shared helper in main `_rate_limited()`
returns JSONResponse 429 `{"detail":"Rate limit exceeded"}` with
`Retry-After: 60`; apply all endpoints:
- `POST /login` all profiles before verify; key client IP, login limit.
- `/upload/zip` & `/upload/file` all profiles; key client IP, upload limit;
  replace existing hardcoded upload check and add file check.
- `/api/v1/analyze/{user_id}` use `analysis_requests_per_minute`, normalized
  429 helper (replaces old detail).
- Production SecurityMiddleware before auth/route for unsafe methods where
  `access_control.is_api_path(path)` is true (covers `/api/*`, `/upload/*`,
  `/parse/*`, including legacy `/parse/code`) except webhook path; key session
  username when available else client IP, api mutations limit; 429 helper.
  Upload endpoints therefore consume both the global mutation bucket and their
  upload bucket; `/login` is not an API path and uses only login bucket;
  trusted-local has no extra API mutation limit. All route rate checks call
  `from utils import cache; await cache.check_rate(...)` dynamically (do not
  import `check_rate` by value) so existing monkeypatch tests keep working.
- Production webhook client IP webhook limit before processing; 429 helper.
- Existing Redis/rate tests and integration updated: `integration/redis_checks.py`
  asserts Redis-success path unchanged and after stopping Redis direct
  `cache.check_rate` returns local fallback `(True, 1)` then enforces limit
  (repeated calls denied) and `/api/v1/analyze` still 429 when Redis down;
  note updated from fail-open to local fail-closed; docs OPERATIONS line about
  fail-open updated. Add autouse fixture in `tests/conftest.py` resetting
  local limiter before/after each test (isolates login tests); test-specific
  resets too.

Webhook `github_webhook`: trusted-local preserves existing behavior (optional
secret verify when configured; unsigned empty secret accepted; unsupported
events existing). Production (`PROFILE == "production"`): if secret empty/
whitespace return 503 `{"detail":"Webhook verification is not configured"}`
before parsing; validate `X-Hub-Signature-256` via helper; missing/invalid ->
401 `{"detail":"Invalid signature"}` no payload/secret logs; require
X-GitHub-Event in `{"push","pull_request","ping"}` else 400
`{"detail":"Unsupported webhook event"}`; body/rate limits above; valid signed
push/pull_request existing processing; ping returns received no side effects.
`test_access_control.py` production webhook assertion updated to 503 with
missing secret.

## 4. Deployment/container hardening (bind mounts retained)

- `Dockerfile`: create `autocure` user/group UID/GID 10001 (`groupadd
  --gid 10001 autocure && useradd --uid 10001 --gid 10001 --no-create-home
  --shell /usr/sbin/nologin autocure`), create runtime dirs, `chown -R
  autocure:autocure /app`, `USER 10001:10001` before ENTRYPOINT; keep existing
  COPY allowlist/pip-check/ENTRYPOINT lines.
- `docker-compose.yml`: keep bind mounts `./{data,logs,temp,repos,reports}`/
  `/app/...` and existing app healthcheck entrypoint --check/ports/network
  isolation. Redis service gets environment `REDIS_PASSWORD: ${REDIS_PASSWORD:?
  Set REDIS_PASSWORD in .env}`, command `["redis-server","--appendonly","yes",
  "--requirepass","${REDIS_PASSWORD:?Set REDIS_PASSWORD in .env}"]`, healthcheck
  `CMD-SHELL` `test "$$(redis-cli --raw ping)" = PONG` with Redis service
  `environment: REDIS_PASSWORD: ${REDIS_PASSWORD:?Set REDIS_PASSWORD in .env}`
  and `REDISCLI_AUTH: ${REDIS_PASSWORD:?Set REDIS_PASSWORD in .env}` (so the
  healthcheck's redis-cli authenticates inside the container; no prefix-assignment
  shell bug); app REDIS_PASSWORD required same expression (no empty default).
  Postgres/redis add `security_opt: ["no-new-privileges:true"]`. App adds
  `read_only: true`, `security_opt: ["no-new-privileges:true"]`,
  `cap_drop: ["ALL"]`, `tmpfs: ["/tmp:size=64m,noexec,nosuid"]`,
  `pids_limit: 256`, `mem_limit: 1g`, `cpus: 2.0`; writable bind mounts allow
  non-root writes. `.env.example` comments updated for REDIS_PASSWORD.
- Container verifier/probe compatibility: `scripts/verify_containers.py`
  creates bind directories with mode 0777 and `.ac-verifier` marker mode 0644
  (best effort) so UID 10001 can read/write, includes non-empty
  `REDIS_PASSWORD` in its generated `.env`, and runs its `_OWN` chown helper
  container with `--user 0:0` (root) so cleanup can reclaim files; its
  `snapshot()` mount requirement explicitly expects/ignores the `/tmp` tmpfs
  mount alongside the exact five bind mounts, and its mount fixture in
  `tests/test_container_runner.py` is updated. `integration/container_probe.py`
  preflight asserts `REDIS_PASSWORD` non-empty and constructs
  `Redis(... password=os.environ["REDIS_PASSWORD"])` (never logs the value),
  keeping bind-based `/app` layout assumptions. Docs for upgrading existing
  bind data require recursive `chown -R 10001:10001` (not only directory
  ownership). Verifier remains opt-in Docker/Linux (may report Blocked without
  Docker; not a hosted-CI claim). Docs README/OPERATIONS/ARCHITECTURE document
  bind ownership/non-root/Redis password, H4 vs H5 authenticated Redis
  distinction, and stale statements removed (ARCHITECTURE no-password/root,
  OPERATIONS fail-open rate).

## 5. Documentation

README/ARCHITECTURE/OPERATIONS/PRODUCTION_HARDENING: H4 limits/defaults/env,
fail-closed local fallback semantics, 429 Retry-After, webhook policy, Compose
hardening/non-root/Redis password/bind ownership, H3 committed `64ae9b9`, H4
status; remaining H5 distributed/multi-worker. Explicitly replace stale
reversible/no-password/root/fail-open claims.

## 6. Tests and acceptance

`tests/test_request_limits.py` covers:
- parse_limit defaults/whitespace/sign/float/bounds/config load/invalid
  startup before files/env scrub mixed-case; `.dockerignore`/Compose/Dockerfile
  assertions in container tests.
- BodyLimitMiddleware ASGI/FastAPI: content-length fast 413, no-length/chunked/
  more_body streaming enforce, upload vs request limits, chunked JSON route
  catching Exception and multipart upload still return 413 (response replacement),
  response-started no double response, JSON detail.
- ZIP: valid nested with explicit directory entries; count all entries; raw
  orig_filename vs effective filename NUL/backslash/drive/UNC/traversal/empty/
  double separators/dot segments/trailing slash non-dir; unicode extra path;
  encrypted; symlink; duplicate normalized; per-file/total/ratio; upload zip
  valid parse, oversized 413, archive rejection 400; upload file 413; parse code
  aliases/missing/default filename language/surrogate invalid/filename limits/
  code size 400 vs middleware 413; parse file path 400; registration field
  limits no side effects; ast_visualizer direct default limits.
- Logs/WS: add_log truncates all LogEntry byte fields, payload/metadata JSON
  bound, huge numeric fields/user_id/multibyte UTF-8 entry <= max_ws_message_bytes
  with minimal fallback; outgoing broadcast_dashboard/server-log frames bounded
  UTF-8; log/dashboard WS oversized frame closes 1009 no analysis/broadcast;
  uvicorn.run ws_max_size mocked; server logs tail bounded small unchanged,
  limit 0/1001 422.
- Rate: LocalRateLimiter windows/deny/reset/max_keys/invalid; cache Redis
  success/error/unavailable local fallback enforcement; local internal failure
  denies; 429+Retry-After+exact detail on login/upload zip/file/analyze/
  production mutation/webhook; trusted-local below threshold; integration
  redis checks updated semantics; autouse reset fixture.
- Webhook production 503/401/valid push/pull/ping/unsupported 400/oversized
  413/rate 429/no secret/payload echo; trusted-local optional/unsigned
  behavior; test_access_control production webhook updated 503.
- Container config assertions updated: non-root USER/UID, Redis REDISCLI_AUTH
  env + requirepass + authenticated healthcheck, required passwords,
  read_only/security opts/cap_drop/tmpfs/pids/mem/cpu, bind mounts preserved,
  H4 env example lines; verifier/probe assertions updated for nonroot
  chmod/marker/OWN --user 0:0/tmpfs mount fixture/REDIS_PASSWORD Redis client;
  entrypoint tests pass/updated only if needed.

Acceptance commands as H3 with new test file and container tests; optional
`python scripts/verify_containers.py` documented as Docker/Linux environment
only (may report Blocked locally; no hosted CI claim).

```sh
git add <H4 allowlisted files>
python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider \
  tests/test_request_limits.py tests/test_token_encryption.py \
  tests/test_access_control.py tests/test_runtime_profile.py \
  tests/test_auth_hardening.py tests/test_dashboard_api.py \
  tests/test_server_lifecycle.py tests/test_launchers.py \
  tests/test_container_config.py tests/test_container_entrypoint.py \
  tests/test_container_runner.py tests/test_verification_runner.py \
  tests/test_pg_connections.py tests/test_integration_runner.py \
  tests/test_operations_drill.py
python scripts/verify.py --suite all
python scripts/verify.py --suite healing
python scripts/verify_integration.py all --pg-bin <PG_BIN> \
  --redis-server <REDIS_SERVER> --browser-path <PLAYWRIGHT_BROWSERS_PATH>
```

Fresh independent spec review READY before implementation; fresh independent
implementation review READY before local commit; no push.

## Allowed files

New: `docs/development/H4_LIMITS_WEBHOOKS.md`, `src/request_limits.py`,
`tests/test_request_limits.py`.

Modified: `.dockerignore`, `.env.example`, `Dockerfile`, `docker-compose.yml`,
`src/config.py`, `src/main.py`, `src/utils/cache.py`,
`src/services/ast_visualizer.py`, `README.md`, `docs/ARCHITECTURE.md`,
`docs/OPERATIONS.md`, `docs/development/PRODUCTION_HARDENING.md`,
`tests/conftest.py`, `tests/test_runtime_profile.py`,
`tests/test_access_control.py`, `tests/test_launchers.py`,
`tests/test_verification_runner.py`, `tests/test_integration_runner.py`,
`tests/test_container_config.py`, `tests/test_container_entrypoint.py`,
`tests/test_container_runner.py`, `integration/worker.py`,
`integration/redis_checks.py`, `integration/container_probe.py`,
`scripts/verify.py`, `scripts/verify_containers.py`.
