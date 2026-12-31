# AutoCure

AutoCure turns application errors into reviewable reports. A FastAPI server receives logs over WebSockets, locates the failing code in a Git checkout and saves an HTML report with the diagnosis and any suggested changes. The dashboard lets you inspect those changes and explicitly request a new review branch.

The [local Python CLI](docs/HEALING.md) runs a separate workflow. It can try a single source change against pytest and restore the original bytes or retain a verified candidate. Streaming an error never starts the CLI, runs the project's tests or pushes code.

## Product highlights

- **Ingestion:** WebSocket log streaming (Python/Node clients) plus OTLP/HTTP JSON endpoints `/v1/logs` and `/v1/traces` with service-token authentication.
- **Triage:** persistent incidents with fingerprinting, grouping, occurrence counts, severity, assignee and lifecycle status; REST API at `/api/v1/incidents` and an MCP stdio server (`python src/mcp_server.py`).
- **Remediation:** AST root-cause tracing, AI fix proposals, GitHub checkout/review/publication, and verification-first local healing with repeatable evaluation (`python scripts/eval_healing.py`).
- **Operations:** Prometheus `/metrics`, `/health`, `/readyz`, structured JSON logging (`AUTOCURE_LOG_JSON=1`), durable SQLite/PostgreSQL jobs, Redis live-state/distributed events, Helm chart under `deploy/helm/autocure`, nginx TLS example under `deploy/nginx`, and SQLite backup/restore (`scripts/backup_restore.py`). Backup archives include `data/token.key` when present and must be protected as credentials.
- **Integrations:** GitHub App token/check-run helpers, Slack/Teams/PagerDuty/generic webhook notifications, and OpenAI-compatible provider presets (Groq, Cerebras, Azure, OpenAI, OpenRouter, Ollama, Anthropic-compatible, Gemini-compatible, mock).
- **Security:** best-effort pattern redaction masks common API keys, bearer tokens, and secret-like fields server-side in stored incidents and evidence sent to AI providers; it is not a complete PII/secret guarantee, so avoid sending secrets in logs. See [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md); public release candidate license is MIT.

## Start locally

Use Git and Python 3.12 for the full application. The launcher accepts Python 3.10 or newer, but the pinned Tree-sitter grammars need compatible wheels. Node.js 18+ is needed only for the Node client and its tests.

From the project root, create a virtual environment with `python -m venv .venv`. Activate it with `.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` in Bash. Then run these commands.

```sh
python -m pip install -r requirements.txt
python quickstart.py --check
python quickstart.py --yes
```

Open [the dashboard](http://127.0.0.1:9292/) and, in the trusted-local quickstart used by `quickstart.py`, sign in with `admin` / `admin` on a fresh database. The [health endpoint](http://127.0.0.1:9292/health) reports server liveness. [Interactive API docs](http://127.0.0.1:9292/docs) list the HTTP routes in trusted-local; production disables `/docs`, `/redoc` and `/api/v1/openapi.json`.

Quickstart defaults to SQLite, mock analysis, the explicit `trusted-local` profile and a loopback listener. Email and scheduled pulls are off. No `.env` file, model key or running Redis instance is required. `--check` checks local prerequisites and configuration without starting the server. Omit `--yes` for an interactive prompt.

Use a trusted local environment for the trusted-local profile. The dashboard uses cookie sessions and seeds development accounts; trusted-local keeps permissive API/WebSocket access. Repository tokens are encrypted at rest with the H3 cipher (`data/token.key` generated locally with restrictive permissions on first token write/read; set `AUTOCURE_TOKEN_KEY` to override). Leave the token blank for the local walkthrough.

Direct `python src/main.py` defaults to the `production` profile: it refuses startup without a strong `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD`, an explicit `AUTOCURE_TOKEN_KEY` (generate a Fernet key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`), and a loopback listener unless `AUTOCURE_BIND_NON_LOOPBACK=1` explicitly permits non-loopback. It disables production `/signup` and automatic viewer creation, disables legacy `password == username` accounts on bootstrap, and enforces authenticated/ownership-scoped HTTP routes, admin-only viewer provisioning (`POST /api/v1/users`), admin-only dashboard WebSockets, CSRF double-submit protection (`X-CSRF-Token` / `csrf_token` cookie), same-origin CORS by default (`CORS_ORIGINS` must list explicit origins), host-only `Secure` session cookies (serve behind HTTPS/reverse proxy or set `AUTOCURE_COOKIE_SECURE=0` only for local HTTP testing), and disabled production docs/OpenAPI. Production viewer Reports/Logs pages rely on backend ownership scoping. Repository/access tokens are encrypted at rest (`enc:v1:`) with legacy Base64 rows migrated on read; rotate keys with `AUTOCURE_TOKEN_KEY_PREVIOUS`, re-save every existing registration before dropping the previous key, and keep production `AUTOCURE_TOKEN_KEY` separately from `data/token.key` (used only by trusted-local), protecting both privately. H4 adds bounded requests/uploads/ZIPs/log messages/WebSockets (config defaults 2 MiB request, 20 MiB upload, 1000 ZIP entries/50 MiB uncompressed/5 MiB file, 256 KiB WS, 8 KiB log, 512 KiB code), fail-closed Redis/local rate limiting (429 + `Retry-After: 60`), and production GitHub webhook policy (required `GITHUB_WEBHOOK_SECRET`, HMAC-SHA256 signature, `push`/`pull_request`/`ping` events). Compose uses a non-root UID 10001 image, read-only root filesystem/cap-drop/no-new-privileges/tmpfs/resource limits, and a password-protected Redis (`REDIS_PASSWORD` required); bind directories need `chown -R 10001:10001` (or verifier `0777` scratch dirs). H5 adds persistent DB-backed auth sessions (`auth_sessions` rows keyed by SHA-256 token hash), restart/multi-worker sharing and scoped bootstrap revocation, a Redis pub/sub event bridge (`autocure:events`) for dashboard/log/service/revocation events, and a distributed publication lock (`autocure:publish:*`, 300-second TTL, 100-second renewal, owner-checked release). `AUTOCURE_WORKERS` defaults to `1`; setting `workers > 1` (1..32) requires `DB_TYPE=postgres`, non-empty `REDIS_PASSWORD`, `UVICORN_RELOAD` false, and startup fails closed if authenticated Redis initialization fails. H7 syncs registrations, owners and checkouts across workers through shared PostgreSQL token-store events plus a 10-second reconciliation loop, conflict-safe insert-only registration creation and a checkout maintenance lock with coalesced bounded retries; H6 publication Git work is not serialized by the checkout lock. H6 adds a durable SQLite/PostgreSQL publication outbox (`jobs` table; lease/heartbeat/retry/expiry, startup/periodic recovery) for explicit apply-fix publications, with checkpointed replay-idempotent Git branch publishing, active-job visibility, and operator inspection/cancellation via the job store. H8 reuses the SQLite/PostgreSQL outbox for automatic/manual log analysis, branch/PR/commit reviews, explicit clone/sync and periodic pulls with scoped claims, deterministic job-derived report IDs, privacy-safe payload/logging, bounded deferrals and lease recovery; notifications remain at-most-once/best-effort and each worker claims jobs only for its locally loaded registrations (empty-scope unregistered analysis and job recovery remain claimable by any worker, while publication never claims empty scope). H9 secures production log-ingestion WebSocket `/ws/logs/{user_id}` with session authentication (same-origin cookie or `Authorization: Bearer <session_token>`), service ownership/visibility and Origin validation, and binds service sockets to session token hashes for revocation across workers; production logout is a CSRF-protected `POST /logout` HTML form (trusted-local stays permissive). H10 adds admin-only production service-ingestion tokens (`POST/DELETE /api/v1/repo/{user_id}/service-token`), hash-only SQLite/PostgreSQL storage, scoped `Authorization: Bearer acs_...` WebSocket authentication/revocation (rotation/service/user deletion close token-bound sockets without clearing log buffers), and client `token`/`AUTOCURE_SERVICE_TOKEN` support. H11 adds Redis-backed global live service-socket leases (60s TTL/20s heartbeat) and replacement close events across workers, plus durable Redis log buffers (`autocure:logs:<service_id>`, last 2000 full entries, no TTL, cleared explicitly or on registration lifecycle) with aggregated connection/log APIs; single-worker/no-Redis fallback remains local. Remaining production limits: no hosted CI/publication, real provider/email or live-mutation validation, durable dashboard sockets or notification tasks, and no Redis cluster. See [production hardening](docs/development/PRODUCTION_HARDENING.md), [H2b access control](docs/development/H2B_ACCESS.md), [H3 token encryption](docs/development/H3_TOKEN_ENCRYPTION.md), [H4 limits/webhooks](docs/development/H4_LIMITS_WEBHOOKS.md), [H5 distributed operation](docs/development/H5_DISTRIBUTED.md), [H6 durable publication](docs/development/H6_DURABLE_PUBLICATION.md), [H7 distributed state](docs/development/H7_DISTRIBUTED_STATE.md), [H8 durable jobs](docs/development/H8_DURABLE_JOBS.md), [H9 security residuals](docs/development/H9_SECURITY_RESIDUALS.md), [H10 service tokens](docs/development/H10_SERVICE_TOKENS.md) and [H11 live state](docs/development/H11_LIVE_STATE.md).

## See a report

1. From the project root, run `python -c "from pathlib import Path; print(Path.cwd().as_uri())"` to get the local Git repository URL.
2. Open **Integration** as admin. Register `inventory-svc` with that URL and base branch `main`. Refresh **Registered Services** until it shows **Ready**. The server clones committed files, so the running service and branch should match.
3. Follow the [one-error walkthrough](docs/WORKFLOW.md#send-one-error) to send a real inventory traceback from a second terminal. It uses the local checkout and needs no hosted services.
4. Open **Logs** and **Reports**. Look for `IndexError` in `demo_services/inventory_service.py`. **Show Changes** displays the proposed fallback. Mock output is labeled and uses the Python AST patcher against the cloned source. A high confidence score alone does not guarantee a proposal.

For your own service, use the registration's WebSocket URL and the [Python, Node.js or raw JSON integration guide](docs/HANDLER_INTEGRATION.md). Give each active sender a unique ID. A second connection for the same ID replaces the first.

## Run the demos

Run `python demo_services/start_all.py` in a second activated terminal. It starts all four services. Use `--equipped` for the first two or `--bare` for the last two. Press Ctrl+C to stop the group. Each service exposes `/health` and `/docs` on its own port.

| Service | Registration ID | Port | Streams by default |
| --- | --- | --- | --- |
| Inventory | `inventory-svc` | 9001 | Yes |
| Payment | `payment-svc` | 9002 | Yes |
| Notification | `notification-svc` | 9003 | No |
| Analytics | `analytics-svc` | 9004 | No |

Register each ID against this repository for source analysis. Set the following variables in the **demo process environment** before launching the group.

| Variable | Effect |
| --- | --- |
| `AUTOCURE_ENABLED=1` | Connect all selected demos. `0` disables streaming for all of them. |
| `AUTOCURE_INJECT_ERRORS=1` | Enable random simulated errors. By default the demos only report actual activity. |
| `AUTOCURE_WS_BASE` | Override `ws://127.0.0.1:9292/ws/logs`. The demo appends its registration ID. |
| `AUTOCURE_WS` | Override the full URL. Grouped launches require a `{user_id}` placeholder. |

For example, to stream all four services with simulated errors in PowerShell, run the following in the demo terminal.

```powershell
$env:AUTOCURE_ENABLED = '1'
$env:AUTOCURE_INJECT_ERRORS = '1'
python demo_services/start_all.py --all
```

In Bash, use `AUTOCURE_ENABLED=1 AUTOCURE_INJECT_ERRORS=1 python demo_services/start_all.py --all`. The demo servers bind to all interfaces. Their in-memory business data resets on restart.

## Configure the server

Copy [.env.example](.env.example) to `.env` to customize startup. Environment variables take precedence over `.env`, then the launcher supplies its defaults. Restart after changes. `python src/main.py` uses [the server defaults](src/config.py) directly; its default profile is `production`, requiring `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD` (12–256 characters, distinct from username) and a loopback `SERVER_HOST` unless `AUTOCURE_BIND_NON_LOOPBACK=1` is explicitly set. Quickstart selects `trusted-local` only when `AUTOCURE_PROFILE` is unset. H2a profile/bootstrap keys in `.env.example` are commented so the example never overrides quickstart or supplies secrets.

| Setting | Quickstart (`trusted-local`) | Direct server (`production`) |
| --- | --- | --- |
| `SERVER_HOST` | `127.0.0.1` | `127.0.0.1` (loopback required unless `AUTOCURE_BIND_NON_LOOPBACK=1`) |
| `SERVER_PORT` | `9292` | `9292` |
| `AUTOCURE_PROFILE` | `trusted-local` (default when unset) | `production` (default) |
| `AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD` | unused | required strong password |
| `DB_TYPE` | `sqlite` | `postgres` |
| `AI_PROVIDER` | `mock` | `groq` |
| `ENABLE_EMAIL_NOTIFICATIONS` | `false` | `true` |
| `GIT_PULL_INTERVAL` in minutes | `0` | `5` |
| `AUTOCURE_WORKERS` | `1` | `1` (1..32; `>1` requires PostgreSQL, authenticated Redis and no reload) |

- `AUTOCURE_DATA_ROOT` selects the parent of `data/`, `logs/`, `repos/`, `reports/` and `temp/`. It defaults to the project root. Set it before startup to isolate separate instances.
- `PUBLIC_URL` controls absolute report links. The registration response derives its WebSocket URL from the incoming request.
- For PostgreSQL, select an existing database and a role that can create the application tables. Redis adds caching, buffering, fail-closed rate limits, the H5 event bridge, publication/checkout locks, H11 live socket leases and durable log buffers; multi-worker operation requires authenticated Redis (`REDIS_PASSWORD`). See [storage and startup](docs/ARCHITECTURE.md#storage-and-startup) for details, including Docker Compose, H7 registration/checkout synchronization and H11 live-state behavior.
- Before an upgrade or after an interruption, see [Operating AutoCure locally](docs/OPERATIONS.md) for how to stop writers, restore a backup and check a pending publication.
- Hosted analysis supports OpenAI-compatible presets (Groq, Cerebras, OpenAI,
  OpenRouter, Anthropic-compatible, Gemini-compatible) plus Azure OpenAI and
  local Ollama. Anthropic uses its experimental OpenAI-compatibility endpoint
  and omits `temperature`; use a supported model family and validate output.
  Missing keys, `provider=mock`, or `MOCK_AI=1` select mock mode. Reports are
  saved even with email disabled.

## Review or verify a change

**Dashboard.** In **Reports → Show Changes**, an admin can choose **Push review branch** with a registration token that has repository write access. A saved proposal belongs to the repository URL and base branch used for analysis. If either changed or the report has no recorded checkout, analyze the error again once the checkout is ready.

The server checks the whole batch against the fetched base and requests a new branch. `queued` means the request was accepted. Use **Refresh status** to check for `pushed` or `failed`. Review the diff and run project tests before merging. See [publication and retry rules](docs/WORKFLOW.md#publish-a-review-branch).

**Local CLI.** On Windows or Linux, run the following with the target project's dependencies installed. Replace the path, file and one-based line with your own.

```sh
python autocure.py heal --repo ../project --file src/catalog.py --line 12 --error IndexError --check
```

The default and `--check` try the candidate and restore the source. Only `--apply` can retain a candidate, and `--check` takes priority. The default verifier requires a matching pytest failure before retention and the same executed tests passing afterward. Read the [supported patterns and recovery instructions](docs/HEALING.md) before retaining a change.

## Run the tests

For repeatable verification, use Python 3.12 and Node 24 in an isolated
environment:

```sh
python -m pip install -r requirements.txt -c requirements/py312.txt
npm ci
python scripts/verify.py --suite all
```

Each run writes separate logs, pytest XML and a JSON summary under
`test-results/verification/`. Direct `python -m pytest -q` and `npm test` remain
available. See the [development guide](docs/DEVELOPMENT.md) for the minimal
Python 3.14 healing lane, CI configuration and evidence handling.

The Python tests start their own loopback servers and use temporary application data. Git publication tests use local file remotes. The Node suite exercises the WebSocket client and logging adapter. See [validation and verification coverage](docs/VALIDATION_SYSTEM.md) for focused commands, confidence scoring and external integration limits.

Run `python scripts/verify_integration.py sqlite` to follow an exception through
report storage, server restarts and explicit publication to a disposable Git
remote. The [integration guide](docs/DEVELOPMENT.md#opt-in-integration-checks)
also covers PostgreSQL, Redis, all seven client examples, headless Chromium,
local provider and mail checks, and [recovery and workload drills](docs/DEVELOPMENT.md#operations-drills).
