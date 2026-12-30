# Development and repeatable verification

Use a disposable environment with trusted source. These tests run Python, Git
and Node processes as your user; they are not a sandbox for untrusted projects.
The [development roadmap](development/ROADMAP.md) records the protected behavior
and the separate authorization needed for live external checks or publication.
H7 cross-worker registration/checkout synchronization adds authoritative
token-store events/reconciliation and checkout maintenance locks; its focused
coverage lives in `tests/test_distributed_state.py` and the existing lifespan,
distributed, review and integration lanes. H8 reuses the durable job outbox for
automatic/manual analysis, branch/PR/commit reviews, explicit clone/sync and
periodic pulls with deterministic report IDs, strict payloads, bounded
deferrals and privacy-safe logs; focused coverage lives in
`tests/test_durable_nonpublication.py` and `tests/test_durable_jobs.py`, with
lifespan, delivery/logging, stress/load and integration coverage retained. H9
secures production log-ingestion `/ws/logs/{user_id}` with session auth
(cookie or Bearer), ownership/Origin checks and token-hash socket revocation,
and replaces GET `/logout` with a CSRF-protected POST form; focused coverage
lives in `tests/test_h9_security_residuals.py` with updated auth/access/
distributed tests and existing lifecycle/log-WS coverage retained. H10 adds
admin-only hash-only `acs_` service-token provisioning/rotation/revocation,
serialized SQLite/PostgreSQL token transactions, production service-token
WebSocket auth/revocation and Python/Node client Bearer support; focused
coverage lives in `tests/test_h10_service_tokens.py`, `tests/test_websocket_client.py`
and the PostgreSQL fake tests in `tests/test_distributed_operations.py`. H11
adds cross-worker Redis live service-socket leases, replacement close events,
aggregated connection/log APIs and durable Redis service log buffers with
ordered writes/clears; focused coverage lives in `tests/test_h11_live_state.py`
plus real-Redis checks in `integration/redis_checks.py`.

## Full application lane

Use **Python 3.12, Node 24 and Git**, on Windows x64 or Linux x64. From the
repository root, create an environment with `py -3.12 -m venv .venv` on Windows
or `python3.12 -m venv .venv` on Linux. Activate it with
`.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` in
Bash. Then run:

```sh
python -m pip install -r requirements.txt -c requirements/py312.txt
npm ci
python scripts/verify.py --suite all
```

The constraints pin the observed Python dependency versions, including
transitive dependencies and Uvicorn's Linux-only extra. `package-lock.json`
pins the Node dependencies. This is not a hermetic operating-system image or a
hash-locked set of wheel bytes. Root `requirements.txt` remains the flexible
application dependency declaration; omit the constraints only when deliberately
testing a new resolution.

The full lane runs `pip check`, quickstart's local preflight, the Python test
suite, Node/npm version checks and the Node client tests. It does not install
anything. A preflight pass means imports and configuration are valid, not that
a database, Redis or repository is ready.

## Focused Python 3.14 healing lane

Use a separate environment, not the full application's Tree-sitter dependencies.
Create it with `py -3.14 -m venv venv` on Windows or
`python3.14 -m venv venv` on Linux, then activate `venv` rather than `.venv`.

```sh
python -m pip install -r requirements/healing.txt
python scripts/verify.py --suite healing
```

This lane runs `pip check` and exactly these six files:

- `tests/test_healing_engine.py`
- `tests/test_ast_patcher_rigor.py`
- `tests/test_transaction.py`
- `tests/test_transaction_cli.py`
- `tests/test_regression_guard.py`
- `tests/test_cascading_patcher.py`

It covers the supported patcher, CLI, transaction, process ownership, verifier
and read-only cascading behavior. It does not certify the full app on 3.14 or
cover every standalone experimental healer. At the Phase 0 code revision it
collects 166 cases. Windows skips the Linux-only interruption case; hosts
without symlink permission can skip additional capability cases. Record those
skips instead of claiming the omitted cases passed. The Phase 0 Windows host
could create fixture symlinks.

## Other selections

```sh
python scripts/verify.py --suite python
python scripts/verify.py --suite node
python scripts/verify.py --suite all --artifacts "test-results/manual run"
```

`python` omits Node. `node` uses only the standard-library runner and the
installed Node dependencies; it does not require the full Python application.
Relative artifact paths are resolved against the repository, even if the
runner is called from another directory. The selected Python executable drives
all Python subprocesses; activate the intended environment first.

## Evidence and failure behavior

Each invocation creates a fresh timestamp/UUID directory beneath
`test-results/verification/`, or the requested artifact base. It prints that
directory and each step's result/log path. The directory contains:

- `verification.json`: selected suite, platform, Python/package versions,
  timestamps, exact commands and step/aggregate states.
- Numbered logs with merged command output; Python output is forced to UTF-8.
- `python.xml` or `healing.xml` when pytest starts and writes its report.

No previous run is cleared or reused. A missing XML file is not a pass. Inspect
the JSON for the run you invoked, not an older sibling directory. A run returns
0 only when every planned step passes, 1 on failure, and 130 on an interrupt.
Independent steps continue after a failed command so their evidence is still
available. An interrupt or report-write failure stops further launches. A crash
can leave a report marked `running`; that is incomplete evidence, not success.

The runner removes inherited pytest options/plugin injection and loads the
asyncio plugin explicitly. It removes inherited proxy variables and forces proxy
bypass for local peers. It also clears inherited Node/npm options and explicitly
overrides npm's node-options setting so environment or `.npmrc` test filters
cannot turn the Node lane into a zero-test pass. Child settings select temporary data, SQLite, mock AI,
disabled email and disabled scheduled pulls without loading `.env`. These are
deterministic test defaults, not operating-system network isolation. Do not put
real credentials or production endpoints into test fixtures.

Generated evidence is ignored by Git. It can contain test output and local
paths; inspect it before sharing. The runner never writes the historical XML
reports at the repository root.

## CI and execution limits

[The verification workflow](../.github/workflows/verify.yml) defines full
Python 3.12/Node 24 and focused Python 3.14 jobs on Windows and Ubuntu 24.04.
It uses a read-only repository token, no provider secrets, no live services,
and uploads each job's evidence even when a verification step fails. Each job
has a 20-minute limit. Local command success and YAML validation do **not** prove
that a hosted workflow ran.

See [current phase status](development/STATUS.md) for actual executions and
pending gates. The project remains on a no-push hold; preparing this workflow
does not authorize publishing the rewritten branch.

The default offline suite does not establish real PostgreSQL/Redis operation,
container startup, provider responses, SMTP delivery, hosted publication,
browser interaction or physical-device behavior. Those need their own explicit
integration scenarios. Do not add real secrets to make an offline job pass.

## Opt-in integration checks

Use a separate Python 3.12 environment with the [full requirements](#full-application-lane)
and Git on PATH. Other Python versions record a blocked result before any worker
starts. The `sqlite` lane requires no installed database server:

```sh
python scripts/verify_integration.py sqlite
```

It upgrades sample legacy data, then starts a real one-worker server against
empty storage and registers a disposable repository. A Python exception should
produce a reviewable report. Two server restarts check persistence before and
after explicit publication to a temporary bare file remote. The `postgres`
lane repeats those checks using PostgreSQL. The `redis` lane exercises a real
cache, its outage and its recovery. Supply trusted executables, **never an
existing service, credentials or data directory**:

```sh
python scripts/verify_integration.py postgres --pg-bin /path/to/postgresql/16/bin
python scripts/verify_integration.py redis --redis-server /path/to/redis-server
```

The PostgreSQL directory must contain `initdb`, `postgres` and `pg_ctl` plus
their normal installation resources. Use PostgreSQL 16 and Redis 7.4. Run as
a normal user on a trusted single-user host. The checks start and stop private
instances on ephemeral loopback ports and discard their work directories on
success. They do not download tools or use Docker. The application uses mock AI,
disabled email and scheduled pulls, and Git file transport only.

For the [seven sender examples](HANDLER_INTEGRATION.md), use Node 24 and install
both locks from the repository root. Avoid a separate installation under
`src/websocket_client`, which could mask the tested root `ws` version.

```sh
npm ci
npm ci --prefix integration
python scripts/verify_integration.py clients
```

For dashboard automation, add the pinned browser packages to the full integration
environment. Install the matching Chromium headless shell into a dedicated
directory. The cache path passed to the runner must match the installation:

```sh
python -m pip install -r requirements/browser.txt
export PLAYWRIGHT_BROWSERS_PATH="$PWD/test-results/playwright"
python -m playwright install --only-shell chromium
python scripts/verify_integration.py browser --browser-path "$PLAYWRIGHT_BROWSERS_PATH"
```

In PowerShell, set `$env:PLAYWRIGHT_BROWSERS_PATH = "$PWD\test-results\playwright"`
and use `--browser-path "$env:PLAYWRIGHT_BROWSERS_PATH"`. On Linux install
Playwright's OS dependencies first. External dashboard assets are blocked in
this test. Headless screenshots cover desktop and narrow layouts, not physical
phones or external icon delivery.

### Local provider and mail checks

Use the same full Python 3.12 environment and Git. These two checks require
neither a browser nor an installed database server. Leave real credentials out.

```sh
python scripts/verify_integration.py providers
python scripts/verify_integration.py smtp
```

`providers` runs Groq, Cerebras and Azure OpenAI request handling against a
local HTTP stub. It checks a read-only tool call, analysis, proposals, review,
retries and invalid replies. `smtp` starts a local sink with a temporary
certificate. It verifies STARTTLS, authentication and receipt of one synthetic
message. The saved report must survive disabled mail, missing credentials and
each injected protocol failure. The sink cannot forward mail.

Each worker uses a private numeric loopback endpoint and checks audited Python
connections against observations from the peer. This is a test of these clients,
not operating-system network isolation. A mismatch or blocked connection fails
the scenario, including when the client handled the exception. Inspect case
summaries and counts in `worker.log`. Live API compatibility, provider quotas
and mailbox delivery remain untested. See the [contract and failure cases](development/PHASE_4.md).

### Operations drills

Use the full Python 3.12 environment and Git. The fixtures create their own
workspaces, SQLite databases and local Git remotes. Run from the project root:

```sh
python scripts/verify_integration.py recovery
python scripts/verify_integration.py operations
python scripts/verify_integration.py workload
```

- `recovery` interrupts a real patch transaction. The supervisor must observe
  child exit 73 and confirm the process tree has stopped before the drill checks
  workspace exclusion, restores the exact bytes and mode and tries another rollback.
- `operations` takes an offline backup of the SQLite databases (including
  `jobs.db`), report files and checkout. It verifies the restored tree before
  reopening it. The second of four servers exits with code 74 after creating a
  local review ref and leaving a durable running job with checkpoint progress.
  A read-only observer with publication guard verifies no early retry while
  reporting remains pending/publishing. Lease expiry is then simulated, and the
  fourth writable server recovers the job by replaying the checkpoint without
  new pushes or ref changes, updates the report to pushed/job succeeded, and
  rejects a duplicate apply (HTTP 409).
- `workload` sends 400 ordered events from four simultaneous WebSocket clients
  and verifies delivery within 30 seconds. Ten interleaved health probes each
  have a five-second limit. Two services then have 45 seconds to receive their
  own analyses and verify both stored reports and HTML. These limits describe
  a short, repeatable test on one worker. They do not predict sustained throughput.

Each worker has a 240-second limit. Its named JSON file (for example,
`operations.json`) records ordered stages, measured facts and limits. Inspect
it alongside `integration.json`, `completion.json` and the sanitized lifecycle
logs. A partial checkpoint can help locate a failure. Both deliberate exits
are nested; the verifier itself must exit zero. If termination is uncertain,
keep the recorded scratch directory private and confirm all writers have
stopped before inspecting it. See [the runbook](OPERATIONS.md) for manual
recovery and [Phase 5](development/PHASE_5.md) for the exact assertions.
The separate [Redis check](#opt-in-integration-checks) covers an outage and
reconnection with a real disposable Redis 7.4 server.

### Combined run and evidence

To run all ten lanes sequentially:

```sh
python scripts/verify_integration.py all --pg-bin /path/to/postgresql/16/bin --redis-server /path/to/redis-server --browser-path "$PLAYWRIGHT_BROWSERS_PATH"
```

Each run gets a separate directory under `test-results/integration/`. Optional
`--artifacts DIR` and executable/cache paths are relative to the caller's
working directory. A blocked prerequisite, timeout, failed assertion, missing
completion record or cleanup failure makes the command fail. An interrupted
run returns 130. Inspect the current run's summary and per-lane logs before
sharing; artifacts may contain local paths and synthetic reports. The
[Phase 2 plan](development/PHASE_2.md) lists the individual acceptance checks.

## Opt-in container checks

Use a trusted checkout on a single-user Linux x86-64 host with Python 3.12,
Git, Docker Engine 28+ on `/var/run/docker.sock`, Docker Buildx and Compose v2
with `up --wait`. Docker access gives broad control over the host. Use a
disposable VM for isolation. The build can download base images, Debian
packages and Python wheels. Run from the project root:

```sh
python scripts/verify_containers.py
```

This stages tracked build inputs from the current working tree. Stage new
inputs in Git first. When adding, removing or renaming runtime files, update
the exact paths in `.dockerignore` too. Run `python -m pytest -q
tests/test_container_config.py` in the Git checkout to check the list against
the index. Local code changes to listed files still affect the image. Review
the checkout and use a clean tree when verifying a candidate.

The verifier uses a private project, throwaway data and credentials,
an ephemeral host loopback port, mock AI, disabled email and scheduled pulls,
and a local Git fixture. It checks two expected failures, a fresh install,
shutdown and recreation with the same database, cache volumes and files.
The second cycle must recover the original report and accept another log.

Read `containers.json` and the step logs under `test-results/containers/`
(or `--artifacts DIR`). A missing runtime is blocked. Evidence is local and
may include paths and synthetic service data. A failed cleanup fails the run.
For recovery after interruption, locate the exact project and scratch directory
in the report. Allow the verifier to finish cleanup on SIGTERM or Ctrl+C.
If a mutating CLI was terminated, the daemon may still be working even when
the CLI process tree has stopped. Recheck project resources after daemon
work finishes. Compare Docker project labels and mounts to that directory;
if ownership is uncertain, leave resources alone. Clean up only the verified
disposable project. Do not use global prune or delete volumes on a developer
stack. Downloaded base images and reusable build cache can remain. See the
[Compose upgrade notes](ARCHITECTURE.md#upgrading-an-existing-project) before
touching an existing installation.

## Updating the pinned versions

Resolve root `requirements.txt` in a new empty Python 3.12 environment. Capture
`pip freeze`, review every changed version and retain the Linux-only constraint.
Do not freeze an environment containing unrelated tools. Update the exact
healing inputs when their selected versions change. Repeat both fresh installs,
the full and focused lanes, Node tests and available Linux executions. Review
dependency changes separately from application fixes and record any unexecuted
platform checks. Do not silently refresh versions inside the verification runner.
