# Phase 5 — Operations and recovery

Input: `39bed819000ee4ffc862882a0c2bb4bd71633daf` on local main. A fresh
read-only EGM review approved this plan before implementation. It requires
supervised process termination before touching data, separate recovery and
workspace paths, private raw logs and ordered checkpoints on failures.

## Decision and scope

Validate the trusted-local, single-worker operating envelope. Offline backup
with all writers stopped avoids coordinating an online snapshot across three
databases, Git and HTML files. Use SQLite for a real destructive restore drill
inside disposable scratch. Reuse the Phase 2 PostgreSQL and Redis lanes and
Phase 3 persistent volumes as separate evidence for those services. Do not
claim PostgreSQL point-in-time restore, multi-worker coordination, exactly-once
delivery, durable background jobs or capacity beyond the measured workload.
All inputs are synthetic. Keep production APIs, defaults and storage unchanged.

Automatic retries after a crash could publish twice, or overwrite an independent
edit that arrived after a patch was written. Prefer manual reconciliation with
independent comparisons and a retained copy. Rolling back an online database
alone would leave stale absolute report paths, checkouts and token state. A
timed, fixed workload gives a repeatable lower bound; sustained load testing on
this guest would confound machine capacity with application behavior.

Link an operations runbook covering startup, degraded states, failure diagnosis,
stopping writers and descendant processes, offline backup and dry-run restore
to an isolated copy. Preserve absolute report paths, database credentials and
bindings. Protect source, logs, snapshots and repository tokens. Document the
limits of power-loss recovery and the danger of deleting pending transaction
evidence. No changes to the recovery protocol or automatic retry after a crash.

## Ownership and drills for independent review

Each scenario exports synchronous `run(ctx) -> None` in an isolated worker,
240 s cap, no non-loopback network access or inherited configuration. Use
`integration.support` fixtures and `ctx.note` for counts and evidence, never
print private keys, passwords, credentials or raw Git commands. Use 15 s
timeouts for child/HTTP/WS/Git operations, 35 s for server startup, and bound
all waits. Preserve existing clean shutdown requirements except for the single
explicitly crashed test instance below.

The lead provides `integration.drill.Drill(ctx)` as a context manager. Each
owner wraps the **entire** scenario, including server shutdown, with it and
calls `drill.record(stage, **facts)` before risky steps and after outcomes.
Each call atomically updates `<lane>.json` with `lane`, `stage`, `status`
(`running`, `failed`, `passed`), monotonic `seconds` since entry, cumulative
`facts`, `stages` (ordered list of distinct stages reached) and `limits`
(`{"child_seconds":15}`, `{}`, `{"info_seconds":30,"health_seconds":5,"analysis_seconds":45}`
respectively); on failure retain the current stage and
observations. Restrict values to the fixed schema below. Write timings/counts
**before** checking them, including failed threshold measurements. No secret,
path or arbitrary exception message. Raise on missing or invalid evidence at
normal exit. The lead rechecks the terminal evidence in worker and runner
before accepting success. A timeout, kill, interrupted worker or artifact
failure can leave the last checkpoint incomplete or missing: fail the top-level
manifest, never infer success or reconstruct unobserved facts. Worker failures
before entering a drill remain visible through the terminal runner manifest.

Stage names and success facts (cumulative, exact keys, JSON booleans where
marked true/false, numeric durations in seconds):

- `recovery`: `prepare`, `crash`, `inspect`, `restore`, `rollback`, `complete`.
  `child_exit=73`, `tree_stopped=true`, `lease_blocked=true`, `original_sha256`
  and `candidate_sha256` (different lowercase 64 hex), `restored_sha256` equal
  to original, `mode_restored=true`, `rollback_verified=true`. Record the exit
  and stop flag before checking either. Child limit 15 seconds.
- `operations`: `seed`, `backup`, `restore`, `publish`, `observe`, `reconcile`,
  `duplicate`, `complete`. `backup_files` positive, `restore_verified=true`,
  `crash_log` (`server-` plus 12 lowercase hex plus `.log`), `crash_exit=74`,
  `crash_stopped=false` (graceful marker absent), `created_sha` (40 lowercase
  hex), `branch_verified=true`, `pending_verified=true`, `retry_calls=0`
  across both restarts, `reconciled_rows=1`, `duplicate_status=409`. Checkpoint
  crash code and log immediately on observing exit, before further checks.
  Exactly four server lifecycles: seed, restored crash, observation, final.
- `workload`: `prepare`, `info`, `analysis`, `complete`. `events=400`,
  `info_seconds` <=30, `health_seconds` (list of ten durations each <=5),
  `max_health_seconds` equal to max, `healthy=10`, `analysis_seconds` <=45,
  `report_ids` (two distinct 12 lowercase hex), `routing_verified=true`.
  Durations finite and nonnegative. Update after each group and probe.

Require the first stage on entry, then enforce all transitions in the given
order, no jumps or reversals. Owners may repeat a stage to record results and advance to
`complete` only after all checks and contexts closed. Test failure immediately
after the crash, missing shutdown evidence and excess latency offline, including
their retained stage, numeric observations and absence of successful completion.

1. `integration/recovery.py`: real `PatchTransaction` child over a private
   temporary workspace. Use known CRLF non-ASCII original bytes, record mode,
   run with separate TEMP/TMP/TMPDIR inside scratch, explicitly reset the
   worker's cached tempfile.tempdir to the same private directory before any
   transaction (including the parent-side lease check), capture snapshot, apply a
   compiled candidate, then simulate abrupt process loss with os._exit(73).
   Require the exact child code, expected manifest, hashes and snapshot bytes,
   candidate present, no descendants, blocked new workspace lease. Use
   `healing.test_runner.run_tests` inside the worker (15 s) for the crash child,
   with cwd the fresh worker root. In the isolated child explicitly set all
   three temp variables and `tempfile.tempdir` to the same known subdirectory
   of that root before touching the lease; the nested supervisor supplies its
   own environment. Before lease checks or restoration require exactly
   `completed-fail`, exit 73, `tree_stopped=True` and `error is None`. Test that
   uncertain cleanup prevents recovery and leaves the fixture and manifest
   untouched. Discard synthetic scratch only after outer supervision confirms
   the entire worker tree stopped. Fail closed
   on unknown target, edited post-crash content, mode, links or manifest mismatch.
   Model operator recovery only on this known fixture after all writers stop:
   restore original atomically from verified snapshot with a same-directory
   temporary file, flush/fsync, chmod, last source identity check and os.replace.
   Confirm expected target, manifest, mode, both hashes and fixture bytes before
   acting and reject any extra recovery files, symlinks, junctions or hardlinks.
   Check byte/mode equality,
   preserve recovery evidence outside the pending path, retake lease and prove
   normal rollback. Use separate `-I -B` invocation of the same module with an
   internal fixture mode, cwd private worker root, never accept arbitrary input
   paths. Specifically use sibling paths `ctx.root/workspace` for the transaction
   and `ctx.root/recovery-temp` for the temporary directory, never nest recovery
   under the workspace. Run `[sys.executable, '-I', '-B', str(Path(__file__).resolve()),
   '--crash-fixture']` with explicit absolute `sys.path` entries for the checkout
   and `src` in script mode, treating the private cwd as fixture root. Check
   expected fixture identity and contents before any replacement. Use
   `tests/test_recovery_drill.py` for refusal checks including
   modified source and snapshot. No new general purpose mutation command.
2. `integration/operations.py`, `integration/serve.py`, `integration/support.py`,
   `tests/test_operations_drill.py`: use `make_origin`, `Server`, `emit_python` and
   `workflow` checks. Register service, emit error, save login, HTML, proposal,
   checkout and database facts, stop. Snapshot complete private app tree with
   all writers closed. Verify bytes, file modes and exact tree membership using
   a per-file SHA-256 manifest. Use independent copies (no shared Git object
   hardlinks with origin; refuse symlinks and junctions). Reject a
   copy missing a report, checkout or Git object. Capture the reference manifest
   from the stopped original. Compare each of backup and restored trees against
   it independently **before** any SQLite or Git open or server start, so
   startup cannot repair a broken restore. Move the original aside, restore
   from backup at the original absolute path, verify SQLite integrity and rows in all three DBs,
   reopen server and verify login, registration, same proposal, HTML, checkout.
   Retain the original untouched in scratch. On any verification failure do
   not reopen or launch the app. Then exercise the actual Git publication
   boundary on a file-only remote.
   Interrupt after the exact review commit is created but before status can be
   recorded. Compare actual branch parent, changed paths, mode and reviewed
   bytes; never infer success from the name alone. Confirm restart with stale
   pending row, no automatic publication and unchanged origin. In the private
   integration server only, recognize a one-shot `control/crash-after-push`
   file containing the exact report ID. Before lifespan, wrap the service's
   `publish_fixes`: delegate once, on successful commit for the expected
   `autocure/fix-ID` record the SHA in `control/created`, flush and exit 74
   before returning. No production code changes. Use `Server` subclass in
   operations.py to create the flag before server import (e.g. via an explicit
   `Server` hook in `integration/support.py` called after control.mkdir),
   require agreed exit, marker, and absence of graceful `stopped`, always close
   HTTP and stop/wait on failure. Leave pre-Phase-5 lanes untouched.
   Record this server log filename, expected code, absence of graceful exit,
   created SHA, verified restore and reconciliation outcomes in a bounded
   `operations.json` artifact; never include database contents or secrets.
   Only this exact log may lack the normal shutdown marker. Use a different
   server instance for each restart. Normal restarts must complete lifespan.
   For both new server lanes use a nested `healing.test_runner.run_tests`
   for **each server**, called on a dedicated worker thread. Its child runs
   the absolute `serve.py` under `-I -B -u -X utf8` with private cwd, a
   fixture-only mode and a private control path. Before importing the
   application recreate only the known isolated worker defaults (including
   its reserved loopback Redis port, file-only Git, mock and private SQLite
   root), redirect raw output to the control directory, write its real PID
   there and check the cwd/control relationship. Do not forward the host env.
   Use a bounded server lifetime within the outer 240 s budget, e.g. 120 s,
   independent 35 s readiness and 15 s orderly shutdown deadlines; signal via
   `stop`, check for early supervisor completion, and always join or fail the
   worker. The outer supervisor retains ownership on timeout or interruption.
   Require `tree_stopped=True`, no error and proper outcome (`completed-pass`,
   exit 0, actual `stopped` and shutdown log, or `completed-fail`, exit 74 with
   the expected created marker and neither shutdown indication). Require this
   **before** backup, restart or reconciliation; abort on uncertainty. Test
   each boundary with a failed or uncertain supervisor, no further operation.
   In `integration/support.py` direct all raw server stdout/stderr for both
   `operations` and `workload` into private scratch under the control directory,
   including during launch, startup failure, crash and cleanup. Keep `Server.log`
   as the artifact path. Emit only fixed lifecycle labels and numeric PID/exit
   codes there after stopping the process. For a confirmed tree stop the only
   valid log is `pid=N exit=M tree_stopped=1` plus newline, followed only for
   a graceful exit by `SELF-HEALING SYSTEM SHUTDOWN COMPLETE` plus newline.
   Use ASCII and LF, N positive, M 0 or 74. Unconfirmed stops never certify
   success. Lead checks exact server log names, counts (0/4/1 respectively),
   grammar and exits against crash_log, in both worker and runner. Emit `SELF-HEALING SYSTEM SHUTDOWN
   COMPLETE` only if the actual marker was observed in raw output and the
   normal exit and stopped-file checks succeeded. Never copy a raw log line.
   Keep `emit_python` worker logging enabled for its client handler. Add an
   offline regression for each lane: inject a synthetic `subprocess.TimeoutExpired`
   containing a private Git argument into fake server output on normal shutdown,
   startup failure and intentional crash where applicable. Scan **every** retained
   artifact for the marker; require real shutdown evidence on the success path
   and ensure a missing marker fails. No external services in these tests.
   Trigger through `POST /api/v1/fix/apply/{uid}`, require queue acceptance;
   the background task runs after sending the response. Require HTTP 200,
   `queued` and the exact branch. Compare SHA from the crash marker with the
   exact origin ref, the complete set of refs, base, patch, mode, checkout and
   the initial proposal before and after read-only observation on restart.
   Use a second test-only control flag `reject-publication` on both post-crash
   restarts. Instrument the same method before lifespan to record any call by
   creating a marker and then raise without delegating; require positive
   instrumentation confirmation and no calls through shutdown. Require pending
   status, empty branch, no active reservation and no blocker on first restart.
   Demonstrate
   explicit operator reconciliation with writers stopped, current registration
   and matching publication target. Require independent evidence of exact commit
   and proposal before recording pushed; refuse mismatched evidence without
   writes. Verify after restart that duplicate gives 409, base and checkout
   including unrelated changes are unchanged. Check all three SQLite rows via
   independent connections (use `users` in `data/auth.db`, `registrations` in
   `data/tokens.db`, `reports` in `data/reports.db`), `workflow.verify_branch`, observed SHA and
   `sha256(json.dumps([origin.as_uri(), 'main']).encode())` then use a single
   conditional SQL update on the pending reports row, set fix_status='pushed',
   branch_name to verified name, require exactly one row. Bind the update to
   report ID, service ID, analysis type, pending status, empty branch, matching
   publication target, original proposals_json and count. Require the pushed
   status and exact branch, `publishing=false`, duplicate-specific detail
   `This report already has a review branch` and independent persisted facts
   after final restart. Test changed proposal refusal. No production retry/replay.
   Regression tests for corrupt/missing backup and mismatched ref/registration.
3. `integration/workload.py`, `tests/test_workload.py`: run one real server,
   four independent loopback WebSocket senders (unique IDs), 100 numbered INFO
   events per sender, validate per-user ordering, count and no cross-talk through
   `GET /api/v1/logs/{user_id}?limit=100`. Require `total_logs == 100`,
   matching user and exact 100 ordered entries for each, including level,
   user ID and message. Two additional separately registered
   services using two `make_origin` fixtures submit one IndexError each
   concurrently via raw WebSocket, with unique message and service ID per
   service, source `processor.py`, line 2 and valid traceback. Observe
   `error_received` then `analysis_complete` on the right connection and with
   that service ID. Match each completion to the sole persisted analysis for
   that service, report ID and unique message marker in served HTML, excluding
   the other marker. Require pending mock proposals, no active publication,
   unchanged checkouts and only the original main ref in each origin. Record
   monotonic duration, successful counts, latency and thresholds atomically in
   the lane directory with `scripts.verify._write_report`. Use concurrent
   senders with barrier and unique `<uid>:<sequence>` events. Require delivery
   within 30 seconds from barrier release, 10 `/health` calls during the
   workload (pace the senders together and make one request per ten events
   per sender, with all sockets open, including after the final group)
   each HTTP 200 with `status=healthy` and <= 5 s, both errors complete within
   45 s after starting that pair. Measure deadlines through observed delivery
   (all logs verified for INFO; both acknowledgments, completions, reports and
   their HTML verified for errors). Test excess total, fast but unhealthy
   response, wrong service, mismatched report, changed origin and delayed
   observation offline, as well as event ordering and threshold failures.
   Include maximum health latency, 400 INFO events, 2 distinct report IDs and
   measured durations in `workload.json`. Verify missing, duplicated, mixed-up
   or reordered events and threshold overruns fail offline.
   Reuse real Redis loss and recovery checks and container failed readiness.
4. Lead: `scripts/verify_integration.py`, `integration/worker.py`,
   `tests/test_integration_runner.py`, `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`,
   `docs/development/PHASE_5.md`, `docs/development/STATUS.md`, `README.md`,
   `integration/drill.py`.
   For all three new lanes constrain worker error output to the exception type,
   including timeouts. Test nonzero runner exit with no private Git arguments
   or credentials in artifacts. Never invoke real Git in these new unit tests:
   use fakes for all ref, checkout and diff observations. Use the sanitized
   worker and its file-only Git environment for every real fixture.
   Keep worker stdout/stderr private: the existing supervisor's bounded
   in-memory capture is discarded for these three lanes on **all** paths,
   including unsuccessful exits. Build retained worker.log only from fixed
   result labels, verified stage and numeric evidence, validated server names
   and PIDs. Never copy a raw line. Use fixed blocked reasons and allowlisted
   error classes only. Do not suppress the logging handler used by `emit_python`.
   Test injected markers in worker library logs, stderr, raised Git timeouts and
   malformed completion/evidence. Scan every retained artifact from those fake
   runs for the marker; simulate malformed evidence using safe numeric values
   or in-memory reads. Require failure if any expected milestone is missing.
   Apply this allowlist also to result.error, cleanup failures, log-write
   errors, blocked reasons, invalid completions, the runner exception path,
   manifest and console. Only the independently generated scratch path may be
   retained for recovery on cleanup failure. Inject private markers through
   each path, including failed scratch removal, and inspect stdout/stderr as
   well as all retained files. Update the existing all-lanes fake for complete
   drill evidence and sanitized logs; test omissions and stage order.
   Append `recovery`, `operations`, `workload` to `all`, integrate and repeat
   on Windows/Linux. Run affected offline suites and opt-in real Redis lane.
   Review implementation independently, resolve findings, check history, commit
   locally. Final full gate on the precise candidate belongs to Phase 6.

## Acceptance commands

Owners run the corresponding offline test file under Python 3.12 with the
full requirements. Lead reruns all of these commands on both platforms after
integration using the Phase 2 prerequisites and a trusted disposable Redis 7.4.

```sh
python -B -m pytest -q -p no:cacheprovider tests/test_recovery_drill.py
python -B -m pytest -q -p no:cacheprovider tests/test_operations_drill.py
python -B -m pytest -q -p no:cacheprovider tests/test_workload.py
python -B -m pytest -q -p no:cacheprovider tests/test_integration_runner.py tests/test_transaction.py tests/test_transaction_cli.py tests/test_server_lifecycle.py
python scripts/verify_integration.py recovery
python scripts/verify_integration.py operations
python scripts/verify_integration.py workload
python scripts/verify_integration.py redis --redis-server "$REDIS_SERVER"
```

Inspect completion and supervisor evidence. Confirm the expected crashed
server and no others lacked graceful exit. Record workload metrics, all
relevant failures, limits and per-platform results. Phase 6 repeats all lanes
at the frozen revision. No live work or real incident data is required.

## Initial integrated execution — 2026-12-23

The first `integrated` attempt started from tree
`531d15c16b5b3b1eba9639c7524096c631e0f3d6`. The operations owner finished
the fixture Git timeout and four regressions after that snapshot. The Windows
wrapper detected changes at exit and failed the attempt. The Ubuntu run on
the older snapshot finished, but neither run counts toward acceptance. Both
remain in local ignored results for diagnosis.

The `verified` runs used tree `1cc9c0af78bd743564c5544e541e50ae9b6a9b81`
before and after all commands. The Ubuntu checkout was reconstructed from the
Git tree with LF line endings. Evidence roots are `test-results/phase5/verified/`
and `test-results/vm/ac5verified/test-results/phase5/verified/`. Each contains
`run.json`, four JUnit files (`recovery`, `operations`, `load`, `runner`) and
separate `recovery`, `operations`, `workload` and `redis` runner directories.

SHA-256 of each `run.json`:

- Windows: `e1ee31270033b02d62c57e720c0b7b275e43b360f048e65d15dcbeb03edc8cfd`
- Ubuntu: `b225aff0aacb0779f47ac07ea408bb55e6230fa5fc6ba02e201339af043f867b`

| Check | Windows x64 | Ubuntu 24.04 x64 |
| --- | --- | --- |
| Python 3.12, Node 24, npm | 3.12.10, 24.22.1, 11.19.1 | 3.12.16, 24.22.1, 11.19.1 |
| Both offline npm installs and integration `pip check` | Passed | Passed |
| Recovery, operations, workload regressions | 41 + 79 + 59 passed | 41 + 79 + 59 passed |
| Runner, transactions and server lifecycle | 243 passed, one Linux-only skip | 244 passed |
| Recovery, operations, workload and Redis 7.4.11 | Four passed | Four passed |
| Offline files verified against original | 41 | 43 |
| 400 ordered events, 30 s limit | 0.312 s | 0.278 s |
| Ten healthy probes, 5 s each, slowest | 0.062 s | 0.067 s |
| Two routed analyses including report and HTML checks, 45 s limit | 0.484 s | 0.221 s |
| Redis outage, running / newly started app | 2.02 / 0.00 s | 0.00 / 0.01 s |

The same 423 JUnit cases appeared on both hosts. Each of the four suites
matched the corresponding cases in a fresh pytest collection. Only Windows skipped
`test_runner_real_interruption_stops_tree`, which uses a Linux timer.
The server lifecycle tests produced one known Tree-sitter deprecation warning
per host. Short measurements can round to zero or fall below clock resolution.
The figures describe one bounded workload per host and do not establish
sustained capacity.

On each host the recovery child exited 73, the supervisor confirmed the tree
had stopped and the pending transaction blocked the lease. The restored file
matched the original bytes and mode and a new transaction rolled back.
Both offline file copies matched their own stopped original. The second of
four operations servers exited 74 after creating the expected local commit.
Both restarts observed zero publication calls. The offline update matched
one row and the duplicate request returned HTTP 409. Seven other servers
across the four lanes shut down normally. All worker trees stopped and the
runner removed scratch. Only disposable file remotes were used. The [operations
runbook](../OPERATIONS.md) describes the operator decisions these checks model.

## Implementation review and corrections

The initial `verified` results describe the earlier tree only. An independent
review returned NOT READY for `1cc9c0a`. Five findings could invalidate the
drill results. The corrections are confined to verification and its tests:

1. Check the bare origin's symbolic `HEAD` and the checkout's full ref set,
   including symbolic destinations. Compare them with the seed before the
   offline update and again after restart. Changes leave the pending row intact.
2. Continue reading each analysis WebSocket after completion through report
   and HTML verification. Require client-initiated, orderly closure. A trailing
   duplicate or a message meant for the other service fails the drill.
3. Give synchronous drill requests an elapsed-time check in addition to HTTPX
   I/O timeouts. Polls share a monotonic deadline across retries and the list
   and detail reads. A late successful response cannot pass.
4. Check the complete supervised worker duration against 240 seconds before
   reporting success and retain the unrounded measurement. Reject a nested
   server that exceeds its 120-second lifetime, including an intentional crash.
5. Require the exact relative `/api/v1/reports/{id}/view` path for the
   identified report on seed and restart. Construct the request locally.

The first Windows regression run exposed an outdated fake client's assertion
about POST arguments. It now checks the explicit timeout and the original
request body. The corrected three-file run passed 294 tests; standalone
Windows operations and workload checks also passed. These exploratory runs
are separate from the matching-tree gate.

## Corrected execution — 2026-12-23

Both platforms started and finished on tree
`229e27980d4f1a2a71dc913ea42c316c5b5791bb`. The same tool versions, commands
and limits applied. Both offline npm installs and the integration `pip check`
passed. The ignored results and SHA-256 of each `run.json` are:

- Windows: `test-results/phase5/corrected/`,
  `893aca977f3d9c64757a9f282f0f2043e65e54d345de666d7b72e107a371da69`
- Ubuntu: `test-results/vm/ac5corrected/test-results/phase5/corrected/`,
  `674f221bd855b8b50faebade45bda0bbdf79c5abe013b128fb1710b16524ad24`

| Check | Windows x64 | Ubuntu 24.04 x64 |
| --- | --- | --- |
| Recovery, operations, workload tests | 41 + 100 + 67 passed | 41 + 100 + 67 passed |
| Runner, transactions and server lifecycle | 246 passed, one Linux-only skip | 247 passed |
| Recovery, operations, workload and Redis | Four passed | Four passed |
| Offline files verified against original | 41 | 43 |
| 400 ordered events, 30 s limit | 0.188 s | 0.186 s |
| Ten healthy probes, 5 s each, slowest | 0.063 s | 0.042 s |
| Two analyses through report and HTML checks, 45 s limit | 0.250 s | 0.204 s |
| Redis outage, running / newly started app | 2.00 / 0.00 s | 0.00 / 0.00 s |

All 455 JUnit cases on each platform matched the fresh collection for their
files. The Windows timer skip and the one warning per host were unchanged.
All four XML hashes and the run manifest matched the Ubuntu originals after
transfer. On each host the recovery child exited 73 and the restored bytes,
mode, lease and next rollback checked out. The second operations server alone
exited 74; seven others shut down normally. Both observation runs counted zero
retries, updated one row and rejected a duplicate with HTTP 409. All worker
trees stopped within their limits. No integration scratch remained. The
bounded results support the local operating procedure for these fixtures;
power-loss recovery, sustained load and hosted publication remain untested.

## Staged file recovery

An independent review of `531d15c` returned NOT READY. Two observations
overlapped the ref and WebSocket findings above. The third identified a gap
that remained in `229e279`: a Git index entry could still name a missing blob.
Matching copies alone would preserve that loss. The `corrected` measurements
above describe the earlier implementation; its review was superseded.

At each Git checkpoint the operations drill now runs
`git fsck --full --cache --no-dangling` and reads the blob at `:notes.txt`.
It compares the bytes with the known staged edit, which differs from both the
commit and the working file. The copy comparisons still precede opening the
restored checkout. Twelve offline cases cover disconnected objects, failed
reads and wrong staged bytes after each of the four servers stops. Loss before
reconciliation must leave the report pending. Loss after reconciliation must
fail the final check. The runbook now includes both object checks.

An exploratory isolated Python invocation omitted the repository from the
import path and stopped during collection. The documented `python -B -m pytest`
invocation passed all 23 selected Git checks, including the twelve new cases.

## Object verification results — 2026-12-23

The `objects` attempts began and ended on tree
`48fb15f4706446e2a0bd59a1a5eb2a14763e87c3`. They repeated the same offline
installs, integration `pip check`, focused tests and four live drills. The
ignored results and SHA-256 of each `run.json` are:

- Windows: `test-results/phase5/objects/`,
  `61c2334d2a30164adcf4efe99774a65b35e2d15b8e20357cec9af4b976eaef35`
- Ubuntu: `test-results/vm/ac5objects/test-results/phase5/objects/`,
  `0b8b9c8ab7da6819acd8efa7cedc0b26f73e0b0161763cab623c3c06179b7650`

| Check | Windows x64 | Ubuntu 24.04 x64 |
| --- | --- | --- |
| Recovery, operations, workload tests | 41 + 112 + 67 passed | 41 + 112 + 67 passed |
| Runner, transactions and server lifecycle | 246 passed, one Linux-only skip | 247 passed |
| Recovery, operations, workload and Redis | Four passed | Four passed |
| Offline files verified against original | 41 | 43 |
| 400 ordered events, 30 s limit | 0.219 s | 0.315 s |
| Ten healthy probes, 5 s each, slowest | 0.078 s | 0.078 s |
| Two analyses through report and HTML checks, 45 s limit | 0.266 s | 0.257 s |
| Redis outage, running / newly started app | 2.00 / 0.02 s | 0.00 / 0.01 s |

All 467 JUnit cases on each platform matched fresh collection and fell within
their execution windows. Each host reported one known Tree-sitter warning.
The Windows skip covers Linux timer interruption. All 29 transferred Ubuntu
files matched the original SHA-256 inventory. Each host confirmed exit 73,
exact byte and mode restoration, lease exclusion and a subsequent rollback.
Only the second operations server exited 74. The other seven servers shut
down normally. Checkout and branch checks passed, with zero retries, one
reconciled row and duplicate HTTP 409. All four workers stopped within their
limits and no integration scratch remained on either host.

## Final review

A fresh independent implementation review returned **READY** on
`48fb15f4706446e2a0bd59a1a5eb2a14763e87c3` against `39bed81`. It confirmed
all six corrections: Git refs, trailing WebSocket frames, shared HTTP
deadlines, unrounded supervisor limits, report paths and staged object
integrity. There were no further substantive findings for the trusted-local,
single-worker fixtures. The lead verified both `objects` runs separately.
Only this record and the [status](STATUS.md) changed after those runs.
