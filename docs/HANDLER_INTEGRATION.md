# Send application logs to AutoCure

[Register the service](WORKFLOW.md#connect-a-checkout) and wait for **Ready**. Use the returned WebSocket URL, including the service ID. The examples use `catalog-svc` and assume the process starts in the root of the Git checkout. Set `source_root` in Python or `sourceRoot` in Node if your application starts elsewhere.

Use one active connection per service ID. A second connection replaces the first. For multiple workers, give each sender its own registration or forward logs through one shared process. A path such as `src/catalog.py` must identify the same source on the registered branch.

The examples below use the permissive trusted-local profile. Production `/ws/logs/{user_id}` accepts either a human session (same-origin cookie or `Authorization: Bearer <session_token>`) or an admin-provisioned scoped service token (`Authorization: Bearer acs_...` from `POST /api/v1/repo/{id}/service-token`) for a registered/visible service, plus a same-host Origin when Origin is present. Prefer service tokens for senders: pass `token=` to Python `SelfHealerClient`/`AutoCureHandler` or `attach_autocure`, `token` to Node `SelfHealerClient`/`attach`, or set `AUTOCURE_SERVICE_TOKEN` for the adapters. See [H9 security residuals](development/H9_SECURITY_RESIDUALS.md) and [H10 service tokens](development/H10_SERVICE_TOKENS.md).

The logging adapters read `AUTOCURE_WS_URL`, `AUTOCURE_SERVICE` and optional `AUTOCURE_SERVICE_TOKEN` from the process environment. Set them before startup or pass the values in code. The adapters do not load `.env` files themselves. The bundled [demo launcher](../README.md#run-the-demos) uses its own URL settings.

To exercise all seven paths against a temporary AutoCure server, follow the
[integration setup](DEVELOPMENT.md#opt-in-integration-checks) and run
`python scripts/verify_integration.py clients`. The check expects a stored
analysis for every sender. JavaScript errors can produce a report with no
suggested change in mock mode.

## Python logging

Install `python -m pip install "websockets>=12"`. Copy [autocure_handler.py](../src/websocket_client/autocure_handler.py) and [python_client.py](../src/websocket_client/python_client.py) into the same directory on your import path. The examples use those files as top-level modules. Inside this repository, import them from `src.websocket_client`.

### Synchronous service

Call `attach_autocure` once at startup. It forwards `ERROR` and higher from the selected logger, including records from worker threads. Omitting `logger_name` attaches to the root logger. `logger.exception` inside an exception handler includes the traceback.

```python
import logging
from pathlib import Path
from autocure_handler import attach_autocure

logger = logging.getLogger("catalog")
handler = attach_autocure(
    ws_url="ws://127.0.0.1:9292/ws/logs/catalog-svc",
    service_name="catalog",
    logger_name=logger.name,
    source_root=Path.cwd(),
)

def process_job(job):
    try:
        return job()
    except Exception:
        logger.exception("Catalog job failed")
        raise

def shutdown():
    if handler is not None:
        handler.close()
```

Call `shutdown()` when the service stops. `close()` removes the handler and stops its WebSocket thread. Without a URL, `attach_autocure()` returns `None` and logs a warning. Repeated calls with the same logger and URL reuse the handler.

### Direct Python client

Use `SelfHealerClient` to send individual errors from a synchronous service. Connect once at startup and call `shutdown()` when the service stops.

```python
from python_client import SelfHealerClient

client = SelfHealerClient("ws://127.0.0.1:9292/ws/logs/catalog-svc", service_name="catalog")
client.connect()

def lookup(items):
    try:
        return items[0]
    except IndexError as exc:
        client.error("Catalog lookup failed", exception=exc, metadata={"operation": "lookup"})
        raise

def shutdown():
    client.disconnect()
```

The convenience function `create_client("catalog-svc")` starts the connection for you. Pass `server_host` and `server_port` to override its defaults of `localhost` and `9292`.

### FastAPI lifespan

For an async service, start `AutoCureHandler` inside its running event loop. This example forwards exceptions to AutoCure and lets FastAPI handle the HTTP error. The `extra` fields identify the original request and mark any replay.

```python
from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI, Request
from autocure_handler import AutoCureHandler

logger = logging.getLogger("catalog")

@asynccontextmanager
async def lifespan(app):
    handler = AutoCureHandler(
        "ws://127.0.0.1:9292/ws/logs/catalog-svc",
        level=logging.ERROR, service_name="catalog",
    )
    handler.start_background()
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        await handler.stop()
        handler.close()

app = FastAPI(lifespan=lifespan)

@app.middleware("http")
async def report_errors(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception:
        logger.exception("Catalog request failed", extra={
            "api_endpoint": request.url.path,
            "http_method": request.method,
            "is_autocure_try": request.headers.get("autocure-try") == "true",
        })
        raise
```

The async handler runs on the existing loop. Use either the synchronous or lifespan adapter for a given logger. Both expose `is_connected`, `dropped` and `last_result`. The most recent connection error is available as `handler.stream.last_error`.

## Node.js

Use Node.js 18+ and install `npm install ws`. Copy [autocure_handler.js](../src/websocket_client/autocure_handler.js) and [js_client.js](../src/websocket_client/js_client.js) together in a CommonJS directory. From this repository, run `npm ci` and adjust the relative import paths to `./src/websocket_client/`.

### Express

In your Express application, install the error middleware **after** the routes and before the final error response handler. It forwards the original error with `next(error)`.

```js
const express = require('express');
const autocure = require('./autocure_handler');
const app = express();
const stream = autocure.attach({
  wsUrl: 'ws://127.0.0.1:9292/ws/logs/catalog-svc',
  serviceName: 'catalog',
  sourceRoot: process.cwd(),
});

// Register your routes here.
app.use(autocure.expressErrorHandler());
const server = app.listen(3000, '127.0.0.1');
server.once('close', () => autocure.detach());
```

Call `server.close()` during graceful shutdown. For errors you handle yourself, call `autocure.sendError(error, { operation: 'lookup' }, req)`. Omit `req` for background work. Avoid forwarding the same error through both paths.

### Fastify

Fastify normally scopes hooks to the plugin that registers them. Use `fastify-plugin` to expose the `onError` hook to the application's routes. This example needs `fastify` and `fastify-plugin` in addition to `ws`. Fastify 5 requires Node.js 20 or newer.

```js
const app = require('fastify')();
const plugin = require('fastify-plugin');
const autocure = require('./autocure_handler');

autocure.attach({ wsUrl: 'ws://127.0.0.1:9292/ws/logs/catalog-svc' });
app.register(plugin(autocure.fastifyPlugin, { name: 'autocure' }));
app.addHook('onClose', async () => autocure.detach());
// Register your routes here, then start the app with app.listen().
```

Call `await app.close()` on shutdown. Both framework adapters forward object request bodies and read the replay marker from the request. `attach()` returns the active client or `null` when no URL is set. It installs an `uncaughtExceptionMonitor` listener. Node retains its normal fatal exception behavior, so delivery just before process exit is best effort. `detach()` removes the listener and disconnects the client.

### Direct Node client

For an independent client without a process listener, call `createClient` from `js_client`. The example uses the default server at `ws://127.0.0.1:9292`. For other servers pass the complete registration URL as `serverUrl` in the options. The third argument to `error` holds the original error and optional request fields. `reconnectDelay` is in milliseconds. The Python clients use seconds.

```js
const { createClient } = require('./js_client');
const client = createClient('catalog-svc', { serviceName: 'catalog', capacity: 256 });
client.on('message', event => {
  if (event.type === 'analysis_complete') console.log(event.payload.report_id);
});

function reportLookup(error) {
  client.error(error.message, { operation: 'lookup' }, {
    error, endpoint: '/items', method: 'GET', responseStatus: 500,
  });
}

function shutdown() {
  client.disconnect();
}
```

Call `shutdown()` when the service stops. Inspect `connected`, `dropped`, `lastError` and `lastResult` on the client. `new SelfHealerClient({ serverUrl })` uses the default export of `js_client` and requires a separate `connect()` call.

## Raw WebSocket protocol

Connect to `/ws/logs/{user_id}` using `ws` or `wss`. In production, the service ID must be registered and visible to the authenticated account, and the handshake must carry a same-host Origin when Origin is present plus either a same-origin session cookie, `Authorization: Bearer <session_token>`, or a scoped admin-provisioned `Authorization: Bearer acs_...` service token (service tokens cannot access HTTP APIs or `/ws/dashboard`; trusted-local remains unauthenticated). Send one JSON object per text or UTF-8 binary frame. For example, a service with a failing lookup at `src/catalog.py` line 12 could send this frame.

```json
{
  "level": "ERROR",
  "message": "IndexError: list index out of range",
  "source": "catalog",
  "source_file": "src/catalog.py",
  "line_number": 12,
  "stack_trace": "Traceback (most recent call last):\n  File \"src/catalog.py\", line 12, in first\n    return items[0]\nIndexError: list index out of range",
  "api_endpoint": "/items",
  "http_method": "GET",
  "response_status": 500,
  "metadata": { "operation": "lookup" }
}
```

- The connection URL determines `user_id`. `source` labels the application. An omitted timestamp defaults to the server's current time. Supply an ISO 8601 timestamp with an offset to preserve the event time.
- `level` defaults to `INFO`. `DEBUG`, `INFO` and `WARNING` are buffered. `ERROR`, `CRITICAL` and `FATAL` can start analysis. Use uppercase values. `message` defaults to an empty string.
- Include the traceback and one-based line number. A parsed stack frame takes precedence over the explicit `source_file` and `line_number`. Use JSON objects for `payload` and `metadata`.
- For a request marked `autocure-try: true`, set `is_autocure_try` to `true`. A Boolean `autocure-try` flag set to `true` in `payload` or `metadata` also suppresses repeat analysis. See [replay scoring](VALIDATION_SYSTEM.md#http-replay-and-confidence).

The server sends events with `type`, `user_id`, `timestamp` and `payload`. Actionable errors receive `error_received`, then `analysis_complete`, `error_ignored` or `analysis_failed`. Malformed frames receive `error`. Ordinary and filtered logs have no acknowledgement. Concurrent analyses may finish out of order. See [the one-error walkthrough](WORKFLOW.md#send-one-error) for a complete sender that waits for a result.

## Delivery and shutdown

The clients queue up to 256 pending messages by default. They send in order and evict the oldest entry when full. `dropped` counts these evictions. Reconnection is enabled by default. The Python stream backs off to 30 seconds and Node retries after its configured delay. Stopping a running client cancels reconnects and clears its pending queue. A completed send only tells you that the socket accepted the message. Use the report ID or the [report API](WORKFLOW.md#interpret-the-result) to confirm that analysis finished.
