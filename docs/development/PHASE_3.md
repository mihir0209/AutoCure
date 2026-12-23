# Phase 3 — Container startup and persistent state

Input: `d9e7faa` on local main. Status: complete locally.

## Decision

The native checks cannot tell whether the published port is local, a fresh
volume completes initialization, a replacement container sees the same files,
or SIGTERM reaches the ASGI lifespan. Prove those properties with a disposable
Docker Compose project using **the shipped image and service definitions**.
Windows has no Docker daemon here. A disposable Ubuntu 24.04 x64 guest using
the already-enabled Windows Hypervisor Platform can run a local Linux Docker
Engine without enabling WSL or changing host networking. Use no remote context,
registry publication, hosted repository, AI provider or mail. Pull official
base images and download dependencies only. A missing runtime is a blocked gate.

Retain the root project's PostgreSQL/Redis named volumes and existing `/app`
file paths. PostgreSQL report rows store absolute paths. Swapping to a new data
root or silently replacing existing report/repository binds with empty named
volumes would strand data. The verifier instead copies the precise build inputs
to fresh scratch and binds its own empty directories there. Keep this a trusted
single-user test; the app runs as the container's default user for bind-mount
compatibility. Fresh checkouts belong to that user. Existing checkouts with
different owners may require manual migration. Do not mark every repository
safe. No changes to local quickstart, registration, storage or job semantics.

TCP accepts and `GET /health` alone do not establish service readiness. Compose
dependency health and an authenticated entrypoint check have distinct jobs:
the first avoids racing initial SQL; the second checks actual application
credentials even on app-only restarts. A live database and a pre-existing empty
database without the wider optional schema can both support the three real
stores. Keep the first-volume init script, never replay it on a populated DB.
The host test independently verifies application writes, Redis copies and
shutdown. Avoid a new public diagnostics endpoint.

## Changes and ownership

1. Image owner: `Dockerfile`, `.dockerignore`, `docker-compose.yml`,
   `tests/test_container_config.py`. Restrict build inputs to the Dockerfile,
   `requirements.txt`, `requirements/py312.txt`, `docker/entrypoint.py` and the
   runtime `src` Python packages/modules, database schema, templates and static
   assets. Exclude nested caches, node_modules, dotenv files, reports, local data,
   test results and .git. Install Git and CA certificates, constrained Python
   dependencies and `pip check` in Python 3.12 slim. No project-wide COPY.
   Keep a single exec-form `python /app/docker/entrypoint.py` and port 9292.
   Remove fixed container names and wildcard trust. Use postgres:16-alpine,
   redis:7.4-alpine (appendonly yes), per-project volumes `postgres_data` and
   `redis_data`, existing app binds, no DB/cache port publication. Check PostgreSQL
   with TCP `pg_isready -h 127.0.0.1` using container-side user/database and
   Redis with an exact PONG check. Use long-form `depends_on: service_healthy`.
   Set app health to `python /app/docker/entrypoint.py --check`, interval 5 s,
   timeout 12 s, 20 retries, start period 20 s; allow 30 s stop grace. Use
   `127.0.0.1:${AUTOCURE_HOST_PORT:-9292}:9292` and allow host port 0 in tests.
   Compose supplies both DB configurations from identical substitutions
   (DB_NAME=selfhealer, DB_USER=postgres, require nonempty DB_PASSWORD). Keep
   `.env` as app env_file. Override DB_TYPE, service host/ports, server listen
   0.0.0.0:9292, AUTOCURE_DATA_ROOT=/app, REDIS_PASSWORD empty (private,
   unauthenticated Redis), REDIS_DB=0, PYTHON_DOTENV_DISABLED=1 and reload off.
   Keep .env.example mock, no mail/pulls and default to those when absent.
   Set WEB_CONCURRENCY=1 even when .env overrides it. Test parsed YAML and
   build conventions offline using installed PyYAML. Avoid copying JS test
   fixtures, client dependencies or any untracked settings. Required assets:
   `src/*.py`, `src/{database,healing,services,utils,websocket_client}/*.py`,
   `src/database/schema.sql`, `src/templates/*.html`, CSS, JS, SVG and HTML
   under `src/static/`. Do not add client builds or external front-end assets.
2. Startup owner: `docker/entrypoint.py`, `tests/test_container_entrypoint.py`.
   Require PostgreSQL `SELECT 1` via psycopg2 kwargs from DB_* and Redis PING
   via sync redis-py with retries disabled. Bound connections/reads/statement
   with 2 s timeouts; close all resources on errors. Use one monotonic readiness
   deadline `WAIT_FOR_SERVICES_TIMEOUT` (positive integer seconds, default 120),
   retry at one-second intervals, exit nonzero on timeout and log the failed
   component only. `--check` runs once, including an HTTP GET to 127.0.0.1:9292
   `/health` requiring 200 and JSON status healthy with 2 s timeout. No loop or
   exec in check mode. On normal success replace PID 1 with `sys.executable
   /app/src/main.py` via os.execv. Constrain reload off. Test success, transient
   failures, wrong result, deadline, no sensitive logs, invalid timeout, no
   exec on failure, health semantics, single process command and cleanup offline.
   Deadline expiry writes `Timed out waiting for PostgreSQL` or `Timed out
   waiting for Redis` and exits 1. Reject a result arriving after the deadline.
   For a hard bound across blocking driver calls, run dependency checks in a
   disposable child using `subprocess.run` with `min(2, remaining_seconds)`
   per component including HTTP (also bound --check to 10 s total). Test a
   hanging probe and both timeout bounds. Use the same script with an internal
   probe argument per component, a nonzero exit on any failure, no credentials
   in argv, stdout or stderr. Child timeout/launch errors count as failures.
   On a successful attempt recheck the deadline before exec. Keep the module
   importable on Windows. Probe HTTP loopback directly without proxies or
   redirects. Only the normal startup path may exec the application.
3. Scenario owner: `integration/container_probe.py`. Standalone Python script
   passed via `docker compose exec -T autocure python - MODE` stdin; avoid
   importing the app, reading external URLs or printing credentials. `seed`
   creates a tiny Git source with `processor.py` (def pick(data), return
   data[0] on line 2) and a bare main-only file remote in `/app/data` with
   local synthetic identity. Register `compose-demo` via loopback API, wait
   for ready main checkout under `/app/repos/compose-demo/`, add an untracked
   sentinel, send a matching IndexError via websockets.sync.client and require
   error_received then analysis_complete. Verify one persisted pending mock
   proposal with correct file/line and readable HTML under `/app/reports`.
   Independently check registration, viewer and report rows via psycopg2 and
   buffered log via redis-py, store random Redis sentinel without TTL. Record
   report ID, HTML digest, sentinel, checkout HEAD in `/app/data` as JSON.
   `restore` requires same ID/bytes/HEAD/checkout marker and persisted Redis
   sentinel, current registration and viewer login, and a new independently
   observed INFO WebSocket log. Check `/app` has no `.env`, .git, test results
   or node_modules. No publication. Cap network calls to 10 s and readiness
   waits to 45 s. Reject optimized Python. On success print exactly one JSON
   line containing mode, report_id and html_sha256. Use `integration/support.py`,
   `integration/clients.py` and `integration/workflow.py` as the references
   for the WebSocket payload, API paths, SQL, checks and login. Check a table outside
   the application store factories (`public.audit_logs`) to prove schema.sql
   ran. Require `GIT_ALLOW_PROTOCOL=file`, mock AI and disabled mail/pulls,
   and the random verifier marker in the scratch data bind before mutation.
   Disable proxies and HTTP redirects for loopback probes and WS proxy use.
4. Lead: `scripts/verify_containers.py`, `tests/test_container_runner.py`,
   `.env.example`, `docs/ARCHITECTURE.md`, `docs/DEVELOPMENT.md`,
   `docs/VALIDATION_SYSTEM.md`, `docs/development/PHASE_3.md`,
   `docs/development/STATUS.md`. Also `src/database/pg_auth.py`,
   `src/database/pg_report_store.py`, `src/database/pg_token_store.py` and
   `tests/test_pg_connections.py`: replace raw DSN string interpolation with
   psycopg2.connect keyword arguments for host, port, dbname, user and password
   just like the probe. Preserve binding to original config and autocommit.
   Verify exact keyword forwarding including spaces, quotes and backslashes,
   resource closure and real store access in Compose and native PostgreSQL.

Document upgrade preflight: inventory existing Compose project, volumes, DB
credentials, binds and absolute paths; take an offline backup, verify checkout
ownership and Git access as the app user. Stop for a custom data root until
equivalent absolute mappings and overrides have been arranged. Retain previous
image/config and original state for rollback, never down -v on user data. In a
private rollback copy replace the old all-interface port mapping with only
127.0.0.1:9292:9292. Inspect resolved mappings locally before startup; do not
share resolved config because it contains credentials.

## Runner contract and execution

`python scripts/verify_containers.py [--artifacts DIR]` targets Python 3.12
on Linux x64 with Docker Engine's local `/var/run/docker.sock` and Compose v2.
Use subprocess argument lists, checked exits, fixed PATH plus private HOME and
DOCKER_CONFIG, no inherited context/build overrides. Explicit Docker Unix socket,
project name `acverify` + UUID hex, absolute -f/--env-file, cwd freshly made
temporary project. No user path or project argument. Stage only required tracked
inputs using `git ls-files -z` plus the checked out files; reject links/nonfiles
or paths escaping the project and missing inputs. Generate private `.env` with
`AUTOCURE_HOST_PORT=0`, random hex DB password with one embedded space
(single-quoted dotenv), synthetic DB, mock provider, disabled notifications,
pulls and reload, file-only Git protocol. No copies of caller data or secrets.
Use a separate unique evidence directory under `test-results/containers`,
atomic `containers.json` via `scripts.verify._write_report`, step logs with
redaction, bounded commands (build up to 1200 s, startup up to 300 s, other
steps up to 150 s). Record version, project, milestones, terminal result and
cleanup; nonzero on failure/block/interrupt, 130 on interrupt. Never infer pass
from CLI exit alone. Refuse optimized execution. Require Docker Engine **28+**
linux/amd64 and Compose v2 before any mutation (older loopback isolation is
insufficient). Run Git and Docker CLIs via `healing.test_runner.run_tests`
unchanged: Linux subreaper owns CLI, plugins and detached descendants. A Python
`-I -B -c` shim sets fixed PATH, private HOME and DOCKER_CONFIG, optionally
redirects stdin from a known probe/helper file and execs an absolute binary.
Direct stderr to a private scratch file, merge only for redacted diagnostics.
Require completed result with no execution error, outputs below the 1 MiB
supervisor cap for machine-readable checks, and `tree_stopped` including on
exception. Use the existing bounded stop and reap deadline. If any tree stop
is uncertain, issue no further Docker commands, retain scratch and fail with
manual recovery details. Test a real child left alive by an exiting CLI stub
and simulated unconfirmed stop. Report daemon-side work separately: interrupted
build/start commands can leave asynchronous work beyond CLI supervision; retain
recovery details, fail and inspect the daemon again after such interruptions.

- Require Docker Linux engine and Compose, check project labels have no existing
  containers/networks/volumes, the generated image tag (`<project>-autocure`),
  volume names (`<project>_postgres_data`, `<project>_redis_data`) and network
  name (`<project>_default`), one-off names `<project>-badpg`, `<project>-badredis`
  and helper `<project>-owner` are unused before allowing mutations. No Docker
  cleanup until the entire ownership preflight succeeds. Use a trusted
  single-user daemon; concurrent changes to this UUID project are unsupported.
  Build the app, start
  dependencies healthy. Exercise real bad application password and unreachable
  Redis (override REDIS_HOST=127.0.0.1 inside the app container) with
  `compose run --name ... --rm --no-deps -T`, short wait, require nonzero and
  component-specific timeout, no application launch. Start all with `up -d
  --wait`; require healthy services, loopback assigned port and working host
  `/health` (use http.client on 127.0.0.1, no proxies or redirects, require
  healthy JSON) as well as the in-container seed proof. Inspect every container's
  exact ID, project/service labels, mounts, ports, health and running status,
  require only the app port 9292/tcp on 127.0.0.1, ensure neither dependency
  has host ports. Record actual image IDs. Inspect mounts and labels before
  accepting the probe. Use only a trusted, reviewed checkout. Do not log
  `docker inspect` output, resolved Compose config or environment values.
- Stop application, require shutdown-complete logs and graceful exit code 0 or
  SIGTERM 143 (Uvicorn can re-raise SIGTERM). Capture all three service logs
  before each `down`. Require `down` without volumes,
  then `up` without rebuild, three different container IDs with the same image
  IDs, volume names and matching restore proof. Repeat graceful stop. Require
  `SELF-HEALING SYSTEM SHUTDOWN COMPLETE` from that app container each time,
  no OOM kill or restart. Never remove a ref or mutate a user project.
- In finally collect app/service logs, `down --volumes --rmi local` for this
  exact project and recheck all preflight names, image tag and label queries
  empty. For interrupted one-offs remove only exact named containers with the
  matching project label (use a distinct verifier ownership label for the helper);
  check absence after cleanup, including on interruption. Never prune globally. If cleanup
  fails, fail the run and keep project path/ID for recovery. Delete owned scratch
  only when cleanup is certain. SIGKILL or host loss can require manual cleanup.
  Offline regressions: missing runtime, project collision, failure/interrupt
  cleanup, wrong bind/exit, missing shutdown/probe evidence, stale state,
  redaction, cleanup failure. Reuse application layers on repeat builds where
  available. A live run using fresh and reused volumes is mandatory for closure.

### Scratch ownership

Linux containers can create root-owned directories below the five writable
binds. Pre-create the directories in the private temporary project, put the
project ID in `data/.ac-verifier` and set `AUTOCURE_VERIFY_PROJECT` in its
private `.env`. After stopping the app and before final teardown, if there are
files owned by other users in those binds, run the already built app image as a
one-off with `--rm --name <project>-owner --label autocure.owner=<project>`
and `--network none` and a Python entrypoint. Mount only the verifier's
five resolved directories at `/scratch/<name>`; require the marker to match.
Use a fixed script to give the invoking uid/gid ownership beneath those five
roots only (`follow_symlinks=False`, never traverse links). Do not run `sudo`
or a privileged container, mount the Docker socket or use recursive deletion
inside the container. Remove the private host tree with `shutil.rmtree` after
teardown. If recovery fails retain the directory and return failure. Always try
teardown even if log capture or ownership recovery failed.

After fresh specification review and revisions, implement with bounded owners,
obtain an independent aggregate review, resolve findings, run affected offline
tests and real Compose, check diff/history then commit locally. Hosted CI and
production deployment remain outside this phase.

## Review record

The first independent review requested revisions for local port and proxy
isolation, per-child deadlines, credential compatibility, first-cycle evidence
and owned teardown, and data/checkout migration. All five are addressed above.
The second review requested Engine 28+, explicit rollback port correction and
owned supervisor cleanup before teardown. These requirements now apply to the
host runner and upgrade guide.
The third independent review found the revised design ready for implementation.

### Implementation review and correction plan

The independent implementation review confirmed the two-cycle evidence and
identified four gaps. Limit corrections to `scripts/verify_containers.py`,
`docker/entrypoint.py`, `.dockerignore`, `tests/test_container_runner.py`,
`tests/test_container_entrypoint.py`, `tests/test_container_config.py`,
`docs/development/PHASE_3.md`, `docs/development/STATUS.md` and
`docs/DEVELOPMENT.md`.

1. On Linux, scope SIGTERM and SIGINT handling to the verifier run. Convert
   the first request during execution to `KeyboardInterrupt` so the existing
   supervisor stops the CLI tree. During teardown record cancellation and let
   bounded cleanup finish; repeated signals must not interrupt reaping. Restore
   prior handlers, record `interrupted` and exit 130. Test a real SIGTERM while
   a supervised CLI stub and detached descendant are running. Require both
   gone, step evidence, ownership-aware cleanup and retained recovery details
   for a mutating operation. Preserve hard-kill limitations.
2. Treat signal death (negative exit or shell-style 128+signal) of a mutating
   CLI as uncertain even for a completed-fail result. Test both representations
   and verify the recovery path survives a successful teardown attempt.
3. While PID 1 awaits readiness, handle SIGTERM with a stop flag. Let the
   current bounded child finish or time out and be reaped. Check cancellation
   before further probes, sleeps and exec; exit 143 without starting the app.
   Verify with SIGTERM during a real sleeping probe and stop an actual app
   container while its dependency is unavailable. After both negatives,
   issue `compose run -d --no-deps -T --name <project>-waiting -e
   DB_HOST=127.0.0.1 -e WAIT_FOR_SERVICES_TIMEOUT=120 autocure` without
   `--rm`. Add this name and project label to `Project.oneoffs` before
   preflight. Confirm matching project, service, running state and the
   `Waiting for PostgreSQL` line emitted once on first failed probe while
   the handler is active. Bound the log wait to ten attempts with 0.25 s
   pauses and five-second CLI deadlines. `docker stop -t 10` by inspected ID,
   inspect exit 143, no OOM, no restart, no app startup or timeout in final
   logs. Remove this exact labeled one-off by ID; retry through normal cleanup
   on failure. Keep normal app PID and Uvicorn signal handling after exec.
4. Replace file globs with exact exceptions in `.dockerignore`. Require equality
   against tracked runtime paths (`git ls-files -z -- src`): Python modules
   directly under `src` and `database`, `healing`, `services`, `utils` and
   `websocket_client` beneath it; `src/database/schema.sql`; `.html` under
   `src/templates`; `.css` and `.js` under `src/static/css` and `src/static/js`
   respectively; `.html` and `.svg` under `src/static/visualizer` and `.css`
   and `.js` under its `assets` directory (direct children only, exclude dot
   files and `*.test.js`). Exclude WebSocket JS and packages. Add only
   `Dockerfile`, `requirements.txt`, `requirements/py312.txt` and
   `docker/entrypoint.py` as fixed build inputs;
   reject softening patterns and document updating the list. Test a normal
   build with synthetic untracked Python and JS settings files in the private
   context by exclusively creating `src/local_settings.py` and
   `src/static/js/settings.js` **after** staging, before build. During the seed
   cycle use `docker exec` with isolated Python to require both paths absent
   under `/app` and `src/main.py` and `src/static/js/app.js` present. This keeps direct Compose
   use and avoids maintaining a second mandatory wrapper for normal builds.

Recheck this plan and the integrated corrections independently and repeat
the real Compose gate. No new host features, external services or shared data.

The first correction-plan reviewer requested explicit paths, an observable
stop-during-readiness protocol and a tracked input filter with synthetic files
added after staging. The revised plan above received a fresh READY decision.

## Implementation and initial evidence

The image, entrypoint and in-container probe were built by separate owners.
The lead integrated the supervisor, PostgreSQL drivers, tests and upgrade guide.
`docs/ARCHITECTURE.md` describes offline migration and rollback. The supported
host is Linux x86-64 with Engine 28+ and Compose v2. The verifier intentionally
records a block on Windows. Here it ran inside the disposable Ubuntu 24.04.5
guest with Docker Engine 29.1.3, Buildx 0.30.1 and Compose 2.40.3. Downloaded
base images: Python 3.12.16 slim, PostgreSQL 16.16 and Redis 7.4.12 Alpine.

The first real build and two-cycle run on tree `b2c82e9` passed 51 steps.
The bad-password and unavailable-Redis containers each exited 1 before app
startup. The two application containers exited 0 after graceful shutdown.
They served report `4fb3f0bbddde` with matching HTML SHA-256. All observed
CLI trees stopped and project cleanup passed. A second run on `6583fb4` with
the final entrypoint and probe passed all 51 steps on new loopback ports
32770/32771, recovered report `e4077d7d62ad` byte-for-byte and confirmed both
clean exits. A separate daemon inspection found only the three base images and
default networks, no containers, volumes or verifier scratch directories.
Evidence paths below are under `test-results/`:

- `vm/ac3start/test-results/containers/5060ee8a0c814a32bf09278a80b9a30b/containers.json`
- `vm/ac3review/test-results/containers/703e6d299f6f45a8beaa07aafda8afd9/containers.json`
- `phase3/blocked/ae500f8233d34dcc91ce198a85cf7e64/containers.json` (Windows)
- `phase3/postgres/20261222T230845Z-89be7d1449e543f6b49efb1be13b9031/integration.json`
- `vm/ac3review/test-results/integration/20261222T231728Z-65df493604974fbbb14fc1373e4e2776/integration.json`

The native PostgreSQL integration passed on both hosts. The four container and
connection test files plus the integration runner regressions passed 111 cases
on Windows with one Linux-only child-process skip and all 112 on Ubuntu on
review tree `6583fb4`. Reports: `phase3/offline.xml` and
`vm/ac3review/test-results/offline.xml`.

The Windows full suite on that implementation passed 549 Python tests with
two Linux-only skips, six known Tree-sitter warnings and three Node passes:
`phase3/full/20261222T232040.644887Z-c01a3fe69b90409ca98fee268f343fd3/verification.json`.
Thirteen subsequent offline cases cover bad mounts, exposed dependency ports,
unexpected restart, negative-probe evidence and interrupted runs. The extended
Windows selection passed 124 with one Linux-only skip (`phase3/extended.xml`).

A live Ubuntu interruption drill injected `KeyboardInterrupt` at proof
validation after the real seed command returned. The controller recorded
`interrupted`, returned 130, stopped every observed CLI tree and removed the
owned project and scratch. A separate daemon inspection found no remaining
containers or volumes. This tests cooperative interruption between commands;
daemon or host loss still requires inspection. Deliberately interrupted report:
`vm/ac3cancel/test-results/ce31891decec4368a4d0fbe50fb57ede/containers.json`.

On Ubuntu tree `96376ee`, all 125 extended cases passed and `npm ci --offline`
succeeded. Full verification passed 564 Python tests with six known warnings
and all three Node tests. Evidence under `vm/ac3extended/test-results/`:
`extended.xml` and
`verification/20261222T232705.133546Z-0ebb1899a9cd4955a9099cc056208a48/verification.json`.
The matching Windows run passed 562 Python tests, with six known warnings
and skips only for Linux process interruption and detached-plugin ownership.
All three Node tests passed. See
`phase3/extended-full/20261222T233245.834921Z-39108918312b4551b24bf610241f736c/verification.json`.

## Post-review gate

The corrected implementation was staged as tree
`9e7959787709e76504922f471b0ceee76b896370`. The Ubuntu copy reproduced that
tree before execution. A fresh implementation reviewer returned READY on all
four corrections. The only changes after this gate are the evidence and status
notes. Both full runs passed `pip check`, quickstart preflight and all three
Node tests. The six known Tree-sitter warnings remain on both platforms.

| Platform | Focused regression tests | Full Python suite |
| --- | --- | --- |
| Windows, Python 3.12.10 | 136 passed, 3 skipped | 574 passed, 4 skipped |
| Ubuntu, Python 3.12.16 | 139 passed | 578 passed |

The Windows skips use Linux signals or process tracking: a detached Docker
plugin, controller SIGTERM, readiness SIGTERM and, in the full suite, interruption
of the healing runner. All four passed on Linux. Windows did not run Docker.

All 61 observed Compose steps passed. The verifier found both tracked image
files and excluded both synthetic settings files. The waiting one-off exited
143 after SIGTERM without starting the app. Bad PostgreSQL credentials and
unavailable Redis each produced the intended timeout and exit 1. All three
containers were replaced on restore. Ports 32773 and 32774 served the same
report `dbdc0e56f682` with HTML SHA-256
`714adbfa73cc1495e0f276743c31cf4eb47937f52f4107671646818154af6921`.
Both normal application exits were 0, with shutdown markers. All observed CLI
trees stopped. A separate daemon and filesystem check found only the three
base images and default networks, no containers, volumes or verifier scratch.

Evidence under `test-results/`:

- `phase3/revisions.xml`
- `phase3/corrected/20261222T235042.263420Z-940b44212ff247b98e7d466f82b9ab65/verification.json`
- `vm/ac3fix/test-results/revisions.xml`
- `vm/ac3fix/test-results/verification/20261222T235531.212949Z-a472204449594e879597b43b37591051/verification.json`
- `vm/ac3fix/test-results/containers/3edec96bd0a543488f60e17ada24f1b9/containers.json`
