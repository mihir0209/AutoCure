"""Gate startup and container health on bounded, credential-aware probes."""

from contextlib import closing
from http.client import HTTPConnection
import json
import os
import signal
import subprocess
import sys
import time


def _postgres() -> bool:
    import psycopg2

    connection = psycopg2.connect(
        host=os.getenv("DB_HOST", "postgres"), port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "selfhealer"), user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", ""), connect_timeout=2, options="-c statement_timeout=2000",
    )
    with closing(connection), closing(connection.cursor()) as cursor:
        cursor.execute("SELECT 1")
        return cursor.fetchone() == (1,)


def _redis() -> bool:
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    client = Redis(
        host=os.getenv("REDIS_HOST", "redis"), port=int(os.getenv("REDIS_PORT", "6379")),
        db=int(os.getenv("REDIS_DB", "0")), password=os.getenv("REDIS_PASSWORD") or None,
        socket_connect_timeout=2, socket_timeout=2, retry=Retry(NoBackoff(), retries=0),
    )
    with closing(client):
        return client.ping() is True


def _http() -> bool:
    # HTTPConnection connects directly and never follows redirects.
    with closing(HTTPConnection("127.0.0.1", 9292, timeout=2)) as connection:
        connection.request("GET", "/health")
        with closing(connection.getresponse()) as response:
            return response.status == 200 and json.load(response).get("status") == "healthy"


PROBES = {"PostgreSQL": _postgres, "Redis": _redis, "HTTP": _http}


def _run_probe(name: str, deadline: float) -> bool:
    # Bound the entire operation, including name resolution and blocking driver calls.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", __file__, "--probe", name], timeout=min(2, remaining),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and time.monotonic() < deadline


def _start() -> int:
    # PID 1 needs an explicit handler before Uvicorn takes over. Do not raise
    # through subprocess creation: let the bounded probe finish and reap it.
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        return _wait(lambda: stopping)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _wait(stopping) -> int:
    try:
        timeout = int(os.getenv("WAIT_FOR_SERVICES_TIMEOUT", "120"))
        if timeout <= 0:
            raise ValueError
        deadline = time.monotonic() + timeout
    except (ValueError, OverflowError):
        print("WAIT_FOR_SERVICES_TIMEOUT must be a positive integer", file=sys.stderr)
        return 2

    os.environ.update(UVICORN_RELOAD="false", WEB_CONCURRENCY="1")
    pending, other = "PostgreSQL", "Redis"
    announced = set()
    while not stopping():
        # Retry the failing service first, then confirm both in the same attempt.
        if _run_probe(pending, deadline) and not stopping():
            pending, other = other, pending
            if _run_probe(pending, deadline) and time.monotonic() < deadline and not stopping():
                return os.execv(sys.executable, [sys.executable, "/app/src/main.py"])
        if stopping():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f"Timed out waiting for {pending}", file=sys.stderr)
            return 1
        if pending not in announced:
            print(f"Waiting for {pending}", flush=True)
            announced.add(pending)
        if not stopping():
            time.sleep(min(1, remaining))
    return 143


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return _start()
    if args == ["--check"]:
        deadline = time.monotonic() + 10
        for name in PROBES:
            if not _run_probe(name, deadline):
                print(f"{name} check failed", file=sys.stderr)
                return 1
        return 0
    if len(args) == 2 and args[0] == "--probe" and args[1] in PROBES:
        try:
            return 0 if PROBES[args[1]]() else 1
        except Exception:
            # Driver diagnostics may include connection details.
            return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
