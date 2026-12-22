# Phase 1 — Repeatable verification

Status: implemented and validated locally; Linux and hosted-CI execution pending.
Builds on [Phase 0](PHASE_0.md).
Use the pinned EGM feature, implementation-readiness and zoom-out standards
listed there. Implement only after review objections are resolved.

## Problem and scope

The 389-test Windows baseline can be reproduced today, but `requirements.txt`
mostly contains lower bounds. Re-resolving those bounds already selected newer
FastAPI and Uvicorn releases than the previous stabilization environment. There
is no repository-owned full verification command or hosted CI configuration.

Deliver pinned verification dependency versions, a standard-library command
runner, tests for its orchestration, CI configuration and setup documentation.
Do not change application behavior, authentication, database schemas, provider
logic, Docker or existing tests' assertions. Do not contact real providers or
hosted repositories. Do not push to run CI.

Integration amendment: fresh `npm ci` reported advisories for locked
`ws@8.19.0` (GHSA-58qx-3vcg-4xpx, GHSA-96hv-2xvq-fx4p and
GHSA-37g9-w4hg-h9qr). The lead may change only the `ws` minimum to `^8.23.0`
and lock it to 8.23.0 in `package.json` and `package-lock.json`. This is the
same major/API and is compatible with the declared Node minimum. Validate with
fresh `npm ci`, `npm audit --json` and all existing Node client tests. No general
audit fix, new package or Node client source change is included. The integrated
independent diff review must inspect this bounded amendment as well.

## Chosen design and alternatives

Keep pip and the current flexible `requirements.txt` for application consumers.
Add `requirements/py312.txt` as exact constraints covering the **entire** Phase 0
Windows dependency resolution and Uvicorn's Linux-only `uvloop==0.24.0`.
Install verification environments with:

```sh
python -m pip install -r requirements.txt -c requirements/py312.txt
```

Use `name==version` entries from the Phase 0 `pip freeze`, normalized and sorted.
Add `uvloop==0.24.0; sys_platform != "win32" and platform_python_implementation == "CPython"`.
This pins versions, not platform wheel bytes or the operating system. Do not
claim supply-chain hermeticity or support for every OS/architecture. Keep the
baseline package list intact, including currently declared development tools;
dependency pruning is outside this phase.

Add `requirements/healing.txt` containing `-c py312.txt` and exactly the three
top-level requirements `pytest==9.2.0`, `pytest-asyncio==1.5.0` and
`httpx==0.29.0`. These suffice for the six selected healing files and the shared
conftest's module imports without loading Tree-sitter or the application. The
constraints pin their transitive versions. Verify in an empty Python 3.14
environment rather than inferring compatibility from syntax or 3.12 results.

Alternatives rejected by the document author:

- Replacing packaging with Poetry/uv: adds a tool migration before there is a
  packaged project; pip constraints meet this bounded verification need.
- Freezing only direct dependencies: leaves resolver drift in the transitive
  closure and the Linux Uvicorn extra.
- Installing the full app on 3.14: pinned Tree-sitter binary compatibility is
  not established there; the supported lane is focused healing only.
- Shell-only wrappers: duplicate Windows/POSIX behavior. A small Python runner
  can use the selected interpreter and explicit argument lists on both.

## Supported verification lanes

| Lane | OS | Interpreter | Inputs | Commands |
| --- | --- | --- | --- | --- |
| Full app | Windows and Ubuntu 24.04, x64 | Python 3.12 | Full constraints install; Node 24 and `npm ci` | `python scripts/verify.py --suite all` |
| Focused healing | Windows and Ubuntu 24.04, x64 | Python 3.14 | `pip install -r requirements/healing.txt` | `python scripts/verify.py --suite healing` |
| Node client only | Windows and Ubuntu 24.04, x64 | Node 24; Python only drives the runner | `npm ci` | `python scripts/verify.py --suite node` |

Other versions retain the existing declared application minimums; they are not
newly certified by this matrix. Ubuntu/hosted executions are pending until an
available execution environment or separately authorized hosted CI run exists.

## Runner contract: `scripts/verify.py`

Use only the Python standard library. Expose `--suite` with choices `all`
(default), `python`, `healing`, `node`, and `--artifacts` with default
`test-results/verification`. This option names a **base directory**. Resolve it
against the repository root, not the caller's directory, and create an exclusive
new child directory named by UTC timestamp plus UUID for each invocation. Never
reuse, clear or overwrite a previous run's directory; concurrent runs must have
different directories. Put all logs, XML and JSON inside the new run directory
and print its absolute path. Always run commands with repository root as `cwd`;
never invoke a shell command string or install packages.

Construct these fixed command sequences:

- `python`: selected `sys.executable -m pip check`; `sys.executable
  quickstart.py --check`; selected interpreter `-B -m pytest -q --tb=short
  --show-capture=no -p no:cacheprovider -p pytest_asyncio.plugin
  --junitxml=<absolute run directory/python.xml>`.
- `healing`: selected interpreter `-m pip check`; the same pytest invocation,
  XML filename `healing.xml`, with exactly `tests/test_healing_engine.py`,
  `tests/test_ast_patcher_rigor.py`, `tests/test_transaction.py`,
  `tests/test_transaction_cli.py`, `tests/test_regression_guard.py`, and
  `tests/test_cascading_patcher.py`. There are 166 collected tests at the input
  revision, including one Linux-only test. Do not silently substitute the old,
  unspecified 178-test selection or claim equivalent counts.
- `node`: resolve `node` and `npm` (`npm.cmd` first on Windows) with
  `shutil.which`; run `node --version`, `npm --version`, then
  `npm --node-options= test` (an explicitly empty npm node-options setting).
- `all`: `python` steps followed by `node` steps, without duplicate preflight.

For each invocation create an isolated temporary data root. Force child
environment values: `AUTOCURE_DATA_ROOT` to that root, `DB_TYPE=sqlite`,
`AI_PROVIDER=mock`, `ENABLE_EMAIL_NOTIFICATIONS=false`, `GIT_PULL_INTERVAL=0`,
`PYTHON_DOTENV_DISABLED=1`, `PYTHONDONTWRITEBYTECODE=1`, `GITHUB_TOKEN=` and
`GITHUB_WEBHOOK_SECRET=`. Do not print environment values or credentials.
Set `SERVER_HOST=127.0.0.1` and `SERVER_PORT=9292` for a deterministic preflight.
Remove every inherited `PYTEST_*` variable before setting
`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`, `PYTEST_ADDOPTS=` and `PYTEST_PLUGINS=`.
Only load the required asyncio plugin through the fixed pytest argument list.
Remove inherited environment keys ending in `_proxy`, case-insensitively, then
set both `NO_PROXY=*` and `no_proxy=*` so Python/Node loopback requests bypass
environment and OS proxy discovery. This is a local-test determinism measure,
not a general outbound-network filter.
Remove inherited `NODE_OPTIONS` and npm `node-options` environment configuration
case-insensitively (normalize hyphens/underscores), set `NODE_OPTIONS=` and
`npm_config_node_options=`, and pass the explicit empty npm CLI setting above.
npm ignores empty environment config values, so the CLI option is needed to
override a project/user `.npmrc` as well. Tests must prove that a deliberately
failing local `node:test` canary cannot be filtered into a zero-test pass through
either Node environment options or npm environment/project configuration.
Set `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8:backslashreplace`; the known Python
and Node commands write UTF-8 logs even on Windows. Do not claim this is an OS
sandbox or a network-isolation boundary.

Write each step's merged stdout/stderr directly to its own log, not an unbounded
in-memory capture. Log filenames are a numbered step name such as
`01-pip-check.log`. Print step names, results and log paths to the console. All
planned steps are independent evidence: continue after a failed preflight,
package check or test command, but the aggregate must remain failed. A missing
executable is failed/127; another process-launch `OSError` is failed/126; failure
to open or finish a log is failed/1. Each sets the step's `error` string. Do not
implement a second process-tree timeout engine: tests own their children, and
CI bounds the whole disposable job. On `KeyboardInterrupt`, mark the current
step interrupted/130, every unstarted step not_run/null, and the aggregate
interrupted; start no further command and return 130.

Write `verification.json` before launching any command, update it before and
after each step, and finalize it after the last step. Write atomically using a
temporary sibling plus replace. Schema version 1 has these fields:

- `schema_version` (1), `suite` (CLI choice), `run_id` (new directory name),
  `started_at` (UTC ISO timestamp), `finished_at` (UTC ISO timestamp or null),
  `platform` (`platform.platform()` string), `python_executable`, `python_version`,
  `packages` (distribution-name to installed-version mapping), `status` and
  `error` (string or null), plus `steps` (ordered array).
- Each step: `name`, `command` (argument string array), `log_path` (absolute),
  `status`, `exit_code` (integer or null), `error` (string or null).
- Initial aggregate status is `running`. Initial steps are `pending`/null,
  then `running`/null before launch, then `passed`/0 or `failed`/nonzero.
  Interrupted and unstarted states are specified above. Terminal aggregate
  values are `passed`, `failed`, `interrupted`; return 0 only for all-passed,
  130 for interrupt, otherwise 1. A crash leaves `running`, never a false pass.

Do not record the environment. If a report update fails, stop launching commands,
mark unstarted steps not_run, print the error to stderr and return 1. Attempt a
final failed report if writable; do not claim a report exists when filesystem
failure prevents it. Directory-creation failure returns 1 without launching a
child. Logs, XML and JSON are generated artifacts under already-ignored
`test-results/`; never commit them or overwrite historical tracked XML reports.

## Exact file ownership and changes

| Owner | File allowlist | Changes |
| --- | --- | --- |
| A — Runner | `scripts/verify.py`, `tests/test_verification_runner.py` | Implement the contract and mocked orchestration tests; no application imports in runner |
| B — Dependencies / CI | `requirements/py312.txt`, `requirements/healing.txt`, `.github/workflows/verify.yml` | Freeze the provided Phase 0 environment; pin Linux uvloop; add workflow below |
| Lead | `README.md`, `docs/VALIDATION_SYSTEM.md`, `docs/DEVELOPMENT.md`, `docs/development/PHASE_1.md`, `docs/development/STATUS.md`, `package.json`, `package-lock.json` | Setup and results, review resolutions, integration; only the bounded ws dependency amendment above |

The Phase 0 full environment executable is available to the dependency owner at
`C:\Users\mihir\AppData\Local\Temp\3\opencode\ac-py312\Scripts\python.exe`.
Do not use the system Python 3.14 to produce the full constraints. Shared-core
files, existing test cases, `requirements.txt` and `.agents` pointers are outside
the write allowlist. Ask the lead to amend/review the spec
if any additional dependency or file is actually needed.

### CI details

Trigger `.github/workflows/verify.yml` on `push`, `pull_request` and
`workflow_dispatch`. Set `permissions: contents: read`. Two jobs, each with
`fail-fast: false` and `timeout-minutes: 20`: full Python 3.12/Node24 on
`windows-latest` and `ubuntu-24.04`, and focused Python3.14 healing on the same
OS matrix. Use checkout v4, setup-python v5, setup-node v4 and upload-artifact v4.
No secrets, service containers, writable token, external provider calls or
publication step. Install the inputs above, run the corresponding runner suite,
and upload the artifact directory with `if: always()` and unique names based
on lane and OS. Include the requirements/constraints in Python cache keys and
the package-lock in Node cache inputs. Workflow files can be locally parsed and
their commands exercised; do not describe that as an observed hosted CI pass.

### Required runner tests

Use mocked process execution and temporary artifact directories; never recurse
into the real full suite from a runner test. Test all suite selections, exact
healing allowlist, same interpreter, shell-free commands, root working directory,
path-with-spaces and non-ASCII artifacts/output, forced offline configuration,
contamination by `PYTEST_ADDOPTS=--collect-only` and inherited plugins, no install
commands, proxy contamination (mixed-case HTTP/HTTPS/ALL/WS/WSS proxy keys removed
and both bypass keys forced), Node/npm test-filter contamination, successful and
failing aggregate exit, missing executable, other
launch errors, log errors, interrupts and report-write errors. Check the exact
states/schema above. Prepopulate the base with a passing prior run, fail or
interrupt the next run, and assert old files are untouched and never attributed
to the new run. Check two invocations have distinct paths. Ensure failure cannot
be reported as passed. Test invocation planning from outside the repository and
invalid CLI suite selection. Existing assertions remain unchanged.

## Integration and acceptance

After implementation and read-only diff review:

1. Create a new empty Windows Python 3.12 environment, install full inputs with
   constraints, run `pip check`, then `python scripts/verify.py --suite all`.
   Expect the 389 baseline tests plus new runner tests and all 3 Node client
   tests. The baseline host can create fixture symlinks and had only the one
   Linux-only skip. On hosts without symlink privilege/Developer Mode, record
   every capability skip explicitly; do not count that lane as full symlink
   coverage. Investigate other changes to baseline behavior.
2. Create a new empty Windows Python 3.14 environment, install only healing
   inputs, then run the healing lane. Expect 165 passed, 1 Linux-only skip on a
   symlink-capable Windows host; otherwise qualify the missing capability cases.
3. Run the node-only lane and invoke the runner from another directory with
   an artifact path containing spaces. Check generated logs, XML and JSON.
4. Validate YAML structure, matrix, read-only permissions and artifact steps.
   Check Linux wheel availability for the pinned Python 3.12 set where possible;
   only actual Linux execution can pass the Linux gate.
5. Run `git diff --check`, review exact changed-file boundaries and repeat the
   excluded-history guard. Integrate locally and record the local commit.

Do not claim full Phase 1 execution on Linux or hosted runners without evidence.
If those environments are unavailable, publish a qualified phase result and
retain the pending gates explicitly. The next phase's specification can be
prepared locally without treating a deferred gate as passed.

## Specification review resolutions

The initial independent design and readiness reviews both failed the draft.
Before implementation, their findings were resolved in the contract above:

- Clear inherited pytest configuration, disable plugin auto-discovery and load
  only the required asyncio plugin explicitly. Test selection contamination.
- Remove inherited proxies and force wildcard bypass for loopback test peers.
- Create a fresh exclusive directory for every run; test stale success evidence
  followed by failure/interruption and concurrent directory allocation.
- Define exact report/step states, execution continuation, launch/log/report
  errors and interruption behavior, with failure-path tests.
- Qualify Windows symlink-capability skips rather than assuming one skip on
  every machine. Force UTF-8 Python output and test non-ASCII paths/output.

These are verification-boundary changes only; no application behavior or live
external integration was added. The fresh-context re-check returned PASS with
no remaining actionable findings before synthesis. A pre-implementation probe
of the six-file lane using the specified minimal Python 3.14 environment and
explicit asyncio plugin returned 165 passed, 1 skipped in 195.73 seconds.

The integrated implementation review found one additional Node test-filter
injection path. The lead applied the bounded environment/CLI correction above
and added real local failing-canary regressions, including project `.npmrc`
configuration. No new dependency or application code was needed for the fix.

## Integration results — 2026-12-22

| Gate | Actual result |
| --- | --- |
| Pinned full Python 3.12 environment | All 91 installed non-bootstrap packages exactly match active repository constraints; `pip check` passed |
| Minimal Python 3.14 environment | Only the 14-package healing closure plus pip; versions match constraints; `pip check` passed |
| Runner-focused tests after review correction | 49 passed, including real Node/npm failing canaries |
| Final full lane, Windows Python 3.12.10 / Node 24.22.1 | 438 passed, 1 Linux-only skip; 6 known Tree-sitter warnings; 3 Node client tests passed |
| Final healing lane, Windows Python 3.14.10 | 165 passed, 1 Linux-only skip |
| Node lane invoked from outside the checkout with a space/non-ASCII artifact path | Passed; artifacts resolved against repository root |
| Fresh `npm ci`, `ws@8.23.0`, `npm audit --json` | Install succeeded; audit reported zero advisories at execution time |
| CI configuration | YAML/matrices, read-only permissions, credential-free checkout, caches and always-upload paths checked locally |
| Documentation and syntax | 41 relative file links checked; new Python files parse with Python 3.10 grammar (not a 3.10 runtime certification) |

The final full run deliberately inherited collect-only pytest options, an invalid
pytest plugin name, Node/npm test filters and non-working HTTP/HTTPS/ALL proxies.
All planned tests still executed. JSON, pytest XML and UTF-8 logs agreed on the
counts and successful step states. Every artifact run remained separate.

Local evidence directories (generated, ignored, not committed):

- `test-results/phase1/final-full/20261222T195634.047789Z-8cc0a8fee2414bda908d0c56ea0afef4/`
- `test-results/phase1/final-healing/20261222T200351.192181Z-b5d2f2c6083c455ab3f58c72a242c4e9/`
- `test-results/phase1 outside path 雪/20261222T194449.569857Z-008f49a06bf1495f9407c0f4f82b6f96/`

Two implementation agents owned disjoint runner/test and dependency/CI files.
Independent implementation review found the Node filter issue, which the lead
resolved and regression-tested; no post-fix reviewer-pass claim is made. No
existing application source, test assertion or root Python dependency declaration
changed. The Node dependency amendment is the only runtime dependency update.

Windows execution gates are closed. Binary-only cross-target dependency probes
from Windows are packaging evidence only. **Actual Linux execution and hosted CI
are still pending**, as are real service, browser and container integrations.
This qualified local completion permits preparing Phase 2 without counting any
deferred gate as passed. No remote branch was pushed or synchronized.
