"""Offline operations checks: real scratch copies and SQLite, fake Git and servers."""

from contextlib import closing
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from healing import test_runner
from integration import drill, operations as ops, serve, support, workflow


RID, BASE, SHA = 'ab' * 6, 'ba' * 20, 'ca' * 20
BRANCH = f'autocure/fix-{RID}'
PRIVATE = 'private-fixture-value'
OUTPUT = str(subprocess.TimeoutExpired(['git', 'push', PRIVATE], 15))
SHUTDOWN = b'SELF-HEALING SYSTEM SHUTDOWN COMPLETE'


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    root, artifacts = tmp_path / 'scratch', tmp_path / 'evidence'
    root.mkdir()
    artifacts.mkdir()
    monkeypatch.setenv('AUTOCURE_DATA_ROOT', str(root / 'app'))
    return drill.DrillContext(root, artifacts, 'operations')


def _evidence(ctx):
    for path in ctx.artifacts.rglob('*'):
        if path.is_file():
            assert PRIVATE.encode() not in path.read_bytes()
    return drill.read_record(ctx.artifacts / f'{ctx.lane}.json')


def _sql(ctx, db, statement, values=()):
    with closing(sqlite3.connect(ctx.root / 'app' / 'data' / f'{db}.db')) as conn, conn:
        return conn.execute(statement, values).fetchall()


@pytest.fixture
def catalog(ctx, monkeypatch):
    """Populate expected rows and worktree bytes; all Git observations are synthetic."""
    app, source, origin = ctx.root / 'app', ctx.root / 'source', ctx.root / 'origin'
    checkout = app / 'repos' / ops._UID / 'catalog'
    source.mkdir()
    origin.mkdir()
    (checkout / '.git' / 'objects').mkdir(parents=True)
    (checkout / '.git' / 'objects' / 'one.pack').write_bytes(b'object')
    for path in source, checkout:
        (path / 'notes.txt').write_bytes(b'tracked\n')
    (app / 'reports').mkdir()
    html = app / 'reports' / 'report.html'
    html.write_bytes(b'Mock analysis: IndexError\r\n')
    proposal = dict(target_file='processor.py', line_number=2, original_code='return data[0]',
                    suggested_code='return data[0] if data else None')
    detail = dict(user_id=ops._UID, report_id=RID, report_type='analysis', source_file='processor.py',
                  error_type='IndexError', line_number=2, root_cause='Mock analysis', proposals_count=1,
                  proposals=[proposal], file_name=html.name, view_url=f'/api/v1/reports/{RID}/view', publication_blocker='',
                  fix_status='pending', branch_name='', publishing=False)
    (app / 'data').mkdir()
    _sql(ctx, 'auth', 'CREATE TABLE users (username,role,password_hash,salt)')
    _sql(ctx, 'auth', "INSERT INTO users VALUES (?,'viewer',?,'salt')", (ops._UID, PRIVATE))
    _sql(ctx, 'tokens', 'CREATE TABLE registrations (user_id,repo_url,base_branch,repo_token)')
    _sql(ctx, 'tokens', "INSERT INTO registrations VALUES (?,?,'main',?)", (ops._UID, origin.as_uri(), PRIVATE))
    _sql(ctx, 'reports', '''CREATE TABLE reports (report_id,user_id,report_type,publication_target,
         proposals_json,proposals_count,fix_status,branch_name,file_path,file_name,branch_url,compare_url)''')
    target = hashlib.sha256(json.dumps([origin.as_uri(), 'main']).encode()).hexdigest()
    _sql(ctx, 'reports', "INSERT INTO reports VALUES (?,?,'analysis',?,?,1,'pending','',?,?,'','')",
         (RID, ops._UID, target, json.dumps([proposal]), str(html), html.name))
    target_json = json.dumps([proposal])
    _sql(ctx, 'jobs', '''CREATE TABLE jobs (
        job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, subject_id TEXT NOT NULL DEFAULT '',
        scope_key TEXT NOT NULL DEFAULT '', idempotency_key TEXT UNIQUE,
        payload_json TEXT NOT NULL, progress_json TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3, available_at REAL NOT NULL,
        lease_owner TEXT NOT NULL DEFAULT '', lease_expires_at REAL,
        last_error TEXT NOT NULL DEFAULT '', result_json TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL)''')
    data = SimpleNamespace(origin=origin, checkout=checkout, detail=detail, pushed=False, fault='',
                           target=target, proposal_json=target_json, html_name=html.name,
                           html_path=str(html), job_id='job-durable')

    def git(path, command, *args):
        if command == 'for-each-ref':
            if path == checkout:
                assert args == ('--format=%(refname) %(objectname) %(symref)',)
                head = 'other' if data.fault == 'symbolic' else 'main'
                refs = (f'refs/heads/main {BASE} \nrefs/remotes/origin/HEAD {BASE} refs/remotes/origin/{head}\n'
                        f'refs/remotes/origin/main {BASE} \n')
                if data.fault == 'local-ref':
                    refs += f'refs/heads/extra {BASE} \n'
                return refs.encode()
            assert path == origin
            refs = f'refs/heads/main {BASE}\n'
            if data.pushed:
                ref = 'a' * 40 if data.fault == 'sha' else SHA
                refs += f'refs/heads/{BRANCH} {ref}\n'
            if data.fault == 'extra-ref':
                refs += f'refs/heads/extra {BASE}\n'
            return refs.encode()
        if command == 'rev-parse':
            return (SHA if path == origin else BASE).encode()
        if command == 'rev-list':
            return f'{SHA} {BASE if data.fault != "parent" else SHA}'.encode()
        if command == 'diff':
            return b'notes.txt\n' if data.fault == 'paths' else b'processor.py\n'
        if command == 'show':
            return b'changed' if data.fault == 'patch' else b'def pick(data):\n    return data[0] if data else None\n'
        if command == 'ls-tree':
            return b'100755' if data.fault == 'mode' and args[0] == SHA else b'100644'
        if command == 'remote':
            return b'other' if data.fault == 'remote' else origin.as_uri().encode()
        if command == 'symbolic-ref':
            if data.fault == 'origin-head' and path == origin:
                return f'refs/heads/{BRANCH}\n'.encode()
            return b'refs/heads/main\n'
        if command == 'ls-files':
            if data.fault == 'index':
                return b'changed'
            return b'staged' if (path / 'untracked.txt').exists() else b'initial'
        if command == 'fsck':
            assert path == checkout and args == ('--full', '--cache', '--no-dangling')
            if data.fault == 'disconnected':
                raise RuntimeError(f'git fsck: {PRIVATE}')
            return b''
        if command == 'cat-file':
            assert path == checkout and args == ('blob', ':notes.txt')
            if data.fault == 'missing-blob':
                raise RuntimeError(f'git cat-file: {PRIVATE}')
            return b'in progress\n' if data.fault == 'wrong-blob' else b'staged\n'
        if command == 'status' and (path / 'untracked.txt').exists():
            return b'MM notes.txt\n?? untracked.txt\n'
        assert command in ('status', 'add')
        return b''

    for module in ops, workflow, support:
        monkeypatch.setattr(module, 'git', git)
    monkeypatch.setattr(ops, 'make_origin', lambda ctx: (source, origin))
    monkeypatch.setattr(ops, 'emit_python', lambda *_: detail)
    return data


@pytest.fixture
def servers(ctx, catalog, monkeypatch):
    """Drive the real Server context and dedicated thread without spawning a child."""
    state = SimpleNamespace(controls=[], clients=[], views=[], fail_at=None, fault='', queued='queued',
                            branch=BRANCH, observed='pending', duplicate='This report already has a review branch')
    ready, done = threading.Event(), threading.Event()
    touch = Path.touch

    def signal(path, *args, **kwargs):
        touch(path, *args, **kwargs)
        if path.name == 'stop':
            done.set()

    def supervise(command, cwd, timeout):
        assert threading.current_thread() is not threading.main_thread()
        assert command[:-1] == [sys.executable, '-I', '-B', '-u', '-X', 'utf8',
                               str(Path(serve.__file__).resolve()), '--fixture']
        control = Path(command[-1])
        assert control.parent == Path(cwd) == ctx.root and timeout == 120
        state.controls.append(control)
        n = len(state.controls)
        fault = state.fault if n == state.fail_at else ''
        crash = (control / 'crash-after-push').exists()
        if crash:
            assert (control / 'crash-after-push').read_text() == RID
        if (control / 'reject-publication').exists() and fault != 'unguarded':
            (control / 'rejecting').touch()
        (control / 'pid').write_text(str(100 + n))
        (control / 'port').write_text('1234')
        (control / 'raw.log').write_bytes(OUTPUT.encode() + b'\n')
        if n == 4:
            # Simulate the recovery worker replaying the stored checkpoint.
            import time as _time
            _sql(ctx, 'jobs', "UPDATE jobs SET status='succeeded', result_json=?, "
                              "lease_owner='', lease_expires_at=NULL, finished_at=?, updated_at=? "
                              "WHERE job_id=?",
                 (json.dumps({'status': 'pushed'}), _time.time(), _time.time(), catalog.job_id))
            _sql(ctx, 'reports', 'UPDATE reports SET fix_status=?, branch_name=? WHERE report_id=?',
                 ('pushed', BRANCH, RID))
            catalog.pushed = True
        done.clear()
        ready.set()
        if fault == 'startup':
            return test_runner.TestRun(1, OUTPUT, 1, 'completed-fail', True)
        assert done.wait(3)
        result = test_runner.TestRun(74 if crash else 0, OUTPUT, 1,
                                     'completed-fail' if crash else 'completed-pass', True)
        if crash and fault != 'no-created':
            (control / 'created').write_text('bad' if fault == 'bad-created' else SHA)
        if (not crash and fault != 'no-stopped') or fault == 'stopped':
            (control / 'stopped').touch()
        if (not crash and fault != 'no-shutdown') or fault == 'shutdown':
            with (control / 'raw.log').open('ab') as stream:
                stream.write(b'logger |    ' + SHUTDOWN + b'\r\n')
        if fault == 'retry':
            (control / 'publication-calls').write_bytes(b'11')
        if fault == 'uncertain':
            result.tree_stopped = False
        if fault == 'error':
            result.error = OUTPUT
        if fault == 'outcome':
            result.outcome = 'timeout'
        if fault == 'exit':
            result.exit_code = 1
        if fault == 'overrun':
            result.duration_seconds = math.nextafter(120.0, math.inf)
        if fault in ('origin-head', 'local-ref', 'symbolic', 'disconnected', 'missing-blob', 'wrong-blob'):
            catalog.fault = fault
        return result

    class Client:
        def __init__(self, **kwargs):
            assert kwargs == dict(base_url='http://127.0.0.1:1234', trust_env=False, timeout=15)
            self.closed = False
            state.clients.append(self)

        def close(self):
            self.closed = True
            if state.fault == 'close':
                raise subprocess.TimeoutExpired(['git', 'push', PRIVATE], 15)

        def get(self, url, **kwargs):
            request = httpx.Request('GET', 'http://localhost')
            assert 0 < kwargs['timeout'] <= 15
            if url == f'/api/v1/reports/{RID}/view':
                state.views.append(url)
                return httpx.Response(200, request=request, content=b'Mock analysis: IndexError\n')
            payload = {'/health': {'status': 'healthy'}, '/api/v1/status': {'ai_provider': 'mock'},
                       '/reports': {}, f'/api/v1/user/{ops._UID}': dict(user_id=ops._UID, base_branch='main',
                                                                      repo_url=catalog.origin.as_uri()),
                       f'/api/v1/repo/{ops._UID}/status': dict(status='ready', current_branch='main',
                                                              local_path=str(catalog.checkout)),
                       '/api/v1/reports': dict(total=1, reports=[{'report_id': RID}]),
                       f'/api/v1/reports/{RID}': catalog.detail}
            if len(state.controls) == 3:
                payload[f'/api/v1/reports/{RID}'] = dict(catalog.detail, fix_status=state.observed,
                                                        publishing=True)
            if len(state.controls) == 4:
                payload[f'/api/v1/reports/{RID}'] = dict(catalog.detail, fix_status='pushed',
                                                        branch_name=BRANCH)
            return httpx.Response(200, json=payload[url], request=request)

        def post(self, url, **kwargs):
            assert 0 < kwargs.pop('timeout') <= 15
            if url == '/login':
                return httpx.Response(302, headers={'location': '/'})
            if url == '/api/v1/register':
                return httpx.Response(200, json={'websocket_url': f'ws://127.0.0.1:1234/ws/logs/{ops._UID}'},
                                      request=httpx.Request('POST', 'http://localhost'))
            assert url == ops._APPLY and kwargs == {'json': {'report_id': RID}}
            if len(state.controls) == 2:
                catalog.pushed = True
                now = __import__('time').time()
                progress = json.dumps({'states': [{
                    'tree': '1' * 40, 'parent': '2' * 40,
                    'message_sha256': '3' * 64}], 'notify_started': False})
                _sql(ctx, 'jobs',
                     'INSERT INTO jobs (job_id,kind,subject_id,scope_key,payload_json,'
                     'progress_json,status,attempts,max_attempts,available_at,lease_owner,'
                     'lease_expires_at,last_error,result_json,created_at,updated_at,finished_at) '
                     'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)',
                     (catalog.job_id, 'publish_review', RID, ops._UID,
                      json.dumps({'report_id': RID, 'user_id': ops._UID}),
                      progress, 'running', 1, 3, now, 'fixture-worker:claim', now + 120,
                      '', '', now, now))
                done.set()
                return httpx.Response(200, json={'status': state.queued, 'branch_name': state.branch, 'fixes_count': 1})
            assert len(state.controls) == 4
            return httpx.Response(409, json={'detail': state.duplicate})

    def wait_for(probe, timeout, *, deadline=None):
        if timeout == 35:
            assert ready.wait(3)
            ready.clear()
            if state.fault == 'startup':
                probe.__self__._thread.join(timeout=3)
        result = probe()
        assert result
        return result

    monkeypatch.setattr(test_runner, 'run_tests', supervise)
    monkeypatch.setattr(Path, 'touch', signal)
    monkeypatch.setattr(httpx, 'Client', Client)
    monkeypatch.setattr(support, 'wait_for', wait_for)
    return state


def test_four_lifecycles_and_independent_copies(ctx, servers, catalog):
    assert ops.run(ctx) is None
    data = _evidence(ctx)
    assert data['status'] == 'passed' and data['facts']['created_sha'] == SHA
    assert data['facts']['duplicate_status'] == 409 and data['facts']['retry_calls'] == 0
    assert len(servers.controls) == len(servers.clients) == 4 and all(c.closed for c in servers.clients)
    assert servers.views == [f'/api/v1/reports/{RID}/view'] * 4
    observed = drill.validate('operations', ctx.artifacts, ctx.root)
    assert [pid for pid, _ in observed] == [101, 102, 103, 104]
    assert observed[1][1] == data['facts']['crash_log']
    assert ops._manifest(ctx.root / 'backup') == ops._manifest(ctx.root / 'original')
    assert _sql(ctx, 'reports', 'SELECT fix_status,branch_name FROM reports') == [('pushed', BRANCH)]
    assert (catalog.checkout / 'notes.txt').read_bytes() == b'in progress\n'


@pytest.mark.parametrize('fault', ['origin-head', 'local-ref', 'symbolic'])
def test_observation_shutdown_cannot_change_refs_before_reconciliation(ctx, servers, fault):
    servers.fail_at, servers.fault = 3, fault
    with pytest.raises(AssertionError):
        ops.run(ctx)
    assert len(servers.controls) == 3
    data = _evidence(ctx)
    assert data['status'] == 'failed' and data['stage'] == 'reconcile'
    assert data['facts']['reconciled_rows'] == 1
    assert _sql(ctx, 'reports', 'SELECT fix_status,branch_name FROM reports') == [('pending', '')]


@pytest.mark.parametrize('fault,error', [('disconnected', RuntimeError), ('missing-blob', RuntimeError),
                                         ('wrong-blob', AssertionError)])
@pytest.mark.parametrize('server,stage', [(1, 'restore'), (2, 'publish'), (3, 'reconcile'), (4, 'duplicate')])
def test_lost_objects_fail_at_next_git_check(ctx, servers, server, stage, fault, error):
    # Leave the index IDs, status and worktree observations unchanged.
    servers.fail_at, servers.fault = server, fault
    with pytest.raises(error):
        ops.run(ctx)
    assert len(servers.controls) == server
    data = _evidence(ctx)
    assert data['status'] == 'failed' and data['stage'] == stage
    if server in (1, 2):
        assert 'reconciled_rows' not in data['facts']
        assert _sql(ctx, 'reports', 'SELECT fix_status,branch_name FROM reports') == [('pending', '')]
    elif server == 3:
        assert data['facts']['reconciled_rows'] == 1
        assert _sql(ctx, 'reports', 'SELECT fix_status,branch_name FROM reports') == [('pending', '')]


@pytest.mark.parametrize('url', ['https://example.invalid/view', '//example.invalid/view', '/view',
                                 '/api/v1/reports/000000000000/view', f'/api/v1/reports/{RID}/view?other=1'])
def test_seed_refuses_wrong_view_before_get(ctx, servers, catalog, url):
    catalog.detail['view_url'] = url
    with pytest.raises(ValueError, match='view path'):
        ops.run(ctx)
    assert not servers.views and len(servers.controls) == 1
    assert _evidence(ctx)['stage'] == 'seed' and not (ctx.root / 'backup').exists()


def test_restart_cannot_fetch_even_a_matching_absolute_view(ctx, pending, monkeypatch):
    pending.detail['view_url'] = 'https://example.invalid/view'
    app = Mock()
    app.report.return_value = pending.detail
    app.ready.return_value = pending.checkout
    monkeypatch.setattr(workflow, '_login', Mock())
    monkeypatch.setattr(ops, '_check_registration', Mock())
    with pytest.raises(ValueError, match='view path'):
        ops._check_live(app, pending)
    app.http.get.assert_not_called()


@pytest.mark.parametrize('method', ['get', 'post'])
def test_http_phase_timeout_does_not_permit_late_success(monkeypatch, method):
    end = math.nextafter(15.0, math.inf)
    monkeypatch.setattr(support, 'time', SimpleNamespace(monotonic=Mock(side_effect=[0, end])))
    client = Mock()
    with pytest.raises(TimeoutError, match='response'):
        getattr(support._DrillHTTP(client), method)('/api/v1/status')
    getattr(client, method).assert_called_once_with('/api/v1/status', timeout=15)


def test_wait_for_rejects_success_after_probe_deadline(monkeypatch):
    monkeypatch.setattr(support, 'time', SimpleNamespace(monotonic=Mock(side_effect=[0, 14.9, 15.1])))
    with pytest.raises(TimeoutError, match='within 15s'):
        support.wait_for(lambda: True, timeout=15)


@pytest.mark.parametrize('elapsed,request_count', [(15, 1), (14, 2)])
def test_report_shares_a_single_deadline_across_reads(ctx, monkeypatch, elapsed, request_count):
    now = 0
    budgets = []

    def get(path, timeout, **kwargs):
        nonlocal now
        budgets.append(timeout)
        if path == '/api/v1/reports':
            now = elapsed
            body = dict(total=1, reports=[{'report_id': RID}])
        else:
            assert path == f'/api/v1/reports/{RID}'
            now = math.nextafter(15.0, math.inf)
            body = dict(report_id=RID, user_id=ops._UID, report_type='analysis')
        return httpx.Response(200, json=body, request=httpx.Request('GET', 'http://localhost'))

    monkeypatch.setattr(support, 'time', SimpleNamespace(monotonic=lambda: now))
    app = support.Server(ctx)
    app.http = support._DrillHTTP(SimpleNamespace(get=get))
    with pytest.raises(TimeoutError):
        app.report(ops._UID)
    assert budgets == [15, 1][:request_count]


@pytest.mark.parametrize('n,stage', [(1, 'seed'), (2, 'publish'), (3, 'observe'), (4, 'duplicate')])
@pytest.mark.parametrize('fault', ['uncertain', 'error', 'exit', 'outcome', 'overrun'])
def test_bad_supervisor_stops_at_each_boundary(ctx, servers, n, stage, fault):
    servers.fail_at, servers.fault = n, fault
    with pytest.raises(RuntimeError, match='supervisor'):
        ops.run(ctx)
    failed = _evidence(ctx)
    assert failed['status'] == 'failed' and failed['stage'] == stage
    assert len(servers.controls) == n and all(c.closed for c in servers.clients)
    assert len(list(ctx.artifacts.glob('*.log'))) == n - 1
    if n == 1:
        assert not (ctx.root / 'backup').exists()
    if n == 2:
        facts = failed['facts']
        assert facts['crash_exit'] == (1 if fault == 'exit' else 74)
        assert facts['crash_stopped'] is False and facts['crash_log'] == servers.controls[-1].name + '.log'
    if n <= 3:
        assert _sql(ctx, 'reports', 'SELECT fix_status FROM reports') == [('pending',)]


@pytest.mark.parametrize('lane', ['operations', 'workload'])
@pytest.mark.parametrize('fault', ['', 'startup', 'no-shutdown', 'no-stopped'])
def test_private_output_and_required_shutdown(ctx, servers, lane, fault):
    ctx = replace(ctx, lane=lane)
    servers.fail_at, servers.fault = 1, fault
    if not fault:
        with support.Server(ctx) as app:
            pass
        assert app.log.read_bytes() == b'pid=101 exit=0 tree_stopped=1\n' + SHUTDOWN + b'\n'
        assert list(ctx.artifacts.iterdir()) == [app.log]
        assert len(drill._starts(ctx.root)) == 1
    else:
        with pytest.raises(RuntimeError), drill.Drill(ctx), support.Server(ctx):
            pass
        failed = _evidence(ctx)
        assert failed['status'] == 'failed' and failed['stage'] == drill.STAGES[lane][0]
        assert not list(ctx.artifacts.glob('*.log'))
    assert PRIVATE.encode() in (servers.controls[0] / 'raw.log').read_bytes()
    assert all(c.closed for c in servers.clients)


@pytest.mark.parametrize('lane', ['operations', 'workload'])
def test_cleanup_failure_still_signals_and_joins(ctx, servers, lane):
    ctx = replace(ctx, lane=lane)
    servers.fault = 'close'
    with pytest.raises(subprocess.TimeoutExpired), drill.Drill(ctx), support.Server(ctx) as app:
        pass
    assert (app.control / 'stop').exists() and not app._thread.is_alive()
    assert _evidence(ctx)['status'] == 'failed'


def test_fixture_git_calls_use_the_shorter_deadline():
    run = Mock()
    git = SimpleNamespace(_run_git=run)
    serve._limit_git_timeout(git)
    git._run_git('clone', timeout=120, check=True)
    run.assert_called_once_with('clone', timeout=15, check=True)
    git._run_git('fetch', timeout=3)
    run.assert_called_with('fetch', timeout=3)


def test_fixture_output_validates_control_before_redirection(ctx, monkeypatch):
    control = ctx.root / 'server-0123456789ab'
    control.mkdir()
    dup = Mock()
    monkeypatch.setattr(serve, 'sys', SimpleNamespace(flags=SimpleNamespace(isolated=True)))
    monkeypatch.setattr(serve, 'os', SimpleNamespace(dup2=dup, getpid=lambda: 999))
    monkeypatch.chdir(ctx.root)
    with pytest.raises(RuntimeError, match='private server'):
        serve._fixture_output(ctx.artifacts)
    dup.assert_not_called()
    serve._fixture_output(control)
    assert [call.args[1] for call in dup.call_args_list] == [1, 2]
    assert (control / 'raw.log').is_file() and (control / 'pid').read_bytes() == b'999'


@pytest.mark.parametrize('fault', ['no-created', 'bad-created', 'stopped', 'shutdown'])
def test_crash_observations_survive_invalid_evidence(ctx, servers, fault):
    servers.fail_at, servers.fault = 2, fault
    with pytest.raises((FileNotFoundError, ValueError, RuntimeError)):
        ops.run(ctx)
    failed = _evidence(ctx)
    assert failed['stage'] == 'publish' and failed['status'] == 'failed'
    assert failed['facts']['crash_exit'] == 74 and failed['facts']['crash_stopped'] is (fault == 'stopped')
    assert 'branch_verified' not in failed['facts'] and len(servers.controls) == 2


@pytest.mark.parametrize('n', [3])
@pytest.mark.parametrize('fault', ['retry', 'unguarded'])
def test_publication_guards_required_through_shutdown(ctx, servers, n, fault):
    servers.fail_at, servers.fault = n, fault
    with pytest.raises(RuntimeError, match='publication'):
        ops.run(ctx)
    failed = _evidence(ctx)
    assert failed['status'] == 'failed' and len(servers.controls) == n
    if fault == 'retry':
        assert failed['facts']['retry_calls'] == 2
    assert 'reconciled_rows' not in failed['facts']


@pytest.mark.parametrize('field,value,stage', [('branch', 'wrong', 'publish'), ('queued', 'wrong', 'publish'),
                                               ('observed', 'pushed', 'observe'),
                                               ('duplicate', 'This report is already being published', 'duplicate')])
def test_wrong_http_outcomes(ctx, servers, field, value, stage):
    setattr(servers, field, value)
    with pytest.raises(AssertionError):
        ops.run(ctx)
    failed = _evidence(ctx)
    assert failed['status'] == 'failed' and failed['stage'] == stage
    if field == 'duplicate':
        assert failed['facts']['duplicate_status'] == 409


@pytest.mark.parametrize('stage', ['backup', 'restore'])
@pytest.mark.parametrize('fault', ['html', 'checkout', 'object', 'corrupt', 'extra', 'mode', 'hardlink'])
def test_bad_copy_refused_before_any_database_git_or_server_open(ctx, catalog, monkeypatch, stage, fault):
    def copy(source, target, **kwargs):
        shutil.copytree(source, target, **kwargs)
        if target.name != ('backup' if stage == 'backup' else 'app'):
            return
        checkout = target / catalog.checkout.relative_to(ctx.root / 'app')
        pack = checkout / '.git' / 'objects' / 'one.pack'
        if fault == 'html':
            (target / 'reports' / 'report.html').unlink()
        elif fault == 'checkout':
            shutil.rmtree(checkout)
        elif fault == 'object':
            pack.unlink()
        elif fault == 'corrupt':
            pack.write_bytes(b'borked')
            if stage == 'restore':
                # Both copies now agree; only a reference to the original can catch it.
                (source / pack.relative_to(target)).write_bytes(b'borked')
        elif fault == 'extra':
            (target / 'empty').mkdir()
        elif fault == 'mode':
            pack.chmod(stat.S_IREAD)
        else:
            (catalog.origin / 'external').hardlink_to(pack)

    def forbidden(*args, **kwargs):
        pytest.fail('Opened unverified copy')

    monkeypatch.setattr(ops, '_seed', lambda ctx: None)
    monkeypatch.setattr(ops, 'shutil', SimpleNamespace(copytree=copy))
    monkeypatch.setattr(ops, '_CrashServer', forbidden)
    monkeypatch.setattr(ops, '_check_git', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    with pytest.raises(ValueError):
        ops.run(ctx)
    failed = _evidence(ctx)
    assert failed['status'] == 'failed' and failed['stage'] == stage
    assert (ctx.root / 'original').exists() is (stage == 'restore')


@pytest.mark.parametrize('kind', ['junction', 'symlink'])
def test_refuse_link_before_descent(ctx, monkeypatch, kind):
    path = ctx.root / 'app'
    path.mkdir()
    info = SimpleNamespace(st_mode=stat.S_IFDIR if kind == 'junction' else stat.S_IFLNK,
                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if kind == 'junction' else 0)
    monkeypatch.setattr(Path, 'lstat', lambda _: info)
    with pytest.raises(ValueError, match='Linked'):
        ops._manifest(path)


@pytest.fixture
def pending(ctx, catalog):
    catalog.pushed = True
    return ops._Fixture(catalog.origin, b'refs/heads/main\n', BASE, catalog.checkout,
                        ops._checkout_refs(catalog.checkout), workflow._snapshot(catalog.checkout),
                        catalog.detail, b'Mock analysis: IndexError\n', ops._read_rows(ctx))


def _insert_job(ctx, *, status='running', progress=None, lease_owner='fixture-worker:claim',
                lease_expires_at=None, attempts=1, job_id='job-durable'):
    now = __import__('time').time()
    if progress is None:
        progress = json.dumps({'states': [{
            'tree': '1' * 40, 'parent': '2' * 40,
            'message_sha256': '3' * 64}], 'notify_started': False})
    if lease_expires_at is None:
        lease_expires_at = now + 120
    _sql(ctx, 'jobs',
         'INSERT INTO jobs (job_id,kind,subject_id,scope_key,payload_json,progress_json,'
         'status,attempts,max_attempts,available_at,lease_owner,lease_expires_at,'
         'last_error,result_json,created_at,updated_at,finished_at) '
         'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)',
         (job_id, 'publish_review', RID, ops._UID, json.dumps({'report_id': RID}),
          progress, status, attempts, 3, now, lease_owner, lease_expires_at,
          '', '', now, now))


def test_activate_recovery_expires_running_job_without_editing_report(ctx, pending):
    _insert_job(ctx)
    evidence = Mock()
    ops._activate_recovery(ctx, evidence, pending)
    evidence.record.assert_called_once_with('reconcile', reconciled_rows=1)
    row = ops._job_row(ctx, RID)
    assert row['status'] == 'running' and row['lease_expires_at'] == 0
    assert ops._read_rows(ctx) == pending.rows


def test_activate_recovery_requires_running_job_with_checkpoint(ctx, pending):
    with pytest.raises(AssertionError):
        ops._activate_recovery(ctx, Mock(), pending)
    _insert_job(ctx, status='succeeded')
    with pytest.raises(AssertionError):
        ops._activate_recovery(ctx, Mock(), pending)
    _sql(ctx, 'jobs', "UPDATE jobs SET status='running', progress_json=? WHERE job_id=?",
         (json.dumps({'states': []}), 'job-durable'))
    with pytest.raises(AssertionError):
        ops._activate_recovery(ctx, Mock(), pending)
    _sql(ctx, 'jobs', 'UPDATE jobs SET progress_json=?, lease_owner=? WHERE job_id=?',
         (json.dumps({'states': [{'tree': '1' * 40, 'parent': '2' * 40,
                                  'message_sha256': '3' * 64}]}), 'owner', 'job-durable'))
    _insert_job(ctx, job_id='job-extra')
    with pytest.raises(AssertionError):
        ops._activate_recovery(ctx, Mock(), pending)
    assert ops._read_rows(ctx) == pending.rows


async def test_crash_hook_delegates_once_and_stops_before_return(ctx, monkeypatch):
    publish = AsyncMock(return_value=SHA)
    service = SimpleNamespace(publish_fixes=publish)
    (ctx.root / 'crash-after-push').write_text(RID)
    serve._instrument(ctx.root, service)

    def exit_now(code):
        assert (ctx.root / 'created').read_bytes() == SHA.encode()
        raise SystemExit(code)

    monkeypatch.setattr(serve, 'os', SimpleNamespace(_exit=exit_now, fsync=os.fsync))
    with pytest.raises(RuntimeError):
        await service.publish_fixes(ops._UID, 'main', 'other', [], '', '')
    publish.assert_not_awaited()
    with pytest.raises(SystemExit) as stopped:
        await service.publish_fixes(ops._UID, 'main', BRANCH, [], '', '')
    assert stopped.value.code == 74
    with pytest.raises(FileNotFoundError):
        await service.publish_fixes(ops._UID, 'main', BRANCH, [], '', '')
    publish.assert_awaited_once_with(ops._UID, 'main', BRANCH, [], '', '')


async def test_reject_hook_records_calls_without_delegating(ctx):
    publish = AsyncMock()
    service = SimpleNamespace(publish_fixes=publish)
    (ctx.root / 'reject-publication').touch()
    serve._instrument(ctx.root, service)
    assert (ctx.root / 'rejecting').exists()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await service.publish_fixes()
    publish.assert_not_awaited()
    assert (ctx.root / 'publication-calls').read_bytes() == b'11'
