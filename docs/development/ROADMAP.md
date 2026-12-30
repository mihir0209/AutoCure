# Release-candidate development plan

The owner approved Phases 0–6 on 2026-12-22 and asked for phase-by-phase execution.
This plan builds on local commit `738b03f7390e1eea606ce19492a00f826f8744c6`.
It targets a repeatable **trusted-local, single-worker** release candidate, not
an internet-facing production deployment. The access-control and token-storage
limitations in the [README](../../README.md) still apply.

## Gates

| Phase | Deliverable | Required evidence |
| --- | --- | --- |
| 0 — Baseline | Environment, invariants, review decisions | Exact local revision, Python and Node results, accessible review standards |
| 1 — Verification | Pinned verification dependencies, runner, CI configuration | Fresh Windows installs, full Python and Node suites, focused Python 3.14 suite; hosted CI reported separately |
| 2 — Integration | Repeatable database, Redis, client, dashboard and local-Git scenarios | Explicit real-service tests distinct from the offline suite; artifacts and failure cases |
| 3 — Containers | Build, readiness, persistence and shutdown checks | Disposable Compose project; fresh and existing-volume scenarios; runtime execution required |
| 4 — Providers | Provider contracts and local SMTP/Git checks | Deterministic responses, retry/error cases, local SMTP sink, local bare Git remotes |
| 5 — Operations | Recovery and bounded single-worker workloads | Defined workload and thresholds; interrupted healing/publication, backup/restore and dependency-loss evidence |
| 6 — Candidate review | Independent exact-revision validation | Integrated report, resolved serious findings, explicit deferred checks and clean local commits |

Each phase gets an implementation-ready specification before code changes.
Specifications use the recovered EGM feature, implementation-readiness and
zoom-out standards described in [Phase 0](PHASE_0.md). A fresh-context reviewer
must scrutinize new architecture and task boundaries before implementation.
Reviews are read-only; the lead records and resolves findings.

## Protected behavior

- CLI healing is single-file and transactional. Default and `--check` restore
  exact source bytes; only `--apply` can retain a verified candidate.
- Automatic pytest verification needs matching failure evidence and the same
  executed tests passing afterward. Unsupported or ambiguous edits are rejected.
- Streamed analysis produces proposals, not working-tree edits or pushes.
- Publication is explicit, registration-bound, and creates a new review ref.
  It must preserve the base branch and unrelated checkout work.
- Mock analysis and unexecuted suggested tests remain labeled as such.
- SQLite and PostgreSQL remain supported. H5/H6 make auth sessions, publication
  locks/jobs and publication recovery durable/multi-worker-aware; H7 converges
  registrations, owners and checkouts across workers; H8 extends durable
  outbox/recovery to analysis, review, clone/sync and periodic-pull jobs; H11
  adds Redis global live service-socket leases and durable log buffers with
  aggregated connection/log APIs when Redis is active (dashboard sockets/local
  fallback remain local); H9 secures
  production service-ingestion sockets with session/ownership/Origin checks and
  token-hash revocation, and requires a CSRF-protected POST logout; H10 adds
  admin-only hash-only `acs_` service tokens and Python/Node Bearer support; H11
  adds Redis live service-socket leases and durable service log buffers (see
  architecture/operations limits).
- Experimental healers remain explicit imports; cascading previews stay read-only.

## Delegation and integration

Use at most four active children. Assign exact file ownership and acceptance
commands. Shared entry points, schemas and configuration have one integration
owner. Tests use unique temporary data directories, ports and repository remotes;
they must not reuse a developer database or real service credentials. Reviewers
start with fresh context. Implementers cannot approve their own changes.

The lead integrates and tests each bounded change before committing. Re-review
material design changes, not just the original specification. Record pass/fail,
versions, skipped/deferred checks and commit IDs in [STATUS](STATUS.md).

## External-action boundary

**Do not push AutoCure or a test branch to a hosted remote.** Do not pull, merge
or rebase the 17 excluded achievement commits back into local `main`. Hosted CI
cannot be marked passed until separately authorized publication permits a run.

Default external integration tests use synthetic source, provider stubs, a
loopback SMTP sink and disposable local Git remotes. No real provider charge,
source upload, email recipient, live mutation/replay or hosted branch creation
is authorized by the roadmap alone. Those checks require separate opt-in and
are listed as deferred rather than silently counted as passes. Test recovery
with local substitutes before enabling any live external check.

Container execution needs an available runtime. Device checks need an available
physical or supported virtual device. Static configuration review is not a
substitute for either. A blocked external gate does not prevent preparing its
test harness, but the affected phase cannot claim full execution coverage.

## Alternatives and limits

- Feature expansion now was rejected because temporary verification harnesses
  were lost and dependency resolution drifted. Repeatable gates come first.
- Immediate multi-worker support was rejected: it would change job/socket/ref
  coordination and requires a separate architecture proposal.
- A production-hardening claim was rejected: this cycle does not close all
  authentication, default-account or token-storage boundaries.
- Updating from `origin/main` to run CI was rejected: it would reintroduce the
  intentionally removed history and violate the publication hold.
