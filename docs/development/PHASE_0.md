# Phase 0 — Baseline and governance

Date: 2026-12-22. Input revision:
`738b03f7390e1eea606ce19492a00f826f8744c6` on local `main`.
No application source changed in this phase.

## Baseline evidence

The working tree was clean at entry. The local branch was 12 commits ahead and
17 behind the recorded `origin/main`; this divergence is intentional. No fetch,
pull, merge, rebase or push was needed.

| Check | Observed result |
| --- | --- |
| Windows Python 3.12.10, newly created isolated environment, `pip install -r requirements.txt` | Installed successfully |
| `python quickstart.py --check` in that environment | Passed: loopback, SQLite, mock AI; preflight only, not service readiness |
| `python -B -m pytest -q --tb=short --show-capture=no -p no:cacheprovider` | 389 passed, 1 Linux-only skip, 6 known Tree-sitter deprecation warnings; 335.30 seconds |
| Node 24.22.1 / npm 11.19.1, `npm test` | 3 passed |
| `git diff --check` | Passed |
| History guard against base `57d5435f82f31ebb1a3c9c789501ff75c4894f32` and excluded tip `4de19cbb62126a63f5a97dec3426890221f056ee` | All 17 excluded commits absent from ancestry; all 100 excluded module/test paths absent; all pre-batch tracked paths retained |

The official Python Software Foundation Python 3.12.10 package was installed
for this user through WinGet. Python 3.14.10 remains installed and is still the
system default. The baseline used an explicit Python 3.12 executable in an
isolated environment; installing packages into the system interpreter was not
necessary. This phase does not establish repeatable Python resolution: the
existing requirements are mostly lower bounds. Phase 1 addresses that gap.

## Review materials recovered

Git records `.agents/resources`, `.agents/skills` and `.agents/agents` as
symlinks. In this Windows checkout they are ordinary files pointing to an
unavailable `/data/home/elephant-goldfish-model` installation. The harness also
could not load `egm_review_loop`. Neither the pointers nor harness settings were
overwritten.

The matching upstream project is
[google/elephant-goldfish-model](https://github.com/google/elephant-goldfish-model).
Its standards, persona files and review instructions were fetched into a
separate checkout at exact revision
`636786c9706f999006deaf9d729e50580b3ae885` and read directly. The applicable
standards are:

- `resources/document_standards/feature-spec-standard.md`
- `resources/document_standards/implementation-readiness-standard.md`
- `resources/document_standards/zoom-out-standard.md`
- `resources/execution_instructions.md`

Resolve these paths from that checkout's root and pass their absolute paths to
reviewers. Do not resolve bundled files against AutoCure's broken pointers.
To recover the same sources elsewhere, clone the upstream repository into a
separate tools directory, check out the recorded revision, and read the above
files plus the persona under `agents/`. Do not execute an installer or change
global plugin settings as part of reading the standards.

This is **manual use of the pinned upstream standards with isolated reviewers**,
not a claim that all five named harness skills or a full EGM plugin were
installed. The local pointer portability issue remains visible; reading the
recovered standards allows reviewed specifications without inventing a waiver.

## Fresh-context review and resolutions

Two read-only agents independently examined the roadmap and prerequisites.
Their findings resulted in the following bounded execution decisions:

1. **Missing standards:** recovered pinned upstream documents as above; never
   claim the unavailable local skills were loaded.
2. **Hosted Git conflicts with no-push:** keep publication tests on local bare
   remotes; real hosted branch creation remains separately authorized.
3. **CI is not currently hosted:** prepare and locally validate workflows, but
   report hosted execution as not run until publication is authorized.
4. **Dependency drift and runtime ambiguity:** Phase 1 defines pinned Python
   verification resolution and a Windows/Linux Python 3.12 matrix, plus a
   separate focused Python 3.14 healing lane and Node 24 client lane.
5. **Offline fixtures are not integration evidence:** Phase 2 must distinguish
   real PostgreSQL/Redis/client/browser checks from mocked SQLite tests.
6. **Liveness is not readiness:** Phase 3 must test actual dependency operations,
   startup ordering and both fresh and existing persistent state.
7. **Crash recovery and backups need explicit evidence:** Phase 5 must include
   database-plus-report-file recovery and interrupted publication reconciliation,
   not promise durable background jobs that do not exist.
8. **Side effects and deployment scope:** synthetic data and local substitutes
   by default; trusted-local, single-worker candidate only. No production claim.
9. **Parallel-agent interference:** exact file ownership and unique temporary
   resources; serialize shared-core changes and keep secrets out of task briefs.

## Remaining environment limits

No Docker, Podman or nerdctl command was available. Linux execution, PostgreSQL,
Redis, hosted CI, live AI, SMTP delivery, hosted Git publication and physical
phones were not exercised by this new baseline. Previous stabilization results
are historical evidence, not fresh executions. `wsl --list --quiet` reported
that Windows Subsystem for Linux is not installed; no system feature was enabled.

## Exit decision

Baseline restored and matched; protected history intact; standards accessible
at a pinned source; review objections bounded in the [roadmap](ROADMAP.md).
Proceed to a separately reviewed [Phase 1 specification](PHASE_1.md). External
execution gates remain explicitly deferred, not passed.
