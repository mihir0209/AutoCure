# Development and repeatable verification

Use a disposable environment with trusted source. These tests run Python, Git
and Node processes as your user; they are not a sandbox for untrusted projects.
The [development roadmap](development/ROADMAP.md) records the protected behavior
and the separate authorization needed for live external checks or publication.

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

## Updating the pinned versions

Resolve root `requirements.txt` in a new empty Python 3.12 environment. Capture
`pip freeze`, review every changed version and retain the Linux-only constraint.
Do not freeze an environment containing unrelated tools. Update the exact
healing inputs when their selected versions change. Repeat both fresh installs,
the full and focused lanes, Node tests and available Linux executions. Review
dependency changes separately from application fixes and record any unexecuted
platform checks. Do not silently refresh versions inside the verification runner.
