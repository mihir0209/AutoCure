# Development status

Owner approval: full roadmap, phase by phase, 2026-12-22. No-push hold remains.

| Phase | State | Evidence / next action |
| --- | --- | --- |
| 0 | Complete | [Baseline and review decisions](PHASE_0.md): 389 Python passed, 1 skip; 3 Node passed; history intact |
| 1 | Complete locally; hosted CI pending | [Initial Windows results](PHASE_1.md#integration-results--2026-12-22): full 438 passed/1 skip; healing 165 passed/1 skip; Node 3 passed. [Linux reruns](PHASE_2.md#linux-evidence) during Phase 2. |
| 2 | Complete locally | [Integration evidence](PHASE_2.md#post-review-gate): all five lanes passed on Windows and Linux. Full Python: 473 passed/1 skip and 474 passed respectively; healing 165 passed/1 skip and 166 passed; Node 3 passed on each. |
| 3 | Complete locally | [Container evidence](PHASE_3.md#post-review-gate): 61 Compose steps on Ubuntu, including image inputs, readiness termination, persistence and cleanup. Full Python: Windows 574 passed/4 Linux-only skips, Ubuntu 578 passed; Node 3 passed on each. |
| 4 | Complete locally | [Provider and mail evidence](PHASE_4.md#post-review-gate): all seven integration lanes passed on both hosts. Full Python: Windows 890 passed/4 Linux-only skips, Ubuntu 894 passed; Node 3 passed on each. |
| 5 | Complete locally | [Operations results](PHASE_5.md#object-verification-results--2026-12-23) and [runbook](../OPERATIONS.md): 466 focused passes/1 Linux-only skip on Windows, 467 passes on Ubuntu. Recovery, reconciliation, workload and Redis passed on both. |
| 6 | Complete locally | [Independent candidate validation](PHASE_6.md): candidate `5682d54` on Windows and Ubuntu; full 1190 passed/4 Linux-only skips + 6 known warnings and 1194 passed; healing 165 passed/1 skip and 166 passed; Node 3 each; all ten integration lanes, 61 Compose steps, cleanup and 12-mutation checker challenge passed. |

Starting code revision: `738b03f7390e1eea606ce19492a00f826f8744c6`.
Phase 0 documentation commit: `9ae2170`.
Phase 1 dependency and verification commits: `f82d0a3`, `6fb4715`.
Phase 2 integration commit: `d9e7faa`.
Phase 3 container commit: `3a9d850`.
Phase 4 provider and mail commit: `39bed81`.
Phase 5 implementation commit: `f8ae070`.
Phase 6 candidate commit: `5682d54` (tree `c05b57162a9ea083575e68054b8028375a33afdf`).
No hosted CI run or hosted publication is authorized or claimed.
Node `ws` was updated to 8.23.0 after fresh installation exposed advisories in
the former lock. All service data and Git remotes for these checks were local
and disposable. The release-candidate scope remains trusted-local; post-H6
hardening H1-H6 are committed locally (latest H6 `a689b8e`), H7
cross-worker registration/checkout synchronization is committed locally
(`9ee1ded`) per [H7_DISTRIBUTED_STATE](H7_DISTRIBUTED_STATE.md), H8 durable
non-publication jobs are committed locally (`42ee5e4`) per
[H8_DURABLE_JOBS](H8_DURABLE_JOBS.md), H9 security residuals are committed
locally (`ab09236`) per [H9_SECURITY_RESIDUALS](H9_SECURITY_RESIDUALS.md): production
`/ws/logs/{user_id}` requires session auth, visible service ownership, same-host
Origin and token-hash socket revocation, while production logout is a
CSRF-protected `POST /logout` form (GET 405). H9 verification artifacts:
[full](../../test-results/verification/20261229T172211.296302Z-525046f530e2486fa0776e37df8aa263/verification.json)
(1389 passed, 4 skipped, 9 warnings; Node 3 passed),
[healing](../../test-results/verification/20261229T172211.485930Z-77d534d03ac843188c408720316635d1/verification.json)
(165 passed, 1 skipped), and
[all 10 integration lanes](../../test-results/integration/20261229T173351Z-a046b763eaa64749b5b89b1f33144631/integration.json).
H10 adds admin-only, hash-only service ingestion tokens with serialized
SQLite/PostgreSQL mutations and Python/Node client Bearer support; it is
committed locally as `74acc37`. Its verification artifacts are
[full](../../test-results/verification/20261230T002732.355727Z-661f8e7cddf549c9844c03e48177633b/verification.json)
(1404 passed, 4 skipped, 9 warnings; Node 4 passed),
[healing](../../test-results/verification/20261230T003900.725923Z-442c6c62b73e46379c74dc0757b3ec4d/verification.json)
(165 passed, 1 skipped), and
[all 10 integration lanes](../../test-results/integration/20261230T005146Z-fe29a6fe61484364a52eaf8e1fbeab35/integration.json).
H11 adds cross-worker Redis live service-socket leases (claim/renew/guarded
restore, replacement close events, heartbeat/graceful shutdown), durable
full-entry service log lists with ordered clears and sticky failure fallback,
and aggregated Redis connection snapshots; it is committed locally as `f216363`.
Its verification artifacts are
[full](../../test-results/verification/20261230T052045.606177Z-f879ae80392c4c8c8e1cfe4154454a8a/verification.json)
(1421 passed, 4 skipped, 9 warnings; Node 4 passed),
[healing](../../test-results/verification/20261230T053218.528063Z-20df85e43bae4cb8bd9beed75f9b3f89/verification.json)
(165 passed, 1 skipped), and
[all 10 integration lanes](../../test-results/integration/20261230T054207Z-771dffd45f7340e09eac3498726d9080/integration.json).
No hosted CI or hosted publication is authorized or claimed.
