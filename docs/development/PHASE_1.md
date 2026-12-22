# Phase 1 — Repeatable verification

Status: draft for fresh-context review. Builds on [Phase 0](PHASE_0.md).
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
`test-results/verification`. Resolve relative artifact paths against the
repository root, not the caller's directory. Always run commands with repository
root as `cwd`; never invoke a shell command string or install packages.

Construct these fixed command sequences:

- `python`: selected `sys.executable -m pip check`; `sys.executable
  quickstart.py --check`; selected interpreter `-B -m pytest -q --tb=short
  --show-capture=no -p no:cacheprovider --junitxml=<absolute artifacts/python.xml>`.
- `healing`: selected interpreter `-m pip check`; the same pytest invocation,
  XML filename `healing.xml`, with exactly `tests/test_healing_engine.py`,
  `tests/test_ast_patcher_rigor.py`, `tests/test_transaction.py`,
  `tests/test_transaction_cli.py`, `tests/test_regression_guard.py`, and
  `tests/test_cascading_patcher.py`. There are 166 collected tests at the input
  revision, including one Linux-only test. Do not silently substitute the old,
  unspecified 178-test selection or claim equivalent counts.
- `node`: resolve `node` and `npm` (`npm.cmd` first on Windows) with
  `shutil.which`; run `node --version`, `npm --version`, then `npm test`.
- `all`: `python` steps followed by `node` steps, without duplicate preflight.

For each invocation create an isolated temporary data root. Force child
environment values: `AUTOCURE_DATA_ROOT` to that root, `DB_TYPE=sqlite`,
`AI_PROVIDER=mock`, `ENABLE_EMAIL_NOTIFICATIONS=false`, `GIT_PULL_INTERVAL=0`,
`PYTHON_DOTENV_DISABLED=1`, `PYTHONDONTWRITEBYTECODE=1`, `GITHUB_TOKEN=` and
`GITHUB_WEBHOOK_SECRET=`. Do not print environment values or credentials.
Set `SERVER_HOST=127.0.0.1` and `SERVER_PORT=9292` for a deterministic preflight.
Do not claim this is an OS sandbox or a network-isolation boundary.

Write each step's merged stdout/stderr directly to its own UTF-8-readable log
in the artifact directory, not an unbounded in-memory capture. Print step names,
results and log paths to the console. Continue independent steps after a failure
so the aggregate is useful; return 0 only if every step returns 0. Represent a
missing executable as failed (exit 127), not skipped/passed. Do not implement a
second process-tree timeout engine: tests own their children, and CI bounds the
whole disposable job. On `KeyboardInterrupt`, record interrupted state and
return 130 without starting remaining steps.

Always write `verification.json` for a started run, including schema version 1,
suite, UTC start/end timestamps, platform, selected Python executable/version,
installed package versions, aggregate status, and step objects with name,
argument list, log path, exit code and status. Do not record the environment.
Failure to write the report or create its directory must return nonzero. Logs,
XML and JSON are generated artifacts under already-ignored `test-results/`;
never commit them or overwrite historical tracked XML reports at repository root.

## Exact file ownership and changes

| Owner | File allowlist | Changes |
| --- | --- | --- |
| A — Runner | `scripts/verify.py`, `tests/test_verification_runner.py` | Implement the contract and mocked orchestration tests; no application imports in runner |
| B — Dependencies / CI | `requirements/py312.txt`, `requirements/healing.txt`, `.github/workflows/verify.yml` | Freeze the provided Phase 0 environment; pin Linux uvloop; add workflow below |
| Lead | `README.md`, `docs/VALIDATION_SYSTEM.md`, `docs/DEVELOPMENT.md`, `docs/development/PHASE_1.md`, `docs/development/STATUS.md` | Setup and results, review resolutions, integration |

The Phase 0 full environment executable is available to the dependency owner at
`C:\Users\mihir\AppData\Local\Temp\3\opencode\ac-py312\Scripts\python.exe`.
Do not use the system Python 3.14 to produce the full constraints. Shared-core
files, existing test cases, `requirements.txt`, `.agents` pointers and lockfiles
for Node are outside the write allowlist. Ask the lead to amend/review the spec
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
path-with-spaces artifacts, forced offline configuration, no install commands,
successful and failing aggregate exit, missing executable, interrupt behavior,
JSON/log metadata and report-write errors. Ensure failure cannot be reported as
passed. Test invocation planning from outside the repository and invalid CLI
suite selection. Existing assertions remain unchanged.

## Integration and acceptance

After implementation and read-only diff review:

1. Create a new empty Windows Python 3.12 environment, install full inputs with
   constraints, run `pip check`, then `python scripts/verify.py --suite all`.
   Expect the 389 baseline tests plus new runner tests, the existing one skip,
   and all 3 Node client tests. Investigate any change to baseline behavior.
2. Create a new empty Windows Python 3.14 environment, install only healing
   inputs, then run the healing lane. Expect 165 passed, 1 Linux-only skip.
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
