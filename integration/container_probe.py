"""Seed or verify the private Compose project, via python - {seed,restore}."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import sys
import time
import traceback

import httpx
import psycopg2
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from websockets.sync.client import connect

APP = Path('/app')
DATA = APP / 'data'
SOURCE, ORIGIN, STATE = DATA / 'catalog', DATA / 'catalog.git', DATA / 'probe.json'
USER = 'compose-demo'
REGISTRATION = {'user_id': USER, 'repo_url': ORIGIN.as_uri(), 'base_branch': 'main'}
WS = f'ws://127.0.0.1:9292/ws/logs/{USER}'
SENTINEL = 'phase3:sentinel'
PROCESSOR = b'def pick(data):\n    return data[0]\n'


def preflight(mode):
    project = os.getenv('AUTOCURE_VERIFY_PROJECT', '')
    marker = DATA / '.ac-verifier'
    assert re.fullmatch(r'acverify[0-9a-f]{32}', project), 'Invalid verifier project'
    assert marker.resolve() == marker and marker.is_file(), 'Missing regular scratch marker'
    assert marker.read_bytes() == project.encode(), 'Mismatched scratch marker'
    for key, expected in {
        'GIT_ALLOW_PROTOCOL': 'file', 'AI_PROVIDER': 'mock', 'ENABLE_EMAIL_NOTIFICATIONS': 'false',
        'GIT_PULL_INTERVAL': '0', 'AUTOCURE_DATA_ROOT': '/app', 'DB_TYPE': 'postgres',
        'DB_HOST': 'postgres', 'DB_PORT': '5432', 'REDIS_HOST': 'redis', 'REDIS_PORT': '6379',
        'REDIS_DB': '0',
    }.items():
        assert os.getenv(key) == expected, f'Unexpected verifier setting: {key}'
    assert os.getenv('REDIS_PASSWORD'), 'Missing verifier Redis password'
    for path in APP.rglob('*'):
        # The seed creates two Git working trees on the writable binds.
        if mode == 'restore' and path.name == '.git' and (
            path.parent == SOURCE or path.parent.parent == APP / 'repos' / USER
        ):
            continue
        assert path.name not in {'.env', '.git', 'test-results', 'node_modules'}, f'Unexpected {path.name} in /app'


def git(path, *args):
    result = subprocess.run(['git', *args], cwd=path, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, f'Fixture git {args[0]} failed'
    return result.stdout.strip()


def register(http):
    SOURCE.mkdir()
    git(SOURCE, 'init', '-b', 'main')
    git(SOURCE, 'config', 'user.name', 'Compose Fixture')
    git(SOURCE, 'config', 'user.email', 'fixture@example.invalid')
    (SOURCE / 'processor.py').write_bytes(PROCESSOR)
    git(SOURCE, 'add', 'processor.py')
    git(SOURCE, 'commit', '-m', 'Catalog fixture')
    git(DATA, 'clone', '--bare', '--', SOURCE.as_uri(), str(ORIGIN))
    response = http.post('/api/v1/register', json=REGISTRATION)
    assert response.status_code == 200 and response.json()['websocket_url'] == WS, 'Registration failed'


def wait_for(probe, message):
    deadline = time.monotonic() + 35  # Leave room for the final bounded request.
    while time.monotonic() < deadline:
        if result := probe():
            return result
        time.sleep(0.2)
    raise AssertionError(message)


def checkout(http):
    user = http.get(f'/api/v1/user/{USER}').raise_for_status().json()
    assert REGISTRATION.items() <= user.items(), 'Active registration does not match fixture'
    login = http.post('/login', data={'username': USER, 'password': USER})
    assert login.status_code == 302 and login.headers.get('location') == '/', 'Viewer login failed'
    assert http.get('/reports').status_code == 200, 'Viewer cannot access reports'

    def ready():
        repo = http.get(f'/api/v1/repo/{USER}/status').raise_for_status().json()
        if repo['status'] == 'ready':
            return repo

    repo = wait_for(ready, 'Checkout did not become ready')
    path = Path(repo['local_path']).resolve()
    assert path.parent == APP / 'repos' / USER and (path / '.git').is_dir(), 'Unexpected checkout path'
    assert repo['current_branch'] == git(path, 'branch', '--show-current') == 'main', 'Expected main checkout'
    assert repo['latest_commit'] == git(SOURCE, 'rev-parse', 'HEAD'), 'Unexpected checkout commit'
    return path, repo['latest_commit']


def error_entry():
    pick = runpy.run_path(str(SOURCE / 'processor.py'))['pick']
    try:
        pick([])
    except IndexError as exc:
        trace = traceback.TracebackException.from_exception(exc, limit=-1)
        trace.stack[-1].filename = 'processor.py'
        return {'level': 'ERROR', 'source': USER, 'message': f'IndexError: {exc}',
                'source_file': 'processor.py', 'line_number': trace.stack[-1].lineno,
                'stack_trace': ''.join(trace.format())}
    raise AssertionError('Fixture did not raise IndexError')


def send_log(cache, entry):
    def buffered():
        latest = json.loads(cache.lindex(f'autocure:logs:{USER}', -1) or '{}')
        return latest.get('message') == entry['message'] and latest.get('level') == entry['level']

    with connect(WS, proxy=None, open_timeout=5, close_timeout=2) as ws:
        ws.send(json.dumps(entry))
        rid = None
        if entry['level'] == 'ERROR':
            for expected in ('error_received', 'analysis_complete'):
                event = json.loads(ws.recv(timeout=10))
                assert event['type'] == expected and event['user_id'] == USER, f'Expected {expected}'
            assert event['payload']['email_sent'] is False, 'Unexpected mail delivery'
            rid = event['payload']['report_id']
        wait_for(buffered, 'WebSocket log missing from Redis')
        assert not cache.exists(f'logs:{USER}:'), 'Legacy log buffer was written'
        return rid


def postgres_report(report):
    db = psycopg2.connect(host=os.environ['DB_HOST'], port=os.environ['DB_PORT'],
                          dbname=os.environ['DB_NAME'], user=os.environ['DB_USER'],
                          password=os.environ['DB_PASSWORD'], connect_timeout=5,
                          options='-c statement_timeout=5000')
    with closing(db), db.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_tables WHERE schemaname='public' AND tablename='audit_logs'")
        assert cursor.fetchone(), 'Missing schema.sql table public.audit_logs'
        cursor.execute('SELECT role FROM auth_users WHERE username=%s', (USER,))
        assert cursor.fetchall() == [('viewer',)], 'Missing PostgreSQL viewer'
        cursor.execute('SELECT repo_url, base_branch FROM token_registrations WHERE user_id=%s', (USER,))
        assert cursor.fetchall() == [(ORIGIN.as_uri(), 'main')], 'PostgreSQL registration mismatch'
        cursor.execute('SELECT report_id, file_path, proposals_json, fix_status, branch_name '
                       'FROM store_reports WHERE user_id=%s', (USER,))
        rows = cursor.fetchall()
        assert len(rows) == 1, 'Expected one PostgreSQL report'
        rid, path, proposals, status, branch = rows[0]
        assert rid == report['report_id'] and status == 'pending' and not branch, 'Unexpected report row'
        assert json.loads(proposals) == report['proposals'], 'PostgreSQL proposal mismatch'
        return Path(path)


def report_digest(http, rid):
    assert re.fullmatch(r'[0-9a-f]{12}', rid), 'Invalid report ID'
    url = f'/api/v1/reports/{rid}'
    report = http.get(url).raise_for_status().json()
    assert report['report_id'] == rid and report['user_id'] == USER, 'Report identity mismatch'
    assert report['report_type'] == 'analysis' and 'Mock analysis' in report['root_cause'], 'Expected mock analysis'
    assert report['error_type'] == 'IndexError', 'Expected IndexError report'
    assert (report['source_file'], report['line_number']) == ('processor.py', 2), 'Incorrect error location'
    assert report['fix_status'] == 'pending' and not report['publication_blocker'], 'Expected pending fix'
    assert report['proposals_count'] == len(report['proposals']) == 1, 'Expected one proposal'
    proposal = report['proposals'][0]
    assert proposal['target_file'] == 'processor.py' and proposal['line_number'] == 2, 'Incorrect fix location'
    assert proposal['original_code'] == 'return data[0]', 'Incorrect original code'
    assert proposal['suggested_code'] != proposal['original_code'], 'Expected replacement for the failing line'
    path = postgres_report(report)
    assert path == path.resolve() and path.parent == APP / 'reports', 'Unexpected HTML path'
    assert path.name == report['file_name'] and path.is_file(), 'Missing report file'
    html = path.read_bytes()
    assert b'Mock analysis' in html and b'IndexError' in html, 'Invalid report HTML'
    assert http.get(url + '/view').raise_for_status().content == html, 'Served report differs from disk'
    return hashlib.sha256(html).hexdigest()


def run(mode, http, cache):
    status = http.get('/api/v1/status').raise_for_status().json()
    assert status['ai_provider'] == 'mock', 'Application must use mock AI'
    seed = mode == 'seed'
    if seed:
        assert not STATE.exists() and not cache.exists(
            SENTINEL, f'logs:{USER}:', f'autocure:logs:{USER}',
            f'autocure:live:connection:{USER}'), 'Stale seed state'
        assert not cache.keys('autocure:live:connection:*'), 'Stale live connection state'
        register(http)
    path, head = checkout(http)
    marker = path / 'checkout-marker.txt'
    if seed:
        token = secrets.token_hex(16)
        with marker.open('x') as stream:
            stream.write(token)
        rid = send_log(cache, error_entry())
        assert cache.set(SENTINEL, token, nx=True), 'Could not create Redis sentinel'
    else:
        saved = json.loads(STATE.read_bytes())
        rid, token = saved['report_id'], saved['sentinel']
        assert saved['head'] == head, 'Checkout HEAD changed after replacement'
    assert marker.is_file() and marker.read_text() == token, 'Untracked checkout marker mismatch'
    assert cache.get(SENTINEL) == token and cache.ttl(SENTINEL) == -1, 'Redis sentinel missing or expiring'
    assert git(path, 'rev-parse', 'HEAD') == head, 'Checkout HEAD changed'
    assert git(path, 'status', '--porcelain') == f'?? {marker.name}', 'Unexpected checkout changes'
    assert git(ORIGIN, 'show-ref') == f'{head} refs/heads/main', 'Unexpected publication or main change'
    digest = report_digest(http, rid)
    result = {'report_id': rid, 'html_sha256': digest}
    if seed:
        with STATE.open('x') as stream:
            json.dump(dict(result, sentinel=token, head=head), stream)
    else:
        assert digest == saved['html_sha256'], 'Report bytes changed after replacement'
        send_log(cache, {'level': 'INFO', 'message': f'Restored {secrets.token_hex(16)}'})
    return dict(mode=mode, **result)


if __name__ == '__main__':
    if not __debug__ or sys.argv[1:] not in (['seed'], ['restore']):
        raise SystemExit('Use unoptimized Python with seed or restore')
    try:
        preflight(sys.argv[1])
        with (
            httpx.Client(base_url='http://127.0.0.1:9292', trust_env=False, follow_redirects=False, timeout=5) as client,
            Redis(host='redis', socket_timeout=3, socket_connect_timeout=3,
                  password=os.environ['REDIS_PASSWORD'],
                  decode_responses=True, retry=Retry(NoBackoff(), 0)) as redis,
        ):
            result = run(sys.argv[1], client, redis)
    except Exception as exc:
        # Library errors may include credentials or response bodies.
        frames = traceback.extract_tb(exc.__traceback__)
        if isinstance(exc, AssertionError) and frames[-1].filename == __file__:
            raise SystemExit(str(exc)) from None
        frame = next(f for f in reversed(frames) if f.filename == __file__)
        raise SystemExit(f'{type(exc).__name__} in {frame.name} at line {frame.lineno}') from None
    print(json.dumps(result))
