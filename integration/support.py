"""Loopback application and disposable Git fixtures shared by integration lanes."""

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import uuid


class Blocked(Exception):
    """A required local tool or package is unavailable."""


@dataclass(frozen=True)
class Context:
    root: Path
    artifacts: Path
    lane: str
    pg_bin: Path | None = None
    redis_server: Path | None = None
    browser_path: Path | None = None

    def note(self, message):
        print(f'[{self.lane}] {message}', flush=True)


def wait_for(probe, timeout=20, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        remaining = deadline - time.monotonic()
        if remaining < 0:
            break
        if result:
            return result
        time.sleep(min(0.1, remaining))
    raise TimeoutError(f'{probe.__qualname__} not ready within {timeout}s')


class _DrillHTTP:
    """HTTPX timeouts apply per I/O phase. Also check the whole operation."""

    def __init__(self, client):
        self.client = client

    def _request(self, method, path, *, deadline=None, timeout=15, **kwargs):
        start = time.monotonic()
        end = start + min(15, timeout)
        if deadline is not None:
            end = min(end, deadline)
        if end <= start:
            raise TimeoutError('HTTP operation deadline expired')
        phase_timeout = min(15.0, end - start)
        response = method(path, timeout=phase_timeout, **kwargs)
        if time.monotonic() > end:
            raise TimeoutError('HTTP response exceeded deadline')
        return response

    def get(self, path, **kwargs):
        return self._request(self.client.get, path, **kwargs)

    def post(self, path, **kwargs):
        return self._request(self.client.post, path, **kwargs)

    def close(self):
        self.client.close()


def git(path, *args):
    result = subprocess.run(['git', *args], cwd=path, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError(f'git {args[0]}: {result.stderr.decode(errors="replace")}')
    return result.stdout


def make_origin(ctx):
    root = Path(tempfile.mkdtemp(dir=ctx.root, prefix='fixture-'))
    source, origin = root / 'catalog', root / 'catalog.git'
    git(root, 'init', '-b', 'main', str(source))
    (source / 'processor.py').write_bytes(b'def pick(data):\n    return data[0]\n')
    (source / 'processor.js').write_bytes(
        b'module.exports = function pick() {\n    throw new TypeError("empty catalog");\n};\n')
    (source / 'notes.txt').write_bytes(b'tracked\n')
    git(source, 'add', '.')
    git(source, 'commit', '-m', 'Catalog fixture')
    git(root, 'clone', '--bare', '--', source.as_uri(), str(origin))
    return source, origin


class Server:
    """Start a new process for each entry. Reuse only the lane's persistent data."""

    _crash = False
    _lifetime = 120
    _shutdown = b'SELF-HEALING SYSTEM SHUTDOWN COMPLETE'

    def __init__(self, ctx):
        self.ctx = ctx
        name = f'server-{uuid.uuid4().hex[:12]}'
        self.control = ctx.root / name
        self.log = ctx.artifacts / f'{name}.log'
        self.http = None
        self._nested = ctx.lane in ('operations', 'workload')
        self._pid = None

    def _configure(self):
        """Operations may install a private control flag before launch."""

    def _supervise(self, command):
        try:
            from healing.test_runner import run_tests

            self._result = run_tests(command, cwd=str(self.ctx.root), timeout=self._lifetime)
        except BaseException as exc:
            self._failure = exc

    def _announce(self):
        path = self.control / 'pid'
        if self._pid is None and path.exists():
            value = path.read_bytes()
            if not re.fullmatch(rb'[1-9][0-9]*', value):
                raise RuntimeError('Invalid server PID')
            self._pid = int(value)
            self.ctx.note(f'Started server pid={self._pid}, log={self.log.name}')

    def __enter__(self):
        self.control.mkdir()
        script = Path(__file__).resolve().with_name('serve.py')
        command = [sys.executable, '-I', '-B', '-u', '-X', 'utf8', str(script)]
        if self._nested:
            self._configure()
            command.extend(['--fixture', str(self.control)])
            self._failure = None
            self._thread = threading.Thread(target=self._supervise, args=(command,), daemon=True)
            self._deadline = time.monotonic() + 35
            self._thread.start()
        else:
            with self.log.open('xb') as stream:
                self.process = subprocess.Popen(
                    [*command, str(self.control)], cwd=self.ctx.root,
                    stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT)
            self.ctx.note(f'Started server pid={self.process.pid}, log={self.log.name}')
        try:
            wait_for(self._healthy, timeout=35)
            options = {'timeout': self._remaining(15)} if self._nested else {}
            status = self.http.get('/api/v1/status', **options).raise_for_status().json()
            assert status['ai_provider'] == 'mock'
            if self._nested:
                self._remaining(15)
            return self
        except BaseException:
            self._stop(failed=True)
            raise

    def _remaining(self, timeout):
        if not self._thread.is_alive():
            raise RuntimeError('Server exited during startup')
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Server startup exceeded 35s')
        return min(remaining, timeout)

    def _healthy(self):
        import httpx

        if self._nested:
            self._announce()
            self._remaining(2)
            if self._pid is None:
                return False
        elif self.process.poll() is not None:
            raise RuntimeError(f'Server exited during startup; see {self.log}')
        port = self.control / 'port'
        if self.http is None:
            if not port.exists():
                return False
            self.url = f'http://127.0.0.1:{int(port.read_text(encoding="ascii"))}'
            self.http = httpx.Client(base_url=self.url, trust_env=False, timeout=15 if self._nested else 10)
            if self._nested:
                self.http = _DrillHTTP(self.http)
        try:
            timeout = self._remaining(2) if self._nested else 2
            return self.http.get('/health', timeout=timeout).raise_for_status().json()['status'] == 'healthy'
        except (httpx.ConnectError, httpx.TimeoutException):
            return False

    def _check_exit(self, result, stopped):
        self._announce()
        code, outcome = (74, 'completed-fail') if self._crash else (0, 'completed-pass')
        if (self._pid is None or result.tree_stopped is not True or result.error is not None
                or type(result.duration_seconds) not in (int, float) or not 0 <= result.duration_seconds <= self._lifetime
                or result.outcome != outcome or type(result.exit_code) is not int or result.exit_code != code):
            raise RuntimeError('Server supervisor could not certify exit')
        with (self.control / 'raw.log').open('rb') as raw:
            if self._crash:
                if stopped or any(self._shutdown in line for line in raw):
                    raise RuntimeError('Unexpected graceful exit during publication')
            elif (not stopped or not (self.control / 'stopped').is_file()
                  or not any(line.rsplit(b'|', 1)[-1].strip() == self._shutdown for line in raw)):
                raise RuntimeError('Missing server shutdown evidence')

    def _join(self):
        self._thread.join(timeout=15)
        if self._thread.is_alive():
            raise TimeoutError('Server did not exit within 15s')

    def _finish_nested(self, early):
        if self._failure is not None:
            self._announce()
            raise self._failure
        self._check_exit(self._result, (self.control / 'stopped').exists())
        if early:
            raise RuntimeError('Server exited before stop was requested')
        # Neither the supervisor output nor any raw server line may be retained.
        line = f'pid={self._pid} exit={self._result.exit_code} tree_stopped=1\n'
        with self.log.open('xb') as stream:
            stream.write(line.encode('ascii'))
            if not self._crash:
                stream.write(self._shutdown + b'\n')

    def _stop_nested(self, failed):
        early = False
        try:
            if self.http is not None:
                self.http.close()
            if self._crash and not failed:
                # Let the post-response task reach the crash point on its own.
                self._join()
            elif not self._crash:
                early = not self._thread.is_alive()
        finally:
            try:
                if self._thread.is_alive():
                    (self.control / 'stop').touch()
            finally:
                self._join()
                self._finish_nested(early)

    def _stop(self, failed=False):
        if self._nested:
            self._stop_nested(failed)
            return
        try:
            if self.http is not None:
                self.http.close()
            (self.control / 'stop').touch()
            if self.process.wait(timeout=15) != 0 or not (self.control / 'stopped').exists():
                raise RuntimeError(f'Server failed to shut down cleanly; see {self.log}')
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=5)

    def __exit__(self, exc_type, *_):
        self._stop(failed=exc_type is not None)

    def register(self, uid, origin):
        assert origin.resolve().is_relative_to(self.ctx.root)
        result = self.http.post('/api/v1/register', json={
            'user_id': uid, 'repo_url': origin.as_uri(), 'repo_token': 'local-integration-only',
            'base_branch': 'main',
        }).raise_for_status().json()
        assert result['websocket_url'] == self.ws(uid)
        self.ready(uid)
        return result['websocket_url']

    def ready(self, uid):
        options = {'deadline': time.monotonic() + 15} if self._nested else {}

        def attached():
            data = self.http.get(f'/api/v1/repo/{uid}/status', **options).raise_for_status().json()
            if data['status'] != 'ready':
                return None
            path = Path(data['local_path']).resolve()
            assert path.is_relative_to(Path(os.environ['AUTOCURE_DATA_ROOT']) / 'repos' / uid)
            assert data['current_branch'] == 'main' and (path / '.git').is_dir()
            return path

        return wait_for(attached, timeout=15 if self._nested else 20, **options)

    def ws(self, uid):
        return self.url.replace('http:', 'ws:') + f'/ws/logs/{uid}'

    def report(self, uid):
        options = {'deadline': time.monotonic() + 15} if self._nested else {}

        def persisted():
            data = self.http.get('/api/v1/reports', params={'user_id': uid}, **options).raise_for_status().json()
            if not data['total']:
                return None
            assert data['total'] == len(data['reports']) == 1
            report = self.detail(data['reports'][0]['report_id'], **options)
            assert report['user_id'] == uid and report['report_type'] == 'analysis'
            return report

        return wait_for(persisted, timeout=15 if self._nested else 20, **options)

    def detail(self, rid, *, deadline=None):
        options = {'deadline': deadline} if deadline is not None else {}
        detail = self.http.get(f'/api/v1/reports/{rid}', **options).raise_for_status().json()
        assert detail['report_id'] == rid
        return detail


def emit_python(app, uid, source):
    from websocket_client.autocure_handler import attach_autocure

    pick = runpy.run_path(str(source / 'processor.py'))['pick']
    logger = logging.getLogger(f'catalog.{uid}')
    handler = attach_autocure(app.ws(uid), uid, logger.name, source_root=source)
    try:
        try:
            pick([])
        except IndexError:
            logger.exception('Catalog lookup failed')
        else:
            raise AssertionError('The fixture must raise IndexError')
        event = wait_for(lambda: handler.last_result, timeout=15 if getattr(app, '_nested', False) else 20)
        assert event['type'] == 'analysis_complete', event
        detail = app.report(uid)
        assert event['payload']['report_id'] == detail['report_id']
        assert handler.dropped == 0
        return detail
    finally:
        handler.close()
