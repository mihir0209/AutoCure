"""Loopback application and disposable Git fixtures shared by integration lanes."""

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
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


def wait_for(probe, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.1)
    raise TimeoutError(f'{probe.__qualname__} not ready within {timeout}s')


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

    def __init__(self, ctx):
        self.ctx = ctx
        name = f'server-{uuid.uuid4().hex[:12]}'
        self.control = ctx.root / name
        self.log = ctx.artifacts / f'{name}.log'
        self.http = None

    def __enter__(self):
        self.control.mkdir()
        script = Path(__file__).with_name('serve.py')
        with self.log.open('xb') as stream:
            self.process = subprocess.Popen(
                [sys.executable, '-I', '-B', '-u', '-X', 'utf8', str(script), str(self.control)],
                cwd=self.ctx.root, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT)
        self.ctx.note(f'Started server pid={self.process.pid}, log={self.log.name}')
        try:
            wait_for(self._healthy, timeout=35)
            status = self.http.get('/api/v1/status').raise_for_status().json()
            assert status['ai_provider'] == 'mock'
            return self
        except BaseException:
            self._stop()
            raise

    def _healthy(self):
        import httpx

        if self.process.poll() is not None:
            raise RuntimeError(f'Server exited during startup; see {self.log}')
        port = self.control / 'port'
        if self.http is None:
            if not port.exists():
                return False
            self.url = f'http://127.0.0.1:{int(port.read_text(encoding="ascii"))}'
            self.http = httpx.Client(base_url=self.url, trust_env=False, timeout=10)
        try:
            return self.http.get('/health', timeout=2).raise_for_status().json()['status'] == 'healthy'
        except (httpx.ConnectError, httpx.TimeoutException):
            return False

    def _stop(self):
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

    def __exit__(self, *_):
        self._stop()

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
        def attached():
            data = self.http.get(f'/api/v1/repo/{uid}/status').raise_for_status().json()
            if data['status'] != 'ready':
                return None
            path = Path(data['local_path']).resolve()
            assert path.is_relative_to(Path(os.environ['AUTOCURE_DATA_ROOT']) / 'repos' / uid)
            assert data['current_branch'] == 'main' and (path / '.git').is_dir()
            return path

        return wait_for(attached)

    def ws(self, uid):
        return self.url.replace('http:', 'ws:') + f'/ws/logs/{uid}'

    def report(self, uid):
        def persisted():
            data = self.http.get('/api/v1/reports', params={'user_id': uid}).raise_for_status().json()
            if not data['total']:
                return None
            assert data['total'] == len(data['reports']) == 1
            report = self.detail(data['reports'][0]['report_id'])
            assert report['user_id'] == uid and report['report_type'] == 'analysis'
            return report

        return wait_for(persisted)

    def detail(self, rid):
        detail = self.http.get(f'/api/v1/reports/{rid}').raise_for_status().json()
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
        event = wait_for(lambda: handler.last_result)
        assert event['type'] == 'analysis_complete', event
        detail = app.report(uid)
        assert event['payload']['report_id'] == detail['report_id']
        assert handler.dropped == 0
        return detail
    finally:
        handler.close()
