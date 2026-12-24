# Phase 6 — Independent candidate validation

Status: **complete locally for the trusted-local, single-worker release
candidate**. No push, hosted CI run, deployment or production-readiness claim
is part of this result. The final evidence-only documentation commit does not
change the validated candidate.

## Candidate and invariants

- Candidate implementation commit: `5682d541485e6fc532983968eaaf1dffb93ffc83`
- Candidate tree: `c05b57162a9ea083575e68054b8028375a33afdf`
- Sole candidate parent: Phase 5 commit
  `f8ae070d1b8d43082f88f1d34f89aa3fea07db75`
- Common ancestor with excluded history:
  `57d5435f82f31ebb1a3c9c789501ff75c4894f32`
- Excluded tip: `4de19cbb62126a63f5a97dec3426890221f056ee`

The guard confirmed that all 17 excluded commits and 100 excluded source/test
paths (83 source modules and 17 tests) are absent, all 162 baseline tracked
paths remain, no excluded path is present, the local `origin/main` tracking ref
is unchanged, the history has no connectivity errors, and the candidate passes
whitespace and 99 local documentation link checks. The final staged evidence
delta is limited to `docs/development/PHASE_6.md` and
`docs/development/STATUS.md`.

The candidate preserves the [roadmap](ROADMAP.md) protected behavior: reviewed
healing is single-file and transactional; default and `--check` restore source,
and only `--apply` may retain a verified candidate with matching pytest failure
evidence and the same executed tests passing; analysis is proposal-only;
publication is explicit, registration-bound, creates a new review branch and
preserves checkout/base work; mock results and unexecuted suggested tests stay
labeled; constrained AST transformations and explicit experimental imports
remain; streamed previews remain read-only.

## Candidate fixture corrections and sensitivity

The earlier candidate was
`f8ae070d1b8d43082f88f1d34f89aa3fea07db75` with tree
`83a8ae6db1fec0aa05fc5b7b3846dfcad1ada571`. Its two Windows attempts failed
during combined integration. The independent wrong-call diagnosis was not
established from historical records. Two verification-fixture defects were
identified as credible causes of the observed races: publishing the child
server port before Uvicorn startup completed, and replacing the reports table
asynchronously while observing the terminal publication result. The bounded
correction was independently reviewed and changed only:

- `integration/serve.py`: publish the port marker atomically only after startup
  completed and while the server was still running.
- `integration/browser.py`: close the dialog, reload the authenticated Reports
  page, reject redirects/non-OK/wrong URLs, then observe the persisted terminal
  row and reopen changes by keyboard.
- `tests/test_integration_runner.py` and
  `tests/test_browser_publication.py`: regression coverage for both cases.

The correction is candidate commit `5682d541...` with the same tree as above.
The 20 new regression IDs failed on the old fixture (20 failures, 0 passes)
and passed on the corrected fixture (20 passes, 0 failures, 0 skips), with
matching test IDs. The isolated comparison is
`test-results/phase6/diagnostics/sensitivity/comparison.json` (SHA-256
`002f8640ea0621b37b792939efa2466aaea536fece8d372a9b2526df7ae8bd58`).
The corrected Windows diagnostic suite passed all six steps (326 focused
pytest cases plus two browser, two workload and one operations run); its
summary is `test-results/phase6/diagnostics/corrected/summary.json` (SHA-256
`738a3d11ae7da75dac7eff1541ddfb480eb56f633881ba6d1875f30ba402128d`).
Each corrected browser diagnostic had two apply POSTs and eight distinct
screenshots. These diagnostics are supporting sensitivity evidence only and
are excluded from release certification.

## Excluded attempts and diagnostics

No failed or superseded attempt contributes to the accepted result. All remain
unchanged under `test-results/phase6/diagnostics/exclusions.json` (SHA-256
`3d1e5422224007c9460ba1471ac3475103b71dabf81a7558917001d0b82ab1a7`), which
records the SHA-256 of every file in the five excluded attempts and associated
diagnostics.

| Attempt | Host | Observation | Disposition |
| --- | --- | --- | --- |
| `test-results/phase6/rc1` | Windows | Unsealed manifest. PostgreSQL blocked on a missing `initdb.exe`; operations recorded `TimeoutError` at `duplicate` after 44.359 s with one reconciled row, zero retries and no `duplicate_status`. | Excluded |
| `test-results/phase6/rc2` | Windows | Unsealed manifest. Browser timed out observing the reopened proposal (six screenshots and one apply POST); workload recorded `TimeoutError` at `prepare` after 7.156 s with no measurements. | Excluded |
| `test-results/vm/ac6rc1/test-results/phase6/rc1` | Ubuntu | Sealed 89-file attempt on the earlier candidate; full, healing, Node, all ten lanes and 61 Compose steps passed. It was accepted only by the standalone checker for the earlier candidate. | Superseded and excluded |
| `test-results/phase6/rc3` | Windows | Unsealed manifest. The restarted PostgreSQL scenario application missed its 35-second readiness deadline during integration; 9/10 lanes passed and the worker tree stopped. | Excluded |
| `test-results/vm/ac6rc3/test-results/phase6/rc3` | Ubuntu | Unsealed manifest. Compose `seed-up` exited 1 after 239.043 s because the application became unhealthy; zero completed cycles and the in-attempt cleanup criterion was not reached. | Excluded |

Recorded manifest SHA-256 values for those attempts are respectively:

- Windows `rc1` `run.json`:
  `05f13e6a3e127290b77aa0915bf54be537b52a062c2c9f1ffa9e3c07022dcd2c`;
  integration manifest:
  `127745117d60ba4cf2caf5c25fe72efb38f1bafcdc1789e1cab440b367831df7`.
- Windows `rc2` `run.json`:
  `eac7a177156881c551cddbfc158a5e433ff52ea6a792a4b88e9a54f6d56f5f57`;
  integration manifest:
  `c8471aa6c9a0d4b5f4c077482886991d89708922ba0456d41c8e5ae453c498a0`.
- Ubuntu `ac6rc1` `run.json`:
  `9a5782caa7923c4bbc87919dc6f0023d5a416d392754d9f767030b22a6c7e13d`.
- Windows `rc3` `run.json`:
  `1672d5878997c2b2d8d562b61b5d58a39c2e363856e961afdf4e82dbc2256bfe`;
  integration manifest:
  `994b8a3d039896584d5ee3b644f56b0162746e1fafe7ceb7d4d05232a27e7545`.
- Ubuntu `ac6rc3` `run.json`:
  `ef5f852fb337918e3ae8fcd9a841394ebd1e1e2eebed518516b30e8cb06ecf1d`;
  containers manifest:
  `1b5b4b236f8eba5599e173c7192fea80670bc5a29b9109faf1c04bf12acbd325`.

After the Windows `rc1` dependency failure, all 1,573 PostgreSQL files were
restored from `ac-pg16.jar` (SHA-256
`f9244f7a47415f8b777b6113b59209033de598965340926d992a70dcf3f557ad`); every
file byte and executable version 16.16 matched and the archive remained intact
after a real server run. A standalone Windows operations diagnostic then passed
(`test-results/phase6/diagnostics/operations/20261223T050624Z-9c360736a5a64e4b9059f701967ac3ed/integration.json`,
SHA-256
`f84f4875d55e7c87676c2d41cd47e1c152ed89159ef90159659b233d25c1dc87`);
it has no independent revision binding and is not counted as a release attempt.

Both `rc3` attempts ran simultaneously on the same four-logical-processor
host from approximately 06:32:45 to 06:39:03 UTC on 2026-12-23. An independent
read-only failure disposition returned **READY** for excluding both attempts
and running one complete, strictly serialized rerun per platform on the same
unchanged candidate, tools and deadlines. The cause of both deadline failures
remains unproven; no code or deadline change was made. Preserved `rc3`
diagnostics include partial project-filtered Docker history at
`test-results/phase6/diagnostics/ubuntu-rc3/events.json` (SHA-256
`a23d27a93625f8aa3ddfe32a7f327c0ce298e293c91173eff6ef5e3de5367d57`) and the
guest post-failure inspection at
`test-results/phase6/diagnostics/ubuntu-rc3/post-failure-cleanup.json`
(SHA-256 `325b5d93217e73404470a01de351da5de86d79d9c6e99355d1664c597389c93b`);
they are diagnostic only. The disposition records are
`test-results/phase6/diagnostics/rc3-disposition/windows.json` (SHA-256
`79be143c84a4044fbd3202f721b0b1cf88c593676fbc506cf602cbc19d6b37ef`) and
`test-results/phase6/diagnostics/rc3-disposition/ubuntu.json` (SHA-256
`ba2bd8587295e67257ca15c79252ccdc8676573e758ab97efc5a3bda5fb0cca1`).

## Accepted final attempts

Both final attempts use fresh directories, fresh application data and
fresh services. Windows finished at `2026-12-23T07:13:06.329793+00:00`;
Ubuntu began at `2026-12-23T07:15:14.379146+00:00`, 128 seconds later, so the
heavy suites were strictly serialized.

- Windows attempt: `test-results/phase6/rc4`, sealed `run.json` SHA-256
  `b9c21693981ae999401bc112aeace0df931919ced13f78f9e04a10f76fc5061e`,
  67 recorded artifact files and verified hashes.
- Ubuntu attempt:
  `test-results/vm/ac6rc4/test-results/phase6/rc4`, sealed `run.json`
  SHA-256
  `f2899a68124670232d1d7482f92fe7c909f17e0d18c2ca211d35aa2e5271291a`,
  89 recorded artifact files and verified hashes; the original guest
  transfer and `test-results/vm/ac6rc4/transfer.json` matched all 90 archived
  files and the exact commit/tree.

Both checkouts were clean at the exact candidate commit and tree before and
after execution. Both ran `git fsck --connectivity-only --no-dangling`; Ubuntu
used a reconstructed shallow one-commit index whose `write-tree` matched the
candidate tree. All execution helpers were unchanged and their hashes matched
the sealed manifests.

Evidence receipt:
`test-results/phase6/inspection/rc4/inspection.json` SHA-256
`6ca9454b405a4a85c103ce1fbf9581c64bfd473d3b339e8f458186648b2ff95c`.
Its `guard`, `release` and `challenge` steps exited 0. The checker accepted one
unchanged Ubuntu evidence copy and independently rejected all 12 mutations
(nine required: wrong revision, missing case, duplicate case, missing
lifecycle, unexpected crash, excess latency, absent inspection, extra
container and stale digest; three supplemental: stale report, reordered start
and copied server log). No mutation was accepted and the accepted attempts
were not modified.

### Tool and package inventory

| Item | Windows | Ubuntu 24.04.5 guest |
| --- | --- | --- |
| Platform | `Windows-2025Server-10.0.26100-SP0` | `Linux-6.8.0-155-generic-x86_64-with-glibc2.39` |
| Git | `git version 2.56.0.windows.2` | `git version 2.43.0` |
| Node / npm | `v24.22.1` / `11.19.1` | `v24.22.1` / `11.19.1` |
| Root `ws` | `8.23.0` | `8.23.0` |
| Full Python | `3.12.10`, 92 packages, pip `25.0.1`, pytest `9.2.0` | `3.12.16`, 92 packages, pip `26.3.1`, pytest `9.2.0` |
| Healing Python | `3.14.10`, 15 packages, pip `26.2.2`, pytest `9.2.0` | `3.14.11`, 14 packages, pip `26.3.1`, pytest `9.2.0` |
| Integration Python | `3.12.10`, 94 packages, pip `25.0.1`, pytest `9.2.0`, Playwright `1.66.1` | `3.12.16`, 94 packages, pip `26.3.1`, pytest `9.2.0`, Playwright `1.66.1` |
| Services/browser | PostgreSQL 16.16; Redis 7.4.11; Chromium `161.0.8219.4` | PostgreSQL 16.16; Redis 7.4.11; Compose Engine 29.1.3, Compose 2.40.3, Buildx 0.30.1; Chromium `161.0.8219.4` |

Both `npm ci --offline --no-audit --no-fund` installs matched the frozen root
lock (1 package) and integration lock (114 packages), including integrity and
resolved versions and `ws@8.23.0`. `pip check` passed in all three environments.
Normalized inventory versions matched the pinned constraints with no
mismatches; only allowed platform-specific package differences were absent.
No unrecorded environment repairs occurred during the attempts.

### Offline suites and JUnit reconciliation

| Suite | Windows | Ubuntu |
| --- | --- | --- |
| Full Python 3.12 | 1190 passed, 4 skipped, 6 warnings, 586.02 s | 1194 passed, 0 skipped, 6 warnings, 239.14 s |
| Healing Python 3.14 | 165 passed, 1 skipped, 0 warnings, 284.61 s | 166 passed, 0 skipped, 0 warnings, 130.11 s |
| Node client | 3 passed | 3 passed |

Independent collection on each checkout found 1,194 full cases in 62 files
and 166 healing cases in six files. Every JUnit `classname/name` pair matched
its collection exactly on both hosts, including parametrization; all case IDs
and skip identities agree across hosts. Healing's 166 case IDs are a subset of
the full 1,194. The 20 correction cases were added to full; all prior cases
were retained. The six known Tree-sitter warnings are `Language(path, name) is
deprecated. Use Language(ptr, name) instead.` Allowed Windows skips are the
four documented Linux-only cases: Linux timer interruption, Linux container
probe termination, and the two Linux Docker CLI supervisor cases; healing
skips only the Linux timer interruption case. The equivalent Ubuntu healing
skip is absent because all 166 passed.

Recorded suite manifests are relative to each accepted attempt root:
Windows `full/20261223T065017.175148Z-f86b6456419349efa76e9456c7184996/verification.json`
(SHA-256
`16d7efe254db79165f9ed5f49ce59aabdffd04d6a70945150cc09255fd184a9e`),
`healing/20261223T070021.461781Z-0d02ae07a3fd4e9a97031637c24fb9c1/verification.json`
(SHA-256
`7c01a19c9ab464343e367f3162eaf0cf492e9ee94d818f1e2e30a0f449097059`),
`all/20261223T070512Z-a50343f090ac4b20922538f05880a8ac/integration.json`
(SHA-256
`b011b5fbf3a21fb3b77ba1e9d6d7b2e50a83207c3cd058d26d1101aeb5c4935d`);
Ubuntu `full/20261223T071542.341271Z-19cf53f06bea43e78e354a3199904ade/verification.json`
(SHA-256
`df81f195fbec7d4e7f0ece988520abed0431bf3e7a0d69685b20bc54ccf21eb1`),
`healing/20261223T071946.462165Z-fcfe4f49f54b47fc8f32cfa7d484dd8c/verification.json`
(SHA-256
`faee590b91cb9c19495d7d40c9bfc082cdaeef41ceae35d665f215ea2f6fec3a`),
`all/20261223T072158Z-09095b86ea204d93ba067c0cac30676c/integration.json`
(SHA-256
`c4df5568f1d57894dd5fa11c67fe2a839b70f99aaee5fe5a53d036c9c04ac2f4`).

### Combined integration

Both hosts passed all ten lanes in exact order: `sqlite`, `postgres`, `redis`,
`clients`, `browser`, `providers`, `smtp`, `recovery`, `operations`,
`workload`. Every worker stopped its process tree, every lane produced a
passing completion, and no verifier scratch directory remained.

- SQLite, PostgreSQL and Redis each completed three supervised server
  lifecycles, including the first restart and duplicate rejection; clients had
  one lifecycle and browser two. Across each attempt there were 17 matching
  application server logs, 16 clean shutdown markers and the one identified
  deliberate `operations` server exit 74.
- Database lanes verified migrations/reinitialization, persisted report
  readback and exact reviewed branch bytes after the first restart, and
  duplicate rejection with preserved checkout/backend rows after the second.
  The restore/reconciliation and branch checks passed on both hosts.
- Recovery exit 73, lease exclusion, exact original/candidate SHA-256, byte and
  mode restoration and subsequent rollback passed (`recovery` facts on both
  hosts). The `operations` drill had 41 backup files and created commit
  `09a9303d533fc9a5c89593cf59ab7244ce4cd8ac` on Windows; 43 backup files and
  commit `a6109fb55ca2705d736586ee373ce7da91f55c7c` on Ubuntu. Both recorded
  crash exit 74, verified restore, zero publication retries, one reconciled
  row and duplicate HTTP 409.
- Workloads measured 400 ordered events, ten healthy probes and two separately
  routed analyses on each host. Windows: info 0.312 s, slowest probe 0.109 s,
  analyses 0.406 s. Ubuntu: info 0.302 s, slowest probe 0.069 s, analyses
  0.260 s. All are within the 30 s, 5 s/probe and 45 s thresholds.
- Providers recorded 39 HTTP requests and 39 audited connections, including
  retry/429/503/200 and exhausted/401/307/malformed rejection cases, with Git
  unchanged. SMTP recorded five connections, five audited and one accepted
  message, plus disabled, missing-credential, TLS refusal, untrusted TLS,
  AUTH refusal and DATA refusal cases. Both used only local loopback peers.
- Browser passed three widths (320, 768, 1440), eight distinct PNGs per run,
  failed publication then explicit retry, verified branch contents and exactly
  two successful apply POSTs. On the second server the observed report/action
  order was `GET /reports`, apply POST, `GET /reports`, retry POST, `GET
  /reports`, all HTTP 200; the first server contained none of those report
  actions. This supports persisted readback, not automatic dashboard WebSocket
  refresh or the Reports Refresh button.
- Redis verified authenticated owned startup, buffer/trim/TTL/clear/expiry,
  WebSocket and 429 activity, outage cache miss/fail-open rate/no_errors from
  both running and newly started apps, RDB restore, same-client reconnection
  and fresh writes. Outage response times were 2.00/0.00 s on Windows and
  0.00/0.00 s on Ubuntu, within 30 s.

### Ubuntu Compose evidence and cleanup

`scripts/verify_containers.py` passed all 61 steps in
`test-results/vm/ac6rc4/test-results/phase6/rc4/containers/ceccb5605e6f4b1e8d1c12f4f0bfe6aa/containers.json`
(SHA-256
`20f4beab745028e6934fc8118474bfe87db4d106a21b5956776e1557286ccf8b`).
The run covered image build/inputs, dependencies, intentional `badpg` and
`badredis` failures, readiness termination (`exit 143`), fresh-volume `seed`
and restored-volume `restore` cycles, and down/cleanup. Each cycle used a
distinct container ID while retaining the same application image
`sha256:eebc543f55870d8e759bc2f28defda4c9232726cdec2de12b8938c4436521558`
and report `b592f398f905` with matching HTML SHA-256
`b23441080059ffecb85ed1ab5bb4d8aaf72329f4fdf0fb2b0169ae472b705683`.
Seed ran on loopback port 32778 and restore on 32779; both application
containers exited 0. PostgreSQL used `postgres:16-alpine`
`sha256:e7642ac3...` and Redis `redis:7.4-alpine`
`sha256:7f7d30b7...`, with distinct IDs between cycles. All observed CLI trees
stopped, project cleanup had no errors, and the separate read-only cleanup
inspection at `test-results/vm/ac6rc4/test-results/phase6/rc4/cleanup.json`
(SHA-256
`325b5d93217e73404470a01de351da5de86d79d9c6e99355d1664c597389c93b`)
recorded zero containers, zero volumes, only the three default networks, the
three approved base images and zero `ac-compose-*`/`ac-integration-*`
scratch entries.

## Reviews and limits

Independent fresh-context failure review approved the serialized unchanged
rerun disposition. Independent implementation review returned **READY** for
candidate commit `5682d541485e6fc532983968eaaf1dffb93ffc83` and tree
`c05b57162a9ea083575e68054b8028375a33afdf` (recorded in the execution
handoff). A separate fresh evidence review covers this candidate, both sealed
`rc4` attempts, all excluded attempts and the staged two-file report tree;
its decision is kept in the handoff rather than asserted inside the reviewed
document.

Executed and accepted locally: exact-revision guard/history/link/whitespace
checks, full Python and Node suites, focused Python 3.14 healing, all ten
real-service/local-peer integration lanes on Windows and Ubuntu, Ubuntu
Docker Compose cycles and post-Compose daemon inspection, evidence receipt
verification and twelve-mutation checker challenge. Excluded attempts and
supporting diagnostics remain visible and are not counted.

Not executed or not claimed: no push, tag or merge; no hosted CI; no hosted
GitHub publication, live provider call, real email delivery, live
mutation/replay or physical-device check; no production access-control,
default-account or reversible-token hardening claim; no multi-worker
coordination, sustained capacity, power-loss recovery or PostgreSQL
point-in-time restore claim. Containers ran only in the disposable Ubuntu
x64 guest; Windows cannot run the four Linux-specific signal/Docker-supervisor
cases and does not run Compose. Hosted/live checks require separate
authorization and prerequisites. The disposable Ubuntu guest was retired after
evidence retrieval and all guest access keys/files were removed.
