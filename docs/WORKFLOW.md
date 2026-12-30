# From a traceback to a reviewed change

## Connect a checkout

Start the [local server](../README.md#start-locally). In **Integration**, register a service ID, the repository URL and the base branch that matches the running code. For the walkthrough, use `inventory-svc`, the `file:///` URL of this Git checkout and `main`. Git reads the URL from the server machine. Run `python -c "from pathlib import Path; print(Path.cwd().as_uri())"` at the repository root to get that URL.

Registration saves the mapping and queues a clone. The API defaults an omitted `base_branch` to `main` and rejects blank URLs or branch names. It also tries to create a viewer account with the service ID as its initial username and password. Refresh **Registered Services** or check `GET /api/v1/repo/inventory-svc/status` for `ready`.

Streaming to `/ws/logs/{user_id}` is permissive in trusted-local; in production the service ID must be registered/visible to the authenticated account and the handshake must carry a same-origin session cookie, `Authorization: Bearer <session_token>`, or a scoped admin-provisioned service token (`Authorization: Bearer acs_...`) plus a same-host Origin when present. Service tokens are created/rotated with admin-only `POST /api/v1/repo/{service_id}/service-token` (raw token returned once) and revoked with `DELETE` on the same path; bundled clients accept `token`/`AUTOCURE_SERVICE_TOKEN`. Production logout is `POST /logout` with a CSRF form token (GET returns 405). See [H9 security residuals](development/H9_SECURITY_RESIDUALS.md) and [H10 service tokens](development/H10_SERVICE_TOKENS.md).

If the dashboard stays at **Not ready** (`not_cloned`), check the server log. In the server's checkout, `git remote get-url --all origin` must show exactly one URL matching the registration. `git branch --show-current` must show the registered branch. AutoCure leaves other branches and detached checkouts alone. Preserve any local work before correcting the checkout, then request `POST /api/v1/repo/inventory-svc/sync` and refresh the status. Sync can retry a clone, reattach the corrected checkout or fast-forward a clean, attached branch.

## Send one error

With `inventory-svc` ready, run `python` in a second activated terminal at the project root and paste this example. It calls the demo's empty-warehouse lookup once, sends the resulting traceback and waits for the server's reply. Use the registration's URL if the server is on another port. Stop any running Inventory demo first so the two senders don't replace each other's connection.

```python
import json
from pathlib import Path
from websockets.sync.client import connect
from demo_services.inventory_service import _maybe_index_error
from src.websocket_client.python_client import exception_details

def send_one_error():
    try:
        _maybe_index_error()
    except IndexError as exc:
        entry = exception_details(exc, Path.cwd().resolve())
        entry.update(level="ERROR", message=str(exc), source="inventory")
    else:
        raise RuntimeError("Expected the demo warehouse list to be empty")
    with connect("ws://127.0.0.1:9292/ws/logs/inventory-svc") as ws:
        ws.send(json.dumps(entry))
        event = json.loads(ws.recv(timeout=15))
        if event["type"] == "error_received":
            event = json.loads(ws.recv(timeout=30))
        print(event["type"], event["payload"])

send_one_error()
```

With quickstart defaults, expect `analysis_complete`, `error_type` equal to `IndexError`, a `report_id` and one proposed change. The report labels the mock analysis. Open **Reports → Show Changes** and inspect whether returning `None` is appropriate when there are no warehouses. The demonstration ends here. It requires no GitHub access.

## Interpret the result

- `error_received` confirms that an actionable log was queued. `analysis_complete` includes the report ID, absolute report URL, confidence, replay evidence, proposal count and email outcome.
- `error_ignored` with `non_repo_source` means the server could not map the source to the checkout. Check the deployed revision, the client's source root and the path in the traceback. Refresh the checkout separately with the sync endpoint.
- `error` indicates a malformed log. `analysis_failed` indicates the analysis pipeline failed. Check the event payload and the server logs.
- An ordinary log, replay marker or filtered request can appear in **Logs** without an analysis event. `POST /api/v1/analyze/{user_id}` queues durable jobs for up to the five most recent actionable errors (returning `no_errors` if it finds none and additive `job_ids` on success). WebSocket error ingestion also persists a durable analysis job before sending `error_received`; an enqueue/validation failure sends a static `analysis_failed` event instead.

Use `GET /api/v1/reports?user_id=inventory-svc&report_type=analysis&error_type=IndexError` to find a report after a disconnect. The response includes the filtered `total`, `limit` and `offset`. For a given `report_id`, `GET /api/v1/reports/{report_id}` includes the stored proposals and publication status. Append `/view` for the HTML report or `/proposals` for just the changes and IDs. A missing HTML file returns HTTP 410 even if its metadata remains.

If someone removes or replaces a registration while the server is reading a manual analysis, review or publication request, the request can return HTTP 409. Check the current repository and branch before resubmitting. Durable analysis/review/checkout jobs record the registration target and re-check the captured registration at handler checkpoints; a changed or replaced registration skips remaining side effects without delivering work to the new one. Report-producing jobs use a job-derived deterministic report ID, so retries or recovery resume an existing matching report without repeating AI, GitHub or notification work.

## Publish a review branch

Open **Reports → Show Changes** as admin. If the service is no longer registered, check its ID in **Integration**. If the repository URL or base branch changed, or the report predates checkout tracking, you can still read the proposals. Analyze the error again with the current checkout ready to get a publishable report. The report detail field `publication_blocker` explains these cases.

Choose **Push review branch** to write to the registered remote. The equivalent API call is `POST /api/v1/fix/apply/{user_id}` with a JSON body like `{"report_id":"abc123def456"}`. The registration needs a token with repository write access. The server's fallback `GITHUB_TOKEN` alone does not enable this action.

The endpoint also accepts `POST /api/v1/repo/{user_id}/apply-fix`. Supply either a stored analysis `report_id` for this service or a nonempty `fixes` array. Each submitted edit needs `target_file`, `original_code` and `suggested_code`. Optional fields include a one-based `line_number` per edit and `branch_name` and `commit_message` for the batch. Only requests using `report_id` update a stored report.

1. The endpoint checks the request and returns `queued` with the target branch name. This confirms acceptance only.
2. A background task fetches the registered base branch. It matches complete source lines against that revision, preserving the enclosing indentation for an unindented snippet. An ambiguous match, overlap, stale line, unsupported target or syntax error rejects the batch.
3. Git builds one commit using a temporary index. `git remote get-url --push --all origin` must also show only the registered URL. Git must confirm it created the requested branch, or a checkpointed replay must match the expected existing commit (tree, parent and message digest) after an interrupted/racing attempt without overwriting a mismatched branch. The base branch, working files and normal index are left alone.
4. Select **Refresh status** or retrieve the report again. `publishing` is true while the request is running or a durable publication job is pending/running. `fix_status` stores the outcome, initially `pending`, then `pushed` or `failed`. Check `branch_name` for the attempted branch. A successful GitHub publication also provides `branch_url` and `compare_url`. These links are empty for other remotes.

While publication is running, both publication routes and `DELETE /api/v1/reports/{report_id}` return HTTP 409 for that report. The durable `jobs` outbox records the publication before running; after an interruption/restart an eligible worker recovers pending/expired jobs and reconciles an existing expected branch without duplicate pushes or commits. Broadcast/email use a persisted marker (at-most-once/best-effort). For `failed`, check the server logs/job error, resolve the cause and select **Retry push**; if the source changed, sync and analyze it again.

After a successful push, another publication request for that report returns 409. Deleting a finished report removes the report and its HTML file. The remote branch remains available.

The publication step checks syntax. Run the target project's tests and review the diff before merging. For test-backed local Python changes, see [local healing](HEALING.md).

## Review existing Git changes

`POST /api/v1/review/{user_id}/branch` accepts a `branch` and optional `base_branch`. `POST /api/v1/review/{user_id}/pr` accepts the `PRInfo` object described in `/docs`. GitHub deliveries to `POST /api/v1/webhook/github` can queue reviews for the latest commit in a push or a pull request that was opened, synchronized or reopened. Configure `GITHUB_WEBHOOK_SECRET` to verify signed deliveries.

Review requests and webhook deliveries enqueue durable `review_branch`, `review_pr` or `review_commit` jobs; push/PR webhook duplicates with the same registration lifecycle and commit/head SHA reuse the existing idempotent job. Handlers can sync the checkout, fetch diffs, post review comments (best-effort with existing dedupe markers) and send configured email. They save `review` reports with deterministic job-derived IDs. Mock reviews explicitly state that there was no AI assessment. A review report cannot be used as an analysis proposal for branch publication.
