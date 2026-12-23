# Phase 4 — Provider contracts and delivery

Input: `3a9d850` on local main. Status: complete locally, 2026-12-23.

## Scope

The local mock path never makes an AI request. A report saved to disk can
survive a mail failure. A successful Git command alone cannot tell us whether
the intended ref was created. Test these independently, with opt-in supervised
workers, synthetic data and disposable local peers. No hosted API calls, real
source, production credentials, mail delivery, external replay, application
deployment or AutoCure project publication. This covers `AIAnalyzer`, the
implementation used in `src/main.py`; the separate AutoGen experiment is outside
this application path. Keep existing report, review, registration, confidence
and single-worker contracts. Never execute a model suggestion.

Rejected alternatives: request mocks alone would miss HTTP and SMTP framing,
headers and TLS negotiation; live credentials would add cost and external data
transfer without repeatable fault injection. No new provider SDK, permanent
test endpoint, shared database, public URL override or switch that disables TLS.
Reuse the isolated Phase 2 runner and application fixtures. Add `providers` and
`smtp` to the end of `all`; keep the two native store lanes and browser running
their local bare-remote checks unchanged. No new direct dependency; the pinned
full Python 3.12 closure already includes `aiohttp` and `cryptography`.

## Ownership and contracts

1. Provider implementation owner: `src/services/ai_analyzer.py` and
   `tests/test_provider_contract.py`. Retain mock short-circuit and existing
   provider request bodies. For `AIAnalyzer._raw_api_call`, disable redirects,
   keep the existing 120 s request timeout, and keep `AI_MAX_RETRIES` as the
   total attempt count. Retry 408, 429, 5xx, `aiohttp.ClientConnectionError`
   and timeouts only. For 429 honor finite non-negative numeric Retry-After
   seconds capped at 30, otherwise use the configured initial delay clamped to
   0–30 s (nonfinite uses 0), doubling to 30 between attempts even when a
   server value was used. Never sleep after final failure. Nonpositive attempt
   count gives empty JSON content without requests. Certificate verification
   errors, permanent TLS errors and invalid URLs are terminal even when a
   subclass of ClientConnectionError. Explicitly set trust_env=False.
   CancelledError must propagate. No retry on malformed success, permanent
   client errors, redirects or unknown exceptions. On failure return the
   existing empty JSON content. Require a nonempty choices list, first message
   dict, string content or a usable nonempty tool call list. Reject malformed
   tool structures before executing any: require unique nonempty string ids,
   named functions in the declared tool set, JSON-object argument strings;
   type `function` and declared required fields and argument types (use installed
   jsonschema against the trusted tool parameter definitions). Reject unknown
   arguments, empty required strings and noninteger values for integer parameters.
   No unsolicited tool call when no tools supplied. Allow missing or null content only for a
   valid tool request. Log classes/status and
   attempt counts only; exclude response bodies, exception text, credentials,
   Pydantic input and tool arguments. Existing valid tool conversations remain.
   Execute at most five tool batches followed by one final response opportunity.
   If that response requests more tools, ignore all accompanying content and
   return unavailable without executing it. Test exact HTTP and tool counts.
   Configure synthetic credentials and numeric loopback endpoints, stub transport
   and sleep before clearing the mock override in offline cases.
   Cover status/delay table, final failure count, cancellation, mock and absent
   keys, malformed envelopes and log redaction offline. Preserve the Azure
   deployment URL, api-key and version query, Groq/Cerebras bearer and model.
   Separate the HTTP envelope from model JSON. Keep valid structured responses,
   fences and an unambiguous single object after a prose preamble. Reject
   duplicate keys, multiple objects, malformed JSON and non-object roots; never
   select a nested object out of a malformed document, modify quoted code or
   repair invalid punctuation. Remove reasoning tags only as one complete
   leading `<think>...</think>` block outside JSON; test literal tags in code
   via the public methods. As in `github_service._edit_source`, reject empty
   splitlines, an unchanged edit and a blank first original line; also reject a
   whitespace-only suggestion. Preserve all supplied code whitespace. Remove
   unsafe manual conversions after
   failed Pydantic validation. Non-dict, malformed or invalid model responses
   produce `Unable to determine root cause` with confidence 0, no proposals or
   `comment` review with unavailable summary, score 0, approved false (retain
   local AST metadata). Reject nonfinite and out-of-range confidence (0–1) and
   score (0–100), empty cause, empty fix target, unusable original/suggestion,
   nonpositive line or invalid review assessment/missing summary. Do not create
   a partial proposal batch or promote invalid reviews. Test each failure path,
   including empty and malformed 200 responses and valid embedded braces in code.
   Use strict validation on the external model data, including numbers (reject
   booleans, numeric strings and nonfinite values). Require explicit confidence
   for analysis and each proposal, explicit assessment and score for reviews,
   and a file, message and positive line for each supplied inline comment.
   Only `approve`, `request_changes` or `comment` are valid assessments. Require
   `assistant` if a role is supplied; include that role on recorded tool calls.
   Treat incomplete (`length`, `content_filter`, etc.) results as unavailable;
   a supplied finish_reason must match the message (stop or tool_calls).
   No changes to valid mock output, scoring or publication rules. Keep provider
   failure behavior explicit; successful API calls still require human review.
2. Provider scenario owner: `integration/providers.py` only. Synchronous
   `run(ctx) -> None` via `asyncio.run(..., loop_factory=asyncio.SelectorEventLoop)`
   on both platforms so connections use audited sockets (Windows Proactor's
   ConnectEx may bypass the audit hook). Use aiohttp.web on an already bound
   127.0.0.1 ephemeral socket. Explicit AIConfig for each provider with both
   non-Azure URLs and the Azure endpoint set to that same loopback stub, never
   leave a real endpoint in the config. Clear only the worker's mock override
   for these calls. Reject any outbound connection to a different address/port
   with `integration.peers.restrict_to(port)` (lead-owned) before requests. Set
   trust_env=False; disable real DNS. Assert exact paths, version query, selected
   auth header (synthetic only), model presence/absence, temperature, messages,
   max_tokens and tool_choice. Require the exact sequence and count from the
   recorder after each call. For each provider use `analyze_error` against
   synthetic `processor.py` and an IndexError, return a single read_file request
   and check the matching id and content in the next request. Then valid
   analysis, one valid fix through `generate_fix_proposals` sharing conversation,
   and a valid `review_pull_request` on synthetic diff. Verify all returned
   values, unchanged source and zero Git mutation. Also observe 429 then 503
   then success, exhausted retries, 401, redirect (no follow), malformed 200
   and mock (zero requests). Use 0 delay, 3 attempts and a 60 s scenario cap;
   close the site in finally. Never print headers, raw provider bodies or keys.
   Independently capture any peer handler failure and unexpected or missing
   request. Re-raise a sanitized assertion after joining handlers. Keep checks
   reusable in `tests/test_integration_runner.py`: expose `_check_peer(errors)`
   that raises AssertionError without raw details for any nonempty error list;
   exercise it at the end of the actual scenario. Report request totals by
   provider and each expected outcome using `ctx.note`.
3. Mail owner: `src/services/email_service.py`, `integration/smtp.py`,
   `tests/test_smtp_contract.py`. Keep STARTTLS mandatory, use an explicit
   verifying default SSL context and 10 s SMTP timeout, log exception class only
   on failure, preserve saved report/url and email_sent semantics. Keep public
   APIs unchanged. Exercise a real ephemeral loopback SMTP sink via stdlib
   asyncio.start_server, stream.start_tls and one temporary self-signed trust
   anchor with 127.0.0.1 IP SAN generated with `cryptography` under private
   scratch. Inject only the isolated worker's trusted CA via a test-only
   context factory wrapper; never switch off certificate or hostname checks.
   No mail relaying or external address, use synthetic `.invalid` addresses.
   Bound connection handling to 15 s, overall case to 60 s, close streams and
   server and join all tasks. Advertise STARTTLS before TLS, AUTH PLAIN after
   TLS. Verify EHLO both times, auth order, envelope, MIME subject, HTML content
   and matching report URL, and saved file + SQLite row. Require exactly one
   accepted message. Also test disabled mail, missing credentials, TLS refusal,
   untrusted certificate, auth rejection, DATA refusal; no accepted mail,
   `email_sent` false and saved
   reports still available. Verify offline timeout, TLS arguments, protocol
   order, no auth after TLS errors, no sensitive failures in logs. Never store
   mail, cert, private key or protocol trace in artifacts. Restrict outbound
   traffic with `integration.peers.restrict_to(port)` on one shared bound sink and prevent
   SMTP's local hostname lookup from contacting DNS by supplying a synthetic
   local_hostname in the fixture. Do not log sender, recipient or server text.
   Per case, require zero accepted TCP connections when disabled or missing
   credentials, otherwise exactly one reaching the intended stage. Require
   an explicit 454 STARTTLS refusal, a failed TLS handshake after 220 for
   untrusted certificate, a 535 AUTH refusal or a 5xx DATA refusal as applicable.
   Verify absence of later AUTH, envelope or message commands after each fault
   (allow protocol cleanup). Count accepted DATA separately. Require a clean
   handler join and no unexpected errors/timeouts before worker success. Log
   sanitized stage, case and accepted counts using `ctx.note`. Test unexpected
   handler errors and wrong rejection stage offline in `test_smtp_contract.py`.
4. Lead: `scripts/verify_integration.py`, `integration/worker.py`,
   `tests/test_integration_runner.py`, `docs/DEVELOPMENT.md`,
   `docs/VALIDATION_SYSTEM.md`, `docs/development/PHASE_4.md` and
   `docs/development/STATUS.md`, `integration/peers.py`, `src/main.py` and
   `tests/test_delivery_logging.py`. Add lanes and preflight missing dependencies
   as blocked. Specify `providers` and `smtp` separately, fresh process per lane.
   Use Phase 2 `sqlite`, `postgres` and `browser` for explicit local publication
   acceptance; these already compare actual commit parent, file/mode, base,
   retry on pre-existing branch, checkout contents and repeat rejection.

   `integration.peers.restrict_to(port)` is a context manager in a dedicated
   one-scenario worker. Pass the bound integer port, wrap the entire client
   exchange and cleanup, enter only once. The worker-only `sys.addaudithook`
   accepts only AF_INET `socket.connect` to 127.0.0.1 on that port and
   `socket.getaddrinfo` of that numeric address. Deny other DNS calls including
   gethostbyname, gethostbyaddr and getnameinfo. Record violations in memory
   before raising and fail on exit even if callers swallowed them. Count the
   permitted `socket.connect` events; the context yields a list of allowed
   events (one `True` per observed connection), and requires a positive count
   on normal exit. Providers require count equal to HTTP request count and
   SMTP count equal to the number of connected sessions. Report total counts
   in `ctx.note` so actual audit coverage can be inspected on both platforms.
   Never include
   host names, keys, tokens or messages in diagnostics. Install before clearing
   mock settings. In both new lanes suppress unexpected raw tracebacks from the
   worker; report only exception type on failure. Test missing dependency,
   prohibited connection/resolution, swallowed exceptions, unexpected peer
   failure and cleanup failure using fakes (no persistent hooks in pytest).
   Require nonzero runner status and sanitized evidence with no successful
   completion. For application delivery, keep recipient-free success logging
   solely in EmailService after SMTP succeeds; remove duplicate success logs
   from analysis, PR and webhook paths. Use a shared review notification helper
   for all three review paths, log a neutral delivery failure on False; log
   only the exception type in the fix notification exception path. Cover False,
   True and disabled cases with stub services and captured logs. Preserve report
   saving, notification gates, job registration checks and WS delivery state.

## Gate

After independent specification review, implement with bounded owners. Run
affected offline tests and both new lanes on Windows and Ubuntu, a combined
`all` including actual PostgreSQL, Redis, senders and Chromium and a full
offline run. Check worker failure exits and evidence, review changes with a
fresh reader, resolve serious issues, check history and commit locally. Record
the different scope of synthetic responses and hosted provider compatibility.

Acceptance commands from the repository root with Phase 2 prerequisites:

```sh
python -B -m pytest -q -p no:cacheprovider tests/test_provider_contract.py
python -B -m pytest -q -p no:cacheprovider tests/test_smtp_contract.py
python -B -m pytest -q -p no:cacheprovider tests/test_integration_runner.py tests/test_delivery_logging.py
python scripts/verify_integration.py providers
python scripts/verify_integration.py smtp
python scripts/verify_integration.py all --pg-bin "$PG_BIN" --redis-server "$REDIS_SERVER" --browser-path "$PLAYWRIGHT_BROWSERS_PATH"
python scripts/verify.py --suite all
```

Each owner runs their focused pytest file where applicable; the lead runs all
commands after integration, including matching Windows paths in PowerShell.

## Specification review

The first independent review requested proof of the exact SMTP rejection
stage, a guard against swallowed connection errors, recipient-free and
accurate delivery logging, an explicit tool budget, stricter model response
handling and runnable acceptance commands. The second review found that the
Windows Proactor loop could connect without producing the required audit
event. The revised plan uses the selector loop and reconciles observed
connection counts with the independent peers on both platforms. A third
review returned READY. Runtime verification remains a separate gate.

## Implementation and platform corrections

The application now bounds provider retries and tool batches, validates a
complete response before using it and preserves literal code. Malformed
answers produce an unavailable analysis, no fix proposals or an unapproved
review. The tool-budget regression observes ten executions in five batches
over six requests and no execution of the last response's tools. Review and
fix notifications preserve saved results when delivery fails. Email delivery
requires verified STARTTLS and logs no recipient.

Two initial results required test-fixture corrections:

- Windows sometimes reset the untrusted SMTP connection before the sink could
  observe the client's TLS alert. The synthetic client keeps the failed socket
  open for up to five seconds while the sink observes `TLSV1_ALERT_UNKNOWN_CA`,
  then propagates the certificate error. A generic reset or unrelated TLS
  failure still fails the case. The production mail client has no such hook.
- The first combined Ubuntu attempt stopped during the separate `providers`
  command. Python's selector transport used `socket.sendmsg` after a permitted
  connection. The hook now checks both actual addresses of an established
  IPv4 stream. Only addressless writes between two `127.0.0.1` endpoints,
  one the designated peer, are permitted during the scenario. Seven cases
  cover both directions, wrong port, external address, supplied destination,
  datagram and disconnected socket. The failed attempt did not execute the
  later SMTP, combined or full gates.

## Initial matching-tree verification

Both hosts tested tree `faff6020a5ebbf0000a1bde15bfcfd1797847873`. Ignored
evidence roots: `test-results/phase4/peer/` on Windows and
`test-results/vm/ac4peer/test-results/phase4/peer/` for Ubuntu. Each `run.json`
records the tree, command order, times and exit codes. The focused JUnit files
are `provider.xml`, `mail.xml` and `runner.xml`. Each suite directory holds
one independent runner manifest and its logs.

| Gate | Windows | Ubuntu 24.04 |
| --- | --- | --- |
| Python, Node, npm | 3.12.10, 24.22.1, 11.19.1 | 3.12.16, 24.22.1, 11.19.1 |
| Both offline npm installs; integration `pip check` | Passed | Passed |
| Provider, SMTP, runner and delivery regressions | 231 + 32 + 73 passed | 231 + 32 + 73 passed |
| Standalone providers and SMTP | Passed | Passed |
| Combined integration | Seven passed | Seven passed |
| Full Python | 875 passed, four Linux-only skips, 362.92 s | 879 passed, 250.74 s |
| Node | Three passed | Three passed |

The 879 JUnit case names on each host matched an independent collection.
Both runs had the six known Tree-sitter warnings. The Windows skips were the
two Linux Docker supervisor tests, Linux readiness signal and Linux timer
interruption. Each combined run recorded 12 clean server shutdowns, eight
browser screenshots, two database publication and restart checks and seven
distinct client reports. Each provider run recorded 13 requests per provider,
zero for mock, 39 total and 39 audited connections. Each SMTP run checked
seven cases with five connections, five audited and one accepted message.
All worker trees were stopped and scratch removed. These results cover only
synthetic contracts, a local mail sink and disposable Git remotes. No hosted
service or mailbox was exercised.

## Implementation review

The first independent review found three gaps on the tested tree. An
introductory line could hide a separate `null` before an approval object;
the parser now rejects ambiguous scalar tokens in the preamble of all three
response types. Quickstart and the shared worker preflight both check
`jsonschema` even for a mock provider. The application and AST trace logs
now use neutral messages for model-supplied source locations, including read
and trace failures. Regressions cover ambiguous responses, blocked imports,
and both missing and valid local files with synthetic private pin details.
The earlier passing run does not certify these corrections.

Another review of the initial `faff602` tree also rejected the missing
prerequisite and pin disclosure. It found no additional major issue with the
Linux or Windows peer corrections, which stayed unchanged in the rerun.
A fresh read-only review of `53c65d1164a8c9be5ba467d2cf10851f059726f4`
against `3a9d850` returned READY. It closed all three findings and found no
major or blocking issue in the aggregate provider, mail and peer changes.

## Post-review gate

Both hosts tested that corrected tree, using the same interpreter and Node
versions as above. The Windows attempt is `test-results/phase4/verified/`;
the Ubuntu copy is `test-results/vm/ac4verified/test-results/phase4/verified/`.
Each contains its own `run.json`, focused JUnit files and the four runner
directories `providers`, `smtp`, `all` and `full`.

| Gate | Windows | Ubuntu 24.04 |
| --- | --- | --- |
| Both offline npm installs; integration `pip check` | Passed | Passed |
| Provider, SMTP, runner/delivery/launcher/AST regressions | 237 + 32 + 105 passed | 237 + 32 + 105 passed |
| Standalone providers and SMTP | Passed | Passed |
| Combined integration | Seven passed | Seven passed |
| Full Python | 890 passed, four Linux-only skips, 276.08 s | 894 passed, 243.60 s |
| Node | Three passed | Three passed |

All 894 JUnit cases on each host matched a fresh collection from 58 files.
The same four Linux-only skips and six known warnings applied. Each combined
run confirmed 12 clean shutdowns, eight browser screenshots and complete
cleanup. The standalone and combined peer counts agreed: 39 HTTP requests
and 39 audited connections, five SMTP connections and five audited, one
accepted message. Redis outage checks on running and newly started servers
took 2.00/0.02 s on Windows and 0.00/0.01 s on Ubuntu. These observations
apply to disposable services, synthetic messages and local Git remotes only.
