"""Exercise the entrypoint offline. The only real child is a sleeping Python stub."""

import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg2
import pytest
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry


SCRIPT = Path(__file__).resolve().parents[1] / "docker/entrypoint.py"
SPEC = importlib.util.spec_from_file_location("container_entrypoint", SCRIPT)
entry = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(entry)
SECRET = "hidden 'value' \\test"
OK = SimpleNamespace(returncode=0)
FAIL = SimpleNamespace(returncode=1)


@pytest.fixture(autouse=True)
def launch(monkeypatch):
    monkeypatch.delenv("WAIT_FOR_SERVICES_TIMEOUT", raising=False)
    monkeypatch.setenv("UVICORN_RELOAD", "true")
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    monkeypatch.setenv("DB_PASSWORD", SECRET)
    monkeypatch.setenv("REDIS_PASSWORD", SECRET)
    execv = Mock(return_value=0)
    monkeypatch.setattr(os, "execv", execv)
    return execv


@pytest.mark.parametrize("row,code", [((1,), 0), ((0,), 1), (RuntimeError(SECRET), 1)])
def test_postgres(monkeypatch, capsys, row, code):
    for key, value in dict(DB_HOST="db", DB_PORT="5433", DB_NAME="my db", DB_USER="my'user").items():
        monkeypatch.setenv(key, value)
    connect = Mock()
    monkeypatch.setattr(psycopg2, "connect", connect)
    connection = connect.return_value
    cursor = connection.cursor.return_value
    cursor.fetchone.side_effect = [row]
    assert entry.main(["--probe", "PostgreSQL"]) == code
    connect.assert_called_once_with(host="db", port=5433, dbname="my db", user="my'user",
                                    password=SECRET, connect_timeout=2, options="-c statement_timeout=2000")
    cursor.execute.assert_called_once_with("SELECT 1")
    cursor.close.assert_called_once_with()
    connection.close.assert_called_once_with()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("reply,code", [(True, 0), ("ERR", 1), (RuntimeError(SECRET), 1)])
def test_redis(monkeypatch, capsys, reply, code):
    monkeypatch.setenv("REDIS_HOST", "cache")
    monkeypatch.setenv("REDIS_PORT", "6380")
    monkeypatch.setenv("REDIS_DB", "4")
    client = Mock()
    monkeypatch.setattr(redis, "Redis", client)
    client.return_value.ping.side_effect = [reply]
    assert entry.main(["--probe", "Redis"]) == code
    client.assert_called_once_with(host="cache", port=6380, db=4, password=SECRET,
                                   socket_connect_timeout=2, socket_timeout=2, retry=Retry(NoBackoff(), 0))
    client.return_value.close.assert_called_once_with()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("status,body,code", [
    (200, b'{"status":"healthy","version":"2"}', 0), (302, b'{"status":"healthy"}', 1),
    (503, b'{"status":"healthy"}', 1), (200, b'{"status":"unhealthy"}', 1),
    (200, b'[]', 1), (200, b'bad json', 1), (200, OSError(SECRET), 1),
])
def test_http(monkeypatch, capsys, status, body, code):
    http = Mock()
    monkeypatch.setattr(entry, "HTTPConnection", http)
    connection = http.return_value
    response = connection.getresponse.return_value
    response.status = status
    response.read.side_effect = [body]
    assert entry.main(["--probe", "HTTP"]) == code
    http.assert_called_once_with("127.0.0.1", 9292, timeout=2)
    connection.request.assert_called_once_with("GET", "/health")
    response.close.assert_called_once_with()
    connection.close.assert_called_once_with()
    assert capsys.readouterr() == ("", "")


class Clock:
    now = 0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


@pytest.fixture
def supervisor(monkeypatch):
    clock = Clock()
    child = Mock(return_value=OK)
    monkeypatch.setattr(entry, "time", clock)
    monkeypatch.setattr(subprocess, "run", child)
    return child, clock


def test_retry_then_exec(supervisor, launch, capsys):
    child, clock = supervisor
    child.side_effect = [OSError(SECRET), OK, FAIL, OK, OK]
    assert entry.main([]) == 0
    assert clock.now == 2
    assert [call.args[0][-1] for call in child.call_args_list] == [
        "PostgreSQL", "PostgreSQL", "Redis", "Redis", "PostgreSQL"]
    for call in child.call_args_list:
        assert call.args[0][:-1] == [sys.executable, "-I", "-B", str(SCRIPT), "--probe"]
        assert call.kwargs == dict(timeout=2, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
    launch.assert_called_once_with(sys.executable, [sys.executable, "/app/src/main.py"])
    assert os.environ["UVICORN_RELOAD"] == "false"
    assert os.environ["WEB_CONCURRENCY"] == "1"
    assert capsys.readouterr() == ("Waiting for PostgreSQL\nWaiting for Redis\n", "")


@pytest.mark.parametrize("seconds", ["", "0", "-2", "1.5", SECRET])
def test_invalid_timeout(supervisor, launch, monkeypatch, capsys, seconds):
    monkeypatch.setenv("WAIT_FOR_SERVICES_TIMEOUT", seconds)
    assert entry.main([]) != 0
    supervisor[0].assert_not_called()
    launch.assert_not_called()
    assert capsys.readouterr() == ("", "WAIT_FOR_SERVICES_TIMEOUT must be a positive integer\n")


def test_default_deadline(supervisor, launch, capsys):
    child, clock = supervisor
    child.side_effect = subprocess.TimeoutExpired(SECRET, 2)
    assert entry.main([]) == 1
    assert clock.now == child.call_count == 120
    launch.assert_not_called()
    assert capsys.readouterr() == ("Waiting for PostgreSQL\n", "Timed out waiting for PostgreSQL\n")


def test_redis_outage_reports_redis(supervisor, launch, monkeypatch, capsys):
    child, clock = supervisor
    monkeypatch.setenv("WAIT_FOR_SERVICES_TIMEOUT", "3")
    child.side_effect = [OK, FAIL, FAIL, FAIL]
    assert entry.main([]) == 1
    assert clock.now == 3
    assert [call.args[0][-1] for call in child.call_args_list] == ["PostgreSQL", "Redis", "Redis", "Redis"]
    launch.assert_not_called()
    assert capsys.readouterr() == ("Waiting for Redis\n", "Timed out waiting for Redis\n")


def test_deadline_checked_before_exec(supervisor, launch, monkeypatch):
    _, clock = supervisor

    def passing_probe(name, deadline):
        if name == "Redis":
            clock.now = deadline
        return True

    monkeypatch.setattr(entry, "_run_probe", passing_probe)
    assert entry.main([]) == 1
    launch.assert_not_called()


@pytest.mark.parametrize("args,limit,error", [
    ([], 3, "Timed out waiting for Redis"), (["--check"], 10, "Redis check failed"),
])
def test_one_deadline_rejects_late_success(supervisor, launch, monkeypatch, capsys, args, limit, error):
    child, clock = supervisor
    monkeypatch.setenv("WAIT_FOR_SERVICES_TIMEOUT", "3")

    def delayed(*args, **kwargs):
        clock.now = limit - 0.25 if child.call_count == 1 else limit + 0.01
        return OK

    child.side_effect = delayed
    assert entry.main(args) == 1
    assert [call.kwargs["timeout"] for call in child.call_args_list] == [2, 0.25]
    launch.assert_not_called()
    assert capsys.readouterr() == ("", error + "\n")


@pytest.mark.parametrize("http_result,code", [(OK, 0), (FAIL, 1)])
def test_check_once(supervisor, launch, http_result, code):
    child, clock = supervisor
    child.side_effect = [OK, OK, http_result]
    assert entry.main(["--check"]) == code
    assert [call.args[0][-1] for call in child.call_args_list] == ["PostgreSQL", "Redis", "HTTP"]
    assert clock.now == 0
    launch.assert_not_called()


def test_invalid_command_cannot_launch(supervisor, launch):
    for args in [["--other"], ["--probe"], ["--probe", "other"], ["--check", "extra"]]:
        assert entry.main(args) != 0
    supervisor[0].assert_not_called()
    launch.assert_not_called()


def test_hanging_probe_is_killed(monkeypatch, tmp_path):
    script = tmp_path / "hang.py"
    script.write_text("from pathlib import Path\nimport time\n"
                      "Path(__file__).with_suffix('.started').touch()\ntime.sleep(5)\n")
    monkeypatch.setattr(entry, "__file__", str(script))
    # Avoid the Windows venv launcher leaving a second Python process behind.
    monkeypatch.setattr(entry, "sys", SimpleNamespace(executable=sys._base_executable))
    assert not entry._run_probe("PostgreSQL", time.monotonic() + 10)
    assert script.with_suffix(".started").exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux container signals')
def test_term_during_probe_reaps_child_before_exit(monkeypatch, tmp_path, launch):
    probe = tmp_path / 'waiting.py'
    probe.write_text('import os, signal, time\nfrom pathlib import Path\n'
                     'Path(__file__).with_suffix(".pid").write_text(str(os.getpid()))\n'
                     'os.kill(os.getppid(), signal.SIGTERM)\ntime.sleep(30)\n')
    monkeypatch.setattr(entry, '__file__', str(probe))
    previous = signal.getsignal(signal.SIGTERM)
    assert entry.main([]) == 143
    assert signal.getsignal(signal.SIGTERM) == previous
    assert not Path('/proc', probe.with_suffix('.pid').read_text()).exists()
    launch.assert_not_called()


def test_term_during_last_successful_probe_cannot_exec(supervisor, launch):
    child, _ = supervisor

    def finish(*args, **kwargs):
        if child.call_count == 2:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        return OK

    child.side_effect = finish
    assert entry.main([]) == 143
    assert child.call_count == 2
    launch.assert_not_called()
