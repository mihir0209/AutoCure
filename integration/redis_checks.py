"""Exercise the real Redis service, cache wrappers and app across a saved restart."""

import asyncio
import json
import os
import secrets
import socket
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from redis import Redis, exceptions
from redis.backoff import NoBackoff
from redis.retry import Retry
from websockets.sync.client import connect

from integration.support import Blocked, Context, Server, make_origin, wait_for

HOST = "127.0.0.1"
SENTINEL = "phase2:sentinel"


@contextmanager
def _daemon(ctx: Context, snapshot: Path, observer: Redis):
    if not ctx.redis_server or not os.access(ctx.redis_server, os.X_OK):
        raise Blocked("Supply --redis-server pointing to a Redis 7.4 executable")

    # Relative config and data paths also work with the Windows MSYS2 build.
    with (ctx.artifacts / "redis-server.log").open("ab") as log:
        process = subprocess.Popen(
            [ctx.redis_server, "redis.conf"],
            cwd=snapshot.parent,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )

    def ready():
        if process.poll() is not None:
            raise RuntimeError(
                f"Redis exited early ({process.returncode}); see redis-server.log"
            )
        try:
            return observer.ping()
        except exceptions.AuthenticationError:
            raise
        except (exceptions.ConnectionError, exceptions.TimeoutError):
            return False

    try:
        wait_for(ready)
        # MSYS2 can report a different PID from Popen. Check our random filename
        # and the live child before permitting any writes, including SHUTDOWN.
        info = observer.info("server")
        filename = observer.config_get("dbfilename").get("dbfilename")
        if filename != snapshot.name or process.poll() is not None:
            raise RuntimeError("Could not confirm ownership of Redis")
        version = info["redis_version"]
        if not version.startswith("7.4."):
            raise Blocked(f"Redis 7.4 required; found {version}")
        ctx.note(f"Authenticated owned Redis {version} on loopback")
        try:
            yield
        finally:
            if (
                process.poll() is not None
                or observer.info("server")["run_id"] != info["run_id"]
            ):
                raise RuntimeError("Redis exited or changed identity before shutdown")
            observer.shutdown(save=True)
            if process.wait(timeout=10) != 0 or not snapshot.stat().st_size:
                raise RuntimeError("Redis did not save and exit cleanly")
    finally:
        # Startup/identity/shutdown failures may only stop our own process handle.
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


async def _check_buffers_and_expiry(service, observer: Redis):
    for index in range(1001):
        await service.buffer_log("direct", "repo", {"index": index})
    entries = await service.get_buffered_logs("direct", "repo", count=1001)
    assert [e["index"] for e in entries] == list(range(1000, 0, -1))
    assert observer.llen("logs:direct:repo") == 1000
    assert 3590 <= observer.ttl("logs:direct:repo") <= 3600
    await service.clear_log_buffer("direct", "repo")
    assert not observer.exists("logs:direct:repo")

    for index in range(2005):
        await service.append_service_log("durable", {"index": index, "message": f"m{index}"})
    durable = await service.get_service_logs("durable")
    assert [entry["index"] for entry in durable] == list(range(5, 2005))
    assert observer.llen("autocure:logs:durable") == 2000
    assert observer.ttl("autocure:logs:durable") == -1
    assert (await service.get_service_logs("durable", limit=3))[-1]["index"] == 2004
    await service.clear_service_logs("durable")
    assert not observer.exists("autocure:logs:durable")
    observer.rpush("autocure:logs:malformed", "not-json", json.dumps([1]), json.dumps({"ok": True}))
    assert await service.get_service_logs("malformed") == [{"ok": True}]
    await service.clear_service_logs("malformed")

    key = "ratelimit:short:direct"
    assert await service.check_rate_limit("direct", "short", 1, 2) == (True, 1)
    assert await service.check_rate_limit("direct", "short", 1, 2) == (False, 2)
    assert observer.get(key) == "2" and 0 < observer.pttl(key) <= 2000
    wait_for(lambda: not observer.exists(key), timeout=5)
    assert await service.check_rate_limit("direct", "short", 1, 2) == (True, 1)


def _read_sentinel(observer: Redis):
    data = observer.get(SENTINEL)
    assert data is not None, "Missing Redis persistence sentinel"
    return json.loads(data)


async def _check_distributed(ctx: Context, client, observer: Redis):
    from distributed import (
        EVENTS_CHANNEL, PUBLISH_LOCK_PREFIX, acquire_lock, claim_live_connection,
        envelope, live_connection_key, lock_exists, publish_event,
        release_live_connection, release_lock, renew_lock,
        renew_live_connection, restore_live_connection, worker_origin,
    )
    origin = worker_origin()
    key = f"{PUBLISH_LOCK_PREFIX}integration-h5"
    ps = client.pubsub()
    try:
        await ps.subscribe(EVENTS_CHANNEL)
        subscribed = False
        for _ in range(20):
            ack = await ps.get_message(timeout=2.0)
            if ack and ack["type"] == "subscribe":
                subscribed = True
                break
            await asyncio.sleep(0.02)
        assert subscribed
        assert await publish_event(client, origin, "dashboard", {"integration": True})
        message = None
        for _ in range(20):
            candidate = await ps.get_message(timeout=2.0)
            if candidate and candidate["type"] == "message":
                message = candidate
                break
            await asyncio.sleep(0.05)
        assert message
        payload = json.loads(message["data"])
        assert payload == envelope(origin, "dashboard", {"integration": True})
    finally:
        if hasattr(ps, "aclose"):
            await ps.aclose()
        else:
            await ps.close()
    assert await acquire_lock(client, key, origin, ttl=2)
    assert await lock_exists(client, key)
    assert 0 < observer.ttl(key) <= 2
    assert not await acquire_lock(client, key, "other-worker", ttl=2)
    assert not await renew_lock(client, key, "other-worker", ttl=5)
    assert await renew_lock(client, key, origin, ttl=5)
    assert 3 <= observer.ttl(key) <= 5
    assert not await release_lock(client, key, "other-worker")
    assert await lock_exists(client, key)
    assert await release_lock(client, key, origin)
    assert not await lock_exists(client, key)

    live_key = live_connection_key("integration-live")
    previous, pttl = await claim_live_connection(client, "integration-live", "v1", 60)
    assert previous is None and pttl < 0 and observer.get(live_key) == "v1"
    assert 50 <= observer.ttl(live_key) <= 60
    previous, pttl = await claim_live_connection(client, "integration-live", "v2", 60)
    assert previous == "v1" and 0 < pttl <= 60000
    assert await restore_live_connection(client, "integration-live", "v1", "old", 5000) is False
    assert observer.get(live_key) == "v2"
    assert await restore_live_connection(client, "integration-live", "v2", "v1", 12345) is True
    assert observer.get(live_key) == "v1" and 0 < observer.pttl(live_key) <= 12345
    assert await renew_live_connection(client, "integration-live", "v1", 30) is True
    assert 20 <= observer.ttl(live_key) <= 30
    assert await renew_live_connection(client, "integration-live", "other", 30) is False
    assert await release_live_connection(client, "integration-live", "other") is False
    assert await release_live_connection(client, "integration-live", "v1") is True
    assert not observer.exists(live_key)
    ctx.note("Verified real Redis event pub/sub envelope, lock and live-claim ownership/TTL")


async def _check_cache(observer: Redis, generation: int):
    from utils import cache

    value = {"generation": generation}
    assert await cache.set_cached(SENTINEL, value)
    assert await cache.get_cached(SENTINEL) == value
    assert _read_sentinel(observer) == value
    result = await cache.check_rate("direct", "persistent", 10, 3600)
    assert result == (True, generation)
    assert observer.get("ratelimit:persistent:direct") == str(generation)


def _no_errors(app, uid: str):
    started = time.monotonic()
    response = app.http.post(f"/api/v1/analyze/{uid}", timeout=30)
    elapsed = time.monotonic() - started
    assert elapsed <= 30, f"Analysis request took {elapsed:.2f}s"
    assert response.status_code == 200 and response.json()["status"] == "no_errors"
    return elapsed


def _check_app(app, observer: Redis, uid: str, origin: Path):
    url = app.register(uid, origin)
    key = f"autocure:logs:{uid}"
    legacy_key = f"logs:{uid}:"
    assert not observer.exists(key)
    assert not observer.exists(legacy_key)
    message = f"Redis integration: {uid}"
    with connect(url, proxy=None, open_timeout=5, close_timeout=5) as ws:
        ws.send(json.dumps({"level": "INFO", "message": message}))
        entry = json.loads(wait_for(lambda: observer.lindex(key, -1)))
        assert entry["message"] == message and entry["level"] == "INFO"
        assert entry["user_id"] == uid
    assert not observer.exists(legacy_key)
    assert observer.ttl(key) == -1

    for _ in range(10):
        _no_errors(app, uid)
    assert app.http.post(f"/api/v1/analyze/{uid}").status_code == 429
    assert observer.get(f"ratelimit:analysis:{uid}") == "11"
    return entry


async def _exercise(ctx: Context, snapshot: Path, observer: Redis):
    from database.redis_service import redis_service
    from utils import cache

    _, origin = make_origin(ctx)
    try:
        # Keep the connected app alive until after Redis stops, then also test
        # a new app whose startup connection cannot succeed.
        with ExitStack() as connected:
            with _daemon(ctx, snapshot, observer):
                assert observer.dbsize() == 0
                await redis_service.initialize()
                client = redis_service.redis
                assert redis_service._initialized and client is not None
                await _check_buffers_and_expiry(redis_service, observer)
                await _check_distributed(ctx, client, observer)
                await _check_cache(observer, 1)
                app = connected.enter_context(Server(ctx))
                before_entry = _check_app(app, observer, "redis-before", origin)
                ctx.note("Verified buffer, trim, TTL, clear, expiry, WebSocket and 429")

            assert await cache.get_cached(SENTINEL) is None
            assert await cache.check_rate("direct", "persistent", 10, 3600) == (True, 1)
            assert await cache.check_rate("local-limit", "persistent", 2, 3600) == (True, 1)
            assert await cache.check_rate("local-limit", "persistent", 2, 3600) == (True, 2)
            assert await cache.check_rate("local-limit", "persistent", 2, 3600) == (False, 2)
            assert redis_service._initialized and redis_service.redis is client
            live = _no_errors(app, "redis-before")
            for _ in range(9):
                _no_errors(app, "redis-before")
            down_limited = app.http.post("/api/v1/analyze/redis-before", timeout=30)
            assert down_limited.status_code == 429
            assert down_limited.headers.get("retry-after") == "60"

        with Server(ctx) as app:
            cold = _no_errors(app, "redis-before")
        ctx.note(
            "Redis down: cache miss, local fail-closed rate, analyze 429, no_errors from running app "
            f"({live:.2f}s) and app started during outage ({cold:.2f}s)"
        )

        with _daemon(ctx, snapshot, observer):
            assert _read_sentinel(observer) == {"generation": 1}
            assert observer.ttl("autocure:logs:redis-before") == -1
            restored_log = json.loads(observer.lindex(
                "autocure:logs:redis-before", -1))
            assert restored_log == before_entry
            assert restored_log["user_id"] == "redis-before"
            assert (restored_log["message"] == "Redis integration: redis-before"
                    and restored_log["level"] == "INFO")
            await _check_cache(observer, 2)
            assert redis_service._initialized and redis_service.redis is client
            with Server(ctx) as app:
                _check_app(app, observer, "redis-after", origin)
        ctx.note("Verified RDB restore, durable logs, same-client reconnect and fresh app writes")
    finally:
        await redis_service.close()


def run(ctx: Context) -> None:
    directory = ctx.root / "redis"
    directory.mkdir()
    snapshot = directory / f"{secrets.token_hex(16)}.rdb"
    password = secrets.token_hex(32)
    with socket.socket() as reservation:
        reservation.bind((HOST, 0))
        port = reservation.getsockname()[1]
    (directory / "redis.conf").write_text(
        f"bind {HOST}\nport {port}\nprotected-mode yes\ndaemonize no\n"
        f"requirepass {password}\ndir .\ndbfilename {snapshot.name}\n"
        'maxclients 128\nsave ""\nappendonly no\n',
        encoding="ascii",
        newline="\n",
    )
    os.environ.update(
        REDIS_HOST=HOST, REDIS_PORT=str(port), REDIS_PASSWORD=password, REDIS_DB="0"
    )
    with Redis(
        host=HOST,
        port=port,
        password=password,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=5,
        retry=Retry(NoBackoff(), 0),
    ) as observer:
        asyncio.run(_exercise(ctx, snapshot, observer))
