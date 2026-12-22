# Phase 2 — Repeatable integration checks

Input: `6fb4715` on local main. Status: complete locally. Follow the
[roadmap](ROADMAP.md) and [pinned review standards](PHASE_0.md#review-materials-recovered).

## Decision and limits

The offline tests replace services in `tests/conftest.py`. They cannot prove that
an installed client reaches a real server, that data survives a new process or
that the dashboard publishes exactly the reviewed change. Restore reproducible
evidence with **explicit** Python 3.12 scenarios outside `tests/`, executed in
separate supervised interpreters. A scenario is one fixed callable with ordinary
assertions, not pytest discovery. This avoids silent deselection, plugin drift
and cross-backend module caches. Leave `pytest.ini`, Phase 1 suites and runtime
dependencies alone. Keep focused offline runner regressions under `tests/`.

Reject a shared developer DB, a shared Redis index and inherited service URLs:
cleanup or outage tests could affect unrelated work. Start disposable **native**
PostgreSQL 16 and Redis 7.4 processes from explicit binary paths on loopback.
This permits verification without Docker; image, volume and startup-order checks
belong to Phase 3. A mock Redis or `DatabaseService`-only check would bypass the
application path. A browser-only end-to-end gate would couple every persistence
check to Chromium installation; keep browser coverage additional and separate.
Only synthetic local data, no real provider, recipient or hosted Git operation.
Trusted tools, local single-user test machine and one app worker; no hostile-code
isolation, network service deployment, multi-worker guarantee or physical-device
claim. A killed job may leave local evidence; identify incomplete cleanup.

## Boundaries and sequence

1. Lead owns `scripts/verify_integration.py`, `integration/__init__.py`,
   `integration/worker.py`, `integration/support.py`, `integration/serve.py`,
   `integration/workflow.py`, `tests/test_integration_runner.py`,
   `docs/development/PHASE_2.md`, `docs/development/STATUS.md`,
   `docs/DEVELOPMENT.md`, `docs/HANDLER_INTEGRATION.md`, `README.md`.
   Establish runner, support API and SQLite workflow, then integrate all lanes.
2. Store owner: `integration/stores.py`, `integration/postgres.py`,
   `src/database/pg_report_store.py`, `src/database/pg_token_store.py`. Add only
   the missing additive legacy migrations described below. No other schema edits.
3. Redis owner: `integration/redis_checks.py` only. Client owner:
   `integration/clients.py`, `integration/sender.js`, `integration/package.json`,
   `integration/package-lock.json`. Browser owner: `integration/browser.py`,
   `requirements/browser.txt`. Implement in parallel after specification review,
   at most four children; no commits by children. Lead integrates, fresh reviewer
   checks the aggregate change, lead reruns integration and offline gates and
   commits locally. Any material expansion requires a reviewed amendment.

## Runner contract

`python scripts/verify_integration.py {sqlite,postgres,redis,clients,browser,all}`
with optional `--pg-bin DIR`, `--redis-server FILE`, `--browser-path DIR`
(Playwright browser cache), `--artifacts DIR` (default `test-results/integration`).
Resolve paths from caller; no service URLs or credentials. `all` runs in listed
order, even after individual failures unless interrupted or ownership uncertain.
Create a unique run directory and per-lane subdirectories. Reuse atomic JSON
writer from `scripts/verify.py` and `healing.test_runner.run_tests` with 240 s
per lane, existing environment allowlist, output cap, Job/subreaper and tree
stop check. No change to healing. Start worker by absolute path with `-I -B`,
explicit repo/src imports, cwd in fresh temporary scratch outside the checkout.
Manifest records lane, requested paths to evidence, state, exit, elapsed time,
tree stop and error; log per lane, separate application logs and browser PNGs.
Persist running then terminal summary. Require completed-pass, exit 0,
`TestRun.error is None`, stopped
tree and fresh matching worker completion JSON written **after** all assertions
and shutdown. Never accept skipped, missing, malformed or wrong-lane evidence.
Missing prerequisite => blocked, other exceptions/timeouts/cleanup => failed;
either exits nonzero. Interrupt => interrupted and exit 130, leave unstarted
lanes visible. Delete only owned scratch after confirmed stop. Refuse optimized
worker execution. Runner regressions cover bad/missing completion, nonzero exit,
blocked selection, timeout/uncertain cleanup, interruption, unique artifacts,
contaminated parent options, continued independent lanes, nominal success with
cleanup error and invalid callable results. All `run(ctx) -> None` functions
are synchronous; close and reject returned coroutines and reject any other
non-None result. Async cases must run their own event loop to completion.

`integration.worker` dispatches `run(ctx)` in `clients`, `redis_checks` or
`browser`. For SQLite and PostgreSQL call `stores.run(ctx)` then
`workflow.run(ctx)`; wrap PostgreSQL in `with postgres.cluster(ctx):`. The
cluster owner creates empty `ac_legacy` and `ac_workflow` databases and selects
`ac_legacy` for stores. Lead worker switches `AUTOCURE_DATA_ROOT` from
`ctx.root / 'legacy'` to `ctx.root / 'app'` and PostgreSQL `DB_NAME` to
`ac_workflow` after stores. Only new server processes import app stores for the
workflow. Other lanes start with `ctx.root / 'app'`.
`integration.support` provides `Blocked(Exception)`, `Context` with `root` (Path
scratch), `artifacts` (Path), `lane` (str), `pg_bin`, `redis_server`, `browser_path`
(Path or None), and `ctx.note(message)` for non-sensitive log lines. Set environment
**before** importing app modules: `PYTHON_DOTENV_DISABLED=1`, `AI_PROVIDER=mock`,
`ENABLE_EMAIL_NOTIFICATIONS=false`, `GIT_PULL_INTERVAL=0`, `DB_TYPE=sqlite`,
`AUTOCURE_DATA_ROOT` under scratch, no proxy, no inherited Git config/identity,
`GIT_ALLOW_PROTOCOL=file`, disable prompts, system/global Git config and use
synthetic commit identity. Use a reserved bound non-listening loopback socket as
the default Redis destination. `postgres.cluster` overrides DB_* in `os.environ`
before any factory import; Redis lane overrides REDIS_* likewise. No shared
app imports in runner or support. `wait_for(probe, timeout=20)` retries falsey
results on a monotonic deadline and returns the truthy result; exceptions fail.
`git(path, *args)` returns checked stdout bytes, bounded to 15 s.

`with Server(ctx) as app:` starts a new interpreter running `integration/serve.py`
with `main.app`, Uvicorn's `main.SERVER_LOOP`, one pre-bound 127.0.0.1 ephemeral
socket, assigned port published in a unique control file. Await live `/health`
and check process exit. On exit signal via stop file, require graceful shutdown
with exit 0 within 15 s, terminate on failure and fail the lane. Reopen against
the same data root for restart. `app.url` is the HTTP origin; `app.http` a sync
httpx.Client with base URL, bounded timeouts and environment trust disabled;
`app.register(uid, origin)` POSTs a file URI for Path `origin`, synthetic token
`local-integration-only`, base `main`, waits for ready, returns WebSocket URL.
`app.ready(uid)` returns checkout Path from repo status after verifying it lies
under this run's repos. `app.ws(uid)` returns the local socket URL;
`app.report(uid)` waits for a single persisted analysis and returns detail JSON;
`app.detail(rid)` reads detail once. `make_origin(ctx)` returns `(source, origin)`
Paths: a local worktree containing `processor.py` with `def pick(data):` and
`    return data[0]` at line 2, `processor.js` exporting a function that throws
a TypeError at line 2, a tracked `notes.txt` and a bare clone with main only.
`emit_python(app, uid, source)` uses the actual synchronous logging adapter to
raise/catch IndexError by calling pick([]), waits for a persisted report, closes
the handler, returns detail. Support creates a fresh fixture per call.

## Acceptance cases

- **Stores**: use the application factories for reports, tokens and accounts;
  assert concrete class/backend. Seed explicit legacy report and registration
  SQL tables before initialization (current columns except `proposals_json`,
  `branch_name`, `branch_url`, `compare_url`, `fix_status`, `publication_target`
  and registration `owner`), with rows. Match SQLite defaults on PostgreSQL via
  `ADD COLUMN IF NOT EXISTS` for missing fields; preserve previous values on
  second initialization using new concrete store constructors, bypassing cached
  factories. Check normalized confidence, untouched legacy data,
  proposal/target/status round trip, listing/counting, report file deletion,
  registration update, owner lookup and deletion, account create/verify and
  duplicate handling. Remove seeded registrations before server startup. Exercise
  fresh store creation in a separate empty root/database for workflow. PostgreSQL:
  `initdb` into scratch with synthetic user and random password via private file,
  bind localhost IPv4 only, no shared Unix socket, unique ephemeral port. Start
  `postgres` in foreground, use bounded psycopg2 readiness with short connect
  timeout and verify data directory and version before writes, no fallback. Use
  `pg_ctl` fast stop of that directory, bounded wait; never point at existing data.
- **Workflow**, both backends: verify new viewer login, ready checkout and real
  IndexError report with correct service/source/line, mock label and one stored
  proposal. Await HTML, assert checkout and remote unchanged. Restart server;
  recheck user login, report id/content, exact HTML, attached checkout and no
  publication blocker. Add unrelated staged, unstaged and untracked changes.
  Reject base-name request. Explicit `POST /api/v1/fix/apply/{uid}` by report
  ID must return queued; poll persisted pushed status with publishing false.
  Verify only one new ref, exact main parent, exact expected proposed bytes and
  no other tree difference, unchanged base, checkout HEAD/index/work and source.
  Restart again; verify pushed status and duplicate HTTP 409 with refs intact.
  After shutdown verify registration, account and report including target,
  proposals and status independently via SQL against `ac_workflow` or the
  three SQLite files under `app/data`. Expose `workflow.verify_branch(origin,
  base, detail)` with `base` the original main SHA string and `detail` the
  reviewed report dictionary; check the exact `autocure/fix-{report_id}` ref.
- **Redis**: owned foreground process in scratch, loopback-only random port,
  random password, RDB save on controlled shutdown. Confirm server identity
  and 7.4 version via authenticated client before mutations. No flush or external
  daemon control. Verify ordered buffering, trim/TTL, clearing, count/expiry,
  actual app WebSocket buffer via independent Redis client and manual analysis
  rate limit (ten no-error responses then 429). Require initialized cache
  wrapper set/get and nonzero rate count before outage. Stop daemon, demonstrate safe
  cache miss, fail-open rate, startup without Redis and bounded application
  response (`POST /api/v1/analyze/{uid}` returns `no_errors` within 30 s).
  Restart same data, verify saved sentinel, reconnection of established
  client (same initialized instance; set/get and positive count) and independently
  observed Redis writes from a fresh connected app; do not promise automatic startup-failure
  recovery. Close owned resources on all paths.
- **Clients**: seven unique registered services; real Python logging, direct
  Python, FastAPI lifespan + failing middleware request, Express error middleware,
  Fastify plugin + hook, direct Node and raw WebSocket. Use `processor.py` or
  `processor.js` for actual errors. Framework requests must fail as intended;
  raw socket must receive error acknowledgment and completion. Require matching
  persisted service, source, line, error type and mock label per client. JS may
  yield zero proposals. Shut adapters down; Node subprocesses bounded to 30 s.
  Resolve `ws` via `createRequire` from the actual client and verify root path
  and root lock version; block missing/shadowed installs. Use separate
  `npm ci --prefix integration` with exact Express
  5.3.0, Fastify 5.12.10 and fastify-plugin 6.0.1; lock transitive versions.
- **Browser**: separate `playwright==1.66.1`, `greenlet==3.5.6` and installed
  matching Chromium cache. Fresh headless context, block service workers and
  external traffic; no saved profile. Log in, register via UI, wait for ready,
  call emit_python, restart server and log back in. Check rendered report and
  proposed change, keyboard open/Escape, no horizontal document overflow at
  widths 320, 768 and 1440. Exercise real publication failure (pre-create the
  expected review ref in the disposable remote), verify failed status and no ref
  overwrite by SHA before deleting only that test ref using the expected SHA.
  Explicitly retry, assert published state, no further action, and call
  `workflow.verify_branch` to prove Git contents and base preservation. Capture
  per-width and terminal-state screenshots;
  fail on page errors and missing visible states. Use status refresh where
  necessary; do not require observing a transient in-flight frame.

## Integration gate

Run `python scripts/verify_integration.py all --pg-bin ... --redis-server ...
--browser-path ...` twice with fresh directories, plus a missing-binary check.
Run `python scripts/verify.py --suite all` and `python scripts/verify.py --suite healing` in
their respective environments. Check differences and history guard. Document
commands, real versions, artifacts, failures, limitations and review decisions.
Do not convert any unavailable gate into a pass or push the project.

## Specification review

The first fresh-context reviewer requested revisions. Corrected both offline
commands and made the following requirements explicit above: reject cleanup
errors and unawaited scenarios, isolate legacy from fresh stores and check raw
workflow rows, demonstrate Redis activity on both sides of an outage, verify
the browser retry against Git and verify Node's actual `ws` resolution.
An independent recheck passed all six corrections before implementation. It
also recommended specifying the exact manual-analysis response during outage;
that clarification is included above.

## Implementation and validation

The integration runner uses a private workspace per lane and records the
supervisor outcome independently of the worker's completion file. The new
PostgreSQL migrations add six report fields and registration ownership where
missing. They leave stored publication state untouched on re-initialization.
Both stores still use the existing application factories. The client checks use
FastAPI's in-process `TestClient` with real lifespan handling; Express and
Fastify listen on ephemeral loopback HTTP ports. All seven senders contact a
separate AutoCure server over WebSockets.

Windows observations from the first combined exercise:

- The restricted PostgreSQL process could not read a password file under an
  elevated supervisor's temporary directory. The worker now creates and closes
  that file in its private scratch directory before `initdb` reads it, and
  removes it immediately after initialization. On an elevated Windows host the
  foreground database uses a restricted normal-user token and stays in the
  worker's Job. Non-elevated Windows and Linux use ordinary `Popen`.
- The failed PostgreSQL lane made the whole run fail. The other four lanes
  continued and passed. Selecting a missing PostgreSQL directory or an empty
  browser cache separately produced `blocked` and nonzero results.
- Redis answered authenticated probes before and after a saved shutdown. The
  previously connected client reconnected; a fresh application also wrote to
  Redis. A server started without Redis answered a manual analysis during the
  outage. A server that never connected may need a restart to use the cache.
- Headless Chromium checked the report and comparison dialog at 320, 768 and
  1440 CSS pixels, exercised a conflicting ref and retry and captured eight
  screenshots. Physical phones and third-party asset delivery remain outside
  these checks.

### Repeated execution

The combined Windows command in the [integration guide](../DEVELOPMENT.md#opt-in-integration-checks)
passed twice, with separate temporary directories and fresh service processes.
Each run had 5 successful workers, 12 complete application lifespans and 8 PNGs.
Versions: Windows Server 2025 x64, Python 3.12.10, PostgreSQL 16.16, Redis
7.4.11, Node 24.22.1, npm 11.19.1, `ws` 8.23.0, Playwright 1.66.1,
Chromium 161.0.8219.4. Installed integration dependencies passed `pip check`;
the separate npm lock covers 114 packages with integrity metadata.

Local evidence (ignored by Git, relative to `test-results/phase2`):

- `run1/20261222T221111Z-592039c00a17468a806af118eeae6f6c/integration.json`
- `run2/20261222T221637Z-e7c77f2512334dac99e3a4df7b84598c/integration.json`
- `missing/20261222T215537Z-d2d868b688034925a643fd8fb4e3bb42/integration.json`
- `missing-browser/20261222T221011Z-4067906b4cd84c97bf29dec526887151/integration.json`
- `healing/20261222T215537.408875Z-7e44981b28584a89aca1c7668b6310c4/verification.json`

The first passing run preceded a refinement to the private PostgreSQL
directory's Windows permissions and suppression of duplicate-account SQL in
logs. The second includes both. Failed worker exits now identify the worker log
directly; the runner also rejects an empty non-None cleanup error. Automated
regressions exercise these failure paths. The separate focused Windows lane
passed 165 tests with one Linux-only skip on Python 3.14.10.

### Implementation review and corrections

The PostgreSQL reviewer found that importing the driver after cluster startup
could misreport a missing dependency and race shutdown. The driver and common
application dependencies are now checked before starting services. Missing
`psycopg2` or `httpx` is covered by offline tests. All five lanes also passed
when launched outside the checkout with a Unicode evidence path, after fixing
redirected Windows console output to use UTF-8. The next Windows run passed
463 Python tests (one skip, six known warnings), three Node tests and all five
scenarios; see `reviewed-full` and `reviewed` in the Phase 2 evidence directory.

The independent aggregate review requested four corrections:

- Record log and scratch cleanup errors separately so an interrupt still stops
  the entire run with exit 130. Retain the scratch path if removal fails.
- Let the parent enforce shutdown within 15 seconds. Uvicorn's own timeout can
  cancel requests and still return normally. Reject forced exit explicitly.
- Preserve the absolute Redis invocation path, including a symlink name used to
  select server mode on systems with a multicall Redis binary.
- Check Python 3.12 before allocating scratch. Python 3.11 lacks the required
  `rmtree` callback. Wrong versions now record blocked lanes and exit nonzero.

Regression tests cover all four, including independent and simultaneous
cleanup failures during interruption. The review otherwise accepted the
migrations, persistence, Git object checks, Redis recovery, browser retry and
client resolution. These changes affect verification only.

An independent recheck accepted all five corrections. The focused runner suite
passed 35 tests on Windows, including the symlink regression. The minimal
Python 3.14 environment now exits 1 with five blocked lanes and no scratch
allocation. The prior Python 3.14 check had reached the dependency preflight.

### Linux evidence

On a disposable Ubuntu 24.04.5 x64 guest with two vCPUs, the first Python
3.14 run during package installation failed both escaped-grandchild cases: the
PID marker was absent by the four-second deadline. Both passed in isolation
after installation. The first Windows archive also contained converted CRLF
line endings. Neither attempt establishes a clean Linux result. Subsequent
exports disabled `core.autocrlf` for `git archive` and matched `git write-tree`
on both hosts, including the three tracked symlinks.

With no change to any healing code, timeout or assertion, the sequential rerun
on staged tree `08db98bc7ac608ad4734c125e48cabdde6c7e168` passed all 166
Python 3.14.11 healing cases, 464 full Python 3.12.16 cases (six known
Tree-sitter warnings) and three Node 24.22.1 tests. This predates the final
ten runner tests. It includes the Linux interruption case. The logs are in
`test-results/vm/ac2lf/test-results/{healing,full}`. The initial failure is
consistent with a slow process launch under load; these runs cannot establish
its cause conclusively. Run the suites away from competing builds.

### Post-review gate

The corrected implementation (tree `b02e8169a0b360769b6886caecf3a6beadb4f0d1`,
before final documentation edits) passed all five lanes on both platforms.
Each manifest records five stopped worker trees, successful exit codes and no
retained scratch. Both sets of logs contain twelve completed server lifespans
and eight screenshots. The guest used Git 2.43.0, native PostgreSQL 16.16,
Redis 7.4.11, both npm locks and the same Chromium and Node versions as Windows.
All 35 runner tests passed there as well. Windows mypy reported no issues for
the eleven runner/integration modules with imports skipped.

Evidence paths relative to `test-results/`:

- `phase2/accepted/20261222T224322Z-f30a47bc5195431080cbc1aef7fd6009/integration.json`
- `phase2/accepted-full/20261222T224322.580380Z-154655110bb244a8a2910ebc6101884e/verification.json`
- `vm/ac2rev/test-results/integration/20261222T224451Z-04db9d916e744085af3746422d89aec5/integration.json`
- `vm/ac2rev/test-results/accepted-full/20261222T224834.974017Z-e26f75c6ec824d72a62aff4f5f8a50bf/verification.json`
- `phase2/unsupported/20261222T224135Z-bc4db4d6535e4474b18d4b63527522f2/integration.json`

Windows full verification finished with 473 passed, one Linux-only skip, six
known Tree-sitter warnings and three Node passes. The only skipped case uses
a Linux timer to interrupt a running tree. Linux full verification passed all
474 cases with the same six warnings and three Node passes. The staged history guard confirmed
17 excluded commits, 100 excluded source/test paths and no missing baseline
paths. Git connectivity, whitespace and local documentation link checks passed.

The guest logs copied to Windows retain their original absolute Linux paths.
Use the corresponding relative files alongside each manifest. Hosted CI,
hosted Git, paid AI, real mail and physical devices remain untested.
